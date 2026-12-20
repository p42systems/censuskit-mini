import csv
import json
import pathlib

import duckdb
import pytest

from censuskit_mini.allocate import ADDITIVE_INDICATORS, BuildError, allocate, main


def _polygon(points):
    closed = points + [points[0]]
    wkt = "POLYGON((" + ", ".join(f"{x} {y}" for x, y in closed) + "))"
    geometry = {
        "type": "Polygon",
        "coordinates": [[[x, y] for x, y in closed]],
    }
    return wkt, geometry


def _wkb(wkt):
    con = duckdb.connect()
    try:
        con.execute("LOAD spatial")
        con.execute("SET geometry_always_xy = true")
        return con.execute(
            "SELECT hex(ST_AsWKB(ST_GeomFromText(?)))", [wkt]
        ).fetchone()[0]
    finally:
        con.close()


def _feature(code, name, geometry):
    return {
        "type": "Feature",
        "properties": {"ID": code, "NAME": name},
        "geometry": geometry,
    }


@pytest.fixture
def inputs(tmp_path: pathlib.Path) -> dict[str, pathlib.Path]:
    da1, _ = _polygon([(-83, 42), (-82, 42), (-82, 43), (-83, 43)])
    da2, _ = _polygon([(-82, 42), (-81, 42), (-81, 43), (-82, 43)])
    _, target_a = _polygon([(-83, 42), (-82.5, 42), (-82.5, 43), (-83, 43)])
    _, target_b = _polygon([(-82.5, 42), (-81, 42), (-81, 43), (-82.5, 43)])

    da_path = tmp_path / "da.csv"
    with da_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["DAUID", "WKB"])
        writer.writerow(["da1", _wkb(da1)])
        writer.writerow(["da2", _wkb(da2)])

    census_path = tmp_path / "census.csv"
    with census_path.open("w", encoding="latin1", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "CENSUS_YEAR",
                "ALT_GEO_CODE",
                "GEO_LEVEL",
                "CHARACTERISTIC_ID",
                "C1_COUNT_TOTAL",
                "SYMBOL",
            ]
        )
        writer.writerows(
            [
                ["2021", "da1", "Dissemination area", "1", "100", ""],
                ["2021", "da1", "Dissemination area", "8", "50", ""],
                ["2021", "da2", "Dissemination area", "1", "200", ""],
                ["2021", "da2", "Dissemination area", "8", "", "x"],
                ["2021", "da1", "Dissemination area", "6", "999", ""],
                ["2021", "da1", "Census subdivision", "1", "999", ""],
            ]
        )

    target_path = tmp_path / "targets.geojson"
    target_path.write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    _feature("A", "Alpha", target_a),
                    _feature("B", "Beta", target_b),
                ],
            }
        ),
        encoding="utf-8",
    )
    return {"da": da_path, "census": census_path, "target": target_path}


def _run(inputs, output):
    return allocate(
        inputs["da"],
        inputs["census"],
        inputs["target"],
        target_code="ID",
        target_name="NAME",
        output=output,
    )


def test_physical_overlap_and_partial_values(inputs, tmp_path):
    output = tmp_path / "allocated.parquet"
    assert _run(inputs, output) == output

    con = duckdb.connect()
    try:
        rows = con.execute(
            f"SELECT target_code, target_name, population, age_total, private_dwellings "
            f"FROM read_parquet('{output.as_posix()}') ORDER BY target_code"
        ).fetchall()
        columns = [row[0] for row in con.execute(
            f"DESCRIBE SELECT * FROM read_parquet('{output.as_posix()}')"
        ).fetchall()]
    finally:
        con.close()

    assert [row[:2] for row in rows] == [("A", "Alpha"), ("B", "Beta")]
    assert rows[0][2] == pytest.approx(50, rel=1e-5)
    assert rows[1][2] == pytest.approx(250, rel=1e-5)
    assert rows[0][3] == pytest.approx(25, rel=1e-5)
    assert rows[1][3] == pytest.approx(25, rel=1e-5)
    assert rows[0][4] is None
    assert rows[1][4] is None
    assert "population_density" not in columns
    assert len(ADDITIVE_INDICATORS) == 45


def test_existing_output_is_not_overwritten(inputs, tmp_path):
    output = tmp_path / "allocated.parquet"
    output.write_text("keep", encoding="utf-8")
    with pytest.raises(BuildError, match="already exists"):
        _run(inputs, output)
    assert output.read_text(encoding="utf-8") == "keep"


def test_module_cli(inputs, tmp_path):
    output = tmp_path / "cli.parquet"
    result = main(
        [
            str(inputs["da"]),
            str(inputs["census"]),
            str(inputs["target"]),
            "--target-code",
            "ID",
            "--target-name",
            "NAME",
            "--output",
            str(output),
        ]
    )
    assert result == 0
    assert output.is_file()
