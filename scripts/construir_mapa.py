"""
Construye los datos del mapa (carpeta docs/) a partir de los archivos oficiales
que el agente recolector guarda en data/.

Todas las cifras salen de las fuentes oficiales; este script solo las ordena,
calcula tasas e índices con una metodología explícita (ver docs/metodologia.md)
y une cada dato con su ubicación oficial (límites del IGN).
"""

import csv
import gzip
import io
import json
import math
import re
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import requests
from shapely.geometry import shape, Point, mapping
from shapely.ops import unary_union
from shapely.strtree import STRtree

RAIZ = Path(__file__).resolve().parent.parent
DATA = RAIZ / "data"
GEO = RAIZ / "geo"
SALIDA = RAIZ / "docs" / "datos"
REG = RAIZ / "registro"

# ------------------------------------------------------------------ fuentes geográficas oficiales
WFS = ("https://wms.ign.gob.ar/geoserver/ows?service=WFS&version=1.0.0&request=GetFeature"
       "&outputFormat=application/json&typeName=")
FUENTES_GEO = {
    "departamentos.geojson": "https://infra.datos.gob.ar/georef/departamentos.geojson",
    "provincias.geojson": "https://infra.datos.gob.ar/georef/provincias.geojson",
    "pasos_frontera.json": WFS + "ign:pasos_de_fronteras_internacionales",
    "limite_internacional.json": WFS + "ign:linea_de_limite_FA004",
    "puestos_control.json": WFS + "ign:controles_AH070",
    "aeropuertos.json": WFS + "ign:puntos_de_transporte_aereo_GB005",
    "puertos.json": WFS + "ign:puntos_de_puertos_y_muelles_BB005",
    "rutas_nacionales.json": WFS + "ign:vial_nacional",
}
INFORME_SNIC = "https://cloud-snic.minseg.gob.ar/Informes/SNIC/Informe_SNIC_Nacional_{anio}.pdf"


def categoria_control(nombre, tipo):
    t = norm(f"{tipo or ''} {nombre or ''}")
    if "aeropuerto" in t:
        return None  # ya está en la capa de aeropuertos
    for clave, cat in [("aduan", "Aduana"), ("migracion", "Migraciones"), ("gendarm", "Gendarmería"),
                       ("caminera", "Policía caminera"), ("policia", "Policía"),
                       ("sanitari", "Control sanitario"), ("fitosanit", "Control sanitario"),
                       ("aliment", "Control sanitario"), ("complejo", "Paso / complejo fronterizo"),
                       ("paso", "Paso / complejo fronterizo"), ("limitrofe", "Puesto limítrofe"),
                       ("resguardo", "Aduana")]:
        if clave in t:
            return cat
    return "Puesto de control"

# ------------------------------------------------------------------ componentes del índice (códigos SNIC)
COMPONENTES = {
    "homicidios": {"nombre": "Homicidios dolosos", "codigos": ["1"]},
    "robos": {"nombre": "Robos (incluye agravados por lesiones o muerte)", "codigos": ["15", "17"]},
    "narco": {"nombre": "Narcotráfico (comercialización, organización, contrabando y otros de la Ley 23.737)",
              "codigos": ["28_2", "28_4", "28_5", "28_8", "28_9"]},
    "armas": {"nombre": "Armas de fuego (tenencia, portación, acopio y comercialización ilegal)",
              "codigos": ["22_2", "22_3", "22_4", "22_5"]},
    "trata": {"nombre": "Trata de personas", "codigos": ["14_1", "14_2"]},
    "contrabando": {"nombre": "Contrabando (simple, agravado y de armas o materiales peligrosos)",
                    "codigos": ["29_5", "29_6", "29_7"]},
}
COMP_FRONTERA = ["narco", "contrabando", "trata", "armas", "homicidios"]
ANIO_INICIO_SERIES = 2017  # desde 2017 el SNIC desagrega narcotráfico, armas, trata y contrabando
POB_VOLATIL = 10000
PAISES = ["Bolivia", "Paraguay", "Brasil", "Chile", "Uruguay"]


def norm(t):
    t = "".join(c for c in unicodedata.normalize("NFD", str(t)) if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t.lower()).strip()


def num(x):
    if x is None or x == "" or x == "NA":
        return 0.0
    try:
        return float(str(x).replace(",", "."))
    except ValueError:
        return 0.0


def leer_csv(ruta):
    abrir = gzip.open if str(ruta).endswith(".gz") else open
    with abrir(ruta, "rt", encoding="utf-8") as f:
        yield from csv.DictReader(f)


def obtener_geo():
    GEO.mkdir(exist_ok=True)
    for nombre, url in FUENTES_GEO.items():
        destino = GEO / nombre
        if destino.exists() and destino.stat().st_size > 1000:
            continue
        r = requests.get(url, timeout=300)
        r.raise_for_status()
        json.loads(r.content)  # valida que sea JSON
        destino.write_bytes(r.content)
        print(f"descargado {nombre}")


def redondear(geom, dec=4):
    def r(c):
        if isinstance(c[0], (list, tuple)):
            return [r(x) for x in c]
        return [round(c[0], dec), round(c[1], dec)]
    g = mapping(geom)
    return {"type": g["type"], "coordinates": r(g["coordinates"])}


def escribir(nombre, obj):
    SALIDA.mkdir(parents=True, exist_ok=True)
    (SALIDA / nombre).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")),
                                 encoding="utf-8")


def percentiles(valores):
    """Percentil (0-1) de cada valor dentro del conjunto, con empates promediados."""
    orden = sorted(valores)
    n = len(orden)
    pos = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and orden[j + 1] == orden[i]:
            j += 1
        pos[orden[i]] = ((i + j) / 2) / (n - 1) if n > 1 else 0.5
        i = j + 1
    return [pos[v] for v in valores]


# ================================================================== principal
def main():
    obtener_geo()
    estado = json.loads((REG / "estado.json").read_text(encoding="utf-8"))

    # ---------------------------------------------------------- geometrías IGN
    deptos_geo = json.loads((GEO / "departamentos.geojson").read_text(encoding="utf-8"))["features"]
    provs_geo = json.loads((GEO / "provincias.geojson").read_text(encoding="utf-8"))["features"]
    geo = {}
    for f in deptos_geo:
        p = f["properties"]
        geo[p["id"]] = {"nombre": p["nombre"], "prov_id": p["provincia"]["id"],
                        "provincia": p["provincia"]["nombre"], "geom": shape(f["geometry"])}
    por_nombre = {(v["prov_id"], norm(v["nombre"])): k for k, v in geo.items()}
    ids_geo = list(geo)
    arbol = STRtree([geo[i]["geom"] for i in ids_geo])

    def depto_de_punto(lon, lat):
        pt = Point(lon, lat)
        for idx in arbol.query(pt):
            if geo[ids_geo[idx]]["geom"].contains(pt):
                return ids_geo[idx]
        idx = arbol.nearest(pt)
        if geo[ids_geo[idx]]["geom"].distance(pt) < 0.05:
            return ids_geo[idx]
        return None

    centro_prov = {}
    for f in provs_geo:
        p = f["properties"]
        centro_prov[norm(p["nombre"])] = (p["centroide"]["lat"], p["centroide"]["lon"], p["nombre"])

    # ---------------------------------------------------------- SNIC departamental
    ruta_dep = DATA / "snic_departamental" / "snic-departamentos-anual.csv.gz"
    codigo_comp = {c: k for k, v in COMPONENTES.items() for c in v["codigos"]}
    hechos = defaultdict(float)          # (geo_id, anio, comp) -> hechos
    pob_est = defaultdict(list)          # (snic_id, anio) -> estimaciones de población
    snic_a_geo = {}
    sin_det = defaultdict(lambda: [0.0, 0.0])  # (prov, anio) -> [hechos sin depto, total]
    nombre_prov = {}
    sd_comp = defaultdict(lambda: [0.0, 0.0])  # (comp, anio) -> [sin depto, total]
    anios = set()
    for r in leer_csv(ruta_dep):
        sid = r["departamento_id"]
        anio = int(r["anio"])
        anios.add(anio)
        h = num(r["cantidad_hechos"])
        nombre_prov[r["provincia_id"]] = r["provincia_nombre"]
        sd = sin_det[(r["provincia_id"], anio)]
        sd[1] += h
        comp_sd = codigo_comp.get(r["codigo_delito_snic_id"])
        if comp_sd:
            sd_comp[(comp_sd, anio)][1] += h
        if sid.endswith("999"):
            sd[0] += h
            if comp_sd:
                sd_comp[(comp_sd, anio)][0] += h
            continue
        if sid not in snic_a_geo:
            snic_a_geo[sid] = por_nombre.get((r["provincia_id"], norm(r["departamento_nombre"]))) \
                or (sid if sid in geo else None)
        gid = snic_a_geo[sid]
        if gid is None:
            continue
        t = num(r["tasa_hechos"])
        if h > 0 and t > 0:
            pob_est[(sid, anio)].append(h * 100000 / t)
        comp = codigo_comp.get(r["codigo_delito_snic_id"])
        if comp:
            hechos[(gid, anio, comp)] += h

    pob = defaultdict(float)
    for (sid, anio), ests in pob_est.items():
        ests.sort()
        pob[(snic_a_geo[sid], anio)] += ests[len(ests) // 2]

    Y = max(anios)
    ventana = [Y - 2, Y - 1, Y]
    base_alerta = [Y - 3, Y - 2, Y - 1]
    serie_anios = list(range(ANIO_INICIO_SERIES, Y + 1))
    sin_dato = [g for g in geo if not any(pob[(g, a)] for a in ventana)]

    # Confianza: % de hechos que el SNIC no asignó a ningún departamento.
    # Un año con más de 20 % sin departamento no es comparable a nivel departamental.
    pct_sd = {c: {a: round(100 * v[0] / v[1], 1) if v[1] else None
                  for (cc, a), v in sd_comp.items() if cc == c} for c in COMPONENTES}
    comparable = {c: {a: (pct_sd[c].get(a) is not None and pct_sd[c][a] <= 20)
                      for a in range(min(anios), Y + 1)} for c in COMPONENTES}
    ventana_comp = {c: ([a for a in ventana if comparable[c][a]] or [Y]) for c in COMPONENTES}

    # tasas del período reciente (solo años comparables de cada componente)
    tasa = {}
    for g in geo:
        for c in COMPONENTES:
            p3 = sum(pob[(g, a)] for a in ventana_comp[c])
            h3 = sum(hechos[(g, a, c)] for a in ventana_comp[c])
            tasa[(g, c)] = (h3 / p3 * 100000) if p3 > 0 else None

    validos = [g for g in geo if g not in sin_dato]
    pct = {}
    for c in COMPONENTES:
        vals = [tasa[(g, c)] for g in validos]
        for g, p in zip(validos, percentiles(vals)):
            pct[(g, c)] = p
    indice = {g: round(100 * sum(pct[(g, c)] for c in COMPONENTES) / len(COMPONENTES), 1) for g in validos}

    # alerta temprana: crece bastante más que lo esperado según su propia historia
    # Y ADEMÁS más que la tendencia nacional (descarta cambios generales de registro)
    tend_nac = {}
    for c in COMPONENTES:
        tasa_base = (sum(hechos[(g, a, c)] for g in validos for a in base_alerta)
                     / max(sum(pob[(g, a)] for g in validos for a in base_alerta), 1))
        tasa_y = sum(hechos[(g, Y, c)] for g in validos) / max(sum(pob[(g, Y)] for g in validos), 1)
        tend_nac[c] = (tasa_y / tasa_base) if tasa_base > 0 else 1.0
    comp_alerta = [c for c in COMPONENTES if all(comparable[c][a] for a in base_alerta + [Y])]
    # Tendencia de cada provincia: si toda la provincia subió (p. ej. cambió su forma de
    # registrar), un departamento solo alerta si sube bastante más que su provincia.
    tend_prov = {}
    for c in COMPONENTES:
        acum = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
        for g in validos:
            x = acum[geo[g]["prov_id"]]
            x[0] += sum(hechos[(g, a, c)] for a in base_alerta)
            x[1] += sum(pob[(g, a)] for a in base_alerta)
            x[2] += hechos[(g, Y, c)]
            x[3] += pob[(g, Y)]
        for pv, x in acum.items():
            tb = x[0] / x[1] if x[1] else 0
            ty = x[2] / x[3] if x[3] else 0
            tend_prov[(pv, c)] = (ty / tb) if tb > 0 else (99.0 if ty > 0 else 1.0)
    alertas = defaultdict(list)
    for g in validos:
        for c in comp_alerta:
            obs = hechos[(g, Y, c)]
            base = [hechos[(g, a, c)] for a in base_alerta]
            pb = [pob[(g, a)] for a in base_alerta]
            if not all(pb) or not pob[(g, Y)]:
                continue
            propio = sum(b / p for b, p in zip(base, pb)) / 3 * pob[(g, Y)]
            esperado = propio * max(tend_nac[c], tend_prov[(geo[g]["prov_id"], c)], 1.0)
            z = (obs - esperado) / math.sqrt(max(esperado, 1))
            if obs >= 10 and obs >= 2 * esperado and z >= 4:
                alertas[g].append({"comp": c, "obs": int(obs), "esperado": round(propio, 1),
                                   "z": round(z, 1)})

    # ---------------------------------------------------------- frontera (IGN)
    lim = json.loads((GEO / "limite_internacional.json").read_text(encoding="utf-8"))["features"]
    lineas = defaultdict(list)
    for f in lim:
        gna = (f["properties"].get("gna") or "")
        for p in PAISES:
            if p.lower() in gna.lower():
                lineas[p].append(shape(f["geometry"]))
    lineas = {p: unary_union(v) for p, v in lineas.items()}
    frontera = {}
    for g in geo:
        paises = [p for p, ln in lineas.items() if geo[g]["geom"].distance(ln) < 0.02]
        if paises:
            frontera[g] = paises

    pasos_raw = json.loads((GEO / "pasos_frontera.json").read_text(encoding="utf-8"))["features"]
    pasos = []
    for f in pasos_raw:
        p = f["properties"]
        lat, lon = p.get("lat_pfi"), p.get("lon_pfi")
        if lat is None or lon is None:
            continue
        gid = depto_de_punto(lon, lat)
        pasos.append({"nombre": p.get("nom_pfi"), "pais": (p.get("pvecino") or "").title(),
                      "tipo": p.get("cruce_pfi"), "categoria": p.get("cat_pfi"),
                      "fuerza": p.get("ffss_arg"), "habilitacion": p.get("hab_migr"),
                      "modalidad": p.get("mod_migr"), "aduana": p.get("nom_adf"),
                      "control_integrado": p.get("pres_aci"), "tipo_control_integrado": p.get("tipo_aci"),
                      "centros_frontera": p.get("cant_cf"), "municipio": p.get("muni"),
                      "codigo": p.get("cod_pfi"),
                      "lat": lat, "lon": lon, "depto": gid})

    validos_fr = [g for g in frontera if g in indice]
    pct_fr = {}
    for c in COMP_FRONTERA:
        vals = [tasa[(g, c)] for g in validos_fr]
        for g, p in zip(validos_fr, percentiles(vals)):
            pct_fr[(g, c)] = p
    indice_fr = {g: round(100 * sum(pct_fr[(g, c)] for c in COMP_FRONTERA) / len(COMP_FRONTERA), 1)
                 for g in validos_fr}

    # ---------------------------------------------------------- casos MPF
    casos = []
    ruta_mpf = DATA / "mpf_casos" / "casos.csv"
    if ruta_mpf.exists():
        for r in leer_csv(ruta_mpf):
            lat, lon = num(r["lat"]), num(r["lon"])
            gid = depto_de_punto(lon, lat) if lat and lon else None
            casos.append({"fecha": r["fecha"], "seccion": r["seccion"], "titulo": r["titulo"],
                          "url": r["url"], "localidad": r["localidad"], "provincia": r["provincia"],
                          "lat": lat or None, "lon": lon or None, "depto": gid,
                          "coca": num(r["kilos_cocaina"]) or None, "mari": num(r["kilos_marihuana"]) or None,
                          "pais": r["pais_limitrofe"], "bajada": r["bajada"]})
    casos_por_depto = defaultdict(list)
    for i, c in enumerate(casos):
        if c["depto"]:
            casos_por_depto[c["depto"]].append(i)

    # ---------------------------------------------------------- corredores (texto oficial MPF)
    ref_pais = {}
    for p in PAISES:
        pts = [(x["lat"], x["lon"]) for x in pasos if x["pais"].lower() == p.lower()]
        if pts:
            ref_pais[p] = (sum(a for a, _ in pts) / len(pts), sum(b for _, b in pts) / len(pts))
    lugar_re = r"([A-ZÁÉÍÓÚÑ][\wáéíóúñ]+(?:\s+(?:del|de|la|las|los|el)?\s*[A-ZÁÉÍÓÚÑ][\wáéíóúñ]+){0,3})"

    def ubicar_lugar(txt):
        t = norm(txt)
        for p in PAISES:
            if norm(p) == t:
                return (p, ref_pais.get(p), "pais")
        for k, (la, lo, nom) in centro_prov.items():
            if k == t or k == "ciudad autonoma de buenos aires" and t in ("buenos aires ciudad", "caba"):
                return (nom, (la, lo), "provincia")
        return None

    corredores = defaultdict(lambda: {"casos": [], "coca": 0.0, "mari": 0.0})
    for i, c in enumerate(casos):
        texto = f"{c['titulo']}. {c['bajada']}"
        origen = destino = None
        m = re.search(r"\bentre (?:la provincia de |las provincias de )?" + lugar_re + r" y " + lugar_re, texto)
        if m:
            a, b = ubicar_lugar(m.group(1)), ubicar_lugar(m.group(2))
            if a and b:
                origen, destino = a, b
        if not origen:
            m = re.search(r"\b(?:desde|proveniente[s]? de|procedente[s]? de|ingresad[ao]s? desde) "
                          r"(?:la provincia de |la ciudad de |el )?" + lugar_re, texto)
            if m:
                origen = ubicar_lugar(m.group(1))
            m2 = re.search(r"\b(?:hacia|con destino a|rumbo a) (?:la provincia de |la ciudad de )?" + lugar_re, texto)
            if m2:
                destino = ubicar_lugar(m2.group(1))
            if origen and not destino and c["lat"]:
                destino = (c["localidad"] or c["provincia"], (c["lat"], c["lon"]), "caso")
        if origen and destino and origen[1] and destino[1] and origen[0] != destino[0]:
            k = (origen[0], destino[0])
            e = corredores[k]
            e.update({"origen": origen[0], "destino": destino[0], "o": origen[1], "d": destino[1],
                      "tipo_o": origen[2], "tipo_d": destino[2]})
            e["casos"].append(i)
            e["coca"] += c["coca"] or 0
            e["mari"] += c["mari"] or 0
    lista_corr = sorted(corredores.values(), key=lambda e: -len(e["casos"]))

    # ---------------------------------------------------------- homicidios SAT (puntos)
    calor_hom = []
    hom_depto = defaultdict(int)
    ruta_sat = DATA / "snic_homicidios_sat" / "sat-hd-bu.csv.gz"
    anios_sat = set()
    for r in leer_csv(ruta_sat):
        if r.get("tipo_persona") != "Víctima":
            continue
        a = int(num(r["anio"]))
        anios_sat.add(a)
        if a < Y - 2:
            continue
        lat, lon = num(r["latitud_radio"]), num(r["longitud_radio"])
        if lat and lon:
            calor_hom.append([round(lat, 3), round(lon, 3)])
            g = depto_de_punto(lon, lat)
            if g:
                hom_depto[g] += 1
    agg = defaultdict(int)
    for la, lo in calor_hom:
        agg[(la, lo)] += 1
    calor_hom = [[la, lo, n] for (la, lo), n in agg.items()]

    # ---------------------------------------------------------- CABA (grilla ~100 m)
    caba = {}
    anios_caba = sorted(int(re.search(r"(\d{4})", p.name).group(1))
                        for p in (DATA / "caba_delitos").glob("delitos_*.csv.gz"))
    anio_caba = anios_caba[-1] if anios_caba else None
    if anio_caba:
        grilla = defaultdict(lambda: defaultdict(int))
        for r in leer_csv(DATA / "caba_delitos" / f"delitos_{anio_caba}.csv.gz"):
            la, lo = num(r["latitud"]), num(r["longitud"])
            if la and lo:
                grilla[r["tipo"]][(round(la, 3), round(lo, 3))] += 1
        caba = {t: [[a, b, n] for (a, b), n in g.items()] for t, g in grilla.items()}

    # ---------------------------------------------------------- panorama nacional
    pais_rows = list(leer_csv(DATA / "snic_total_pais" / "snic-pais.csv.gz"))
    serie_pais = defaultdict(dict)
    for r in pais_rows:
        a = int(r["anio"])
        cod = r["codigo_delito_snic_id"]
        for c, v in COMPONENTES.items():
            if cod in v["codigos"]:
                d = serie_pais[c].setdefault(a, [0.0, 0.0])
                d[0] += num(r["cantidad_hechos"])
                d[1] += num(r["tasa_hechos"])
    panorama = {"anio": Y, "series": {c: {str(a): {"hechos": v[0], "tasa": round(v[1], 2)}
                                          for a, v in sorted(s.items()) if a >= 2000}
                                      for c, s in serie_pais.items()}}
    prov_rows = list(leer_csv(DATA / "snic_provincial" / "snic-provincias.csv.gz"))
    ranking = defaultdict(lambda: defaultdict(lambda: [0.0, 0.0]))
    for r in prov_rows:
        if int(r["anio"]) != Y:
            continue
        for c, v in COMPONENTES.items():
            if r["codigo_delito_snic_id"] in v["codigos"]:
                d = ranking[c][r["provincia_nombre"]]
                d[0] += num(r["cantidad_hechos"])
                d[1] += num(r["tasa_hechos"])
    panorama["provincias"] = {c: sorted([{"provincia": p, "hechos": v[0], "tasa": round(v[1], 2)}
                                         for p, v in d.items()], key=lambda x: -x["tasa"])
                              for c, d in ranking.items()}
    panorama["sin_departamento"] = sorted(
        [{"provincia": nombre_prov[p], "porcentaje": round(100 * v[0] / v[1], 1)}
         for (p, a), v in sin_det.items() if a == Y and v[1] > 0], key=lambda x: -x["porcentaje"])

    # ---------------------------------------------------------- departamentos (salida)
    features = []
    series = {}
    for g, info in geo.items():
        props = {"id": g, "nombre": info["nombre"], "provincia": info["provincia"]}
        if g in indice:
            props.update({
                "pob": round(pob[(g, Y)] or pob[(g, Y - 1)]),
                "indice": indice[g],
                "tasas": {c: round(tasa[(g, c)], 2) for c in COMPONENTES},
                "pct": {c: round(100 * pct[(g, c)]) for c in COMPONENTES},
                "hechos": {c: int(hechos[(g, Y, c)]) for c in COMPONENTES},
            })
            if props["pob"] < POB_VOLATIL:
                props["volatil"] = True
        else:
            props["sin_dato"] = True
        if g in frontera:
            props["frontera"] = frontera[g]
            if g in indice_fr:
                props["indice_frontera"] = indice_fr[g]
        if alertas.get(g):
            props["alertas"] = alertas[g]
        if casos_por_depto.get(g):
            props["casos_mpf"] = len(casos_por_depto[g])
        if hom_depto.get(g):
            props["victimas_sat"] = hom_depto[g]
        geom = info["geom"].simplify(0.004, preserve_topology=True)
        features.append({"type": "Feature", "properties": props, "geometry": redondear(geom, 3)})
        series[g] = {c: [int(hechos[(g, a, c)]) for a in serie_anios] for c in COMPONENTES}
        series[g]["pob"] = [round(pob[(g, a)]) for a in serie_anios]

    lim_simple = [{"pais": p, "geom": redondear(ln.simplify(0.01), 3)} for p, ln in lineas.items()]

    # ---------------------------------------------------------- metadatos y confianza
    def meta_fuente(prefijo):
        rec = [v for k, v in estado["recursos"].items() if k.startswith(prefijo)]
        if not rec:
            return {}
        v = rec[0]
        return {"fuente": v["fuente"], "organismo": v["organismo"], "url": v["dataset_url"],
                "descargado": max(x["descargado_utc"] for x in rec)[:10],
                "modificado_portal": (v.get("modificado_en_portal") or "")[:10]}

    meta = {
        "generado_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "anio": Y, "ventana": ventana, "tendencia_nacional": {c: round(v, 3) for c, v in tend_nac.items()},
        "pct_sin_departamento": {c: {str(a): v for a, v in sorted(d.items())} for c, d in pct_sd.items()},
        "ventana_componente": ventana_comp, "componentes_alerta": comp_alerta, "base_alerta": base_alerta, "serie_anios": serie_anios,
        "anio_caba": anio_caba, "anios_sat": [Y - 2, max(anios_sat)] if anios_sat else None,
        "componentes": {c: v["nombre"] for c, v in COMPONENTES.items()},
        "componentes_frontera": COMP_FRONTERA,
        "deptos_con_datos": len(indice), "deptos_frontera": len(frontera),
        "deptos_sin_dato": [geo[g]["nombre"] + " (" + geo[g]["provincia"] + ")" for g in sin_dato],
        "fuentes": {
            "snic_departamental": meta_fuente("snic_departamental/"),
            "snic_total_pais": meta_fuente("snic_total_pais/"),
            "snic_provincial": meta_fuente("snic_provincial/"),
            "snic_homicidios_sat": meta_fuente("snic_homicidios_sat/"),
            "caba_delitos": meta_fuente("caba_delitos/"),
            "mpf_casos": {"fuente": "MPF - Casos comunicados en fiscales.gob.ar",
                          "organismo": "Ministerio Público Fiscal de la Nación",
                          "url": "https://www.fiscales.gob.ar",
                          "casos": len(casos),
                          "rango": [min((c["fecha"] for c in casos), default=""),
                                    max((c["fecha"] for c in casos), default="")]},
            "informe_snic": {"fuente": f"Informe del Sistema Nacional de Información Criminal {Y}",
                             "organismo": "Ministerio de Seguridad Nacional - Dirección Nacional de Estadística Criminal",
                             "url": INFORME_SNIC.format(anio=Y)},
            "ign": {"fuente": "Límites, límite internacional, pasos de frontera, puestos de control, aeropuertos, puertos y red vial nacional",
                    "organismo": "Instituto Geográfico Nacional (IGN) / Georef",
                    "url": "https://www.ign.gob.ar"},
        },
    }

    escribir("provincias.geojson", {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"nombre": f["properties"]["nombre"],
                                           "lat": f["properties"]["centroide"]["lat"],
                                           "lon": f["properties"]["centroide"]["lon"]},
         "geometry": redondear(shape(f["geometry"]).simplify(0.01, preserve_topology=True), 3)}
        for f in provs_geo]})
    escribir("departamentos.geojson", {"type": "FeatureCollection", "features": features})
    escribir("series.json", series)
    escribir("panorama.json", panorama)
    # infraestructura oficial (IGN) para la pestaña Frontera
    def puntos(nombre_archivo):
        return json.loads((GEO / nombre_archivo).read_text(encoding="utf-8"))["features"]
    controles = []
    for f in puntos("puestos_control.json"):
        pr = f["properties"]
        cat = categoria_control(pr.get("fna"), pr.get("gna"))
        if cat and f.get("geometry"):
            lon, lat = f["geometry"]["coordinates"][:2]
            controles.append({"nombre": pr.get("fna") or pr.get("nam") or cat, "cat": cat,
                              "lat": round(lat, 5), "lon": round(lon, 5)})
    aeropuertos = [{"nombre": f["properties"].get("fna"), "tipo": f["properties"].get("gna"),
                    "lat": round(f["geometry"]["coordinates"][1], 5), "lon": round(f["geometry"]["coordinates"][0], 5)}
                   for f in puntos("aeropuertos.json") if f.get("geometry")]
    puertos = [{"nombre": f["properties"].get("fna"),
                "lat": round(f["geometry"]["coordinates"][1], 5), "lon": round(f["geometry"]["coordinates"][0], 5)}
               for f in puntos("puertos.json") if f.get("geometry")]
    por_ruta = defaultdict(list)
    for f in puntos("rutas_nacionales.json"):
        if f.get("geometry"):
            por_ruta[f["properties"].get("rtn") or "s/n"].append(shape(f["geometry"]))
    rutas = [{"ruta": r, "geom": redondear(unary_union(g).simplify(0.01), 3)} for r, g in por_ruta.items()]
    # casos del MPF a menos de ~30 km de cada paso
    for p in pasos:
        p["casos_cerca"] = [i for i, c in enumerate(casos)
                            if c["lat"] and abs(c["lat"] - p["lat"]) < 0.3 and abs(c["lon"] - p["lon"]) < 0.35]
    escribir("frontera.json", {"pasos": pasos, "limite": lim_simple})
    escribir("frontera_infra.json", {"controles": controles, "aeropuertos": aeropuertos,
                                     "puertos": puertos, "rutas": rutas})
    escribir("casos_mpf.json", casos)
    escribir("corredores.json", [{"origen": e["origen"], "destino": e["destino"], "o": e["o"], "d": e["d"],
                                  "tipo_o": e["tipo_o"], "tipo_d": e["tipo_d"], "casos": e["casos"],
                                  "coca": round(e["coca"], 1), "mari": round(e["mari"], 1)}
                                 for e in lista_corr])
    escribir("calor_homicidios.json", calor_hom)
    escribir("calor_caba.json", caba)
    escribir("meta.json", meta)
    print(f"Mapa construido: año {Y}, {len(indice)} departamentos con datos, "
          f"{len(frontera)} de frontera, {len(pasos)} pasos, {len(casos)} casos MPF, "
          f"{len(lista_corr)} corredores, {sum(n for *_, n in calor_hom)} víctimas SAT geolocalizadas, "
          f"{sum(len(v) for v in alertas.values())} alertas.")


if __name__ == "__main__":
    main()
