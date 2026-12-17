"""
Recolector de casos comunicados por el Ministerio Público Fiscal de la Nación
en su portal oficial de noticias (https://www.fiscales.gob.ar).

Por cada nota de las secciones configuradas guarda:
  fecha, sección, título, bajada, URL oficial, localidad y provincia del hecho
  (ubicadas con la API oficial Georef del Estado argentino), cantidades de droga
  mencionadas y si se menciona un país limítrofe.

IMPORTANTE: son los casos que el MPF eligió comunicar, no una estadística completa.
Sirven para ubicar y describir casos con fuente oficial, no para medir el total del delito.
No se guarda el texto completo ni se extraen nombres de personas.
"""

import csv
import html
import json
import re
import time
import unicodedata
from pathlib import Path

GEOREF = "https://apis.datos.gob.ar/georef/api/localidades"
CAMPOS = ["fecha", "seccion", "titulo", "bajada", "url", "lugar_titulo", "localidad",
          "provincia", "lat", "lon", "ubicacion", "provincias_posibles", "kilos_cocaina", "kilos_marihuana",
          "otras_drogas", "pais_limitrofe", "recolectado_utc"]

PROVINCIAS = ["Buenos Aires", "Ciudad Autónoma de Buenos Aires", "Catamarca", "Chaco",
              "Chubut", "Córdoba", "Corrientes", "Entre Ríos", "Formosa", "Jujuy",
              "La Pampa", "La Rioja", "Mendoza", "Misiones", "Neuquén", "Río Negro",
              "Salta", "San Juan", "San Luis", "Santa Cruz", "Santa Fe",
              "Santiago del Estero", "Tierra del Fuego", "Tucumán"]
# Lugares frecuentes en los títulos que no son localidades de Georef
LUGARES_FIJOS = {
    "comodoro py": ("Ciudad Autónoma de Buenos Aires", "Ciudad Autónoma de Buenos Aires"),
    "caba": ("Ciudad Autónoma de Buenos Aires", "Ciudad Autónoma de Buenos Aires"),
    "ciudad de buenos aires": ("Ciudad Autónoma de Buenos Aires", "Ciudad Autónoma de Buenos Aires"),
}
PAISES = ["Bolivia", "Paraguay", "Brasil", "Chile", "Uruguay"]
DROGA = r"(\d{1,3}(?:\.\d{3})*(?:,\d+)?|\d+(?:,\d+)?)\s*(kilos?|kg|toneladas?)\s+(?:y\s+medio\s+)?de\s+([a-záéíóúñ ]{3,25})"


def sin_acentos(t):
    return "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn").lower()


def meta(html_txt, prop):
    m = re.search(rf'<meta property="{prop}" content="([^"]*)"', html_txt)
    return html.unescape(m.group(1)).strip() if m else ""


def a_numero(txt):
    return float(txt.replace(".", "").replace(",", "."))


def drogas(texto):
    coca = mari = 0.0
    otras = set()
    for cant, unidad, sust in re.findall(DROGA, texto, flags=re.I):
        kilos = a_numero(cant) * (1000 if unidad.lower().startswith("tonelada") else 1)
        s = sin_acentos(sust)
        if "cocain" in s:
            coca += kilos
        elif "marihuana" in s or "cannabis" in s:
            mari += kilos
        else:
            otras.add(sust.strip().split(" ")[0])
    return (round(coca, 2) or "", round(mari, 2) or "", ";".join(sorted(otras)))


class Ubicador:
    """Ubica localidades con la API oficial Georef y guarda los resultados en caché."""

    def __init__(self, pedir, cache_path):
        self.pedir = pedir
        self.path = cache_path
        self.cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}

    def guardar(self):
        self.path.write_text(json.dumps(self.cache, ensure_ascii=False, indent=1), encoding="utf-8")

    def candidatos(self, nombre):
        clave = sin_acentos(nombre)
        if clave not in self.cache:
            try:
                r = self.pedir(GEOREF, params={"nombre": nombre, "max": 20, "aplanar": "true",
                                               "campos": "nombre,provincia.nombre,centroide"})
                self.cache[clave] = [
                    {"localidad": x["nombre"], "provincia": x["provincia_nombre"],
                     "lat": x["centroide_lat"], "lon": x["centroide_lon"]}
                    for x in r.json().get("localidades", [])
                    if sin_acentos(x["nombre"]) == clave]
            except Exception:
                return None  # no se guarda en caché: se reintenta la próxima vez
            time.sleep(0.3)
        return self.cache[clave]

    def ubicar(self, lugar, texto):
        """Devuelve (localidad, provincia, lat, lon, calidad, provincias_posibles)."""
        r = self._ubicar(lugar, texto)
        return r if len(r) == 6 else r + ("",)

    def _ubicar(self, lugar, texto):
        if not lugar:
            return ("", "", "", "", "sin_lugar")
        fijo = LUGARES_FIJOS.get(sin_acentos(lugar))
        if fijo:
            return (fijo[0], fijo[1], "", "", "lugar_conocido")
        cands = self.candidatos(lugar)
        if cands is None:
            return ("", "", "", "", "error_georef")
        provincias = {c["provincia"] for c in cands}
        if len(provincias) == 1:
            c = cands[0]
            return (c["localidad"], c["provincia"], c["lat"], c["lon"], "georef")
        if len(provincias) > 1:
            # Desempata solo si el texto oficial nombra una de esas provincias
            mencionadas = [p for p in provincias if sin_acentos(p) in sin_acentos(texto)]
            if len(mencionadas) == 1:
                c = next(c for c in cands if c["provincia"] == mencionadas[0])
                return (c["localidad"], c["provincia"], c["lat"], c["lon"], "georef_desempatado")
            return (lugar, "", "", "", "ambigua", ";".join(sorted(provincias)))
        # No es localidad: puede ser una provincia
        for p in PROVINCIAS:
            if sin_acentos(p) == sin_acentos(lugar):
                return ("", p, "", "", "provincia")
        return (lugar, "", "", "", "no_encontrada")


def recolectar(fuente, pedir, dir_datos, dir_reg, ahora, resumen):
    destino = dir_datos / fuente["id"]
    destino.mkdir(parents=True, exist_ok=True)
    archivo = destino / "casos.csv"
    existentes = {}
    if archivo.exists():
        with archivo.open(encoding="utf-8") as f:
            existentes = {r["url"]: r for r in csv.DictReader(f)}

    ubicador = Ubicador(pedir, dir_reg / "georef_cache.json")
    nuevos = []
    base = fuente["sitio"].rstrip("/")
    for seccion in fuente["secciones"]:
        for pagina in range(1, fuente.get("paginas_max", 20) + 1):
            url_pag = f"{base}/{seccion}/" + (f"page/{pagina}/" if pagina > 1 else "")
            try:
                listado = pedir(url_pag).text
            except Exception as e:
                resumen["avisos"].append(f"{fuente['id']}: no se pudo leer {url_pag} ({e})")
                break
            enlaces = sorted(set(re.findall(
                rf'href="({re.escape(base)}/{seccion}/(?!page/|feed/)[a-z0-9-]+/)"', listado)))
            if not enlaces:
                break
            faltan = [u for u in enlaces if u not in existentes]
            if not faltan and pagina > 1:
                break  # ya estaba todo recolectado de aquí en adelante
            for url in faltan:
                try:
                    nota = pedir(url).text
                except Exception:
                    continue
                titulo = meta(nota, "og:title")
                bajada = meta(nota, "og:description")
                fecha = meta(nota, "article:published_time")[:10]
                if not titulo or not fecha:
                    continue
                lugar = titulo.split(":", 1)[0].strip() if ":" in titulo[:45] else ""
                if len(lugar.split()) > 4 or re.search(r'["“”«»]', lugar):
                    lugar = ""  # es una cita u otra frase, no un lugar
                texto = f"{titulo} {bajada}"
                loc, prov, lat, lon, calidad, posibles = ubicador.ubicar(lugar, texto)
                coca, mari, otras = drogas(texto)
                fila = {"fecha": fecha, "seccion": seccion, "titulo": titulo, "bajada": bajada,
                        "url": url, "lugar_titulo": lugar, "localidad": loc, "provincia": prov,
                        "lat": lat, "lon": lon, "ubicacion": calidad, "provincias_posibles": posibles,
                        "kilos_cocaina": coca, "kilos_marihuana": mari, "otras_drogas": otras,
                        "pais_limitrofe": ";".join(p for p in PAISES if p in texto),
                        "recolectado_utc": ahora}
                existentes[url] = fila
                nuevos.append(fila)
                time.sleep(fuente.get("pausa_segundos", 0.5))

    ubicador.guardar()
    filas = sorted(existentes.values(), key=lambda r: (r["fecha"], r["url"]), reverse=True)
    with archivo.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CAMPOS)
        w.writeheader()
        for r in filas:
            w.writerow({k: r.get(k, "") for k in CAMPOS})
    if nuevos:
        ubicados = sum(1 for r in nuevos if r["provincia"])
        resumen["actualizados"].append(
            f"{fuente['id']}/casos.csv: {len(nuevos)} casos nuevos "
            f"({ubicados} con provincia identificada), {len(filas)} en total")
    else:
        resumen["sin_cambios"].append(f"{fuente['id']}/casos.csv")
    return nuevos
