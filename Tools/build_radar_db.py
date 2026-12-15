#!/usr/bin/env python3
"""Buduje bazę fotoradarów stacjonarnych dla Radar Alert z ekstraktu OpenStreetMap.

Użycie (z katalogu projektu):

    Tools/.venv/bin/python Tools/build_radar_db.py              # użyj pobranego ekstraktu albo pobierz
    Tools/.venv/bin/python Tools/build_radar_db.py --refresh    # pobierz świeży ekstrakt
    Tools/.venv/bin/python Tools/build_radar_db.py --pbf plik.osm.pbf

Wynik: RadarAlert/Resources/radars.sqlite (dołączana do aplikacji), a gdy skrypt działa poza projektem
aplikacji (repozytorium radar-alert-data, GitHub Actions) — Tools/out/radars.sqlite. Raport w Tools/out/.
Działa na macOS i Linuksie (Python 3.11+, biblioteka osmium).

Dane: © autorzy OpenStreetMap, licencja ODbL 1.0 (https://www.openstreetmap.org/copyright).
Skrypt niczego nie dopisuje od siebie — w bazie są wyłącznie obiekty z OSM.
"""

from __future__ import annotations

import argparse
import hashlib
import tempfile
import time
import json
import math
import os
import re
import sqlite3
import sys
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import osm_sections  # noqa: E402  (moduł obok skryptu)

SCHEMA_VERSION = 2  # 1: fotoradary (Etap 2); 2: + odcinkowe pomiary prędkości (Etap 3)
DEFAULT_URL = "https://download.geofabrik.de/europe/poland/poland-latest.osm.pbf"
TOOLS_DIR = Path(__file__).resolve().parent
PROJECT_DIR = TOOLS_DIR.parent
APP_RESOURCES = PROJECT_DIR / "RadarAlert" / "Resources"
# W projekcie aplikacji baza trafia do zasobów aplikacji; w repozytorium danych — obok raportu.
DEFAULT_OUTPUT = (APP_RESOURCES if APP_RESOURCES.is_dir() else TOOLS_DIR / "out") / "radars.sqlite"
DEFAULT_CACHE = (
    Path.home() / "Library" / "Caches" / "RadarAlert" / "osm"
    if sys.platform == "darwin"
    else Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "radar-alert" / "osm"
)
DEFAULT_REPORT_DIR = TOOLS_DIR / "out"
# Limity pobierania: czas bez danych i największy akceptowany plik (ekstrakt Polski ma ok. 2 GB).
DOWNLOAD_TIMEOUT_S = 60
MAX_EXTRACT_BYTES = 6 * 1024**3

# Ekstrakt Geofabrik obejmuje też pas przygraniczny sąsiednich krajów, dlatego każde urządzenie
# jest sprawdzane względem granicy Polski odczytanej z tego samego pliku (relacja ISO3166-1=PL).
COUNTRY_CODE = "PL"
# Dwa punkty bliżej niż tyle metrów uznajemy za to samo urządzenie (np. punkt na jezdni
# i drugi punkt na słupie obok) albo za jedną instalację obejmującą oba kierunki.
DUPLICATE_RADIUS_M = 25.0
# Kierunki jazdy różniące się mniej niż tyle stopni traktujemy jako ten sam kierunek.
SAME_DIRECTION_DEG = 30.0
# Punkty „from” i „to/device” bliżej niż tyle metrów nie dają wiarygodnego kierunku.
MIN_DIRECTION_BASELINE_M = 5.0
MAXSPEED_RANGE = (10, 140)

CARDINALS = {
    name: index * 22.5
    for index, name in enumerate(
        ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]
    )
}


# --------------------------------------------------------------------------- geometria


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360.0


def angle_diff(a: float, b: float) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)


def circular_mean(angles: list[float]) -> float:
    x = sum(math.cos(math.radians(a)) for a in angles)
    y = sum(math.sin(math.radians(a)) for a in angles)
    return math.degrees(math.atan2(y, x)) % 360.0


# --------------------------------------------------------------------------- parsowanie tagów


def parse_maxspeed(value: str | None) -> int | None:
    """Zwraca ograniczenie w km/h albo None, gdy wartość nie jest jednoznaczną liczbą km/h."""
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d{1,3})\s*(km/h|kmh|kph)?\s*", value, flags=re.IGNORECASE)
    if not match:
        return None  # np. "signals", "50 mph", "50;70", "variable"
    speed = int(match.group(1))
    return speed if MAXSPEED_RANGE[0] <= speed <= MAXSPEED_RANGE[1] else None


def parse_directions(value: str | None) -> list[float] | None:
    """Kierunki, w które zwrócona jest kamera: stopnie lub strony świata, także lista „a;b”.

    Zwraca None, gdy wartości nie da się zamienić na kąty: „both” (oba kierunki, ale bez osi),
    „forward”/„backward” (względem linii drogi, której tu nie znamy) i inne.
    """
    if not value:
        return None
    bearings: list[float] = []
    for part in value.split(";"):
        text = part.strip().upper().rstrip("°")
        if text in CARDINALS:
            bearings.append(CARDINALS[text])
            continue
        try:
            number = float(text)
        except ValueError:
            return None
        if not -360.0 <= number <= 360.0:
            return None
        bearings.append(number % 360.0)
    return bearings or None


def enforcement_kinds(tags: dict[str, str]) -> set[str]:
    return {part.strip() for part in tags.get("enforcement", "").split(";") if part.strip()}


# --------------------------------------------------------------------------- modele


@dataclass
class Node:
    id: int
    lat: float
    lon: float
    tags: dict[str, str]
    timestamp: str


@dataclass
class Relation:
    id: int
    tags: dict[str, str]
    members: list[tuple[str, int, str]]  # (typ n/w/r, id, rola)
    timestamp: str


@dataclass
class Device:
    node_ids: list[int]
    lat: float
    lon: float
    travel_bearings: list[float] = field(default_factory=list)  # kierunki jazdy z relacji
    camera_bearings: list[float] = field(default_factory=list)  # tag direction=* punktu
    maxspeeds: list[tuple[int, str]] = field(default_factory=list)  # (km/h, źródło)
    relation_ids: list[int] = field(default_factory=list)
    updated_at: str = ""

    def resolved_direction(self) -> tuple[float | None, str]:
        """Zwraca (kierunek, rodzaj): travel = kierunek jazdy kontrolowanych pojazdów,
        axis = znana tylko oś drogi (oba zwroty możliwe), unknown = brak danych."""
        if self.travel_bearings:
            first = self.travel_bearings[0]
            same = [b for b in self.travel_bearings if angle_diff(b, first) <= SAME_DIRECTION_DEG]
            opposite = [b for b in self.travel_bearings if angle_diff(b, first) >= 180.0 - SAME_DIRECTION_DEG]
            if len(same) == len(self.travel_bearings):
                return circular_mean(same), "travel"
            if len(same) + len(opposite) == len(self.travel_bearings):
                # Kontrola w obu kierunkach tej samej drogi.
                return circular_mean(same + [(b + 180.0) % 360.0 for b in opposite]) % 180.0, "axis"
            return None, "unknown"  # kilka różnych kierunków, np. skrzyżowanie
        if self.camera_bearings:
            first = self.camera_bearings[0]
            folded = [b if angle_diff(b, first) <= 90.0 else (b + 180.0) % 360.0 for b in self.camera_bearings]
            if all(angle_diff(b, first) <= SAME_DIRECTION_DEG for b in folded):
                # Zwrot kamery nie mówi, czy fotografuje przód, czy tył pojazdu — zostaje oś.
                return circular_mean(folded) % 180.0, "axis"
        return None, "unknown"

    def resolved_maxspeed(self) -> tuple[int | None, str | None, bool]:
        """Zwraca (km/h, źródło, konflikt). Sprzeczne wartości = ograniczenie nieznane."""
        values = {speed for speed, _ in self.maxspeeds}
        if not values:
            return None, None, False
        if len(values) > 1:
            return None, None, True
        sources = sorted({source for _, source in self.maxspeeds})
        return values.pop(), "+".join(sources), False


# --------------------------------------------------------------------------- pobieranie


class DownloadError(Exception):
    """Błąd pobierania, po którym warto spróbować ponownie (sieć, przerwany transfer, zmiana pliku)."""


def download(url: str, target: Path, attempts: int = 3) -> None:
    """Pobiera ekstrakt i sprawdza go sumą MD5 publikowaną przez Geofabrik obok pliku (``.md5``).

    Przejściowe błędy sieci i niezgodna suma (np. plik podmieniony w trakcie pobierania)
    są ponawiane do ``attempts`` razy z rosnącą przerwą.
    """
    if not url.lower().startswith("https://"):
        sys.exit(f"Błąd: ekstrakt pobieramy wyłącznie przez HTTPS ({url}).")
    for attempt in range(1, attempts + 1):
        try:
            download_once(url, target)
            return
        except DownloadError as error:
            print(f"Próba {attempt}/{attempts} nieudana: {error}")
            print(connection_report(url))
            if attempt == attempts:
                sys.exit(f"Błąd: nie udało się pobrać ekstraktu: {error}")
            time.sleep(30 * attempt)


def connection_report(url: str) -> str:
    """Diagnostyka nieudanego połączenia: wynik połączenia z każdym adresem serwera osobno."""
    import socket
    from urllib.parse import urlsplit

    host = urlsplit(url).hostname or ""
    lines = [f"  Połączenia z {host}:443:"]
    try:
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as error:
        return f"  DNS {host}: {error}"
    for family, kind, proto, _, address in addresses:
        sock = socket.socket(family, kind, proto)
        sock.settimeout(10)
        try:
            sock.connect(address)
            lines.append(f"    {address[0]}: OK")
        except OSError as error:
            lines.append(f"    {address[0]}: {error}")
        finally:
            sock.close()
    return "\n".join(lines)


def download_once(url: str, target: Path) -> None:
    """Jedna próba. Plik powstaje najpierw jako tymczasowy w katalogu docelowym i dopiero po
    sprawdzeniu sumy jest przenoszony pod właściwą nazwę — przerwane pobieranie nie zostawia
    „gotowego” pliku."""
    target.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "radar-alert-data-builder/1.0"}
    try:
        request = urllib.request.Request(url + ".md5", headers=headers)
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as response:
            expected_md5 = response.read(1024).decode("ascii", "replace").split()[0].lower()
    except (OSError, IndexError) as error:
        raise DownloadError(f"suma kontrolna {url}.md5: {error}") from error
    if not re.fullmatch(r"[0-9a-f]{32}", expected_md5):
        raise DownloadError("plik .md5 ma nieoczekiwany format")

    print(f"Pobieranie {url}")
    request = urllib.request.Request(url, headers=headers)
    digest = hashlib.md5(usedforsecurity=False)
    descriptor, partial_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".part", dir=target.parent)
    partial = Path(partial_name)
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as response, os.fdopen(descriptor, "wb") as out:
            total = int(response.headers.get("Content-Length", 0))
            if total > MAX_EXTRACT_BYTES:
                sys.exit(f"Błąd: ekstrakt ma {total} B — więcej niż limit {MAX_EXTRACT_BYTES} B.")
            done = 0
            while chunk := response.read(4 * 1024 * 1024):
                out.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if done > MAX_EXTRACT_BYTES:
                    sys.exit("Błąd: pobierany plik przekroczył limit rozmiaru.")
                if total and sys.stdout.isatty():
                    print(f"\r  {done / 1e6:,.0f} / {total / 1e6:,.0f} MB", end="", flush=True)
        print(f"  pobrano {done / 1e6:,.0f} MB")
        if total and done != total:
            raise DownloadError(f"pobieranie przerwane ({done} z {total} B)")
        if digest.hexdigest() != expected_md5:
            raise DownloadError("suma MD5 pobranego pliku nie zgadza się z plikiem .md5 z Geofabrik")
        print(f"  suma MD5 zgodna: {expected_md5}")
        os.replace(partial, target)
    except OSError as error:
        raise DownloadError(str(error)) from error
    finally:
        partial.unlink(missing_ok=True)


def resolve_pbf(args: argparse.Namespace) -> tuple[Path, str]:
    if args.pbf:
        path = Path(args.pbf).expanduser()
        if not path.is_file():
            sys.exit(f"Nie ma pliku: {path}")
        return path, args.url or f"plik lokalny {path.name}"
    cache = Path(args.cache_dir).expanduser()
    existing = sorted(cache.glob("*.osm.pbf"), key=lambda p: p.stat().st_mtime) if cache.is_dir() else []
    if existing and not args.refresh:
        print(f"Używam pobranego ekstraktu: {existing[-1]} (świeży: --refresh)")
        return existing[-1], args.url or DEFAULT_URL
    url = args.url or DEFAULT_URL
    target = cache / Path(url).name
    download(url, target)
    return target, url


# --------------------------------------------------------------------------- odczyt OSM


def read_osm(
    pbf: Path,
) -> tuple[dict[int, Node], list[Relation], dict[int, Node], dict[int, osm_sections.OsmWay], str | None]:
    import osmium  # import tutaj, żeby --help działało bez zainstalowanej biblioteki

    header = osmium.io.Reader(str(pbf)).header()
    replication_timestamp = header.get("osmosis_replication_timestamp") or None

    cameras: dict[int, Node] = {}
    relations: list[Relation] = []
    print("Przebieg 1/3: punkty highway=speed_camera i relacje type=enforcement…")
    processor = osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.RELATION).with_filter(
        osmium.filter.TagFilter(("highway", "speed_camera"), ("type", "enforcement"))
    )
    for obj in processor:
        tags = {tag.k: tag.v for tag in obj.tags}
        timestamp = obj.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
        if obj.is_node():
            if tags.get("highway") == "speed_camera" and obj.location.valid():
                cameras[obj.id] = Node(obj.id, obj.location.lat, obj.location.lon, tags, timestamp)
        elif obj.is_relation() and tags.get("type") == "enforcement":
            members = [(member.type, member.ref, member.role) for member in obj.members]
            relations.append(Relation(obj.id, tags, members, timestamp))

    # Linie odcinkowych pomiarów prędkości (rola „section”).
    section_way_ids = {
        ref
        for relation in relations
        if "average_speed" in enforcement_kinds(relation.tags)
        for kind, ref, role in relation.members
        if kind == "w"
    }
    ways: dict[int, osm_sections.OsmWay] = {}
    if section_way_ids:
        print(f"Przebieg 2/3: {len(section_way_ids)} linii dróg odcinkowych pomiarów prędkości…")
        way_filter = osmium.filter.IdFilter(section_way_ids).enable_for(osmium.osm.WAY)
        for obj in osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(way_filter):
            ways[obj.id] = osmium_way(obj)

    wanted = {
        ref
        for relation in relations
        if enforcement_kinds(relation.tags) & {"maxspeed", "average_speed"}
        for kind, ref, role in relation.members
        if kind == "n"
    } | {ref for way in ways.values() for ref in way.nodes}
    wanted -= cameras.keys()

    members: dict[int, Node] = {}
    if wanted:
        print(f"Przebieg 3/3: współrzędne {len(wanted)} punktów należących do relacji i linii…")
        id_filter = osmium.filter.IdFilter(wanted).enable_for(osmium.osm.NODE)
        for obj in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(id_filter):
            if obj.location.valid():
                tags = {tag.k: tag.v for tag in obj.tags}
                members[obj.id] = Node(
                    obj.id, obj.location.lat, obj.location.lon, tags, obj.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")
                )
    return cameras, relations, members, ways, replication_timestamp


def osmium_way(obj) -> osm_sections.OsmWay:
    return osm_sections.OsmWay(obj.id, [node.ref for node in obj.nodes], {tag.k: tag.v for tag in obj.tags})


def read_country_boundary(pbf: Path, country_code: str) -> "Boundary":
    """Odczytuje granicę kraju z ekstraktu: relacja administracyjna z ISO3166-1 = kod kraju."""
    import osmium

    print(f"Granica kraju ({country_code}): relacja, linie, punkty…")
    way_ids: list[int] = []
    for obj in osmium.FileProcessor(str(pbf), osmium.osm.RELATION).with_filter(
        osmium.filter.TagFilter(("ISO3166-1", country_code))
    ):
        tags = {tag.k: tag.v for tag in obj.tags}
        if tags.get("boundary") == "administrative" and tags.get("admin_level") == "2":
            way_ids = [m.ref for m in obj.members if m.type == "w" and m.role in ("outer", "")]
            break
    if not way_ids:
        sys.exit(f"Błąd: w ekstrakcie nie ma relacji granicy kraju {country_code}.")

    ways: dict[int, list[int]] = {}
    way_filter = osmium.filter.IdFilter(way_ids).enable_for(osmium.osm.WAY)
    for obj in osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(way_filter):
        ways[obj.id] = [node.ref for node in obj.nodes]
    missing_ways = len(way_ids) - len(ways)

    node_ids = {ref for refs in ways.values() for ref in refs}
    coordinates: dict[int, tuple[float, float]] = {}
    node_filter = osmium.filter.IdFilter(node_ids).enable_for(osmium.osm.NODE)
    for obj in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(node_filter):
        if obj.location.valid():
            coordinates[obj.id] = (obj.location.lat, obj.location.lon)
    if missing_ways or len(coordinates) != len(node_ids):
        sys.exit("Błąd: granica kraju w ekstrakcie jest niekompletna — nie da się odfiltrować Polski.")

    # Składanie linii w zamknięte pierścienie (linie łączą się końcami, w dowolnym zwrocie).
    by_end: dict[int, list[int]] = defaultdict(list)
    for way_id, refs in ways.items():
        by_end[refs[0]].append(way_id)
        by_end[refs[-1]].append(way_id)
    unused = set(ways)
    rings: list[list[tuple[float, float]]] = []
    while unused:
        way_id = unused.pop()
        ring = list(ways[way_id])
        while ring[0] != ring[-1]:
            following = [w for w in by_end[ring[-1]] if w in unused]
            if not following:
                sys.exit("Błąd: granica kraju nie tworzy zamkniętego obrysu.")
            unused.remove(following[0])
            refs = ways[following[0]]
            ring.extend(refs[1:] if refs[0] == ring[-1] else reversed(refs[:-1]))
        rings.append([coordinates[ref] for ref in ring])
    return Boundary(rings)


class Boundary:
    """Obrys kraju z testem „punkt w wielokącie” (parzystość przecięć; wyspy liczą się same)."""

    BAND = 0.02  # stopnie szerokości; krawędzie są pogrupowane w pasy, żeby test był szybki

    def __init__(self, rings: list[list[tuple[float, float]]]):
        self.ring_count = len(rings)
        self.vertex_count = sum(len(ring) for ring in rings)
        self.bands: dict[int, list[tuple[float, float, float, float]]] = defaultdict(list)
        for ring in rings:
            for (lat1, lon1), (lat2, lon2) in zip(ring, ring[1:]):
                if lat1 == lat2:
                    continue
                low, high = sorted((lat1, lat2))
                for band in range(int(low / self.BAND), int(high / self.BAND) + 1):
                    self.bands[band].append((lat1, lon1, lat2, lon2))

    def contains(self, lat: float, lon: float) -> bool:
        inside = False
        for lat1, lon1, lat2, lon2 in self.bands.get(int(lat / self.BAND), ()):
            if (lat1 > lat) != (lat2 > lat):
                crossing = lon1 + (lat - lat1) * (lon2 - lon1) / (lat2 - lat1)
                if crossing > lon:
                    inside = not inside
        return inside


# --------------------------------------------------------------------------- budowa rekordów


def build_devices(
    cameras: dict[int, Node],
    relations: list[Relation],
    members: dict[int, Node],
    boundary: Boundary,
    stats: Counter,
) -> list[Device]:
    nodes = {**members, **cameras}
    devices: dict[int, Device] = {}

    def device_for(node_id: int) -> Device | None:
        node = nodes.get(node_id)
        if node is None:
            return None
        if node_id not in devices:
            devices[node_id] = Device([node_id], node.lat, node.lon, updated_at=node.timestamp)
        return devices[node_id]

    # Udział punktów w relacjach — do rozpoznania kamer odcinkowych i kamer na światłach.
    roles_by_node: dict[int, set[str]] = defaultdict(set)
    for relation in relations:
        kinds = enforcement_kinds(relation.tags)
        for kind, ref, role in relation.members:
            if kind == "n" and role == "device":
                roles_by_node[ref] |= kinds

    stats["osm_punkty_speed_camera"] = len(cameras)
    stats["osm_relacje_enforcement"] = len(relations)
    for relation in relations:
        for kind in enforcement_kinds(relation.tags) or {"(brak)"}:
            stats[f"osm_relacje_enforcement={kind}"] += 1

    # 1. Samodzielne punkty highway=speed_camera.
    for node in cameras.values():
        kinds = roles_by_node.get(node.id, set())
        if kinds and "maxspeed" not in kinds:
            if "average_speed" in kinds:
                stats["pominiete_kamery_pomiaru_odcinkowego"] += 1  # Etap 3
            else:
                stats["pominiete_inna_kontrola_niz_predkosc"] += 1  # np. światła, waga
            continue
        device = device_for(node.id)
        camera_bearings = parse_directions(node.tags.get("direction"))
        if camera_bearings is not None:
            device.camera_bearings.extend(camera_bearings)
        elif node.tags.get("direction"):
            stats["kierunek_punktu_nieczytelny"] += 1
        speed = parse_maxspeed(node.tags.get("maxspeed"))
        if speed is not None:
            device.maxspeeds.append((speed, "node"))
        elif node.tags.get("maxspeed"):
            stats["maxspeed_nieczytelny"] += 1

    # 2. Relacje enforcement=maxspeed: kierunek jazdy (from → to/device) i ograniczenie.
    for relation in relations:
        if "maxspeed" not in enforcement_kinds(relation.tags):
            continue
        by_role: dict[str, list[int]] = defaultdict(list)
        for kind, ref, role in relation.members:
            if kind == "n":
                by_role[role].append(ref)
            elif role == "device":
                stats["relacje_z_urzadzeniem_jako_linia"] += 1
        if not by_role["device"]:
            stats["relacje_bez_punktu_urzadzenia"] += 1
            continue
        speed = parse_maxspeed(relation.tags.get("maxspeed"))
        if speed is None and relation.tags.get("maxspeed"):
            stats["maxspeed_nieczytelny"] += 1
        for device_id in by_role["device"]:
            device = device_for(device_id)
            if device is None:
                stats["relacje_z_brakujacym_punktem"] += 1
                continue
            device.relation_ids.append(relation.id)
            device.updated_at = max(device.updated_at, relation.timestamp)
            if speed is not None:
                device.maxspeeds.append((speed, "relation"))
            # Kierunek: od punktu „from” do „to”, a gdy „to” nie ma — do samego urządzenia
            # (dokumentacja OSM: urządzenie na drodze pełni wtedy rolę „to”).
            targets = [nodes[ref] for ref in by_role["to"] if ref in nodes] or [nodes[device_id]]
            for from_id in by_role["from"]:
                origin = nodes.get(from_id)
                if origin is None:
                    continue
                for target in targets:
                    if haversine_m(origin.lat, origin.lon, target.lat, target.lon) >= MIN_DIRECTION_BASELINE_M:
                        device.travel_bearings.append(bearing_deg(origin.lat, origin.lon, target.lat, target.lon))
                    else:
                        stats["kierunek_relacji_zbyt_krotka_baza"] += 1

    # 3. Kontrola współrzędnych: poprawny zakres i położenie w granicach Polski.
    valid: list[Device] = []
    for device in devices.values():
        if not (-90.0 <= device.lat <= 90.0 and -180.0 <= device.lon <= 180.0):
            stats["odrzucone_bledne_wspolrzedne"] += 1
        elif not boundary.contains(device.lat, device.lon):
            stats["odrzucone_poza_granica_polski"] += 1
        else:
            valid.append(device)
    return valid


def build_sections(
    relations: list[Relation],
    ways: dict[int, osm_sections.OsmWay],
    nodes: dict[int, Node],
    boundary: Boundary,
    source_date: datetime,
    stats: Counter,
) -> list[osm_sections.Section]:
    """Odcinkowe pomiary prędkości: geometria i walidacja każdej relacji (szczegóły w osm_sections.py)."""
    coordinates = {node_id: (node.lat, node.lon) for node_id, node in nodes.items()}
    sections = []
    for relation in relations:
        if "average_speed" not in enforcement_kinds(relation.tags):
            continue
        stats["opp_relacje_w_osm"] += 1
        section = osm_sections.build_section(
            osm_sections.OsmRelation(relation.id, relation.tags, relation.members, relation.timestamp),
            ways, coordinates, boundary.contains, source_date.date(),
        )
        sections.append(section)
    osm_sections.pair_sections([s for s in sections if s.status != osm_sections.REJECTED])

    for section in sections:
        stats[f"opp_status_{section.status}"] += 1
        for reason in section.reasons:
            stats[f"opp_{section.status}_przyczyna_{reason}"] += 1
        if section.status == osm_sections.REJECTED:
            continue
        for note in section.notes:
            stats[f"opp_uwaga_{note}"] += 1
        if section.points:
            stats["opp_z_geometria"] += 1
        if section.status == osm_sections.VERIFIED:
            stats["opp_verified_z_ograniczeniem" if section.maxspeed_kmh else "opp_verified_bez_ograniczenia"] += 1
            stats["opp_verified_kierunek_potwierdzony" if section.direction_confirmed
                  else "opp_verified_kierunek_tylko_z_rol"] += 1
            if section.paired_with is not None:
                stats["opp_verified_w_parze_przeciwnych_kierunkow"] += 1
    return [section for section in sections if section.status != osm_sections.REJECTED]


def merge_duplicates(devices: list[Device], stats: Counter) -> list[Device]:
    """Łączy punkty leżące bliżej niż DUPLICATE_RADIUS_M w jedno urządzenie."""
    cell = 0.001  # ok. 110 m — wystarczy sprawdzić sąsiednie komórki
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for index, device in enumerate(devices):
        grid[(int(device.lat / cell), int(device.lon / cell))].append(index)

    parent = list(range(len(devices)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for index, device in enumerate(devices):
        cy, cx = int(device.lat / cell), int(device.lon / cell)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for other in grid.get((cy + dy, cx + dx), []):
                    if other > index:
                        candidate = devices[other]
                        if haversine_m(device.lat, device.lon, candidate.lat, candidate.lon) <= DUPLICATE_RADIUS_M:
                            parent[find(other)] = find(index)

    groups: dict[int, list[Device]] = defaultdict(list)
    for index, device in enumerate(devices):
        groups[find(index)].append(device)

    merged: list[Device] = []
    for group in groups.values():
        if len(group) == 1:
            merged.append(group[0])
            continue
        stats["polaczone_duplikaty"] += len(group) - 1
        combined = Device(
            node_ids=sorted({node_id for d in group for node_id in d.node_ids}),
            lat=sum(d.lat for d in group) / len(group),
            lon=sum(d.lon for d in group) / len(group),
            travel_bearings=[b for d in group for b in d.travel_bearings],
            camera_bearings=[b for d in group for b in d.camera_bearings],
            maxspeeds=[m for d in group for m in d.maxspeeds],
            relation_ids=sorted({r for d in group for r in d.relation_ids}),
            updated_at=max(d.updated_at for d in group),
        )
        merged.append(combined)
    return merged


# --------------------------------------------------------------------------- zapis SQLite

SCHEMA = """
PRAGMA user_version = {schema_version};

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

-- Urządzenia punktowe. W Etapie 2 wyłącznie type = 'speed_camera'.
CREATE TABLE device (
    id               TEXT PRIMARY KEY,   -- stabilny identyfikator, np. 'osm-node-123'
    type             TEXT NOT NULL,      -- 'speed_camera'
    lat              REAL NOT NULL,
    lon              REAL NOT NULL,
    direction_deg    REAL,               -- NULL, gdy nieznany
    direction_kind   TEXT NOT NULL,      -- 'travel' (kierunek jazdy) | 'axis' (oś, oba zwroty) | 'unknown'
    maxspeed_kmh     INTEGER,            -- NULL, gdy nieznane lub sprzeczne
    maxspeed_source  TEXT,               -- 'node', 'relation', 'node+relation'
    quality          TEXT NOT NULL,      -- 'complete' | 'partial' | 'minimal'
    source           TEXT NOT NULL,      -- 'osm'
    source_ref       TEXT NOT NULL,      -- obiekty źródłowe, np. 'node/123;relation/456'
    updated_at       TEXT NOT NULL       -- data ostatniej zmiany obiektu w źródle (UTC, ISO 8601)
) WITHOUT ROWID;

CREATE INDEX device_position ON device (lat, lon);

-- Odcinkowe pomiary prędkości (od wersji schematu 2). Kierunek pomiaru = kolejność punktów geometrii.
CREATE TABLE section (
    id                  TEXT PRIMARY KEY,   -- 'osm-relation-123'
    osm_relation_id     INTEGER NOT NULL,
    validation_status   TEXT NOT NULL,      -- 'verified' (aplikacja mierzy) | 'incomplete' (wymaga weryfikacji)
    validation_notes    TEXT NOT NULL,      -- przyczyny i uwagi, rozdzielone ';'
    ref                 TEXT,               -- numer urządzenia z relacji (tag ref)
    start_lat           REAL,               -- początek pomiaru (rola from); NULL, gdy nieznany
    start_lon           REAL,
    end_lat             REAL,               -- koniec pomiaru (rola to)
    end_lon             REAL,
    direction_confirmed INTEGER NOT NULL,   -- 1: kierunek potwierdzony linią jednokierunkową lub parą odcinków
    paired_section_id   TEXT,               -- odcinek w przeciwnym kierunku na tej samej drodze
    maxspeed_kmh        INTEGER,            -- wyłącznie z relacji; NULL, gdy brak
    length_m            REAL,               -- długość trasy wzdłuż drogi
    point_count         INTEGER NOT NULL,
    geometry            BLOB,               -- punkty trasy: int32 LE (szer. × 1e7, dł. × 1e7); NULL, gdy brak
    min_lat             REAL,
    min_lon             REAL,
    max_lat             REAL,
    max_lon             REAL,
    source              TEXT NOT NULL,
    source_ref          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
) WITHOUT ROWID;

CREATE INDEX section_lookup ON section (validation_status, min_lat, max_lat, min_lon, max_lon);
"""


def write_database(
    devices: list[Device], sections: list[osm_sections.Section], output: Path, meta: dict[str, str], stats: Counter
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(".sqlite.tmp")
    temporary.unlink(missing_ok=True)
    connection = sqlite3.connect(temporary)
    try:
        connection.executescript(SCHEMA.format(schema_version=SCHEMA_VERSION))
        rows = []
        for device in sorted(devices, key=lambda d: min(d.node_ids)):
            direction, kind = device.resolved_direction()
            maxspeed, maxspeed_source, conflict = device.resolved_maxspeed()
            if conflict:
                stats["maxspeed_sprzeczne_wartosci"] += 1
            known = (kind != "unknown") + (maxspeed is not None)
            quality = ("minimal", "partial", "complete")[known]
            stats[f"jakosc_{quality}"] += 1
            stats[f"kierunek_{kind}"] += 1
            stats["z_ograniczeniem" if maxspeed is not None else "bez_ograniczenia"] += 1
            refs = [f"node/{n}" for n in device.node_ids] + [f"relation/{r}" for r in device.relation_ids]
            rows.append(
                (
                    f"osm-node-{min(device.node_ids)}",
                    "speed_camera",
                    round(device.lat, 7),
                    round(device.lon, 7),
                    None if direction is None else round(direction, 1),
                    kind,
                    maxspeed,
                    maxspeed_source,
                    quality,
                    "osm",
                    ";".join(refs),
                    device.updated_at,
                )
            )
        connection.executemany("INSERT INTO device VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)

        section_rows = []
        for section in sorted(sections, key=lambda s: s.relation_id):
            points = section.points or []
            section_rows.append(
                (
                    section.id,
                    section.relation_id,
                    section.status,
                    ";".join(section.reasons + section.notes),
                    section.ref,
                    *((round(points[0][0], 7), round(points[0][1], 7)) if points else (None, None)),
                    *((round(points[-1][0], 7), round(points[-1][1], 7)) if points else (None, None)),
                    int(section.direction_confirmed),
                    f"osm-relation-{section.paired_with}" if section.paired_with else None,
                    section.maxspeed_kmh,
                    None if section.length_m is None else round(section.length_m, 1),
                    len(points),
                    osm_sections.encode_geometry(points) if points else None,
                    min(p[0] for p in points) if points else None,
                    min(p[1] for p in points) if points else None,
                    max(p[0] for p in points) if points else None,
                    max(p[1] for p in points) if points else None,
                    "osm",
                    section.source_ref,
                    section.updated_at,
                )
            )
        connection.executemany(f"INSERT INTO section VALUES ({','.join('?' * 22)})", section_rows)
        verified = sum(1 for s in sections if s.status == osm_sections.VERIFIED)
        meta = {
            **meta,
            "device_count": str(len(rows)),
            "section_count": str(verified),
            "section_incomplete_count": str(len(sections) - verified),
        }
        connection.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
        connection.commit()
        connection.execute("VACUUM")
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            sys.exit("Błąd: utworzona baza nie przeszła kontroli integralności.")
    finally:
        connection.close()
    os.replace(temporary, output)
    stats["zapisane_urzadzenia"] = len(rows)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- program


def main() -> None:
    parser = argparse.ArgumentParser(description="Buduje bazę fotoradarów Radar Alert z ekstraktu OSM.")
    parser.add_argument("--pbf", help="gotowy plik .osm.pbf (pomija pobieranie)")
    parser.add_argument("--url", help=f"adres ekstraktu (domyślnie {DEFAULT_URL}); z --pbf: adres, z którego pochodzi plik")
    parser.add_argument("--refresh", action="store_true", help="pobierz ekstrakt ponownie, nawet jeśli już jest")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE), help="gdzie trzymać pobrany ekstrakt")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="plik wynikowej bazy SQLite")
    parser.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR), help="katalog na raport i manifest")
    args = parser.parse_args()

    pbf, source_url = resolve_pbf(args)
    stats: Counter = Counter()
    cameras, relations, members, ways, replication_timestamp = read_osm(pbf)
    boundary = read_country_boundary(pbf, COUNTRY_CODE)
    devices = build_devices(cameras, relations, members, boundary, stats)
    devices = merge_duplicates(devices, stats)
    # Data danych źródłowych — do oceny start_date (urządzenie jeszcze nie działa).
    source_date = (
        datetime.strptime(replication_timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if replication_timestamp else datetime.now(timezone.utc)
    )
    sections = build_sections(relations, ways, {**members, **cameras}, boundary, source_date, stats)

    imported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "schema_version": str(SCHEMA_VERSION),
        "region": "PL",
        "source": "OpenStreetMap",
        "source_url": source_url,
        "source_file": pbf.name,
        "source_timestamp": replication_timestamp or "",
        "imported_at": imported_at,
        "license": "ODbL 1.0",
        "license_url": "https://www.openstreetmap.org/copyright",
        "attribution": "© autorzy OpenStreetMap",
    }
    output = Path(args.output).expanduser()
    write_database(devices, sections, output, meta, stats)

    report_dir = Path(args.report_dir).expanduser()
    report_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schemaVersion": SCHEMA_VERSION,
        "importedAt": imported_at,
        "sourceTimestamp": replication_timestamp,
        "deviceCount": stats["zapisane_urzadzenia"],
        "sectionCount": stats["opp_status_verified"],
        "sha256": sha256_of(output),
        "sizeBytes": output.stat().st_size,
        "fileName": output.name,
    }
    (report_dir / "radars.manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    report = {
        "meta": meta,
        "manifest": manifest,
        "stats": dict(sorted(stats.items())),
        "sections": [
            {
                "id": section.id,
                "ref": section.ref,
                "status": section.status,
                "reasons": section.reasons,
                "notes": section.notes,
                "length_m": None if section.length_m is None else round(section.length_m),
                "maxspeed_kmh": section.maxspeed_kmh,
                "direction_confirmed": section.direction_confirmed,
                "paired_with": section.paired_with,
            }
            for section in sorted(sections, key=lambda s: (s.status, s.relation_id))
        ],
    }
    (report_dir / "import_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    print()
    print(f"Źródło: {source_url}")
    print(f"Stan danych OSM: {replication_timestamp or 'nieznany'}; import: {imported_at}")
    print(f"Baza: {output} ({output.stat().st_size / 1024:.0f} kB)")
    print()
    print(f"  Zapisane urządzenia:            {stats['zapisane_urzadzenia']}")
    print(f"    kompletne (kierunek + limit): {stats['jakosc_complete']}")
    print(f"    niekompletne (jedno z dwóch): {stats['jakosc_partial']}")
    print(f"    minimalne (sama pozycja):     {stats['jakosc_minimal']}")
    print(f"  Kierunek: jazdy {stats['kierunek_travel']}, sama oś {stats['kierunek_axis']}, "
          f"nieznany {stats['kierunek_unknown']}")
    print(f"  Ograniczenie znane: {stats['z_ograniczeniem']}, nieznane: {stats['bez_ograniczenia']}")
    print(f"  Połączone duplikaty:            {stats['polaczone_duplikaty']}")
    print(f"  Odrzucone, poza granicą Polski: {stats['odrzucone_poza_granica_polski']}")
    print(f"  Odrzucone, błędne współrzędne:  {stats['odrzucone_bledne_wspolrzedne']}")
    print(f"  Pominięte kamery odcinkowe:     {stats['pominiete_kamery_pomiaru_odcinkowego']} (należą do OPP)")
    print(f"  Pominięte, inna kontrola:       {stats['pominiete_inna_kontrola_niz_predkosc']}")
    print()
    print("Odcinkowe pomiary prędkości (relacje OSM, nie liczba działających urządzeń):")
    print(f"  Relacje enforcement=average_speed:  {stats['opp_relacje_w_osm']}")
    print(f"    odrzucone (poza Polską itp.):     {stats['opp_status_rejected']}")
    print(f"    z wiarygodną geometrią:           {stats['opp_z_geometria']}")
    print(f"    obsługiwane przez aplikację:      {stats['opp_status_verified']}")
    print(f"      z ograniczeniem prędkości:      {stats['opp_verified_z_ograniczeniem']}")
    print(f"      kierunek potwierdzony:          {stats['opp_verified_kierunek_potwierdzony']}")
    print(f"      w parach (oba kierunki drogi):  {stats['opp_verified_w_parze_przeciwnych_kierunkow']}")
    print(f"    wymagają weryfikacji:             {stats['opp_status_incomplete']}")
    for key, value in sorted(stats.items()):
        if key.startswith(("opp_incomplete_przyczyna_", "opp_rejected_przyczyna_")):
            print(f"      {key.split('_przyczyna_')[1]}: {value}")
    print()
    print(f"Pełny raport: {report_dir / 'import_report.json'}")


if __name__ == "__main__":
    main()
