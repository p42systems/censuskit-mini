# censuskit-mini

`censuskit-mini` allocates additive Statistics Canada 2021 dissemination-area
values onto a GeoJSON polygon file.

## Install

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

The CLI requires the DuckDB `spatial` extension. Install it once in the same
environment before running the CLI:

```bash
.venv/bin/python - <<'PY'
import duckdb

con = duckdb.connect()
con.execute("INSTALL spatial")
con.execute("LOAD spatial")
con.close()
PY
```

The CLI runs `LOAD spatial` automatically for each connection. `INSTALL spatial`
requires network access when the extension is not already installed.

## Data sources

The distributable boundary file is `data/da_boundary_2021.csv`. It is a
project-derived CSV conversion of the Statistics Canada 2021 Census
dissemination area boundary Shapefile. The conversion preserves `DAUID`,
`DGUID`, `LANDAREA`, `PRUID`, and hex-encoded `WKB` geometry.

The WKB representation keeps the distributable boundary file compact because
GeoJSON produces a much larger file for this dataset.

Statistics Canada publishes the official boundary data in Shapefile, GML,
and File Geodatabase formats on the
[2021 Census Boundary files](https://www12.statcan.gc.ca/census-recensement/2021/geo/sip-pis/boundary-limites/index2021-eng.cfm?year=21)
page. The source is Statistics Canada's 2021 Census Boundary files.
Contains information licensed under the
[Open Government Licence - Canada](https://open.canada.ca/en/open-government-licence-canada).

The example target file is `example_boundaries/municipal_ward_boundary.geojson`.
It contains 10 Windsor municipal ward polygons and declares CRS84.
Source: City of Windsor, [municipal ward boundary](https://open-data-portal-citywindsor.hub.arcgis.com/datasets/051e67e0246642c39ff2bfee66b7e58a/explore?location=42.291593%2C-83.001756%2C-1.00).

Contains information licensed under the
[Open Government Licence – The Corporation of the City of Windsor](https://opendata.citywindsor.ca/Documents/OpenDataTermsofUse.pdf).

The boundary conversion script is not included. The CSV is distributed as a
project-derived input artifact.

The complete 57,932-row boundary corpus is available as
[`da_boundary_2021.full.csv.gz`](https://github.com/p42systems/censuskit-mini/releases/download/v0.1.0/da_boundary_2021.full.csv.gz)
on GitHub Releases. Decompress it before use. The full CSV uses the same
columns and EPSG:4326 hex-WKB geometry as the subset. The source Shapefile
uses EPSG:3347. The
[SHA-256 checksum](https://github.com/p42systems/censuskit-mini/releases/download/v0.1.0/da_boundary_2021.full.csv.gz.sha256)
is available alongside the archive.

Download the census Profile input from the
[Statistics Canada 2021 Census Profile download page](https://www12.statcan.gc.ca/census-recensement/2021/dp-pd/prof/details/download-telecharger.cfm?Lang=E).
The local example uses Catalogue no. 98-401-X2021006, released 2022-12-15.

## Run

```bash
RAW=source/98-401-X2021006_Ontario_eng_CSV
.venv/bin/censuskit-mini data/da_boundary_2021.csv \
  "$RAW/98-401-X2021006_English_CSV_data_Ontario.csv" \
  example_boundaries/municipal_ward_boundary.geojson \
  --target-code ward_number --target-name councillor_name \
  --output allocated.parquet
```

Parquet is the default output. Select `--output-format geojson` for joined
GeoJSON or `--output-format csv` for CSV. Add `--include-wkt` to include an
EPSG:4326 WKT geometry column in CSV.

Set `RAW` to the directory containing the downloaded Census Profile CSV. The raw
`source/` directory is not part of the distributable package.

The Census Profile input must cover the target geography and use the same 2021
DA identifiers as the boundary corpus. The full boundary corpus contains all
Canadian DAs, but it does not contain census values. A complete output requires
census rows for every DA contributing to the target polygons. Suppressed values
can still produce null indicators. 

The example uses `ward_number` as the target code and `councillor_name` as the
target name. DuckDB reports the example CRS as `EPSG:4326`.

The DA boundary CSV uses `DAUID` and hex `WKB` columns. The census file uses
the fixed 2021 Profile columns. The target GeoJSON needs one polygon geometry
column and the attributes named by `--target-code` and `--target-name`.

The target CRS defaults to `EPSG:4326`. A conflicting CRS in the GeoJSON stops
the build. Use `--target-crs` for a declared source CRS that needs transformation.

## Allocation contract

Only additive indicators are distributed. Medians, rates, percentages, facts,
regions, and multiple vintages are outside this tool.

Each allocation fraction is intersection area divided by DA area. Values outside
the target polygons are not allocated. A target cell sums the available DA values
and stays null only when no contributing DA has a numeric value. Target polygons
should not overlap one another.

Parquet contains `target_code`, `target_name`, and the additive indicator
columns. GeoJSON contains one feature per target code with only those fields and
geometry. CSV contains one row per target code with the same fields and an
optional final `wkt` column. CSV writes null values as empty fields. Existing
output files are not overwritten.

## Test

```bash
.venv/bin/pytest
```
