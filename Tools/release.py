#!/usr/bin/env python3
"""Kontrola jakości, porównanie, manifest i podpis wydania bazy Radar Alert.

Polecenia (uruchamiane przez GitHub Actions, można też lokalnie):

    python Tools/release.py validate  --db out/radars.sqlite --quality quality.json \\
                                      [--previous-dir prev/] [--allow-drop] --summary out/summary.json
    python Tools/release.py manifest  --db out/radars.sqlite --summary out/summary.json \\
                                      --public-key keys/<id>.pub --out out/manifest.json
    python Tools/release.py sign      --manifest out/manifest.json --out out/manifest.sig  # klucz: zmienna RADAR_SIGNING_KEY
    python Tools/release.py verify    --dir katalog_z_wydaniem --keys keys/
    python Tools/release.py keygen    --private-out ~/klucz.txt --public-dir keys/

Format podpisu: manifest.sig zawiera Base64 z 64-bajtowego podpisu Ed25519 dokładnie tych bajtów,
z których składa się plik manifest.json. Aplikacja iOS sprawdza go przez CryptoKit
(Curve25519.Signing.PublicKey.isValidSignature) i dopiero potem odczytuje JSON.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import osm_sections  # noqa: E402

MANIFEST_FORMAT_VERSION = 1
SUPPORTED_SCHEMA_VERSIONS = {2}
DATABASE_FILE = "radars.sqlite"
MANIFEST_FILE = "manifest.json"
SIGNATURE_FILE = "manifest.sig"
KEY_ENV = "RADAR_SIGNING_KEY"
REQUIRED_META = ("imported_at", "source", "attribution", "license", "device_count", "section_count")
DIRECTION_KINDS = {"travel", "axis", "unknown"}
# Kolumny, które opisują historię obiektu w OSM, a nie jego treść — nie wpływają na decyzję o wydaniu.
VOLATILE_COLUMNS = {"updated_at"}


class QualityError(Exception):
    """Baza nie spełnia warunków publikacji."""


# --------------------------------------------------------------------------- pomocnicze


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def data_version(imported_at: str) -> int:
    """Wersja danych = chwila wygenerowania bazy jako liczba RRRRMMDDGGMMSS (UTC).

    Ta sama reguła obowiązuje w aplikacji dla bazy fabrycznej, więc wersje są porównywalne.
    """
    return int(parse_time(imported_at).strftime("%Y%m%d%H%M%S"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def key_id_for(public_key: bytes) -> str:
    return "radar-ed25519-" + hashlib.sha256(public_key).hexdigest()[:16]


def open_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise QualityError(f"brak pliku bazy: {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


# --------------------------------------------------------------------------- odczyt i kontrola bazy


def read_database(path: Path) -> dict:
    """Czyta bazę i sprawdza jej strukturę oraz treść. Zwraca opis do porównań i manifestu."""
    try:
        connection = open_readonly(path)
    except sqlite3.Error as error:
        raise QualityError(f"nie da się otworzyć bazy: {error}") from error
    try:
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.DatabaseError as error:
            raise QualityError(f"plik nie jest poprawną bazą SQLite: {error}") from error
        if integrity != "ok":
            raise QualityError(f"integrity_check: {integrity}")
        schema = connection.execute("PRAGMA user_version").fetchone()[0]
        if schema not in SUPPORTED_SCHEMA_VERSIONS:
            raise QualityError(f"nieobsługiwana wersja schematu {schema}")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        missing = {"meta", "device", "section"} - tables
        if missing:
            raise QualityError(f"brak tabel: {', '.join(sorted(missing))}")

        meta = dict(connection.execute("SELECT key, value FROM meta"))
        for key in REQUIRED_META:
            if not meta.get(key):
                raise QualityError(f"brak metadanych „{key}”")
        try:
            parse_time(meta["imported_at"])
            if meta.get("source_timestamp"):
                parse_time(meta["source_timestamp"])
        except ValueError as error:
            raise QualityError(f"nieprawidłowa data w metadanych: {error}") from error

        device_columns = [row[1] for row in connection.execute("PRAGMA table_info(device)")]
        devices = [dict(zip(device_columns, row)) for row in connection.execute("SELECT * FROM device ORDER BY id")]
        section_columns = [row[1] for row in connection.execute("PRAGMA table_info(section)")]
        sections = [dict(zip(section_columns, row)) for row in connection.execute("SELECT * FROM section ORDER BY id")]
    finally:
        connection.close()
    return {"schema": schema, "meta": meta, "devices": devices, "sections": sections}


def check_content(db: dict, quality: dict) -> list[str]:
    """Sprawdza każdy rekord. Zwraca listę błędów (pusta = w porządku)."""
    errors: list[str] = []
    boxes = [region["bounding_box"] for region in quality["regions"].values()]

    def inside(lat, lon) -> bool:
        return (
            isinstance(lat, float) and isinstance(lon, float)
            and any(box["min_lat"] <= lat <= box["max_lat"] and box["min_lon"] <= lon <= box["max_lon"] for box in boxes)
        )

    speed_cameras = [d for d in db["devices"] if d["type"] == "speed_camera"]
    for device in db["devices"]:
        ident = device["id"]
        if not ident or not str(ident).startswith(("osm-", "own-")):
            errors.append(f"urządzenie z nieprawidłowym identyfikatorem: {ident!r}")
        if not inside(device["lat"], device["lon"]):
            errors.append(f"{ident}: współrzędne poza obsługiwanymi krajami lub nieprawidłowe ({device['lat']}, {device['lon']})")
        if device["direction_kind"] not in DIRECTION_KINDS:
            errors.append(f"{ident}: nieznany rodzaj kierunku {device['direction_kind']!r}")
        elif (device["direction_kind"] == "unknown") != (device["direction_deg"] is None):
            errors.append(f"{ident}: kierunek niezgodny z jego rodzajem")
        elif device["direction_deg"] is not None and not 0 <= device["direction_deg"] < 360:
            errors.append(f"{ident}: kierunek spoza 0–360°")
        if device["maxspeed_kmh"] is not None and not 5 <= device["maxspeed_kmh"] <= 200:
            errors.append(f"{ident}: ograniczenie spoza zakresu ({device['maxspeed_kmh']})")

    verified = [s for s in db["sections"] if s["validation_status"] == "verified"]
    for section in verified:
        ident = section["id"]
        blob = section["geometry"]
        count = section["point_count"]
        if not blob or count < 2 or len(blob) != count * 8:
            errors.append(f"{ident}: brak lub uszkodzona geometria")
            continue
        points = osm_sections.decode_geometry(blob)
        if not all(inside(float(lat), float(lon)) for lat, lon in points):
            errors.append(f"{ident}: punkt geometrii poza obsługiwanymi krajami")
            continue
        length = osm_sections.path_length(points)
        declared = section["length_m"] or 0
        # Ta sama tolerancja, którą stosuje czytnik w aplikacji (RadarDatabaseReader).
        if declared <= 0 or abs(length - declared) > max(5.0, declared * 0.01):
            errors.append(f"{ident}: długość z geometrii {length:.0f} m ≠ zapisana {declared:.0f} m")
        if not quality["min_section_length_m"] <= declared <= quality["max_section_length_m"]:
            errors.append(f"{ident}: nierealna długość odcinka {declared:.0f} m")
        if section["maxspeed_kmh"] is not None and not 5 <= section["maxspeed_kmh"] <= 200:
            errors.append(f"{ident}: ograniczenie spoza zakresu ({section['maxspeed_kmh']})")

    meta = db["meta"]
    if int(meta["device_count"]) != len(speed_cameras):
        errors.append(f"device_count w metadanych ({meta['device_count']}) ≠ liczba fotoradarów ({len(speed_cameras)})")
    unknown_types = {d["type"] for d in db["devices"]} - {"speed_camera", "red_light_camera"}
    if unknown_types:
        errors.append(f"nieznane rodzaje urządzeń: {', '.join(sorted(map(str, unknown_types)))}")
    # Baz sprzed dodania kamer na czerwone światło nie da się sprawdzić (brak wpisu w metadanych).
    if int(meta.get("red_light_count", red_light_count(db))) != red_light_count(db):
        errors.append(f"red_light_count w metadanych ({meta['red_light_count']}) ≠ liczba kamer ({red_light_count(db)})")
    if int(meta["section_count"]) != len(verified):
        errors.append(f"section_count w metadanych ({meta['section_count']}) ≠ liczba odcinków ({len(verified)})")
    if "OpenStreetMap" not in meta["attribution"] or "ODbL" not in meta["license"]:
        errors.append("brak atrybucji OpenStreetMap lub informacji o licencji ODbL w metadanych")
    return errors


def normalized_rows(db: dict) -> tuple[list[tuple], list[tuple]]:
    """Rekordy bez kolumn zmiennych (data edycji w OSM), posortowane — podstawa porównania wydań."""

    def normalize(rows: list[dict]) -> list[tuple]:
        result = []
        for row in sorted(rows, key=lambda item: str(item["id"])):
            values = []
            for key in sorted(row):
                if key in VOLATILE_COLUMNS:
                    continue
                value = row[key]
                if isinstance(value, bytes):
                    value = "blob:" + hashlib.sha256(value).hexdigest()
                elif isinstance(value, float):
                    value = round(value, 7)
                values.append((key, value))
            result.append(tuple(values))
        return result

    return normalize(db["devices"]), normalize(db["sections"])


def content_digest(db: dict) -> str:
    devices, sections = normalized_rows(db)
    payload = json.dumps({"schema": db["schema"], "devices": devices, "sections": sections},
                         ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def diff(previous: dict, current: dict) -> dict:
    """Ile rekordów dodano, usunięto i zmieniono (według identyfikatorów)."""

    def by_id(rows: list[dict]) -> dict[str, tuple]:
        return {row["id"]: tuple((k, row[k]) for k in sorted(row) if k not in VOLATILE_COLUMNS) for row in rows}

    result = {}
    def rows(db: dict, table: str) -> list[dict]:
        if table == "sections":
            return db["sections"]
        return [d for d in db["devices"] if (d["type"] == "red_light_camera") == (table == "redLights")]

    for table in ("devices", "redLights", "sections"):
        old, new = by_id(rows(previous, table)), by_id(rows(current, table))
        result[table] = {
            "added": len(new.keys() - old.keys()),
            "removed": len(old.keys() - new.keys()),
            "changed": sum(1 for key in new.keys() & old.keys() if new[key] != old[key]),
        }
    return result


def counts(db: dict) -> tuple[int, int]:
    devices = sum(1 for d in db["devices"] if d["type"] == "speed_camera")
    sections = sum(1 for s in db["sections"] if s["validation_status"] == "verified")
    return devices, sections


def red_light_count(db: dict) -> int:
    return sum(1 for d in db["devices"] if d["type"] == "red_light_camera")


def region_red_lights(db: dict) -> dict[str, int]:
    """Kamery na czerwone światło w każdym kraju (0 dla krajów zaimportowanych przed ich dodaniem)."""
    raw = db["meta"].get("region_counts")
    if not raw:
        return {db["meta"].get("region") or "PL": red_light_count(db)}
    return {country: values.get("red_lights", 0) for country, values in json.loads(raw).items()}


def region_timestamps(db: dict) -> dict[str, str]:
    """Data danych OSM każdego kraju (kraje są importowane w różne dni)."""
    raw = db["meta"].get("region_counts")
    if not raw:
        return {db["meta"].get("region") or "PL": db["meta"].get("source_timestamp") or ""}
    return {country: values["source_timestamp"] for country, values in json.loads(raw).items()}


def region_counts(db: dict) -> dict[str, tuple[int, int]]:
    """Liczba fotoradarów i odcinków w każdym kraju. Wydania sprzed dodania Niemiec mają tylko Polskę."""
    raw = db["meta"].get("region_counts")
    if not raw:
        return {db["meta"].get("region") or "PL": counts(db)}
    return {country: (values["devices"], values["sections"]) for country, values in json.loads(raw).items()}


def check_against_previous(current: dict, previous: dict | None, quality: dict, allow_drop: bool) -> list[str]:
    """Progi względem ostatniego poprawnego wydania i wartości minimalne."""
    errors: list[str] = []
    # Progi liczone osobno dla każdego kraju: w sumie ubytek w mniejszym kraju byłby niewidoczny.
    regions = region_counts(current)
    if regions.keys() != quality["regions"].keys():
        errors.append(f"kraje w bazie ({', '.join(sorted(regions))}) ≠ oczekiwane ({', '.join(sorted(quality['regions']))})")
    totals = tuple(sum(values[i] for values in regions.values()) for i in (0, 1))
    if totals != counts(current):
        errors.append(f"suma rekordów krajów {totals} ≠ liczba rekordów w bazie {counts(current)}")
    for country, limits in quality["regions"].items():
        devices, sections = regions.get(country, (0, 0))
        if devices < limits["min_devices"]:
            errors.append(f"{country}: za mało fotoradarów: {devices} < {limits['min_devices']}")
        if sections < limits["min_sections"]:
            errors.append(f"{country}: za mało odcinków: {sections} < {limits['min_sections']}")

    timestamps = region_timestamps(current)
    for country, source in timestamps.items():
        if not source:
            errors.append(f"{country}: brak daty danych OSM (source_timestamp)")
            continue
        age_days = (utc_now() - parse_time(source)).total_seconds() / 86400
        if age_days > quality["max_region_age_days"]:
            errors.append(f"{country}: dane OSM mają {age_days:.1f} dnia (limit {quality['max_region_age_days']})")

    if previous is None:
        return errors
    previous_regions = region_counts(previous)
    for country in sorted(previous_regions.keys() - regions.keys()):
        errors.append(f"{country}: kraj z ostatniego wydania zniknął z bazy")
    for country, previous_source in region_timestamps(previous).items():
        source = timestamps.get(country)
        if source and previous_source and parse_time(source) < parse_time(previous_source):
            errors.append(f"{country}: dane OSM ({source}) są starsze niż w ostatnim wydaniu ({previous_source})")
    if data_version(current["meta"]["imported_at"]) <= data_version(previous["meta"]["imported_at"]):
        errors.append("wersja danych nie jest nowsza od ostatniego wydania")

    def drop(old: int, new: int) -> float:
        return 0.0 if old == 0 else max(0.0, (old - new) / old * 100)

    def growth(old: int, new: int) -> float:
        return 0.0 if old == 0 else max(0.0, (new - old) / old * 100)

    checks = [
        ("fotoradarów", 0, quality["max_device_drop_percent"], quality["max_device_growth_percent"]),
        ("odcinków", 1, quality["max_section_drop_percent"], quality["max_section_growth_percent"]),
    ]
    # Kraj dodany w tym wydaniu nie ma z czym się porównać — pilnują go wartości minimalne.
    compared = [(f"{label} ({country})", previous_regions[country][i], regions[country][i], max_drop, max_growth)
                for country in sorted(previous_regions.keys() & regions.keys())
                for label, i, max_drop, max_growth in checks]
    # Kamery na czerwone światło: pilnujemy tylko ubytku. Wzrost od zera jest oczekiwany, gdy kraj ma je pierwszy raz.
    old_lights, new_lights = region_red_lights(previous), region_red_lights(current)
    compared += [(f"kamer na czerwone światło ({country})", old_lights[country], new_lights[country],
                  quality["max_device_drop_percent"], float("inf"))
                 for country in sorted(old_lights.keys() & new_lights.keys())]
    small = quality["min_records_for_percent"]
    for label, old, new, max_drop, max_growth in compared:
        # Przy kilku rekordach jeden dodany lub usunięty to dziesiątki procent — porównanie nic nie mówi.
        if max(old, new) < small:
            continue
        if drop(old, new) > max_drop:
            message = f"podejrzany spadek liczby {label}: {old} → {new} (−{drop(old, new):.1f}%, limit {max_drop}%)"
            if allow_drop:
                print(f"UWAGA (zaakceptowane ręcznie): {message}")
            else:
                errors.append(message)
        if growth(old, new) > max_growth:
            errors.append(f"podejrzany wzrost liczby {label}: {old} → {new} (+{growth(old, new):.1f}%, limit {max_growth}%)")
    return errors


# --------------------------------------------------------------------------- podpis


def load_private_key(text: str):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    try:
        raw = base64.b64decode(text.strip(), validate=True)
    except ValueError as error:
        raise SystemExit("Błąd: klucz prywatny nie jest poprawnym Base64.") from error
    if len(raw) != 32:
        raise SystemExit("Błąd: klucz prywatny Ed25519 musi mieć 32 bajty.")
    return Ed25519PrivateKey.from_private_bytes(raw)


def public_bytes(private_key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return private_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def verify_signature(public_key: bytes, message: bytes, signature_b64: str) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        signature = base64.b64decode(signature_b64.strip(), validate=True)
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


def load_public_keys(directory: Path) -> dict[str, bytes]:
    keys = {}
    for path in sorted(directory.glob("*.pub")):
        raw = base64.b64decode(path.read_text().strip(), validate=True)
        if len(raw) != 32:
            raise SystemExit(f"Błąd: {path} nie zawiera 32-bajtowego klucza publicznego Ed25519.")
        key_id = key_id_for(raw)
        if path.stem != key_id:
            raise SystemExit(f"Błąd: plik {path.name} powinien nazywać się {key_id}.pub.")
        keys[key_id] = raw
    return keys


def verify_release(directory: Path, keys: dict[str, bytes]) -> dict:
    """Sprawdza wydanie tak samo jak aplikacja: podpis, rozmiar, SHA-256, liczby rekordów."""
    manifest_bytes = (directory / MANIFEST_FILE).read_bytes()
    signature = (directory / SIGNATURE_FILE).read_text()
    manifest = json.loads(manifest_bytes)
    key = keys.get(manifest.get("keyId"))
    if key is None:
        raise QualityError(f"nieznany klucz podpisu {manifest.get('keyId')!r}")
    if not verify_signature(key, manifest_bytes, signature):
        raise QualityError("nieprawidłowy podpis manifestu")
    database = directory / manifest["fileName"]
    if database.stat().st_size != manifest["sizeBytes"]:
        raise QualityError("rozmiar bazy niezgodny z manifestem")
    if sha256_file(database) != manifest["sha256"]:
        raise QualityError("SHA-256 bazy niezgodne z manifestem")
    db = read_database(database)
    if counts(db) != (manifest["deviceCount"], manifest["sectionCount"]):
        raise QualityError("liczba rekordów niezgodna z manifestem")
    if data_version(db["meta"]["imported_at"]) != manifest["dataVersion"]:
        raise QualityError("wersja danych w bazie niezgodna z manifestem")
    return manifest


# --------------------------------------------------------------------------- polecenia


def command_validate(args: argparse.Namespace) -> int:
    quality = json.loads(Path(args.quality).read_text())
    database = Path(args.db)
    try:
        current = read_database(database)
        errors = check_content(current, quality)
    except QualityError as error:
        errors = [str(error)]
        current = None

    previous = None
    previous_manifest = None
    if args.previous_dir and (Path(args.previous_dir) / MANIFEST_FILE).is_file():
        keys = load_public_keys(Path(args.keys))
        previous_manifest = verify_release(Path(args.previous_dir), keys)
        previous = read_database(Path(args.previous_dir) / previous_manifest["fileName"])
        print(f"Ostatnie wydanie: dataVersion {previous_manifest['dataVersion']}, "
              f"{previous_manifest['deviceCount']} fotoradarów, {previous_manifest['sectionCount']} odcinków")
    else:
        print("Brak wcześniejszego wydania — porównanie pominięte (pierwsze wydanie).")

    if current is not None:
        errors += check_against_previous(current, previous, quality, args.allow_drop)
    if database.is_file() and database.stat().st_size > quality["max_database_bytes"]:
        errors.append(f"baza ma {database.stat().st_size} B — więcej niż limit {quality['max_database_bytes']} B")

    if errors:
        print("KONTROLA JAKOŚCI NIEUDANA — wydanie nie zostanie opublikowane:")
        for error in errors[:50]:
            print(f"  - {error}")
        if len(errors) > 50:
            print(f"  … i {len(errors) - 50} kolejnych")
        write_output(args, changed="false", valid="false")
        return 1

    devices, sections = counts(current)
    digest = content_digest(current)
    previous_digest = content_digest(previous) if previous is not None else None
    changed = previous_digest != digest
    summary = {
        "dataVersion": data_version(current["meta"]["imported_at"]),
        "generatedAt": current["meta"]["imported_at"],
        "osmDataTimestamp": current["meta"].get("source_timestamp"),
        "sourceProvider": current["meta"].get("source_provider") or "nieznany",
        "sourceUrl": current["meta"].get("source_url") or "",
        "schemaVersion": current["schema"],
        "regions": sorted(region_counts(current), reverse=True),
        "deviceCount": devices,
        "sectionCount": sections,
        "incompleteSectionCount": int(current["meta"].get("section_incomplete_count", 0)),
        "contentDigest": digest,
        "previousDataVersion": previous_manifest["dataVersion"] if previous_manifest else None,
        "previousContentDigest": previous_digest,
        "changed": changed,
        "diff": diff(previous, current) if previous is not None else None,
    }
    Path(args.summary).write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    print(f"Kontrola jakości OK: {devices} fotoradarów, {sections} odcinków, dane OSM {summary['osmDataTimestamp']}")
    print(f"Treść znormalizowana: {digest}")
    print("Zmiana względem ostatniego wydania: " + ("TAK" if changed else "NIE — publikacja zbędna"))
    if summary["diff"]:
        print(f"Różnice: {json.dumps(summary['diff'], ensure_ascii=False)}")
    write_output(args, changed="true" if changed else "false", valid="true", data_version=str(summary["dataVersion"]))
    return 0


def command_validate_region(args: argparse.Namespace) -> int:
    """Kontrola bazy jednego kraju zaraz po imporcie. Tylko taka baza zostaje artefaktem dla wydań."""
    quality = json.loads(Path(args.quality).read_text())
    try:
        current = read_database(Path(args.db))
        code = current["meta"].get("region")
        if code not in quality["regions"]:
            raise QualityError(f"brak progów jakości dla {code}")
        # Świeży import: ostrzejszy limit wieku danych i prostokąt wyłącznie tego kraju.
        quality = {**quality, "regions": {code: quality["regions"][code]},
                   "max_region_age_days": quality["max_osm_age_days"]}
        previous = read_database(Path(args.previous)) if Path(args.previous).is_file() else None
        errors = check_content(current, quality) + check_against_previous(current, previous, quality, args.allow_drop)
    except QualityError as error:
        errors = [str(error)]
    if errors:
        print("KONTROLA KRAJU NIEUDANA — zostaje jego poprzednia baza:")
        for error in errors[:50]:
            print(f"  - {error}")
        return 1
    devices, sections = counts(current)
    print(f"Kontrola {code} OK: {devices} fotoradarów, {sections} odcinków"
          + ("" if previous else " (pierwszy import, bez porównania)"))
    return 0


def write_output(args: argparse.Namespace, **values: str) -> None:
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a") as handle:
            for key, value in values.items():
                handle.write(f"{key}={value}\n")


def command_manifest(args: argparse.Namespace) -> int:
    database = Path(args.db)
    summary = json.loads(Path(args.summary).read_text())
    db = read_database(database)
    if content_digest(db) != summary["contentDigest"] or counts(db) != (summary["deviceCount"], summary["sectionCount"]):
        raise SystemExit("Błąd: baza różni się od tej, która przeszła kontrolę jakości.")
    public_key = base64.b64decode(Path(args.public_key).read_text().strip(), validate=True)
    manifest = {
        "formatVersion": MANIFEST_FORMAT_VERSION,
        "dataVersion": summary["dataVersion"],
        "schemaVersion": summary["schemaVersion"],
        "minAppVersion": args.min_app_version,
        "osmDataTimestamp": summary["osmDataTimestamp"],
        "generatedAt": summary["generatedAt"],
        "deviceCount": summary["deviceCount"],
        "sectionCount": summary["sectionCount"],
        "fileName": DATABASE_FILE,
        "sizeBytes": database.stat().st_size,
        "sha256": sha256_file(database),
        "contentDigest": summary["contentDigest"],
        "keyId": key_id_for(public_key),
        "source": source_description(summary),
        "license": "ODbL-1.0",
        "attribution": "© OpenStreetMap contributors",
    }
    Path(args.out).write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(manifest, indent=2, ensure_ascii=False))
    return 0


def source_description(summary: dict) -> str:
    """Opis źródła do manifestu: dostawca ekstraktu i jego serwer (np. Geofabrik, download.geofabrik.de)."""
    from urllib.parse import urlsplit

    provider = summary.get("sourceProvider") or "nieznany"
    hosts = dict.fromkeys(urlsplit(url).hostname for url in (summary.get("sourceUrl") or "").split(", "))
    known = ", ".join(host for host in hosts if host)
    regions = ", ".join(summary.get("regions") or ["PL"])
    return f"OpenStreetMap — ekstrakty ({regions}): {provider}" + (f" ({known})" if known else "")


def command_sign(args: argparse.Namespace) -> int:
    secret = os.environ.get(KEY_ENV, "")
    if not secret:
        raise SystemExit(f"Błąd: brak klucza w zmiennej środowiskowej {KEY_ENV}.")
    private_key = load_private_key(secret)
    del secret
    manifest_path = Path(args.manifest)
    message = manifest_path.read_bytes()
    manifest = json.loads(message)
    public_key = public_bytes(private_key)
    if key_id_for(public_key) != manifest["keyId"]:
        raise SystemExit("Błąd: klucz z sekretu nie pasuje do keyId w manifeście (sprawdź rotację kluczy).")
    signature = base64.b64encode(private_key.sign(message)).decode() + "\n"
    if not verify_signature(public_key, message, signature):
        raise SystemExit("Błąd: kontrola świeżo utworzonego podpisu nie powiodła się.")
    Path(args.out).write_text(signature)
    print(f"Podpisano manifest kluczem {manifest['keyId']}.")
    return 0


def command_verify(args: argparse.Namespace) -> int:
    keys = load_public_keys(Path(args.keys))
    try:
        manifest = verify_release(Path(args.dir), keys)
    except (QualityError, OSError, KeyError, ValueError) as error:
        print(f"Wydanie NIEPOPRAWNE: {error}")
        return 1
    print(f"Wydanie poprawne: dataVersion {manifest['dataVersion']}, podpis {manifest['keyId']}, "
          f"{manifest['deviceCount']} fotoradarów, {manifest['sectionCount']} odcinków.")
    return 0


def command_keygen(args: argparse.Namespace) -> int:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    private_out = Path(args.private_out).expanduser()
    if private_out.exists():
        raise SystemExit(f"Błąd: {private_out} już istnieje — nie nadpisuję klucza.")
    private_key = Ed25519PrivateKey.generate()
    raw = private_key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    descriptor = os.open(private_out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(base64.b64encode(raw).decode() + "\n")
    public = public_bytes(private_key)
    key_id = key_id_for(public)
    public_dir = Path(args.public_dir)
    public_dir.mkdir(parents=True, exist_ok=True)
    (public_dir / f"{key_id}.pub").write_text(base64.b64encode(public).decode() + "\n")
    # Wypisujemy wyłącznie dane publiczne.
    print(f"keyId: {key_id}")
    print(f"klucz publiczny (Base64): {base64.b64encode(public).decode()}")
    print(f"klucz prywatny zapisany w: {private_out} (uprawnienia 600)")
    return 0


def command_changelog(args: argparse.Namespace) -> int:
    manifest = json.loads(Path(args.manifest).read_text())
    summary = json.loads(Path(args.summary).read_text())
    changes = summary.get("diff")
    detail = "pierwsze wydanie" if not changes else (
        f"fotoradary +{changes['devices']['added']} / −{changes['devices']['removed']} / zmienione {changes['devices']['changed']}; "
        + (f"kamery na czerwone światło +{lights['added']} / −{lights['removed']} / zmienione {lights['changed']}; "
           if (lights := changes.get("redLights")) and any(lights.values()) else "")
        + f"odcinki +{changes['sections']['added']} / −{changes['sections']['removed']} / zmienione {changes['sections']['changed']}"
    )
    line = (f"| {args.tag} | {manifest['osmDataTimestamp'][:10]} | {manifest['deviceCount']} | "
            f"{manifest['sectionCount']} | {detail} |\n")
    path = Path(args.file)
    text = path.read_text() if path.exists() else ""
    marker = "|---|---|---|---|---|\n"  # nowe wydanie trafia na górę tabeli
    if marker not in text:
        raise SystemExit(f"Błąd: w {path} brak nagłówka tabeli wydań")
    path.write_text(text.replace(marker, marker + line, 1))
    notes = (
        f"Baza fotoradarów i odcinkowych pomiarów prędkości dla Radar Alert.\n\n"
        f"- Dane OSM: {manifest['osmDataTimestamp']}\n- Wygenerowano: {manifest['generatedAt']}\n"
        f"- Fotoradary: {manifest['deviceCount']}, odcinkowe pomiary (zweryfikowane): {manifest['sectionCount']}\n"
        f"- Zmiany: {detail}\n- SHA-256: `{manifest['sha256']}`\n- Klucz podpisu: `{manifest['keyId']}`\n\n"
        f"Dane: © OpenStreetMap contributors, {manifest['source'].split(' — ')[-1]}. "
        f"Baza jest udostępniana na licencji "
        f"Open Database License 1.0 (ODbL) — zob. DATA_LICENSE.md.\n"
    )
    Path(args.notes).write_text(notes)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="kontrola jakości i porównanie z ostatnim wydaniem")
    validate.add_argument("--db", required=True)
    validate.add_argument("--quality", required=True)
    validate.add_argument("--previous-dir")
    validate.add_argument("--keys", default=str(Path(__file__).resolve().parent.parent / "keys"))
    validate.add_argument("--allow-drop", action="store_true", help="świadomie zaakceptuj duży spadek liczby rekordów")
    validate.add_argument("--summary", required=True)
    validate.set_defaults(handler=command_validate)

    region = sub.add_parser("validate-region", help="kontrola bazy jednego kraju po imporcie")
    region.add_argument("--db", required=True)
    region.add_argument("--quality", required=True)
    region.add_argument("--previous", required=True, help="poprzednia baza kraju (może nie istnieć)")
    region.add_argument("--allow-drop", action="store_true")
    region.set_defaults(handler=command_validate_region)

    manifest = sub.add_parser("manifest", help="tworzy manifest.json")
    manifest.add_argument("--db", required=True)
    manifest.add_argument("--summary", required=True)
    manifest.add_argument("--public-key", required=True)
    manifest.add_argument("--min-app-version", default="1.0")
    manifest.add_argument("--out", required=True)
    manifest.set_defaults(handler=command_manifest)

    sign = sub.add_parser("sign", help=f"podpisuje manifest kluczem ze zmiennej {KEY_ENV}")
    sign.add_argument("--manifest", required=True)
    sign.add_argument("--out", required=True)
    sign.set_defaults(handler=command_sign)

    verify = sub.add_parser("verify", help="sprawdza wydanie (podpis, rozmiar, SHA-256, rekordy)")
    verify.add_argument("--dir", required=True)
    verify.add_argument("--keys", required=True)
    verify.set_defaults(handler=command_verify)

    keygen = sub.add_parser("keygen", help="tworzy nową parę kluczy Ed25519")
    keygen.add_argument("--private-out", required=True)
    keygen.add_argument("--public-dir", required=True)
    keygen.set_defaults(handler=command_keygen)

    changelog = sub.add_parser("changelog", help="dopisuje wydanie do DATA_CHANGELOG.md i tworzy opis wydania")
    changelog.add_argument("--manifest", required=True)
    changelog.add_argument("--summary", required=True)
    changelog.add_argument("--tag", required=True)
    changelog.add_argument("--file", required=True)
    changelog.add_argument("--notes", required=True)
    changelog.set_defaults(handler=command_changelog)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
