import csv
import json
import pathlib

import duckdb
import pytest

from censuskit_mini.allocate import (
    ADDITIVE_INDICATORS,
    BuildError,
    _load_da,
    allocate,
    main,
)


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


def _run(inputs, output, **kwargs):
    return allocate(
        inputs["da"],
        inputs["census"],
        inputs["target"],
        target_code="ID",
        target_name="NAME",
        output=output,
        **kwargs,
    )


def _target_geometries(inputs):
    document = json.loads(inputs["target"].read_text(encoding="utf-8"))
    return {
        feature["properties"]["ID"]: feature["geometry"]
        for feature in document["features"]
    }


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


def test_geojson_output(inputs, tmp_path):
    output = tmp_path / "allocated.geojson"
    assert _run(inputs, output, output_format="geojson") == output

    document = json.loads(output.read_text(encoding="utf-8"))
    assert document["type"] == "FeatureCollection"
    features = sorted(
        document["features"],
        key=lambda feature: feature["properties"]["target_code"],
    )
    assert [feature["properties"]["target_code"] for feature in features] == ["A", "B"]
    expected_properties = {
        "target_code",
        "target_name",
        *(indicator.code for indicator in ADDITIVE_INDICATORS),
    }
    assert all(set(feature["properties"]) == expected_properties for feature in features)
    assert features[0]["properties"]["population"] == pytest.approx(50, rel=1e-5)
    assert features[1]["properties"]["population"] == pytest.approx(250, rel=1e-5)
    assert features[0]["properties"]["age_total"] == pytest.approx(25, rel=1e-5)
    assert features[0]["properties"]["private_dwellings"] is None

    expected = _target_geometries(inputs)
    con = duckdb.connect()
    try:
        con.execute("LOAD spatial")
        for feature in features:
            code = feature["properties"]["target_code"]
            equal, crs = con.execute(
                f"SELECT ST_Equals(geom, ST_GeomFromGeoJSON(?)), ST_CRS(geom) "
                f"FROM st_read('{output.as_posix()}') WHERE target_code = ?",
                [json.dumps(expected[code]), code],
            ).fetchone()
            assert equal
            assert crs == "EPSG:4326"
    finally:
        con.close()


def test_csv_output(inputs, tmp_path):
    output = tmp_path / "allocated.csv"
    assert _run(inputs, output, output_format="csv") == output

    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["target_code"] for row in rows] == ["A", "B"]
    assert float(rows[0]["population"]) == pytest.approx(50, rel=1e-5)
    assert float(rows[1]["population"]) == pytest.approx(250, rel=1e-5)
    assert rows[0]["private_dwellings"] == ""
    assert "wkt" not in rows[0]
    assert list(rows[0]) == [
        "target_code",
        "target_name",
        *(indicator.code for indicator in ADDITIVE_INDICATORS),
    ]


def test_csv_wkt_output(inputs, tmp_path):
    output = tmp_path / "allocated_wkt.csv"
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
            "--output-format",
            "csv",
            "--include-wkt",
        ]
    )
    assert result == 0

    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 2
    assert list(rows[0])[-1] == "wkt"

    expected = _target_geometries(inputs)
    con = duckdb.connect()
    try:
        con.execute("LOAD spatial")
        for row in rows:
            equal = con.execute(
                "SELECT ST_Equals(ST_GeomFromText(?), ST_GeomFromGeoJSON(?))",
                [row["wkt"], json.dumps(expected[row["target_code"]])],
            ).fetchone()[0]
            assert equal
    finally:
        con.close()


def test_output_option_validation(inputs, tmp_path):
    with pytest.raises(BuildError, match="unsupported output format"):
        _run(inputs, tmp_path / "bad.out", output_format="json")
    with pytest.raises(BuildError, match="include_wkt"):
        _run(
            inputs,
            tmp_path / "bad.geojson",
            output_format="geojson",
            include_wkt=True,
        )
    assert not (tmp_path / "bad.out").exists()
    assert not (tmp_path / "bad.geojson").exists()


def test_da_reader_accepts_large_rows(tmp_path: pathlib.Path):
    path = tmp_path / "large_da.csv"
    wkt, _ = _polygon([(-83, 42), (-82, 42), (-82, 43), (-83, 43)])
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["DAUID", "WKB", "padding"])
        writer.writerow(["da1", _wkb(wkt), "x" * 2_100_000])

    con = duckdb.connect()
    try:
        con.execute("LOAD spatial")
        con.execute("SET geometry_always_xy = true")
        _load_da(con, path)
        assert con.execute("SELECT count(*) FROM da_areas").fetchone()[0] == 1
    finally:
        con.close()
