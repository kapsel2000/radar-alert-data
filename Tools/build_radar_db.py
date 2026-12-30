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
import json
import math
import os
import pickle
import re
import signal
import sqlite3
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import osm_download  # noqa: E402  (moduły obok skryptu)
import osm_sections  # noqa: E402

SCHEMA_VERSION = 2  # 1: fotoradary (Etap 2); 2: + odcinkowe pomiary prędkości (Etap 3)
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

# Ekstrakt Geofabrik obejmuje też pas przygraniczny sąsiednich krajów, dlatego każde urządzenie
# jest sprawdzane względem granicy kraju odczytanej z tego samego pliku (relacja ISO3166-1 = kod kraju
# z pipeline.json). Jedno uruchomienie buduje bazę jednego kraju; łączy je merge_regions.py.
# Dwa punkty bliżej niż tyle metrów uznajemy za to samo urządzenie (np. punkt na jezdni
# i drugi punkt na słupie obok) albo za jedną instalację obejmującą oba kierunki.
DUPLICATE_RADIUS_M = 25.0
# Kierunki jazdy różniące się mniej niż tyle stopni traktujemy jako ten sam kierunek.
SAME_DIRECTION_DEG = 30.0
# Punkty „from” i „to/device” bliżej niż tyle metrów nie dają wiarygodnego kierunku.
MIN_DIRECTION_BASELINE_M = 5.0
MAXSPEED_RANGE = (10, 140)

# Kamery na czerwone światło: wartości tagu enforcement w relacjach. W bazie mają własny typ urządzenia
# i nie wliczają się do device_count, więc starsze wersje aplikacji (czytają tylko 'speed_camera') ich nie widzą.
RED_LIGHT_KINDS = {"traffic_signals", "red_light", "red_light_camera"}
SPEED_CAMERA = "speed_camera"
RED_LIGHT_CAMERA = "red_light_camera"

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


def resolve_pbf(args: argparse.Namespace) -> tuple[Path, str, str]:
    """Zwraca (plik .osm.pbf, adres źródła, nazwa dostawcy). Pobieranie — moduł ``osm_download``
    (limity czasu, ponawianie, wznawianie, kontrola MD5), ten sam co w GitHub Actions."""
    if args.pbf:
        path = Path(args.pbf).expanduser()
        if not path.is_file():
            sys.exit(f"Nie ma pliku: {path}")
        return path, args.url or f"plik lokalny {path.name}", args.source_name or "plik lokalny"
    cache = Path(args.cache_dir).expanduser()
    if args.region:
        cache /= args.region  # ekstrakty różnych krajów nie mogą się pomylić
    existing = sorted(cache.glob("*.osm.pbf"), key=lambda p: p.stat().st_mtime) if cache.is_dir() else []
    if existing and not args.refresh:
        print(f"Używam pobranego ekstraktu: {existing[-1]} (świeży: --refresh)")
        return existing[-1], args.url or f"plik lokalny {existing[-1].name}", args.source_name or "plik lokalny"
    region, network, _ = osm_download.load_config(Path(args.config), args.region)
    if args.url:
        region.sources = [osm_download.Source("podany adres", args.url, ["{final_url}.md5", "{url}.md5"])]
    try:
        plan = osm_download.choose_source(region, network)
        plan.save(cache)
        path = osm_download.fetch(plan, cache, network, region.max_extract_bytes)
        osm_download.verify(plan, cache)
    except (osm_download.DownloadError, osm_download.FatalDownloadError) as error:
        sys.exit(f"Błąd pobierania: {error}")
    return path, plan.final_url, plan.source


# --------------------------------------------------------------------------- postęp i limit czasu


class ProcessingTimeout(Exception):
    """Przekroczony łączny limit czasu przetwarzania danych OSM."""


class ProcessingBudget:
    """Wspólny limit czasu wszystkich etapów przetwarzania. Chwila startu jest zapisana w katalogu
    roboczym, więc kolejne kroki workflow (fotoradary, OPP, SQLite) nie zaczynają liczenia od nowa."""

    def __init__(self, work_dir: Path, budget_s: float):
        self.budget_s = budget_s
        marker = work_dir / "processing.json"
        if marker.is_file():
            self.started = json.loads(marker.read_text())["started_at"]
        else:
            self.started = time.time()
            marker.write_text(json.dumps({"started_at": self.started, "budget_s": budget_s}) + "\n")

    def remaining(self) -> float:
        return self.budget_s - (time.time() - self.started)

    def arm(self) -> None:
        """Alarm przerywający przetwarzanie po wyczerpaniu limitu (tylko systemy z SIGALRM)."""
        left = self.remaining()
        if left <= 0:
            raise ProcessingTimeout(self.message())
        print(f"Limit przetwarzania: {osm_download.duration_text(self.budget_s)}, "
              f"pozostało {osm_download.duration_text(left)}", flush=True)
        if hasattr(signal, "setitimer"):
            def on_alarm(signum, frame):  # noqa: ARG001
                raise ProcessingTimeout(self.message())

            signal.signal(signal.SIGALRM, on_alarm)
            signal.setitimer(signal.ITIMER_REAL, left)

    def disarm(self) -> None:
        if hasattr(signal, "setitimer"):
            signal.setitimer(signal.ITIMER_REAL, 0)

    def message(self) -> str:
        return (f"przekroczono limit czasu przetwarzania danych OSM "
                f"({osm_download.duration_text(self.budget_s)}) — baza nie została wygenerowana")


class PassProgress:
    """Postęp przebiegu po pliku PBF co ``interval`` s: czas i liczba znalezionych obiektów.
    Biblioteka osmium filtruje obiekty w C++ i nie udostępnia liczby przejrzanych obiektów ani pozycji
    przetwarzania (czyta plik z wyprzedzeniem w osobnym wątku, więc pozycja w pliku nie oznacza postępu)."""

    interval = 15.0

    def __init__(self, label: str, pbf: Path, what: str):
        self.label = label
        self.what = what
        self.found = 0
        self._stop = threading.Event()

    def __enter__(self) -> "PassProgress":
        self.start = time.monotonic()
        print(f"  {self.label}…", flush=True)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._thread.join(timeout=1)
        print(f"  {self.label}: {self.found} {self.what}, "
              f"{osm_download.duration_text(time.monotonic() - self.start)}", flush=True)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            print(f"    … {osm_download.duration_text(time.monotonic() - self.start)}: "
                  f"dotąd {self.found} {self.what}", flush=True)


# --------------------------------------------------------------------------- odczyt OSM


def node_from(obj) -> Node:
    tags = {tag.k: tag.v for tag in obj.tags}
    return Node(obj.id, obj.location.lat, obj.location.lon, tags, obj.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ"))


def read_header_timestamp(pbf: Path) -> str | None:
    import osmium  # import tutaj, żeby --help działało bez zainstalowanej biblioteki

    return osmium.io.Reader(str(pbf), osmium.osm.NOTHING).header().get("osmosis_replication_timestamp") or None


def read_cameras_and_relations(pbf: Path) -> tuple[dict[int, Node], list[Relation]]:
    import osmium

    cameras: dict[int, Node] = {}
    relations: list[Relation] = []
    processor = osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.RELATION).with_filter(
        osmium.filter.TagFilter(("highway", "speed_camera"), ("type", "enforcement"))
    )
    with PassProgress("Przebieg: punkty highway=speed_camera i relacje type=enforcement", pbf,
                      "obiektów") as progress:
        for obj in processor:
            progress.found += 1
            tags = {tag.k: tag.v for tag in obj.tags}
            if obj.is_node():
                if tags.get("highway") == "speed_camera" and obj.location.valid():
                    cameras[obj.id] = node_from(obj)
            elif obj.is_relation() and tags.get("type") == "enforcement":
                members = [(member.type, member.ref, member.role) for member in obj.members]
                relations.append(Relation(obj.id, tags, members, obj.timestamp.strftime("%Y-%m-%dT%H:%M:%SZ")))
    return cameras, relations


def read_nodes(pbf: Path, wanted: set[int], label: str) -> dict[int, Node]:
    import osmium

    nodes: dict[int, Node] = {}
    if not wanted:
        return nodes
    id_filter = osmium.filter.IdFilter(wanted).enable_for(osmium.osm.NODE)
    with PassProgress(f"Przebieg: {label} ({len(wanted)})", pbf, "punktów") as progress:
        for obj in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(id_filter):
            if obj.location.valid():
                nodes[obj.id] = node_from(obj)
                progress.found += 1
    return nodes


def relation_node_ids(relations: list[Relation]) -> set[int]:
    """Punkty należące do relacji enforcement (urządzenie, początek, koniec)."""
    return {
        ref
        for relation in relations
        if enforcement_kinds(relation.tags) & ({"maxspeed", "average_speed"} | RED_LIGHT_KINDS)
        for kind, ref, role in relation.members
        if kind == "n"
    }


def read_section_ways(pbf: Path, relations: list[Relation]) -> dict[int, osm_sections.OsmWay]:
    import osmium

    way_ids = {
        ref
        for relation in relations
        if "average_speed" in enforcement_kinds(relation.tags)
        for kind, ref, role in relation.members
        if kind == "w"
    }
    ways: dict[int, osm_sections.OsmWay] = {}
    if not way_ids:
        return ways
    way_filter = osmium.filter.IdFilter(way_ids).enable_for(osmium.osm.WAY)
    with PassProgress(f"Przebieg: linie dróg odcinkowych pomiarów ({len(way_ids)})", pbf, "linii") as progress:
        for obj in osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(way_filter):
            ways[obj.id] = osmium_way(obj)
            progress.found += 1
    return ways


def osmium_way(obj) -> osm_sections.OsmWay:
    return osm_sections.OsmWay(obj.id, [node.ref for node in obj.nodes], {tag.k: tag.v for tag in obj.tags})


def read_country_boundary(pbf: Path, country_code: str, partial: bool = False) -> "Boundary":
    """Odczytuje granicę kraju z ekstraktu: relacja administracyjna z ISO3166-1 = kod kraju.

    ``partial``: część kraju leży poza ekstraktem (np. terytoria zamorskie). Pierścienie, których linii
    w ogóle nie ma, są pomijane, a krótkie przerwy domykane prostą (zob. ``assemble_rings``)."""
    import osmium

    way_ids: list[int] = []
    with PassProgress(f"Przebieg: relacja granicy kraju ({country_code})", pbf, "relacji") as progress:
        for obj in osmium.FileProcessor(str(pbf), osmium.osm.RELATION).with_filter(
            osmium.filter.TagFilter(("ISO3166-1", country_code))
        ):
            progress.found += 1
            tags = {tag.k: tag.v for tag in obj.tags}
            if tags.get("boundary") == "administrative" and tags.get("admin_level") == "2":
                way_ids = [m.ref for m in obj.members if m.type == "w" and m.role in ("outer", "inner", "")]
                break
    if not way_ids:
        sys.exit(f"Błąd: w ekstrakcie nie ma relacji granicy kraju {country_code}.")

    ways: dict[int, list[int]] = {}
    way_filter = osmium.filter.IdFilter(way_ids).enable_for(osmium.osm.WAY)
    with PassProgress(f"Przebieg: linie granicy kraju ({len(way_ids)})", pbf, "linii") as progress:
        for obj in osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(way_filter):
            ways[obj.id] = [node.ref for node in obj.nodes]
            progress.found += 1
    missing_ways = len(way_ids) - len(ways)

    node_ids = {ref for refs in ways.values() for ref in refs}
    coordinates: dict[int, tuple[float, float]] = {}
    node_filter = osmium.filter.IdFilter(node_ids).enable_for(osmium.osm.NODE)
    with PassProgress(f"Przebieg: punkty granicy kraju ({len(node_ids)})", pbf, "punktów") as progress:
        for obj in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(node_filter):
            if obj.location.valid():
                coordinates[obj.id] = (obj.location.lat, obj.location.lon)
                progress.found += 1
    if missing_ways:
        print(f"  linie granicy poza ekstraktem: {missing_ways} z {len(way_ids)}", flush=True)
    if not ways or (missing_ways and not partial) or len(coordinates) != len(node_ids):
        sys.exit("Błąd: granica kraju w ekstrakcie jest niekompletna — nie da się odfiltrować kraju.")

    return Boundary(assemble_rings(ways, coordinates, partial))


# Najdłuższa przerwa w granicy, którą wolno domknąć prostą (linie morskie ucięte na krawędzi ekstraktu).
MAX_BOUNDARY_GAP_M = 150_000.0


def assemble_rings(
    ways: dict[int, list[int]], coordinates: dict[int, tuple[float, float]], partial: bool = False
) -> list[list[tuple[float, float]]]:
    """Składa linie w zamknięte pierścienie (linie łączą się końcami, w dowolnym zwrocie).

    ``partial``: gdy brakuje linii, koniec łańcucha jest łączony prostą z najbliższym innym wolnym końcem."""
    by_end: dict[int, list[int]] = defaultdict(list)
    for way_id, refs in ways.items():
        by_end[refs[0]].append(way_id)
        by_end[refs[-1]].append(way_id)
    loose = {node for node, touching in by_end.items() if len(touching) % 2}
    unused = set(ways)
    rings: list[list[tuple[float, float]]] = []
    while unused:
        way_id = unused.pop()
        ring = list(ways[way_id])
        while ring[0] != ring[-1]:
            following = [w for w in by_end[ring[-1]] if w in unused]
            if following:
                unused.remove(following[0])
                refs = ways[following[0]]
                ring.extend(refs[1:] if refs[0] == ring[-1] else reversed(refs[:-1]))
                continue
            loose.discard(ring[-1])
            gaps = sorted((haversine_m(*coordinates[ring[-1]], *coordinates[node]), node) for node in loose)
            if not partial or not gaps or gaps[0][0] > MAX_BOUNDARY_GAP_M:
                sys.exit("Błąd: granica kraju nie tworzy zamkniętego obrysu.")
            print(f"  przerwa w granicy domknięta prostą: {gaps[0][0] / 1000:.1f} km", flush=True)
            loose.discard(gaps[0][1])
            ring.append(gaps[0][1])
        rings.append([coordinates[ref] for ref in ring])
    return rings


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


def relation_bearings(
    by_role: dict[str, list[int]], nodes: dict[int, Node], device_id: int, stats: Counter
) -> list[float]:
    """Kierunki jazdy z relacji: od punktu „from” do „to”, a gdy „to” nie ma — do samego urządzenia
    (dokumentacja OSM: urządzenie na drodze pełni wtedy rolę „to”)."""
    bearings = []
    targets = [nodes[ref] for ref in by_role["to"] if ref in nodes] or [nodes[device_id]]
    for origin in (nodes[ref] for ref in by_role["from"] if ref in nodes):
        for target in targets:
            if haversine_m(origin.lat, origin.lon, target.lat, target.lon) >= MIN_DIRECTION_BASELINE_M:
                bearings.append(bearing_deg(origin.lat, origin.lon, target.lat, target.lon))
            else:
                stats["kierunek_relacji_zbyt_krotka_baza"] += 1
    return bearings


def build_red_lights(
    relations: list[Relation], nodes: dict[int, Node], boundary: Boundary, stats: Counter
) -> list[Device]:
    """Kamery na czerwone światło z relacji enforcement. Duplikatów nie łączymy: na skrzyżowaniu każdy wjazd
    ma własny kierunek, a połączenie sąsiednich wjazdów by go zgubiło."""
    devices: dict[int, Device] = {}
    for relation in relations:
        if not enforcement_kinds(relation.tags) & RED_LIGHT_KINDS:
            continue
        by_role: dict[str, list[int]] = defaultdict(list)
        for kind, ref, role in relation.members:
            if kind == "n":
                by_role[role].append(ref)
        found = [ref for ref in by_role["device"] if ref in nodes]
        if not found:
            stats["swiatla_relacje_bez_punktu_urzadzenia"] += 1
        for device_id in found:
            node = nodes[device_id]
            device = devices.setdefault(
                device_id, Device([device_id], node.lat, node.lon, updated_at=node.timestamp))
            device.relation_ids.append(relation.id)
            device.updated_at = max(device.updated_at, relation.timestamp)
            device.travel_bearings.extend(relation_bearings(by_role, nodes, device_id, stats))
    inside = [device for device in devices.values() if boundary.contains(device.lat, device.lon)]
    stats["swiatla_odrzucone_poza_granica_kraju"] += len(devices) - len(inside)
    return inside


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
            device.travel_bearings.extend(relation_bearings(by_role, nodes, device_id, stats))

    # 3. Kontrola współrzędnych: poprawny zakres i położenie w granicach kraju.
    valid: list[Device] = []
    for device in devices.values():
        if not (-90.0 <= device.lat <= 90.0 and -180.0 <= device.lon <= 180.0):
            stats["odrzucone_bledne_wspolrzedne"] += 1
        elif not boundary.contains(device.lat, device.lon):
            stats["odrzucone_poza_granica_kraju"] += 1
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

-- Urządzenia punktowe: fotoradary i kamery na czerwone światło. device_count w meta liczy tylko fotoradary.
CREATE TABLE device (
    id               TEXT PRIMARY KEY,   -- stabilny identyfikator, np. 'osm-node-123'
    type             TEXT NOT NULL,      -- 'speed_camera' | 'red_light_camera'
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
    devices: list[Device], sections: list[osm_sections.Section], output: Path, meta: dict[str, str], stats: Counter,
    red_lights: list[Device] = (),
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
                    SPEED_CAMERA,
                    round(device.lat, 7),
                    round(device.lon, 7),
                    None if direction is None else round(direction, 1) % 360,  # 359,96° zaokrągla się do 360,0
                    kind,
                    maxspeed,
                    maxspeed_source,
                    quality,
                    "osm",
                    ";".join(refs),
                    device.updated_at,
                )
            )
        # Osobny przedrostek: to samo urządzenie może też być fotoradarem, a identyfikator jest kluczem tabeli.
        red_rows = []
        for device in sorted(red_lights, key=lambda d: min(d.node_ids)):
            direction, kind = device.resolved_direction()
            stats[f"swiatla_kierunek_{kind}"] += 1
            refs = [f"node/{n}" for n in device.node_ids] + [f"relation/{r}" for r in device.relation_ids]
            red_rows.append((
                f"osm-redlight-node-{min(device.node_ids)}", RED_LIGHT_CAMERA,
                round(device.lat, 7), round(device.lon, 7),
                None if direction is None else round(direction, 1) % 360, kind, None, None,
                "minimal" if kind == "unknown" else "partial", "osm", ";".join(refs), device.updated_at,
            ))
        connection.executemany("INSERT INTO device VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows + red_rows)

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
            "red_light_count": str(len(red_rows)),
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
    stats["zapisane_kamery_na_swiatlach"] = len(red_rows)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- program
#
# Import ma trzy etapy, które w GitHub Actions są osobnymi krokami (każdy widoczny w logu z czasem):
#   devices  — fotoradary: punkty i relacje enforcement, granica kraju, punkty relacji → devices.pkl
#   sections — odcinkowe pomiary prędkości: linie i ich punkty → sections.pkl
#   database — zapis SQLite, raport, podsumowanie
# Pliki pośrednie (pickle) powstają i są czytane w tym samym zadaniu, w prywatnym katalogu roboczym.
# Lokalnie (--stage all, domyślnie) etapy wykonują się po kolei w katalogu tymczasowym.

STAGE_TITLES = {"devices": "Import fotoradarów", "sections": "Import OPP", "database": "Generowanie SQLite"}


def save_stage(path: Path, data: dict) -> None:
    with open(path, "wb") as out:
        pickle.dump(data, out, protocol=pickle.HIGHEST_PROTOCOL)


def load_stage(path: Path, previous: str) -> dict:
    if not path.is_file():
        sys.exit(f"Błąd: brak {path.name} — najpierw uruchom etap „{previous}”.")
    with open(path, "rb") as source:
        return pickle.load(source)


def stage_devices(work: Path, region: osm_download.Region, pbf: Path, source_url: str, source_name: str) -> None:
    replication_timestamp = read_header_timestamp(pbf)
    print(f"Ekstrakt: {pbf.name} ({pbf.stat().st_size / 1e6:,.0f} MB), źródło: {source_name}, "
          f"stan danych OSM: {replication_timestamp or 'nieznany'}", flush=True)
    stats: Counter = Counter()
    cameras, relations = read_cameras_and_relations(pbf)
    print(f"Znalezione w OSM: {len(cameras)} punktów highway=speed_camera, {len(relations)} relacji enforcement",
          flush=True)
    country_code = region.country_code
    boundary = read_country_boundary(pbf, region.boundary_iso, region.partial_boundary)
    print(f"Granica kraju: {boundary.ring_count} obrysów, {boundary.vertex_count} wierzchołków", flush=True)
    members = read_nodes(pbf, relation_node_ids(relations) - cameras.keys(), "punkty należące do relacji")
    devices = build_devices(cameras, relations, members, boundary, stats)
    devices = merge_duplicates(devices, stats)
    red_lights = build_red_lights(relations, {**members, **cameras}, boundary, stats)
    print(f"Fotoradary po filtrach i połączeniu duplikatów: {len(devices)} "
          f"(odrzucone poza granicą {country_code}: {stats['odrzucone_poza_granica_kraju']})", flush=True)
    print(f"Kamery na czerwone światło: {len(red_lights)}", flush=True)
    save_stage(work / "devices.pkl", {
        "country_code": country_code, "pbf_name": pbf.name, "pbf_path": str(pbf), "source_url": source_url, "source_name": source_name,
        "replication_timestamp": replication_timestamp, "cameras": cameras, "relations": relations,
        "members": members, "boundary": boundary, "devices": devices, "red_lights": red_lights, "stats": stats,
    })


def stage_sections(work: Path) -> None:
    base = load_stage(work / "devices.pkl", "devices")
    pbf = Path(base["pbf_path"])
    stats: Counter = Counter()
    relations = base["relations"]
    average = [r for r in relations if "average_speed" in enforcement_kinds(r.tags)]
    print(f"Relacje odcinkowych pomiarów prędkości (enforcement=average_speed): {len(average)}", flush=True)
    ways = read_section_ways(pbf, relations)
    known = base["members"].keys() | base["cameras"].keys()
    way_nodes = read_nodes(pbf, {ref for way in ways.values() for ref in way.nodes} - known, "punkty linii odcinków")
    nodes = {**base["members"], **way_nodes, **base["cameras"]}
    timestamp = base["replication_timestamp"]
    # Data danych źródłowych — do oceny start_date (urządzenie jeszcze nie działa).
    source_date = (
        datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        if timestamp else datetime.now(timezone.utc)
    )
    sections = build_sections(relations, ways, nodes, base["boundary"], source_date, stats)
    print(f"OPP: {stats['opp_status_verified']} obsługiwanych, {stats['opp_status_incomplete']} do weryfikacji, "
          f"{stats['opp_status_rejected']} odrzuconych", flush=True)
    save_stage(work / "sections.pkl", {"sections": sections, "stats": stats})


def stage_database(args: argparse.Namespace, work: Path) -> None:
    base = load_stage(work / "devices.pkl", "devices")
    part = load_stage(work / "sections.pkl", "sections")
    stats: Counter = base["stats"] + part["stats"]
    devices, sections = base["devices"], part["sections"]
    replication_timestamp = base["replication_timestamp"]
    source_url = base["source_url"]

    imported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "schema_version": str(SCHEMA_VERSION),
        "region": base["country_code"],
        "source": "OpenStreetMap",
        "source_provider": base["source_name"],
        "source_url": source_url,
        "source_file": base["pbf_name"],
        "source_timestamp": replication_timestamp or "",
        "imported_at": imported_at,
        "license": "ODbL 1.0",
        "license_url": "https://www.openstreetmap.org/copyright",
        "attribution": "© autorzy OpenStreetMap",
    }
    output = Path(args.output).expanduser()
    write_database(devices, sections, output, meta, stats, base["red_lights"])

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
    print_summary(meta, output, stats, report_dir)


def print_summary(meta: dict[str, str], output: Path, stats: Counter, report_dir: Path) -> None:
    print()
    print(f"Źródło: {meta['source_provider']} — {meta['source_url']}")
    print(f"Stan danych OSM: {meta['source_timestamp'] or 'nieznany'}; import: {meta['imported_at']}")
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
    print(f"  Odrzucone, poza granicą kraju:  {stats['odrzucone_poza_granica_kraju']}")
    print(f"  Odrzucone, błędne współrzędne:  {stats['odrzucone_bledne_wspolrzedne']}")
    print(f"  Pominięte kamery odcinkowe:     {stats['pominiete_kamery_pomiaru_odcinkowego']} (należą do OPP)")
    print(f"  Pominięte, inna kontrola:       {stats['pominiete_inna_kontrola_niz_predkosc']}")
    print(f"  Kamery na czerwone światło:     {stats['zapisane_kamery_na_swiatlach']} (osobny typ)")
    print()
    print("Odcinkowe pomiary prędkości (relacje OSM, nie liczba działających urządzeń):")
    print(f"  Relacje enforcement=average_speed:  {stats['opp_relacje_w_osm']}")
    print(f"    odrzucone (poza krajem itp.):     {stats['opp_status_rejected']}")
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
    print(f"Pełny raport: {report_dir / 'import_report.json'}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Buduje bazę fotoradarów Radar Alert z ekstraktu OSM.")
    parser.add_argument("--pbf", help="gotowy plik .osm.pbf (pomija pobieranie)")
    parser.add_argument("--url", help="adres ekstraktu (domyślnie źródła z pipeline.json); z --pbf: adres, "
                                      "z którego pochodzi plik")
    parser.add_argument("--source-name", help="nazwa dostawcy ekstraktu (np. Geofabrik) — trafia do metadanych")
    parser.add_argument("--refresh", action="store_true", help="pobierz ekstrakt ponownie, nawet jeśli już jest")
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE), help="gdzie trzymać pobrany ekstrakt")
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT), help="plik wynikowej bazy SQLite")
    parser.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR), help="katalog na raport i manifest")
    parser.add_argument("--config", default=str(osm_download.DEFAULT_CONFIG), help="źródła i limity (pipeline.json)")
    parser.add_argument("--region", help="klucz regionu z pipeline.json (domyślnie pole „region”)")
    parser.add_argument("--stage", choices=["all", *STAGE_TITLES], default="all",
                        help="etap importu (w GitHub Actions każdy jest osobnym krokiem)")
    parser.add_argument("--work-dir", help="katalog na wyniki pośrednie etapów (wymagany dla --stage innego niż all)")
    args = parser.parse_args()

    region, _, processing = osm_download.load_config(Path(args.config), args.region)
    PassProgress.interval = float(processing.get("progress_interval_s", 15))
    budget_s = float(processing.get("budget_s", 1200))

    with tempfile.TemporaryDirectory(prefix="radar-import-") as temporary:
        if args.stage == "all":
            work = Path(temporary)
        elif args.work_dir:
            work = Path(args.work_dir)
            work.mkdir(parents=True, exist_ok=True)
        else:
            sys.exit("Błąd: --stage wymaga --work-dir.")
        # Pobieranie (jeśli potrzebne) ma własne limity i nie zużywa limitu przetwarzania.
        source = resolve_pbf(args) if args.stage in ("all", "devices") else None
        budget = ProcessingBudget(work, budget_s)
        stages = list(STAGE_TITLES) if args.stage == "all" else [args.stage]
        try:
            for stage in stages:
                with osm_download.Stage(STAGE_TITLES[stage]):
                    budget.arm()
                    try:
                        if stage == "devices":
                            stage_devices(work, region, *source)
                        elif stage == "sections":
                            stage_sections(work)
                        else:
                            stage_database(args, work)
                    finally:
                        budget.disarm()
        except ProcessingTimeout as error:
            osm_download.annotate_error(str(error))
            sys.exit(1)


if __name__ == "__main__":
    main()
