"""
Agente recolector de datos oficiales sobre criminalidad en Argentina.

En cada ejecución:
  1. Pide a cada portal oficial (CKAN) la lista actual de archivos de cada dataset.
  2. Descarga los archivos CSV y verifica si cambiaron (huella SHA-256).
  3. Valida cada archivo: codificación, separador, columnas y cantidad de filas.
     Si un archivo cambió de estructura respecto de la versión anterior,
     NO lo reemplaza y marca la ejecución como fallida (GitHub te avisa por mail).
  4. Guarda los archivos comprimidos en data/ y deja registro de todo en registro/.
  5. Busca informes PDF nuevos de PROCUNAR y los guarda en documentos/.

Nada se inventa ni se completa: si una fuente no responde, queda registrado como error.
"""

import csv
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import noticias_mpf  # noqa: E402

RAIZ = Path(__file__).resolve().parent.parent
CONFIG = RAIZ / "config" / "fuentes.yml"
DIR_DATOS = RAIZ / "data"
DIR_DOCS = RAIZ / "documentos"
DIR_REG = RAIZ / "registro"
ESTADO = DIR_REG / "estado.json"
HISTORIAL = DIR_REG / "historial.csv"

AHORA = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
SESION = requests.Session()
SESION.headers["User-Agent"] = "observatorio-delito/1.0 (recolector de datos abiertos)"
TIMEOUT = 120


# ---------------------------------------------------------------- utilidades

def pedir(url, intentos=3, **kw):
    """GET con reintentos. Devuelve la respuesta o lanza la última excepción."""
    ultimo = None
    for i in range(intentos):
        try:
            r = SESION.get(url, timeout=TIMEOUT, **kw)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            ultimo = e
            time.sleep(5 * (i + 1))
    raise ultimo


def nombre_seguro(texto):
    texto = unquote(texto).strip().lower()
    texto = re.sub(r"[^a-z0-9._-]+", "_", texto)
    return texto.strip("_")[:120] or "archivo"


def decodificar(contenido):
    """Prueba UTF-8 y, si falla, Windows-1252 (el SNIC usó ambas)."""
    for cod in ("utf-8-sig", "cp1252"):
        try:
            return contenido.decode(cod), cod
        except UnicodeDecodeError:
            continue
    return contenido.decode("latin-1"), "latin-1"


def inspeccionar_csv(texto):
    """Devuelve separador, columnas y cantidad de filas de datos."""
    muestra = texto[:20000]
    try:
        separador = csv.Sniffer().sniff(muestra, delimiters=",;\t|").delimiter
    except csv.Error:
        separador = ","
    lector = csv.reader(io.StringIO(texto), delimiter=separador)
    columnas = next(lector, [])
    filas = sum(1 for _ in lector)
    return separador, [c.strip() for c in columnas], filas


def cargar_estado():
    if ESTADO.exists():
        return json.loads(ESTADO.read_text(encoding="utf-8"))
    return {"recursos": {}, "documentos": {}}


def anotar_historial(fila):
    nuevo = not HISTORIAL.exists()
    with HISTORIAL.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=[
            "fecha_utc", "fuente", "recurso", "url", "estado", "detalle",
            "sha256", "filas", "columnas", "codificacion", "separador"])
        if nuevo:
            w.writeheader()
        w.writerow({k: fila.get(k, "") for k in w.fieldnames})


# ---------------------------------------------------------------- datasets CKAN

def recursos_ckan(portal, dataset):
    url = f"{portal.rstrip('/')}/api/3/action/package_show"
    datos = pedir(url, params={"id": dataset}).json()
    if not datos.get("success"):
        raise RuntimeError(f"el portal respondió sin éxito para {dataset}")
    paquete = datos["result"]
    return paquete, paquete.get("resources", [])


def registrar_problema(fuente, resumen, mensaje):
    """Las fuentes marcadas como opcionales no ponen la ejecución en rojo."""
    if fuente.get("opcional"):
        resumen["avisos"].append(mensaje + " (fuente opcional)")
    else:
        resumen["errores"].append(mensaje)


def buscar_candidatos(fuente):
    """Si el dataset cambió de nombre, busca en el portal los que se le parecen."""
    if not fuente.get("busqueda"):
        return []
    try:
        url = f"{fuente['portal'].rstrip('/')}/api/3/action/package_search"
        datos = pedir(url, intentos=1, params={"q": fuente["busqueda"], "rows": 5}).json()
        return [f"{p['name']} ({p.get('title', '')})" for p in datos["result"]["results"]]
    except Exception:
        return []


def procesar_dataset(fuente, estado, resumen):
    fid = fuente["id"]
    formatos = {f.lower() for f in fuente.get("formatos", ["csv"])}
    filtro = re.compile(fuente["filtro_nombre"], re.I) if fuente.get("filtro_nombre") else None

    # "dataset" puede ser un nombre o una lista de nombres posibles: se prueba en orden
    nombres = fuente["dataset"] if isinstance(fuente["dataset"], list) else [fuente["dataset"]]
    # Primero se prueba el último nombre que funcionó
    conocido = estado.setdefault("datasets_ok", {}).get(fid)
    if conocido:
        nombres = [conocido] + [n for n in nombres if n != conocido]
    paquete = recursos = error = None
    for nombre in nombres:
        try:
            paquete, recursos = recursos_ckan(fuente["portal"], nombre)
            fuente["dataset_usado"] = nombre
            break
        except Exception as e:
            error = e
    if paquete is None and fuente.get("titulo_patron"):
        # Busca en el portal un dataset cuyo TÍTULO coincida (por si cambió el nombre interno)
        try:
            url = f"{fuente['portal'].rstrip('/')}/api/3/action/package_search"
            datos = pedir(url, intentos=2, params={"q": fuente.get("busqueda", "SNIC"), "rows": 25}).json()
            patron_t = re.compile(fuente["titulo_patron"], re.I)
            for p in datos["result"]["results"]:
                if patron_t.search(p.get("title", "")):
                    paquete, recursos = p, p.get("resources", [])
                    fuente["dataset_usado"] = p["name"]
                    resumen["avisos"].append(f"{fid}: dataset encontrado por título como '{p['name']}'")
                    break
        except Exception as e2:
            error = e2
    if paquete is None and fuente.get("urls_directas"):
        # Último recurso: archivos publicados directamente en el servidor oficial del organismo
        paquete = {}
        recursos = [{"name": Path(u).name, "url": u, "format": "CSV"} for u in fuente["urls_directas"]]
        fuente["dataset_usado"] = fuente["dataset"][0] if isinstance(fuente["dataset"], list) else fuente["dataset"]
        resumen["avisos"].append(f"{fid}: el portal no lo encontró; se usaron los enlaces directos del servidor oficial")
    if paquete is None:
        e = error
        anotar_historial({"fecha_utc": AHORA, "fuente": fid, "estado": "ERROR_PORTAL",
                          "detalle": str(e)[:300]})
        mensaje = f"{fid}: no se pudo consultar el portal ({e})"
        candidatos = buscar_candidatos(fuente)
        if candidatos:
            mensaje += " | Datasets parecidos en el portal: " + " ; ".join(candidatos)
        # Si ya hay datos validados de esta fuente, una falla pasajera del portal
        # no pone la ejecución en rojo; se avisa y se conservan los datos anteriores.
        # Tras 4 fallas seguidas pasa a ser un error.
        fallas = estado.setdefault("fallas_portal", {})
        fallas[fid] = fallas.get(fid, 0) + 1
        tiene_datos = any(k.startswith(fid + "/") for k in estado["recursos"])
        if tiene_datos and fallas[fid] < 4 and not fuente.get("opcional"):
            resumen["avisos"].append(
                f"{mensaje} — falla {fallas[fid]} de 4 toleradas; se conservan los datos ya validados")
        else:
            registrar_problema(fuente, resumen, mensaje)
        return

    estado.setdefault("fallas_portal", {}).pop(fid, None)
    if fuente.get("dataset_usado") and paquete:
        estado["datasets_ok"][fid] = fuente["dataset_usado"]

    elegidos = []
    for r in recursos:
        fmt = (r.get("format") or "").lower()
        url = r.get("url") or ""
        if fmt not in formatos and not any(url.lower().endswith("." + f) for f in formatos):
            continue
        texto_busqueda = f"{r.get('name', '')} {url}"
        if filtro and not filtro.search(texto_busqueda):
            continue
        elegidos.append(r)

    if not elegidos:
        registrar_problema(fuente, resumen, f"{fid}: el dataset no tiene archivos que coincidan con el filtro")
        anotar_historial({"fecha_utc": AHORA, "fuente": fid, "estado": "SIN_ARCHIVOS"})
        return

    for r in elegidos:
        procesar_recurso(fuente, paquete, r, estado, resumen)


def procesar_recurso(fuente, paquete, recurso, estado, resumen):
    fid = fuente["id"]
    url = recurso["url"]
    base = nombre_seguro(Path(urlparse(url).path).name or recurso.get("name", ""))
    if not base.endswith(".csv"):
        base += ".csv"
    clave = f"{fid}/{base}"
    previo = estado["recursos"].get(clave, {})
    fila = {"fecha_utc": AHORA, "fuente": fid, "recurso": recurso.get("name", base), "url": url}

    try:
        contenido = pedir(url).content
    except Exception as e:
        fila.update(estado="ERROR_DESCARGA", detalle=str(e)[:300])
        anotar_historial(fila)
        opc = fuente.get("recursos_opcionales")
        if opc and re.search(opc, base, re.I):
            resumen["avisos"].append(f"{clave}: no se pudo descargar ({e}) (archivo opcional)")
        else:
            registrar_problema(fuente, resumen, f"{clave}: no se pudo descargar ({e})")
        return

    huella = hashlib.sha256(contenido).hexdigest()
    fila["sha256"] = huella
    if previo.get("sha256") == huella:
        fila.update(estado="SIN_CAMBIOS", filas=previo.get("filas"),
                    columnas=len(previo.get("columnas", [])))
        anotar_historial(fila)
        resumen["sin_cambios"].append(clave)
        return

    texto, codificacion = decodificar(contenido)
    separador, columnas, filas = inspeccionar_csv(texto)
    fila.update(filas=filas, columnas=len(columnas), codificacion=codificacion, separador=separador)

    problemas = []
    if filas == 0:
        problemas.append("el archivo no tiene filas de datos")
    if len(columnas) < 2:
        problemas.append("se detectó una sola columna (separador desconocido)")
    aceptar = os.environ.get("ACEPTAR_CAMBIOS", "").lower() in ("1", "true", "si", "sí")
    if previo.get("columnas") and previo["columnas"] != columnas and not aceptar:
        faltan = [c for c in previo["columnas"] if c not in columnas]
        nuevas = [c for c in columnas if c not in previo["columnas"]]
        problemas.append(f"cambió la estructura. Faltan: {faltan or '-'}. Nuevas: {nuevas or '-'}")
    if previo.get("filas") and filas < 0.5 * previo["filas"] and not aceptar:
        problemas.append(f"tiene muchas menos filas que antes ({filas} vs {previo['filas']})")

    if problemas:
        fila.update(estado="REVISAR", detalle=" | ".join(problemas))
        anotar_historial(fila)
        resumen["revisar"].append(f"{clave}: " + " | ".join(problemas))
        # Se guarda aparte para inspección, sin tocar la versión validada
        cuarentena = DIR_DATOS / "_cuarentena" / fid
        cuarentena.mkdir(parents=True, exist_ok=True)
        (cuarentena / (base + ".gz")).write_bytes(gzip.compress(contenido))
        return

    # Se guarda normalizado: UTF-8 y separador coma, comprimido
    destino = DIR_DATOS / fid
    destino.mkdir(parents=True, exist_ok=True)
    salida = io.StringIO()
    escritor = csv.writer(salida)
    for fila_csv in csv.reader(io.StringIO(texto), delimiter=separador):
        escritor.writerow(fila_csv)
    comprimido = gzip.compress(salida.getvalue().encode("utf-8"), mtime=0)
    if len(comprimido) > 95 * 1024 * 1024:  # GitHub no acepta archivos de más de 100 MB
        fila.update(estado="ERROR_TAMANO", detalle=f"{len(comprimido)} bytes comprimido")
        anotar_historial(fila)
        resumen["errores"].append(f"{clave}: demasiado grande para GitHub aun comprimido")
        return
    (destino / (base + ".gz")).write_bytes(comprimido)

    estado["recursos"][clave] = {
        "fuente": fuente["nombre"], "organismo": fuente["organismo"],
        "dataset_url": f"{fuente['portal'].rstrip('/')}/dataset/{fuente['dataset_usado']}",
        "recurso": recurso.get("name"), "url": url, "sha256": huella,
        "filas": filas, "columnas": columnas,
        "codificacion_original": codificacion, "separador_original": separador,
        "modificado_en_portal": recurso.get("last_modified") or recurso.get("created"),
        "descargado_utc": AHORA,
    }
    fila["estado"] = "ACTUALIZADO" if previo else "NUEVO"
    anotar_historial(fila)
    resumen["actualizados"].append(f"{clave} ({filas} filas)")


# ---------------------------------------------------------------- documentos PDF

class Enlaces(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for k, v in attrs:
                if k == "href" and v:
                    self.hrefs.append(v)


def procesar_documentos_directos(fuente, estado, resumen):
    """Documentos con dirección conocida en el servidor oficial (p. ej. el Informe SNIC de cada año)."""
    fid = fuente["id"]
    anio = dt.datetime.now(dt.timezone.utc).year
    urls = [fuente["url"].format(anio=a) for a in range(fuente.get("desde", anio - 1), anio + 1)]
    destino = DIR_DOCS / fid
    for url in urls:
        if url in estado["documentos"]:
            continue
        try:
            r = SESION.get(url, timeout=TIMEOUT)
        except requests.RequestException:
            continue
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            continue  # todavía no publicado
        destino.mkdir(parents=True, exist_ok=True)
        nombre = nombre_seguro(Path(urlparse(url).path).name)
        (destino / nombre).write_bytes(r.content)
        estado["documentos"][url] = {"fuente": fuente["nombre"], "archivo": f"documentos/{fid}/{nombre}",
                                     "sha256": hashlib.sha256(r.content).hexdigest(), "descargado_utc": AHORA}
        anotar_historial({"fecha_utc": AHORA, "fuente": fid, "recurso": nombre, "url": url, "estado": "NUEVO",
                          "sha256": estado["documentos"][url]["sha256"]})
        resumen["documentos_nuevos"].append(nombre)


def procesar_documentos(fuente, estado, resumen):
    if fuente.get("url"):
        return procesar_documentos_directos(fuente, estado, resumen)
    fid = fuente["id"]
    patron = re.compile(fuente.get("patron_pdf", "."))
    encontrados = set()
    for pagina in fuente["paginas"]:
        try:
            html = pedir(pagina).text
        except Exception as e:
            anotar_historial({"fecha_utc": AHORA, "fuente": fid, "url": pagina,
                              "estado": "ERROR_PAGINA", "detalle": str(e)[:300]})
            resumen["avisos"].append(f"{fid}: no se pudo leer {pagina}")
            continue
        p = Enlaces()
        p.feed(html)
        for h in p.hrefs:
            completo = urljoin(pagina, h)
            archivo = unquote(Path(urlparse(completo).path).name)
            if archivo.lower().endswith(".pdf") and patron.search(archivo):
                encontrados.add(completo)

    # Quita documentos guardados antes que ya no cumplen el criterio
    for url in list(estado["documentos"]):
        info = estado["documentos"][url]
        if info.get("fuente") == fuente["nombre"]:
            archivo = unquote(Path(urlparse(url).path).name)
            if not patron.search(archivo):
                (RAIZ / info["archivo"]).unlink(missing_ok=True)
                del estado["documentos"][url]
                resumen["avisos"].append(f"{fid}: se quitó {archivo} (no es un informe)")

    destino = DIR_DOCS / fid
    for url in sorted(encontrados):
        if url in estado["documentos"]:
            continue
        try:
            contenido = pedir(url).content
        except Exception as e:
            anotar_historial({"fecha_utc": AHORA, "fuente": fid, "url": url,
                              "estado": "ERROR_DESCARGA", "detalle": str(e)[:300]})
            continue
        if not contenido.startswith(b"%PDF"):
            continue
        destino.mkdir(parents=True, exist_ok=True)
        nombre = nombre_seguro(Path(urlparse(url).path).name)
        (destino / nombre).write_bytes(contenido)
        estado["documentos"][url] = {
            "fuente": fuente["nombre"], "archivo": f"documentos/{fid}/{nombre}",
            "sha256": hashlib.sha256(contenido).hexdigest(), "descargado_utc": AHORA}
        anotar_historial({"fecha_utc": AHORA, "fuente": fid, "recurso": nombre, "url": url,
                          "estado": "NUEVO", "sha256": estado["documentos"][url]["sha256"]})
        resumen["documentos_nuevos"].append(nombre)


# ---------------------------------------------------------------- principal

def escribir_resumen(resumen):
    lineas = [f"# Resumen de la ejecución ({AHORA})", ""]
    secciones = [
        ("actualizados", "Archivos nuevos o actualizados"),
        ("documentos_nuevos", "Informes PDF nuevos"),
        ("revisar", "⚠️ Archivos que cambiaron de estructura (NO se reemplazaron, revisar)"),
        ("errores", "❌ Errores"),
        ("avisos", "Avisos"),
        ("sin_cambios", "Sin cambios desde la última ejecución"),
    ]
    for clave, titulo in secciones:
        items = resumen[clave]
        lineas.append(f"## {titulo}: {len(items)}")
        lineas += [f"- {i}" for i in items]
        lineas.append("")
    texto = "\n".join(lineas)
    (DIR_REG / "ultima_ejecucion.md").write_text(texto, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(texto)
    print(texto)


def main():
    DIR_REG.mkdir(parents=True, exist_ok=True)
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    estado = cargar_estado()
    resumen = {k: [] for k in ("actualizados", "documentos_nuevos", "revisar",
                               "errores", "avisos", "sin_cambios")}

    for fuente in config.get("datasets", []):
        procesar_dataset(fuente, estado, resumen)
    for fuente in config.get("documentos", []):
        procesar_documentos(fuente, estado, resumen)
    for fuente in config.get("noticias_oficiales", []):
        try:
            noticias_mpf.recolectar(fuente, pedir, DIR_DATOS, DIR_REG, AHORA, resumen)
        except Exception as e:
            resumen["errores"].append(f"{fuente['id']}: falló la recolección ({e})")

    estado["ultima_ejecucion_utc"] = AHORA
    ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
    escribir_resumen(resumen)

    # Si algo necesita revisión o falló, la ejecución termina en rojo
    # para que GitHub te mande un mail. Lo que sí se descargó bien igual se guarda.
    if resumen["revisar"] or resumen["errores"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
