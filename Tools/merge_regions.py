#!/usr/bin/env python3
"""Łączy bazy poszczególnych krajów (wynik build_radar_db.py) w jedną bazę wydania.

    python Tools/merge_regions.py --config pipeline.json --input katalog --output out/radars.sqlite

W katalogu wejściowym każdy region z listy „publish” ma podkatalog o nazwie klucza regionu
z plikiem radars.sqlite. Brak któregokolwiek kraju przerywa pracę: niepełna baza nie może zostać wydana.
Schemat się nie zmienia (rekordy są tylko dopisywane), a liczby dla krajów trafiają do metadanych
„region_counts”, żeby kontrola jakości mogła pilnować każdego kraju osobno.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_radar_db  # noqa: E402
import osm_download  # noqa: E402


def unique_join(values: list[str]) -> str:
    return ", ".join(dict.fromkeys(value for value in values if value))


def read_region(path: Path, country_code: str) -> tuple[dict[str, str], list[tuple], list[tuple]]:
    if not path.is_file():
        raise SystemExit(f"Błąd: brak bazy regionu {country_code}: {path}")
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        schema = connection.execute("PRAGMA user_version").fetchone()[0]
        if schema != build_radar_db.SCHEMA_VERSION:
            raise SystemExit(f"Błąd: {path} ma schemat {schema}, oczekiwany {build_radar_db.SCHEMA_VERSION}")
        meta = dict(connection.execute("SELECT key, value FROM meta"))
        devices = connection.execute("SELECT * FROM device").fetchall()
        sections = connection.execute("SELECT * FROM section").fetchall()
    finally:
        connection.close()
    if meta.get("region") != country_code:
        raise SystemExit(f"Błąd: {path} dotyczy kraju {meta.get('region')!r}, oczekiwany {country_code}")
    return meta, devices, sections


# Kierunki różniące się bardziej niż tyle stopni to inna jezdnia albo inna droga, więc inny fotoradar.
SUPPLEMENT_DIRECTION_TOLERANCE_DEG = 45.0


def same_direction(kind: str, bearing: float | None, other_kind: str, other_bearing: float | None) -> bool:
    if "unknown" in (kind, other_kind):
        return True
    difference = build_radar_db.angle_diff(bearing, other_bearing)
    if "axis" in (kind, other_kind):
        difference = min(difference, 180.0 - difference)
    return difference <= SUPPLEMENT_DIRECTION_TOLERANCE_DEG


def supplement_rows(supplements: dict, country_code: str, devices: list[tuple]) -> list[tuple]:
    """Własne uzupełnienia kraju bez tych, które są już w OSM (fotoradar w pobliżu, zgodny kierunek)."""
    rows = []
    for item in supplements.get("devices", []):
        if item["region"] != country_code:
            continue
        known = next((row for row in devices if row[1] == build_radar_db.SPEED_CAMERA
                      and build_radar_db.haversine_m(item["lat"], item["lon"], row[2], row[3]) <= supplements["match_radius_m"]
                      and same_direction(item["direction_kind"], item["direction_deg"], row[5], row[4])), None)
        if known:
            print(f"Uzupełnienie {item['id']} pominięte: w OpenStreetMap jest już {known[0]} (wpis można usunąć)")
            continue
        limit = item["maxspeed_kmh"]
        quality = ("minimal", "partial", "complete")[(item["direction_kind"] != "unknown") + (limit is not None)]
        rows.append((item["id"], build_radar_db.SPEED_CAMERA, float(item["lat"]), float(item["lon"]), item["direction_deg"],
                     item["direction_kind"], limit, None if limit is None else "own", quality, "own", item["source"],
                     f"{item['added']}T00:00:00Z"))
    return rows


def merge(
    inputs: list[tuple[str, Path]], output: Path, imported_at: str | None = None, supplements: dict | None = None
) -> dict[str, str]:
    """``inputs``: pary (kod kraju, baza kraju). Zwraca metadane połączonej bazy."""
    metas, devices, sections, region_counts, seen = [], [], [], {}, set()
    for country_code, path in inputs:
        meta, region_devices, region_sections = read_region(path, country_code)
        metas.append(meta)
        region_devices += supplement_rows(supplements or {}, country_code, region_devices)
        # Bazy krajów są z różnych dni, więc obiekt przy zmienionej granicy może być w dwóch — zostaje pierwszy.
        region_devices = [row for row in region_devices if row[0] not in seen]
        region_sections = [row for row in region_sections if row[0] not in seen]
        seen.update(row[0] for row in region_devices + region_sections)
        devices += region_devices
        sections += region_sections
        region_counts[country_code] = {
            "devices": sum(1 for row in region_devices if row[1] == build_radar_db.SPEED_CAMERA),
            "red_lights": sum(1 for row in region_devices if row[1] == build_radar_db.RED_LIGHT_CAMERA),
            "sections": sum(1 for row in region_sections if row[2] == "verified"),
            "source_timestamp": meta["source_timestamp"], "source_url": meta["source_url"],
        }
    timestamps = [meta["source_timestamp"] for meta in metas]
    merged = {
        **metas[0],
        "device_count": str(sum(1 for row in devices if row[1] == build_radar_db.SPEED_CAMERA)),
        "red_light_count": str(sum(1 for row in devices if row[1] == build_radar_db.RED_LIGHT_CAMERA)),
        "section_count": str(sum(1 for row in sections if row[2] == "verified")),
        "section_incomplete_count": str(sum(1 for row in sections if row[2] != "verified")),
        "region": ",".join(region_counts),
        "region_counts": json.dumps(region_counts, sort_keys=True),
        "source_provider": unique_join([meta["source_provider"] for meta in metas]),
        "source_url": unique_join([meta["source_url"] for meta in metas]),
        "source_file": unique_join([meta["source_file"] for meta in metas]),
        # Najstarszy z krajów: data w aplikacji nie może obiecywać świeższych danych niż są.
        "source_timestamp": min(timestamps) if all(timestamps) else "",
        "imported_at": imported_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".sqlite.tmp")
    temporary.unlink(missing_ok=True)
    connection = sqlite3.connect(temporary)
    try:
        connection.executescript(build_radar_db.SCHEMA.format(schema_version=build_radar_db.SCHEMA_VERSION))
        connection.executemany(f"INSERT INTO device VALUES ({','.join('?' * 12)})", devices)
        connection.executemany(f"INSERT INTO section VALUES ({','.join('?' * 22)})", sections)
        connection.executemany("INSERT INTO meta VALUES (?, ?)", sorted(merged.items()))
        connection.commit()
        connection.execute("VACUUM")
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise SystemExit("Błąd: połączona baza nie przeszła kontroli integralności.")
    finally:
        connection.close()
    os.replace(temporary, output)
    return merged


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=str(osm_download.DEFAULT_CONFIG))
    parser.add_argument("--input", required=True, help="katalog z podkatalogami regionów")
    parser.add_argument("--output", required=True)
    parser.add_argument("--supplements", help="plik z fotoradarami spoza OSM (supplements.json)")
    args = parser.parse_args(argv)

    config = Path(args.config)
    keys = json.loads(config.read_text())["publish"]
    inputs = [(osm_download.load_config(config, key)[0].country_code, Path(args.input) / key / "radars.sqlite")
              for key in keys]
    supplements = json.loads(Path(args.supplements).read_text()) if args.supplements else None
    meta = merge(inputs, Path(args.output), supplements=supplements)
    print(f"Połączona baza: {meta['device_count']} fotoradarów, {meta['section_count']} odcinków, "
          f"{meta['red_light_count']} kamer na czerwone światło")
    for country, values in json.loads(meta["region_counts"]).items():
        print(f"  {country}: {values['devices']} fotoradarów, {values['sections']} odcinków, "
              f"dane OSM {values['source_timestamp']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
