"""Allocate additive 2021 DA census values onto GeoJSON polygons.

The input contract is fixed to the Statistics Canada 2021 Profile layout.
Target polygons are read through GeoJSON. Values outside the target polygons
are not allocated. A target cell sums available DA values and stays null only
when no contributing DA has a numeric value.
"""

from __future__ import annotations

import argparse
import pathlib
import tempfile
from dataclasses import dataclass
from typing import Literal

import duckdb


class BuildError(Exception):
    """An input or allocation error that stops the build."""


@dataclass(frozen=True)
class Indicator:
    """One additive characteristic in the fixed 2021 Profile registry."""

    code: str
    characteristic_id: str


DA_CODE_COLUMN = "DAUID"
DA_GEOMETRY_COLUMN = "WKB"
DA_ENCODING = "utf-8"
# The complete DA boundary CSV contains rows larger than DuckDB's default limit.
CSV_MAX_LINE_SIZE = 200_000_000
CENSUS_ENCODING = "latin1"
CENSUS_YEAR = "2021"
CENSUS_YEAR_COLUMN = "CENSUS_YEAR"
CENSUS_CODE_COLUMN = "ALT_GEO_CODE"
CENSUS_LEVEL_COLUMN = "GEO_LEVEL"
CENSUS_LEVEL = "Dissemination area"
CENSUS_CHARACTERISTIC_COLUMN = "CHARACTERISTIC_ID"
CENSUS_VALUE_COLUMN = "C1_COUNT_TOTAL"
CENSUS_SYMBOL_COLUMN = "SYMBOL"
SUPPRESSION_SYMBOLS = ("x", "F", "E", "..", "...", "r", "R", "t", "pen")
OUTPUT_FORMATS = ("parquet", "geojson", "csv")

ADDITIVE_INDICATORS = (
    Indicator("population", "1"),
    Indicator("private_dwellings", "4"),
    Indicator("occupied_dwellings", "5"),
    Indicator("age_total", "8"),
    Indicator("age_0_14", "9"),
    Indicator("age_15_64", "13"),
    Indicator("age_65_over", "24"),
    Indicator("dwelling_type_total", "41"),
    Indicator("dwelling_single_detached", "42"),
    Indicator("dwelling_semi_detached", "43"),
    Indicator("dwelling_row", "44"),
    Indicator("dwelling_apartment_duplex", "45"),
    Indicator("dwelling_apartment_low", "46"),
    Indicator("dwelling_apartment_high", "47"),
    Indicator("household_size_total", "50"),
    Indicator("household_one_person", "51"),
    Indicator("persons_in_private_households", "56"),
    Indicator("families_total", "78"),
    Indicator("families_couple", "79"),
    Indicator("families_one_parent", "86"),
    Indicator("households_multigenerational", "106"),
    Indicator("persons_low_income_lim_at", "340"),
    Indicator("persons_bottom_income_decile", "367"),
    Indicator("persons_top_income_decile", "377"),
    Indicator("indigenous_identity", "1403"),
    Indicator("households_owner", "1415"),
    Indicator("households_renter", "1416"),
    Indicator("households_more_than_one_per_room", "1436"),
    Indicator("households_unsuitable_dwelling", "1439"),
    Indicator("dwellings_major_repairs", "1451"),
    Indicator("households_shelter_cost_30_plus", "1467"),
    Indicator("households_core_housing_need", "1480"),
    Indicator("immigrants", "1529"),
    Indicator("immigrants_2011_to_2021", "1534"),
    Indicator("non_permanent_residents", "1537"),
    Indicator("visible_minority_total", "1684"),
    Indicator("educ_25_64_no_certificate", "2015"),
    Indicator("educ_25_64_high_school", "2016"),
    Indicator("educ_25_64_postsecondary", "2017"),
    Indicator("educ_25_64_bachelor_or_higher", "2024"),
    Indicator("labour_force", "2224"),
    Indicator("labour_force_employed", "2225"),
    Indicator("labour_force_unemployed", "2226"),
    Indicator("labour_force_not_in", "2227"),
    Indicator("worked_at_home", "2594"),
)


def _q(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _literal(value: str | float | int | None) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def _validate_output_options(output_format: str, include_wkt: bool) -> None:
    if output_format not in OUTPUT_FORMATS:
        raise BuildError(f"unsupported output format: {output_format}")
    if include_wkt and output_format != "csv":
        raise BuildError("include_wkt requires output_format='csv'")


def _connect() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    try:
        con.execute("LOAD spatial")
        con.execute("SET geometry_always_xy = true")
    except duckdb.Error as exc:
        con.close()
        raise BuildError(
            "could not load the DuckDB spatial extension. Install it with "
            "'INSTALL spatial' and load it with 'LOAD spatial' before running "
            "censuskit-mini."
        ) from exc
    return con


def _require_file(path: pathlib.Path, label: str) -> pathlib.Path:
    path = path.expanduser()
    if not path.is_file():
        raise BuildError(f"{label} not found: {path}")
    return path


def _schema(con: duckdb.DuckDBPyConnection, relation: str, label: str) -> dict[str, str]:
    try:
        rows = con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()
    except Exception as exc:
        raise BuildError(f"could not read {label}: {exc}") from exc
    return {str(row[0]): str(row[1]) for row in rows}


def _require_columns(schema: dict[str, str], required: list[str], label: str) -> None:
    missing = [column for column in required if column not in schema]
    if missing:
        available = ", ".join(list(schema)[:12])
        raise BuildError(
            f"{label} is missing columns: {', '.join(missing)}. Available: {available}"
        )


def _csv_relation(
    path: pathlib.Path, encoding: str, max_line_size: int | None = None
) -> str:
    options = f"header=true, all_varchar=true, encoding={_literal(encoding)}"
    if max_line_size is not None:
        options += f", max_line_size={max_line_size}"
    return f"read_csv({_literal(str(path))}, {options})"


def _load_indicators(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("CREATE TEMP TABLE indicators (code VARCHAR, characteristic_id VARCHAR)")
    con.executemany(
        "INSERT INTO indicators VALUES (?, ?)",
        [(indicator.code, indicator.characteristic_id) for indicator in ADDITIVE_INDICATORS],
    )


def _load_da(con: duckdb.DuckDBPyConnection, path: pathlib.Path) -> None:
    relation = _csv_relation(
        path, DA_ENCODING, max_line_size=CSV_MAX_LINE_SIZE
    )
    schema = _schema(con, relation, f"DA boundary file {path}")
    _require_columns(schema, [DA_CODE_COLUMN, DA_GEOMETRY_COLUMN], str(path))
    code = _q(DA_CODE_COLUMN)
    wkb = f"CAST({_q(DA_GEOMETRY_COLUMN)} AS VARCHAR)"
    con.execute(
        f"""
        CREATE TEMP TABLE da_source AS
        SELECT CAST({code} AS VARCHAR) AS da_code,
               CASE WHEN regexp_matches({wkb}, '^[0-9A-Fa-f]+$')
                         AND length({wkb}) % 2 = 0
                    THEN ST_MakeValid(ST_GeomFromWKB(unhex({wkb})))
               END AS geom
        FROM {relation}
        """
    )
    bad = con.execute(
        "SELECT count(*) FROM da_source "
        "WHERE da_code IS NULL OR da_code = '' OR geom IS NULL"
    ).fetchone()[0]
    if bad:
        raise BuildError(f"{path}: {bad} DA rows have no code or usable WKB geometry")
    bad_bounds = con.execute(
        """
        SELECT count(*) FROM (
          SELECT ST_XMin(geom) AS xmin, ST_XMax(geom) AS xmax,
                 ST_YMin(geom) AS ymin, ST_YMax(geom) AS ymax
          FROM da_source
        )
        WHERE xmin IS NULL OR xmax IS NULL OR ymin IS NULL OR ymax IS NULL
           OR NOT isfinite(xmin) OR NOT isfinite(xmax)
           OR NOT isfinite(ymin) OR NOT isfinite(ymax)
           OR NOT (xmin BETWEEN -180 AND 180)
           OR NOT (xmax BETWEEN -180 AND 180)
           OR NOT (ymin BETWEEN -90 AND 90)
           OR NOT (ymax BETWEEN -90 AND 90)
        """
    ).fetchone()[0]
    if bad_bounds:
        raise BuildError(
            f"{path}: {bad_bounds} DA geometries have invalid or projected coordinates. "
            "DA WKB must use EPSG:4326 longitude/latitude coordinates."
        )
    con.execute(
        """
        CREATE TEMP TABLE da_areas AS
        SELECT da_code, ST_Union_Agg(geom) AS geom,
               ST_Area_Spheroid(ST_Union_Agg(geom)) AS area_m2
        FROM da_source
        GROUP BY da_code
        """
    )
    if con.execute("SELECT count(*) FROM da_areas").fetchone()[0] == 0:
        raise BuildError(f"{path}: no DA polygons were loaded")
    bad_areas = con.execute(
        "SELECT count(*) FROM da_areas "
        "WHERE area_m2 IS NULL OR NOT isfinite(area_m2) OR area_m2 <= 0"
    ).fetchone()[0]
    if bad_areas:
        raise BuildError(f"{path}: {bad_areas} DA polygons have unusable areas")


def _same_crs(one: str, other: str) -> bool:
    def normalize(value: str) -> str:
        value = value.strip().upper()
        return value[5:] if value.startswith("EPSG:") else value

    return normalize(one) == normalize(other)


def _load_targets(
    con: duckdb.DuckDBPyConnection,
    path: pathlib.Path,
    target_code: str,
    target_name: str | None,
    target_crs: str,
) -> None:
    relation = f"st_read({_literal(str(path))})"
    schema = _schema(con, relation, f"target GeoJSON {path}")
    geometry_columns = [
        name for name, data_type in schema.items() if data_type.upper().startswith("GEOMETRY")
    ]
    if len(geometry_columns) != 1:
        raise BuildError(f"{path}: expected one geometry column, found {geometry_columns}")
    geometry_column = geometry_columns[0]
    required = [target_code] + ([target_name] if target_name else [])
    _require_columns(schema, required, str(path))
    if target_code == geometry_column or target_name == geometry_column:
        raise BuildError(f"{path}: target code and name must be attribute columns")

    name_expression = _q(target_name) if target_name else "NULL"
    con.execute(
        f"""
        CREATE TEMP TABLE target_source AS
        SELECT CAST({_q(target_code)} AS VARCHAR) AS target_code,
               CAST({name_expression} AS VARCHAR) AS target_name,
               {_q(geometry_column)} AS geom
        FROM {relation}
        """
    )
    bad = con.execute(
        "SELECT count(*) FROM target_source "
        "WHERE target_code IS NULL OR target_code = '' OR geom IS NULL"
    ).fetchone()[0]
    if bad:
        raise BuildError(f"{path}: {bad} target rows have no code or geometry")

    found = {
        str(row[0])
        for row in con.execute(
            "SELECT DISTINCT ST_CRS(geom) FROM target_source WHERE geom IS NOT NULL"
        ).fetchall()
        if row[0] is not None
    }
    if len(found) > 1:
        raise BuildError(f"{path}: target geometries carry multiple CRSs: {sorted(found)}")
    carries = next(iter(found)) if found else None
    if carries and not _same_crs(carries, target_crs):
        raise BuildError(
            f"{path}: GeoJSON carries {carries}, but target_crs is {target_crs}"
        )
    effective_crs = carries or target_crs
    if _same_crs(effective_crs, "EPSG:4326"):
        geometry_expression = "geom"
    elif carries:
        geometry_expression = "ST_Transform(geom, 'EPSG:4326')"
    else:
        geometry_expression = (
            f"ST_Transform(ST_SetCRS(geom, {_literal(target_crs)}), 'EPSG:4326')"
        )
    con.execute(
        f"""
        CREATE TEMP TABLE target_transformed AS
        SELECT target_code, target_name,
               ST_MakeValid({geometry_expression}) AS geom
        FROM target_source
        """
    )
    con.execute(
        """
        CREATE TEMP TABLE target_areas AS
        SELECT target_code, any_value(target_name) AS target_name,
               ST_Union_Agg(geom) AS geom,
               ST_Area_Spheroid(ST_Union_Agg(geom)) AS area_m2
        FROM target_transformed
        GROUP BY target_code
        """
    )
    if con.execute("SELECT count(*) FROM target_areas").fetchone()[0] == 0:
        raise BuildError(f"{path}: no target polygons were loaded")
    bad_areas = con.execute(
        "SELECT count(*) FROM target_areas "
        "WHERE area_m2 IS NULL OR NOT isfinite(area_m2) OR area_m2 <= 0"
    ).fetchone()[0]
    if bad_areas:
        raise BuildError(f"{path}: {bad_areas} target polygons have unusable areas")


def _load_census(con: duckdb.DuckDBPyConnection, path: pathlib.Path) -> None:
    relation = _csv_relation(path, CENSUS_ENCODING)
    schema = _schema(con, relation, f"census Profile file {path}")
    _require_columns(
        schema,
        [
            CENSUS_YEAR_COLUMN,
            CENSUS_CODE_COLUMN,
            CENSUS_LEVEL_COLUMN,
            CENSUS_CHARACTERISTIC_COLUMN,
            CENSUS_VALUE_COLUMN,
            CENSUS_SYMBOL_COLUMN,
        ],
        str(path),
    )
    con.execute(
        f"""
        CREATE TEMP TABLE census_source AS
        SELECT TRIM(CAST({_q(CENSUS_CODE_COLUMN)} AS VARCHAR)) AS da_code,
               TRIM(CAST({_q(CENSUS_CHARACTERISTIC_COLUMN)} AS VARCHAR)) AS characteristic_id,
               TRIM(CAST({_q(CENSUS_VALUE_COLUMN)} AS VARCHAR)) AS value_txt,
               TRIM(CAST({_q(CENSUS_SYMBOL_COLUMN)} AS VARCHAR)) AS symbol,
               TRIM(CAST({_q(CENSUS_YEAR_COLUMN)} AS VARCHAR)) AS census_year
        FROM {relation}
        WHERE TRIM(CAST({_q(CENSUS_LEVEL_COLUMN)} AS VARCHAR)) = {_literal(CENSUS_LEVEL)}
          AND TRIM(CAST({_q(CENSUS_CHARACTERISTIC_COLUMN)} AS VARCHAR))
              IN (SELECT characteristic_id FROM indicators)
        """
    )
    wrong_year = con.execute(
        "SELECT count(*) FROM census_source "
        f"WHERE census_year IS NULL OR census_year <> {_literal(CENSUS_YEAR)}"
    ).fetchone()[0]
    if wrong_year:
        raise BuildError(f"{path}: {wrong_year} census rows are not from {CENSUS_YEAR}")

    known = ", ".join(_literal(symbol) for symbol in SUPPRESSION_SYMBOLS)
    bad_values = con.execute(
        f"""
        SELECT count(*) FROM census_source
        WHERE value_txt IS NOT NULL AND value_txt <> ''
          AND (
            (TRY_CAST(value_txt AS DOUBLE) IS NULL
             AND COALESCE(symbol, '') NOT IN ({known}))
            OR
            (TRY_CAST(value_txt AS DOUBLE) IS NOT NULL
             AND NOT isfinite(TRY_CAST(value_txt AS DOUBLE)))
          )
        """
    ).fetchone()[0]
    if bad_values:
        raise BuildError(f"{path}: {bad_values} census values are not finite numbers")
    unknown_symbols = con.execute(
        f"""
        SELECT count(*) FROM census_source
        WHERE (value_txt IS NULL OR value_txt = '')
          AND COALESCE(symbol, '') <> ''
          AND symbol NOT IN ({known})
        """
    ).fetchone()[0]
    if unknown_symbols:
        raise BuildError(f"{path}: {unknown_symbols} rows have unknown suppression symbols")
    duplicate_groups = con.execute(
        """
        SELECT count(*) FROM (
          SELECT da_code, characteristic_id
          FROM census_source
          GROUP BY da_code, characteristic_id
          HAVING count(*) > 1
        )
        """
    ).fetchone()[0]
    if duplicate_groups:
        raise BuildError(f"{path}: {duplicate_groups} DA/characteristic keys are duplicated")

    con.execute(
        """
        CREATE TEMP TABLE da_values AS
        SELECT a.da_code, i.code AS indicator_code,
               TRY_CAST(NULLIF(s.value_txt, '') AS DOUBLE) AS value_num
        FROM census_source s
        JOIN da_areas a ON a.da_code = s.da_code
        JOIN indicators i ON i.characteristic_id = s.characteristic_id
        """
    )
    if con.execute("SELECT count(*) FROM da_values").fetchone()[0] == 0:
        raise BuildError(f"{path}: no census values matched the DA boundary codes")


def _make_overlaps(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TEMP TABLE da_target_overlaps AS
        WITH raw AS (
          SELECT d.da_code, t.target_code,
                 ST_Area_Spheroid(
                   ST_MakeValid(ST_Intersection(d.geom, t.geom))
                 ) AS intersection_m2,
                 d.area_m2 AS da_area_m2
          FROM da_areas d
          JOIN target_areas t ON ST_Intersects(d.geom, t.geom)
        )
        SELECT da_code, target_code, intersection_m2,
               intersection_m2 / da_area_m2 AS fraction
        FROM raw
        WHERE intersection_m2 > 0 AND da_area_m2 > 0
        """
    )
    if con.execute("SELECT count(*) FROM da_target_overlaps").fetchone()[0] == 0:
        raise BuildError("no DA and target polygons overlap")
    bad = con.execute(
        """
        SELECT count(*) FROM da_target_overlaps
        WHERE fraction IS NULL OR NOT isfinite(fraction)
           OR fraction <= 0 OR fraction > 1.000000001
        """
    ).fetchone()[0]
    if bad:
        raise BuildError(f"{bad} overlap fractions are outside the valid range")


def _make_allocated(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TEMP TABLE allocation_cells AS
        WITH base AS (
          SELECT t.target_code, t.target_name, i.code AS indicator_code,
                 o.da_code, o.fraction, v.value_num
          FROM target_areas t
          LEFT JOIN da_target_overlaps o ON o.target_code = t.target_code
          CROSS JOIN indicators i
          LEFT JOIN da_values v
            ON v.da_code = o.da_code AND v.indicator_code = i.code
        )
        SELECT target_code, target_name, indicator_code,
               SUM(value_num * fraction) AS value_num
        FROM base
        GROUP BY target_code, target_name, indicator_code
        """
    )
    pivot = ",\n           ".join(
        f"MAX(CASE WHEN indicator_code = {_literal(indicator.code)} THEN value_num END) "
        f"AS {_q(indicator.code)}"
        for indicator in ADDITIVE_INDICATORS
    )
    con.execute(
        f"""
        CREATE TEMP TABLE allocated AS
        SELECT target_code, target_name, {pivot}
        FROM allocation_cells
        GROUP BY target_code, target_name
        """
    )


def _export(
    con: duckdb.DuckDBPyConnection,
    output: pathlib.Path,
    output_format: str,
    include_wkt: bool,
) -> pathlib.Path:
    if output.exists():
        raise BuildError(f"output already exists: {output}")
    if output_format == "geojson" or include_wkt:
        con.execute(
            """
            CREATE TEMP TABLE allocated_spatial AS
            SELECT a.*, t.geom
            FROM allocated a
            JOIN target_areas t ON a.target_code = t.target_code
            """
        )
    if include_wkt:
        con.execute(
            """
            CREATE TEMP TABLE allocated_csv AS
            SELECT * EXCLUDE (geom), ST_AsText(geom) AS wkt
            FROM allocated_spatial
            """
        )
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".censuskit-mini-", dir=output.parent) as directory:
        staged = pathlib.Path(directory) / output.name
        if output_format == "parquet":
            relation = "allocated"
            options = "(FORMAT PARQUET)"
        elif output_format == "csv":
            relation = "allocated_csv" if include_wkt else "allocated"
            options = "(FORMAT CSV, HEADER)"
        else:
            relation = "allocated_spatial"
            options = "WITH (FORMAT GDAL, DRIVER 'GeoJSON', SRS 'EPSG:4326')"
        con.execute(
            f"COPY (SELECT * FROM {relation} ORDER BY target_code) TO "
            f"{_literal(str(staged))} {options}"
        )
        staged.replace(output)
    return output


def allocate(
    da_boundaries: pathlib.Path,
    census_profile: pathlib.Path,
    target_polygons: pathlib.Path,
    *,
    target_code: str,
    target_name: str | None = None,
    target_crs: str = "EPSG:4326",
    output: pathlib.Path,
    output_format: Literal["parquet", "geojson", "csv"] = "parquet",
    include_wkt: bool = False,
) -> pathlib.Path:
    """Allocate the fixed additive registry and return the output path."""

    _validate_output_options(output_format, include_wkt)
    da_boundaries = _require_file(pathlib.Path(da_boundaries), "DA boundary file")
    census_profile = _require_file(pathlib.Path(census_profile), "census Profile file")
    target_polygons = _require_file(pathlib.Path(target_polygons), "target GeoJSON")
    output = pathlib.Path(output).expanduser()
    if output.exists():
        raise BuildError(f"output already exists: {output}")

    con = _connect()
    try:
        _load_indicators(con)
        _load_da(con, da_boundaries)
        _load_targets(con, target_polygons, target_code, target_name, target_crs)
        _load_census(con, census_profile)
        _make_overlaps(con)
        _make_allocated(con)
        return _export(con, output, output_format, include_wkt)
    except BuildError:
        raise
    except Exception as exc:
        raise BuildError(f"allocation failed: {exc}") from exc
    finally:
        con.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="censuskit-mini",
        description="Allocate additive 2021 DA values onto GeoJSON polygons.",
    )
    parser.add_argument("da_boundaries", type=pathlib.Path)
    parser.add_argument("census_profile", type=pathlib.Path)
    parser.add_argument("target_polygons", type=pathlib.Path)
    parser.add_argument("--target-code", required=True)
    parser.add_argument("--target-name")
    parser.add_argument("--target-crs", default="EPSG:4326")
    parser.add_argument("--output", type=pathlib.Path, required=True)
    parser.add_argument("--output-format", choices=OUTPUT_FORMATS, default="parquet")
    parser.add_argument("--include-wkt", action="store_true")
    args = parser.parse_args(argv)
    try:
        allocate(
            args.da_boundaries,
            args.census_profile,
            args.target_polygons,
            target_code=args.target_code,
            target_name=args.target_name,
            target_crs=args.target_crs,
            output=args.output,
            output_format=args.output_format,
            include_wkt=args.include_wkt,
        )
    except BuildError as exc:
        parser.exit(1, f"error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
