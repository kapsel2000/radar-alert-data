"""Odcinkowe pomiary prędkości (OPP) z relacji OpenStreetMap: składanie geometrii i walidacja.

Moduł nie zależy od biblioteki osmium — dostaje gotowe relacje, linie i punkty, dzięki czemu
da się go sprawdzić testami (`Tools/test_osm_sections.py`) bez ekstraktu OSM.

Zasada nadrzędna: niczego nie zgadujemy. Odcinek jest „zweryfikowany” (aplikacja mierzy na nim
średnią prędkość) tylko wtedy, gdy początek, koniec, przebieg drogi i kierunek wynikają wprost
z danych. Każdy inny przypadek dostaje status „niekompletny” z listą przyczyn.

Tagowanie wg wiki OSM (Relation:enforcement, sprawdzone 18.11.2026):
type=enforcement + enforcement=average_speed; role: from (początek pomiaru), to (koniec),
device (kamery), section (linie, na których liczona jest średnia).
"""

from __future__ import annotations

import heapq
import math
import re
import struct
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

VERIFIED = "verified"
INCOMPLETE = "incomplete"
REJECTED = "rejected"

MIN_LENGTH_M = 200.0
MAX_LENGTH_M = 60_000.0
# Dopuszczalna różnica między długością trasy a tagiem `length` relacji.
LENGTH_TAG_TOLERANCE_M = 100.0
LENGTH_TAG_TOLERANCE_RATIO = 0.05
# Odcinki w przeciwnych kierunkach: końce bliżej niż tyle metrów.
PAIR_RADIUS_M = 150.0
MAXSPEED_RANGE = (10, 140)

ONEWAY_FORWARD = {"yes", "1", "true"}
ONEWAY_BACKWARD = {"-1", "reverse"}
ONEWAY_NONE = {"no", "0", "false"}
# Drogi, które w OSM są jednokierunkowe bez tagu oneway.
IMPLIED_ONEWAY_HIGHWAY = {"motorway"}
ROAD_HIGHWAYS = {
    "motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link",
    "secondary", "secondary_link", "tertiary", "tertiary_link", "unclassified", "residential",
    "living_street", "service", "road",
}


@dataclass
class OsmRelation:
    id: int
    tags: dict[str, str]
    members: list[tuple[str, int, str]]  # (typ n/w/r, id, rola)
    timestamp: str


@dataclass
class OsmWay:
    id: int
    nodes: list[int]
    tags: dict[str, str]


@dataclass
class Section:
    relation_id: int
    status: str
    reasons: list[str] = field(default_factory=list)  # dlaczego nie „verified”
    notes: list[str] = field(default_factory=list)  # uwagi, które nie blokują pomiaru
    ref: str | None = None
    points: list[tuple[float, float]] | None = None  # od początku do końca pomiaru
    length_m: float | None = None
    maxspeed_kmh: int | None = None
    direction_confirmed: bool = False
    paired_with: int | None = None
    updated_at: str = ""
    source_ref: str = ""

    @property
    def id(self) -> str:
        return f"osm-relation-{self.relation_id}"


# --------------------------------------------------------------------------- pomocnicze


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


def parse_maxspeed(value: str | None) -> int | None:
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d{1,3})\s*(km/h|kmh|kph)?\s*", value, flags=re.IGNORECASE)
    if not match:
        return None
    speed = int(match.group(1))
    return speed if MAXSPEED_RANGE[0] <= speed <= MAXSPEED_RANGE[1] else None


def parse_length_m(value: str | None) -> float | None:
    """Tag `length`: metry (domyślnie) albo „x km”."""
    if not value:
        return None
    match = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*(m|km)?\s*", value, flags=re.IGNORECASE)
    if not match:
        return None
    number = float(match.group(1).replace(",", "."))
    return number * 1000 if (match.group(2) or "").lower() == "km" else number


def parse_start_date(value: str | None) -> date | None:
    """`start_date` w formatach spotykanych w danych: RRRR-MM-DD[ …] i DD.MM.RRRR."""
    if not value:
        return None
    if match := re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", value):
        year, month, day = (int(part) for part in match.groups())
    elif match := re.match(r"\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", value):
        day, month, year = (int(part) for part in match.groups())
    else:
        return None
    try:
        return date(year, month, day)
    except ValueError:
        return None


def oneway_direction(tags: dict[str, str]) -> int | None:
    """+1 = tylko zgodnie z kolejnością punktów, -1 = tylko przeciwnie, 0 = oba, None = nieznane."""
    value = tags.get("oneway")
    if value in ONEWAY_FORWARD:
        return 1
    if value in ONEWAY_BACKWARD:
        return -1
    if value in ONEWAY_NONE:
        return 0
    if value is None:
        if tags.get("highway") in IMPLIED_ONEWAY_HIGHWAY or tags.get("junction") in ("roundabout", "circular"):
            return 1
        return 0
    return None  # np. „reversible”, „alternating” — kierunek zmienny


def encode_geometry(points: list[tuple[float, float]]) -> bytes:
    """Pary liczb całkowitych (szerokość × 10⁷, długość × 10⁷), little-endian, 8 bajtów na punkt."""
    return b"".join(struct.pack("<ii", round(lat * 1e7), round(lon * 1e7)) for lat, lon in points)


def decode_geometry(blob: bytes) -> list[tuple[float, float]]:
    return [(lat / 1e7, lon / 1e7) for lat, lon in struct.iter_unpack("<ii", blob)]


# --------------------------------------------------------------------------- składanie trasy


def shortest_directed_path(
    ways: list[OsmWay], coordinates: dict[int, tuple[float, float]], start: int, end: int, respect_oneway: bool
) -> list[int] | None:
    """Najkrótsza trasa po liniach odcinka, z zachowaniem kierunków ruchu (gdy respect_oneway)."""
    graph: dict[int, list[tuple[int, float]]] = {}
    for way in ways:
        direction = oneway_direction(way.tags) if respect_oneway else 0
        if direction is None:
            continue  # kierunek zmienny — linia nie potwierdza żadnego przejazdu
        for a, b in zip(way.nodes, way.nodes[1:]):
            if a == b:
                continue
            length = haversine_m(*coordinates[a], *coordinates[b])
            if direction >= 0:
                graph.setdefault(a, []).append((b, length))
            if direction <= 0:
                graph.setdefault(b, []).append((a, length))

    distances = {start: 0.0}
    previous: dict[int, int] = {}
    queue = [(0.0, start)]
    while queue:
        distance, node = heapq.heappop(queue)
        if node == end:
            path = [end]
            while path[-1] != start:
                path.append(previous[path[-1]])
            return path[::-1]
        if distance > distances[node]:
            continue
        for neighbour, length in graph.get(node, ()):
            candidate = distance + length
            if candidate < distances.get(neighbour, math.inf):
                distances[neighbour] = candidate
                previous[neighbour] = node
                heapq.heappush(queue, (candidate, neighbour))
    return None


def path_length(points: list[tuple[float, float]]) -> float:
    return sum(haversine_m(*a, *b) for a, b in zip(points, points[1:]))


# --------------------------------------------------------------------------- walidacja relacji


def build_section(
    relation: OsmRelation,
    ways: dict[int, OsmWay],
    coordinates: dict[int, tuple[float, float]],
    in_country: Callable[[float, float], bool],
    today: date,
) -> Section:
    roles: dict[tuple[str, str], list[int]] = {}
    for kind, ref, role in relation.members:
        roles.setdefault((kind, role), []).append(ref)

    section = Section(
        relation_id=relation.id,
        status=INCOMPLETE,
        ref=relation.tags.get("ref"),
        updated_at=relation.timestamp,
        source_ref=f"relation/{relation.id}",
    )
    reasons, notes = section.reasons, section.notes

    from_nodes = roles.get(("n", "from"), [])
    to_nodes = roles.get(("n", "to"), [])
    section_way_ids = roles.get(("w", "section"), [])

    # Położenie: relacja musi dotyczyć importowanego kraju (ekstrakt obejmuje też pas przygraniczny sąsiadów).
    anchor = [ref for ref in from_nodes + to_nodes + roles.get(("n", "device"), []) if ref in coordinates]
    if not anchor and section_way_ids:
        anchor = [ways[w].nodes[0] for w in section_way_ids if w in ways and ways[w].nodes[0] in coordinates]
    if not anchor:
        section.status = REJECTED
        reasons.append("brak_wspolrzednych")
        return section
    if not all(in_country(*coordinates[ref]) for ref in anchor):
        section.status = REJECTED
        reasons.append("poza_krajem")
        return section

    # Ograniczenie wyłącznie z relacji — nigdy z linii drogi ani sąsiednich obiektów.
    section.maxspeed_kmh = parse_maxspeed(relation.tags.get("maxspeed"))
    if section.maxspeed_kmh is None:
        notes.append("ograniczenie_nieczytelne" if relation.tags.get("maxspeed") else "brak_ograniczenia")

    if ("n", "disused") in roles or any(key.startswith("disused") for key in relation.tags):
        reasons.append("urzadzenie_oznaczone_jako_nieczynne")
    started = parse_start_date(relation.tags.get("start_date"))
    if started and started > today:
        reasons.append("start_date_w_przyszlosci")
    if not roles.get(("n", "device")):
        notes.append("brak_kamer_w_relacji")

    if len(from_nodes) != 1:
        reasons.append("brak_punktu_from" if not from_nodes else "wiele_punktow_from")
    if len(to_nodes) != 1:
        reasons.append("brak_punktu_to" if not to_nodes else "wiele_punktow_to")
    if not section_way_ids:
        reasons.append("brak_linii_section")
    missing_ways = [w for w in section_way_ids if w not in ways]
    if missing_ways:
        reasons.append("brak_linii_w_danych")
    if ("n", "section") in roles or any(kind == "w" and role not in ("section",) for kind, _, role in relation.members):
        notes.append("nietypowe_role_czlonkow")
    if reasons:
        return section

    section_ways = [ways[w] for w in section_way_ids]
    if any(ref not in coordinates for way in section_ways for ref in way.nodes):
        reasons.append("brak_wspolrzednych_linii")
        return section
    if any(way.tags.get("highway") not in ROAD_HIGHWAYS for way in section_ways):
        reasons.append("linia_nie_jest_droga")
        return section

    start, end = from_nodes[0], to_nodes[0]
    way_nodes = {ref for way in section_ways for ref in way.nodes}
    if start not in way_nodes:
        reasons.append("punkt_from_poza_linia_odcinka")
    if end not in way_nodes:
        reasons.append("punkt_to_poza_linia_odcinka")
    if reasons:
        return section

    path = shortest_directed_path(section_ways, coordinates, start, end, respect_oneway=True)
    if path is None:
        if shortest_directed_path(section_ways, coordinates, start, end, respect_oneway=False):
            reasons.append("kierunek_from_to_sprzeczny_z_oneway")
        else:
            reasons.append("trasa_nieciagla")
        return section

    points = [coordinates[ref] for ref in path]
    points = [p for i, p in enumerate(points) if i == 0 or p != points[i - 1]]
    length = path_length(points)
    section.points = points
    section.length_m = length

    if not MIN_LENGTH_M <= length <= MAX_LENGTH_M:
        reasons.append("dlugosc_nierealna")
    tagged_length = parse_length_m(relation.tags.get("length"))
    if tagged_length is not None:
        tolerance = max(LENGTH_TAG_TOLERANCE_M, LENGTH_TAG_TOLERANCE_RATIO * tagged_length)
        if abs(length - tagged_length) > tolerance:
            reasons.append("dlugosc_niezgodna_z_tagiem_length")
    else:
        notes.append("brak_tagu_length")

    # Kierunek: kolejność from → to. Potwierdzony, gdy trasa biegnie przez linię jednokierunkową
    # zgodnie z jej kierunkiem (wtedy przejazd w drugą stronę jest niemożliwy).
    # Trasa respektuje kierunki ruchu, więc samo przejście przez linię jednokierunkową oznacza,
    # że w przeciwną stronę przejechać się tędy nie da.
    path_edges = set(zip(path, path[1:]))
    section.direction_confirmed = any(
        oneway_direction(way.tags) in (1, -1)
        and any((a, b) in path_edges or (b, a) in path_edges for a, b in zip(way.nodes, way.nodes[1:]))
        for way in section_ways
    )

    used = sum(
        haversine_m(*coordinates[a], *coordinates[b])
        for way in section_ways
        for a, b in zip(way.nodes, way.nodes[1:])
        if (a, b) in path_edges or (b, a) in path_edges
    )
    total = sum(haversine_m(*coordinates[a], *coordinates[b]) for way in section_ways for a, b in zip(way.nodes, way.nodes[1:]))
    if total > 0 and used / total < 0.6:
        notes.append("czesc_linii_section_poza_trasa")

    if not reasons:
        section.status = VERIFIED
    return section


def pair_sections(sections: list[Section]) -> None:
    """Oznacza pary odcinków w przeciwnych kierunkach (dwukierunkowy pomiar na jednej drodze)."""
    candidates = [s for s in sections if s.points]
    for a in candidates:
        for b in candidates:
            if a is b or a.paired_with is not None or b.paired_with is not None:
                continue
            if (
                haversine_m(*a.points[0], *b.points[-1]) <= PAIR_RADIUS_M
                and haversine_m(*a.points[-1], *b.points[0]) <= PAIR_RADIUS_M
            ):
                a.paired_with, b.paired_with = b.relation_id, a.relation_id
    for section in candidates:
        if section.paired_with is not None:
            # Dwie relacje o przeciwnych kierunkach na tej samej drodze potwierdzają kierunek każdej z nich.
            section.direction_confirmed = True
