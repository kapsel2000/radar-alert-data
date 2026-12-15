"""Testy składania i walidacji odcinkowych pomiarów prędkości (dane syntetyczne).

    Tools/.venv/bin/python -m unittest discover -s Tools -p "test_*.py"
"""

import unittest
from datetime import date

import osm_sections as o

TODAY = date(2026, 11, 16)


def everywhere(lat, lon):
    return True


def grid(n, lat=52.0, lon=20.0, step_lon=0.003):
    """Punkty 1..n w linii na wschód, co ok. 205 m."""
    return {i: (lat, lon + (i - 1) * step_lon) for i in range(1, n + 1)}


def relation(members, **tags):
    base = {"type": "enforcement", "enforcement": "average_speed", "maxspeed": "90"}
    base.update(tags)
    return o.OsmRelation(1, base, members, "2026-11-01T00:00:00Z")


def section_members(way_ids, start=1, end=6):
    return [("n", start, "from"), ("n", end, "to"), ("n", start, "device"), ("n", end, "device")] + [
        ("w", w, "section") for w in way_ids
    ]


class AssemblyTests(unittest.TestCase):
    def setUp(self):
        self.coords = grid(6)

    def test_multi_fragment_route_is_joined_in_travel_order(self):
        # Fragmenty w przypadkowej kolejności i z różnym zwrotem punktów.
        ways = {
            10: o.OsmWay(10, [4, 5, 6], {"highway": "primary"}),
            11: o.OsmWay(11, [3, 2, 1], {"highway": "primary"}),
            12: o.OsmWay(12, [3, 4], {"highway": "primary"}),
        }
        result = o.build_section(relation(section_members([10, 11, 12])), ways, self.coords, everywhere, TODAY)
        self.assertEqual(result.status, o.VERIFIED, result.reasons)
        self.assertEqual(result.points, [self.coords[i] for i in range(1, 7)])
        self.assertAlmostEqual(result.length_m, o.path_length(result.points))
        self.assertEqual(result.maxspeed_kmh, 90)

    def test_route_follows_road_not_straight_line(self):
        coords = {1: (52.0, 20.0), 2: (52.005, 20.0), 3: (52.005, 20.01), 4: (52.0, 20.01)}
        ways = {10: o.OsmWay(10, [1, 2, 3, 4], {"highway": "primary"})}
        rel = relation([("n", 1, "from"), ("n", 4, "to"), ("w", 10, "section")])
        result = o.build_section(rel, ways, coords, everywhere, TODAY)
        self.assertEqual(result.status, o.VERIFIED, result.reasons)
        self.assertEqual(len(result.points), 4)
        straight = o.haversine_m(*coords[1], *coords[4])
        self.assertGreater(result.length_m, 2.5 * straight)

    def test_oneway_confirms_direction(self):
        ways = {10: o.OsmWay(10, [1, 2, 3, 4, 5, 6], {"highway": "motorway"})}  # motorway = jednokierunkowa
        result = o.build_section(relation(section_members([10])), ways, self.coords, everywhere, TODAY)
        self.assertEqual(result.status, o.VERIFIED)
        self.assertTrue(result.direction_confirmed)

    def test_two_way_road_direction_comes_only_from_roles(self):
        ways = {10: o.OsmWay(10, [1, 2, 3, 4, 5, 6], {"highway": "primary"})}
        result = o.build_section(relation(section_members([10])), ways, self.coords, everywhere, TODAY)
        self.assertEqual(result.status, o.VERIFIED)
        self.assertFalse(result.direction_confirmed)

    def test_direction_against_oneway_is_not_guessed(self):
        ways = {10: o.OsmWay(10, [1, 2, 3, 4, 5, 6], {"highway": "primary", "oneway": "yes"})}
        rel = relation(section_members([10], start=6, end=1))
        result = o.build_section(rel, ways, self.coords, everywhere, TODAY)
        self.assertEqual(result.status, o.INCOMPLETE)
        self.assertIn("kierunek_from_to_sprzeczny_z_oneway", result.reasons)

    def test_carriageway_choice_respects_oneway(self):
        # Dwie jezdnie: 1→6 górą (zgodnie z ruchem) i 6→1 dołem; pomiar 1→6 musi iść górą.
        coords = dict(self.coords)
        coords.update({i + 10: (51.9997, lon) for i, (_, lon) in self.coords.items()})
        ways = {
            10: o.OsmWay(10, [1, 2, 3, 4, 5, 6], {"highway": "motorway"}),
            11: o.OsmWay(11, [16, 15, 14, 13, 12, 11], {"highway": "motorway"}),
            12: o.OsmWay(12, [1, 11], {"highway": "motorway_link", "oneway": "no"}),
        }
        result = o.build_section(relation(section_members([10, 11, 12])), ways, coords, everywhere, TODAY)
        self.assertEqual(result.status, o.VERIFIED)
        self.assertTrue(all(lat == 52.0 for lat, _ in result.points))
        self.assertIn("czesc_linii_section_poza_trasa", result.notes)


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.coords = grid(6)
        self.ways = {10: o.OsmWay(10, [1, 2, 3, 4, 5, 6], {"highway": "primary"})}

    def build(self, rel, coords=None, in_country=everywhere):
        return o.build_section(rel, self.ways, coords or self.coords, in_country, TODAY)

    def test_missing_roles_make_record_incomplete(self):
        result = self.build(relation([("n", 1, "from"), ("w", 10, "section")]))
        self.assertEqual(result.status, o.INCOMPLETE)
        self.assertIn("brak_punktu_to", result.reasons)
        self.assertIsNone(result.points)

        result = self.build(relation([("n", 1, "from"), ("n", 6, "to")]))
        self.assertIn("brak_linii_section", result.reasons)

    def test_endpoint_off_the_road_is_not_snapped(self):
        coords = dict(self.coords)
        coords[99] = (52.0002, 20.0)  # ok. 20 m obok drogi
        result = self.build(relation(section_members([10], start=99)), coords)
        self.assertEqual(result.status, o.INCOMPLETE)
        self.assertIn("punkt_from_poza_linia_odcinka", result.reasons)

    def test_disconnected_route(self):
        self.ways = {
            10: o.OsmWay(10, [1, 2, 3], {"highway": "primary"}),
            11: o.OsmWay(11, [4, 5, 6], {"highway": "primary"}),
        }
        result = self.build(relation(section_members([10, 11])))
        self.assertIn("trasa_nieciagla", result.reasons)

    def test_length_tag_mismatch(self):
        result = self.build(relation(section_members([10]), length="3000"))
        self.assertIn("dlugosc_niezgodna_z_tagiem_length", result.reasons)
        ok = self.build(relation(section_members([10]), length=str(round(o.path_length(list(self.coords.values()))))))
        self.assertEqual(ok.status, o.VERIFIED)

    def test_unrealistic_length(self):
        coords = dict(self.coords)
        coords[2] = (52.0, 20.001)  # ok. 70 m od początku
        result = self.build(relation(section_members([10], end=2)), coords)
        self.assertIn("dlugosc_nierealna", result.reasons)

    def test_speed_limit_only_from_relation(self):
        self.ways[10].tags["maxspeed"] = "70"  # ograniczenie na drodze nie jest przenoszone na pomiar
        result = self.build(relation(section_members([10]), maxspeed=""))
        self.assertEqual(result.status, o.VERIFIED)
        self.assertIsNone(result.maxspeed_kmh)
        self.assertIn("brak_ograniczenia", result.notes)
        self.assertIsNone(self.build(relation(section_members([10]), maxspeed="50 mph")).maxspeed_kmh)

    def test_future_start_date_and_disused_device(self):
        self.assertIn("start_date_w_przyszlosci",
                      self.build(relation(section_members([10]), start_date="2027-01-01")).reasons)
        self.assertEqual(self.build(relation(section_members([10]), start_date="29.06.2026")).status, o.VERIFIED)
        members = section_members([10]) + [("n", 3, "disused")]
        self.assertIn("urzadzenie_oznaczone_jako_nieczynne", self.build(relation(members)).reasons)

    def test_outside_country_is_rejected(self):
        result = self.build(relation(section_members([10])), in_country=lambda lat, lon: False)
        self.assertEqual(result.status, o.REJECTED)
        self.assertIn("poza_polska", result.reasons)


class PairingAndEncodingTests(unittest.TestCase):
    def test_opposite_sections_are_paired(self):
        coords = grid(6)
        coords.update({i + 10: (51.9997, lon) for i, (_, lon) in grid(6).items()})
        ways = {
            10: o.OsmWay(10, [1, 2, 3, 4, 5, 6], {"highway": "primary"}),
            11: o.OsmWay(11, [16, 15, 14, 13, 12, 11], {"highway": "primary"}),
        }
        east = o.build_section(relation(section_members([10])), ways, coords, everywhere, TODAY)
        west_rel = relation(section_members([11], start=16, end=11))
        west_rel.id = 2
        west = o.build_section(west_rel, ways, coords, everywhere, TODAY)
        o.pair_sections([east, west])
        self.assertEqual((east.paired_with, west.paired_with), (2, 1))
        self.assertTrue(east.direction_confirmed and west.direction_confirmed)

    def test_geometry_round_trip(self):
        points = [(52.1234567, 20.7654321), (54.0, 14.5), (49.0000001, 24.0)]
        self.assertEqual(len(o.encode_geometry(points)), 8 * len(points))
        decoded = o.decode_geometry(o.encode_geometry(points))
        for (a, b), (c, d) in zip(points, decoded):
            self.assertAlmostEqual(a, c, places=7)
            self.assertAlmostEqual(b, d, places=7)

    def test_parsers(self):
        self.assertEqual(o.parse_length_m("8.5 km"), 8500)
        self.assertEqual(o.parse_length_m("2100"), 2100)
        self.assertIsNone(o.parse_length_m("długi"))
        self.assertEqual(o.parse_start_date("2026-05-04 15:00"), date(2026, 5, 4))
        self.assertEqual(o.parse_start_date("24.06.2026"), date(2026, 6, 24))
        self.assertEqual(o.oneway_direction({"highway": "motorway"}), 1)
        self.assertEqual(o.oneway_direction({"highway": "primary", "oneway": "-1"}), -1)
        self.assertIsNone(o.oneway_direction({"highway": "primary", "oneway": "reversible"}))


if __name__ == "__main__":
    unittest.main()
