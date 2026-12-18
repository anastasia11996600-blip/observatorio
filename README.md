# Observatorio del delito: agente recolector de datos oficiales

Este repositorio descarga todos los lunes, solo, los datos oficiales sobre criminalidad en Argentina, los valida y guarda un registro de dónde y cuándo se obtuvo cada archivo.

## Fuentes

| Carpeta en `data/` | Fuente | Organismo |
|---|---|---|
| `snic_provincias_departamentos` | SNIC por provincias y departamentos | Ministerio de Seguridad Nacional |
| `snic_homicidios_sat` | Homicidios dolosos (SAT) | Ministerio de Seguridad Nacional |
| `snic_propiedad_sat` | Delitos contra la propiedad (SAT) | Ministerio de Seguridad Nacional |
| `caba_delitos` | Mapa del Delito CABA | GCBA |
| `documentos/procunar` | Informes PDF de PROCUNAR | Ministerio Público Fiscal |

Las fuentes se configuran en `config/fuentes.yml`.

## Qué hay en cada carpeta

- `data/`: los CSV validados, comprimidos (`.csv.gz`), en UTF-8 y separados por coma. Se abren con Excel después de descomprimirlos, o directo con Python/R.
- `data/_cuarentena/`: archivos que cambiaron de estructura y **no** reemplazaron a la versión validada.
- `documentos/`: informes PDF descargados.
- `registro/historial.csv`: una fila por archivo en cada ejecución, con fecha, URL de origen, estado y huella SHA-256.
- `registro/estado.json`: la última versión validada de cada archivo, con sus columnas.
- `registro/ultima_ejecucion.md`: resumen legible de la última ejecución.

## Estados del historial

- `NUEVO` / `ACTUALIZADO`: descargado y validado.
- `SIN_CAMBIOS`: el archivo es idéntico al anterior.
- `REVISAR`: cambió de columnas o perdió muchas filas. Se guardó en cuarentena.
- `ERROR_*`: la fuente no respondió o el archivo no se pudo bajar.

## Cuando llega un mail de "Run failed"

1. Entrá a **Actions**, abrí la ejecución en rojo y leé el resumen.
2. Si es un `ERROR` de conexión, normalmente se resuelve solo la semana siguiente.
3. Si es `REVISAR`: mirá el archivo en `data/_cuarentena/`. Si el cambio es legítimo (por ejemplo, el organismo agregó una columna), andá a **Actions → Recolectar datos oficiales → Run workflow**, marcá **"Aceptar los cambios de estructura ya revisados"** y ejecutá.

## Mapa

Después de recolectar, `scripts/construir_mapa.py` arma el mapa en `docs/` y GitHub Pages lo publica.

- **Panorama**: indicadores y evolución nacional, ranking de provincias.
- **Mapa de riesgo**: índice 0-100 por departamento (promedio de percentiles de 6 tasas del SNIC).
- **Frontera**: departamentos limítrofes (límite internacional del IGN), 158 pasos de frontera oficiales y su índice.
- **Mapas de calor**: homicidios del SAT, casos del MPF y CABA.
- **Alerta temprana**: departamentos donde un delito creció mucho más que lo esperado, que su provincia y que el país.
- **Corredores**: rutas detectadas en el texto de las notas oficiales del MPF (verificar en cada nota).
- **Fuentes y método**: fuentes, fechas, metodología y la confianza de cada dato.

Las geometrías oficiales (IGN / Georef) se guardan en `geo/`.
