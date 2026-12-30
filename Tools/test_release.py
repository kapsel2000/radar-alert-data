"""Testy kontroli jakości, porównania wydań, manifestu i podpisu (dane syntetyczne).

    python -m unittest discover -s Tools -p "test_*.py"
"""

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import build_radar_db
import merge_regions
import osm_sections
import region_artifacts
import release as r

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "signing"
# Klucz WYŁĄCZNIE do testów: jego ziarno jest publiczne, aplikacja nigdy mu nie ufa.
TEST_SEED = hashlib.sha256(b"radar-alert TEST signing key - public, never trusted by the app").digest()
REPOSITORY_QUALITY = json.loads((Path(__file__).resolve().parent.parent / "quality.json").read_text())


def quality_for(*countries, min_devices=1, min_sections=0, **overrides) -> dict:
    """Progi z repozytorium, z niskimi minimami dla małych baz testowych."""
    regions = {c: {**REPOSITORY_QUALITY["regions"][c], "min_devices": min_devices, "min_sections": min_sections}
               for c in countries}
    return {**REPOSITORY_QUALITY, "min_records_for_percent": 0, "regions": regions, **overrides}


QUALITY = quality_for("PL")


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def make_db(path: Path, devices=None, sections=None, *, imported_at=None, source_timestamp=None, meta_overrides=None,
            schema=2) -> Path:
    """Baza w formacie skryptu importu (ten sam SCHEMA), z kontrolowaną zawartością."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    imported_at = imported_at or iso(now)
    source_timestamp = source_timestamp or iso(now - timedelta(days=1))
    if devices is None:
        devices = [device(i) for i in range(1, 11)]
    if sections is None:
        sections = [section(1)]
    connection = sqlite3.connect(path)
    connection.executescript(build_radar_db.SCHEMA.format(schema_version=schema))
    connection.executemany("INSERT INTO device VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", devices)
    connection.executemany(f"INSERT INTO section VALUES ({','.join('?' * 22)})", sections)
    meta = {
        "imported_at": imported_at, "source_timestamp": source_timestamp, "source": "OpenStreetMap",
        "attribution": "© autorzy OpenStreetMap", "license": "ODbL 1.0",
        "device_count": str(sum(1 for d in devices if d[1] == "speed_camera")),
        "section_count": str(sum(1 for s in sections if s[2] == "verified")),
        "section_incomplete_count": "0",
    }
    meta.update(meta_overrides or {})
    connection.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
    connection.commit()
    connection.close()
    return path


def device(i, lat=52.0, lon=20.0, maxspeed=50, kind="travel", direction=90.0, updated="2026-11-01T00:00:00Z"):
    return (f"osm-node-{i}", "speed_camera", lat + i * 0.01, lon, direction, kind, maxspeed, "node",
            "complete", "osm", f"node/{i}", updated)


def section(i, points=None, length=None, status="verified"):
    points = points or [(52.0, 20.0 + i * 0.1), (52.0, 20.03 + i * 0.1)]
    length = osm_sections.path_length(points) if length is None else length
    return (f"osm-relation-{i}", i, status, "", None, points[0][0], points[0][1], points[-1][0], points[-1][1], 1,
            None, 90, round(length, 1), len(points), osm_sections.encode_geometry(points),
            min(p[0] for p in points), min(p[1] for p in points), max(p[0] for p in points), max(p[1] for p in points),
            "osm", f"relation/{i}", "2026-11-01T00:00:00Z")


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.dir)


class ContentChecks(TempDirTestCase):
    def test_valid_database_passes(self):
        db = r.read_database(make_db(self.dir / "a.sqlite"))
        self.assertEqual(r.check_content(db, QUALITY), [])
        self.assertEqual(r.counts(db), (10, 1))

    def test_empty_or_corrupted_file_is_rejected(self):
        empty = self.dir / "empty.sqlite"
        empty.write_bytes(b"")
        with self.assertRaises(r.QualityError):
            r.read_database(empty)  # pusty plik to pusta baza bez tabel
        broken = self.dir / "broken.sqlite"
        broken.write_bytes(b"to nie jest baza SQLite" * 100)
        with self.assertRaises(r.QualityError):
            r.read_database(broken)
        with self.assertRaises(r.QualityError):
            r.read_database(self.dir / "nie-ma.sqlite")

    def test_wrong_schema_is_rejected(self):
        with self.assertRaises(r.QualityError):
            r.read_database(make_db(self.dir / "s.sqlite", schema=3))

    def test_bad_coordinates_are_rejected(self):
        db = r.read_database(make_db(self.dir / "c.sqlite", devices=[device(1), device(2, lat=10.0)]))
        errors = r.check_content(db, QUALITY)
        self.assertTrue(any("współrzędne" in e for e in errors), errors)

    def test_broken_section_geometry_is_rejected(self):
        bad = list(section(1))
        bad[14] = b"\x00" * 12  # 1,5 punktu
        db = r.read_database(make_db(self.dir / "g.sqlite", sections=[tuple(bad)]))
        self.assertTrue(any("geometria" in e for e in r.check_content(db, QUALITY)))
        wrong_length = section(2, length=5000)
        db = r.read_database(make_db(self.dir / "l.sqlite", sections=[wrong_length]))
        self.assertTrue(any("długość" in e for e in r.check_content(db, QUALITY)))

    def test_meta_counts_must_match_records(self):
        db = r.read_database(make_db(self.dir / "m.sqlite", meta_overrides={"device_count": "11"}))
        self.assertTrue(any("device_count" in e for e in r.check_content(db, QUALITY)))

    def test_incomplete_sections_are_not_validated_as_used(self):
        incomplete = list(section(3, status="incomplete"))
        incomplete[14] = None
        incomplete[13] = 0
        db = r.read_database(make_db(self.dir / "i.sqlite", sections=[section(1), tuple(incomplete)]))
        self.assertEqual(r.check_content(db, QUALITY), [])
        self.assertEqual(r.counts(db), (10, 1))


class ReleaseComparison(TempDirTestCase):
    def quality(self, **overrides):
        return quality_for("PL", **overrides)

    def test_suspicious_drop_blocks_release_unless_accepted(self):
        now = datetime.now(timezone.utc)
        previous = r.read_database(make_db(self.dir / "p.sqlite", imported_at=iso(now - timedelta(days=7)),
                                           source_timestamp=iso(now - timedelta(days=8))))
        current = r.read_database(make_db(self.dir / "c.sqlite", devices=[device(i) for i in range(1, 8)]))
        errors = r.check_against_previous(current, previous, self.quality(), allow_drop=False)
        self.assertTrue(any("spadek liczby fotoradarów" in e for e in errors), errors)
        self.assertEqual(r.check_against_previous(current, previous, self.quality(), allow_drop=True), [])

    def test_small_drop_is_allowed_because_counts_need_not_grow(self):
        now = datetime.now(timezone.utc)
        devices = [device(i) for i in range(1, 21)]
        previous = r.read_database(make_db(self.dir / "p.sqlite", devices=devices,
                                           imported_at=iso(now - timedelta(days=7)),
                                           source_timestamp=iso(now - timedelta(days=8))))
        current = r.read_database(make_db(self.dir / "c.sqlite", devices=devices[:19]))  # −5%
        self.assertEqual(r.check_against_previous(current, previous, self.quality(), allow_drop=False), [])

    def test_suspicious_growth_and_minimums(self):
        now = datetime.now(timezone.utc)
        previous = r.read_database(make_db(self.dir / "p.sqlite", devices=[device(i) for i in range(1, 5)],
                                           imported_at=iso(now - timedelta(days=7)),
                                           source_timestamp=iso(now - timedelta(days=8))))
        current = r.read_database(make_db(self.dir / "c.sqlite"))
        errors = r.check_against_previous(current, previous, self.quality(), allow_drop=False)
        self.assertTrue(any("wzrost" in e for e in errors), errors)
        errors = r.check_against_previous(current, None, self.quality(min_devices=450), allow_drop=False)
        self.assertTrue(any("za mało fotoradarów" in e for e in errors), errors)

    def test_stale_or_older_osm_data_is_rejected(self):
        now = datetime.now(timezone.utc)
        stale = r.read_database(make_db(self.dir / "s.sqlite", source_timestamp=iso(now - timedelta(days=30))))
        self.assertTrue(any("dane OSM mają" in e for e in r.check_against_previous(stale, None, self.quality(max_region_age_days=10), False)))
        previous = r.read_database(make_db(self.dir / "p.sqlite", imported_at=iso(now - timedelta(hours=1)),
                                           source_timestamp=iso(now - timedelta(days=1))))
        older = r.read_database(make_db(self.dir / "o.sqlite", source_timestamp=iso(now - timedelta(days=2))))
        self.assertTrue(any("starsze niż w ostatnim" in e
                            for e in r.check_against_previous(older, previous, self.quality(), False)))

    def test_normalized_digest_ignores_metadata_and_edit_dates(self):
        a = r.read_database(make_db(self.dir / "a.sqlite", imported_at="2026-12-01T10:00:00Z"))
        b = r.read_database(make_db(self.dir / "b.sqlite", imported_at="2026-12-08T10:00:00Z",
                                    devices=[device(i, updated="2026-12-05T00:00:00Z") for i in range(1, 11)]))
        self.assertNotEqual(r.sha256_file(self.dir / "a.sqlite"), r.sha256_file(self.dir / "b.sqlite"))
        self.assertEqual(r.content_digest(a), r.content_digest(b))
        changed = r.read_database(make_db(self.dir / "c.sqlite",
                                          devices=[device(i, maxspeed=70 if i == 3 else 50) for i in range(1, 11)]))
        self.assertNotEqual(r.content_digest(a), r.content_digest(changed))
        self.assertEqual(r.diff(a, changed)["devices"], {"added": 0, "removed": 0, "changed": 1})

    def test_data_version_format(self):
        self.assertEqual(r.data_version("2026-12-15T18:30:05Z"), 20261215183005)


def red_light(i, **values):
    row = device(i, maxspeed=None, **values)
    return (f"osm-redlight-node-{i}", "red_light_camera", *row[2:])


class RegionTests(TempDirTestCase):
    """Połączona baza kilku krajów i progi pilnowane osobno dla każdego z nich."""

    def region_db(self, name, country, devices, sections=(), days=1):
        now = datetime.now(timezone.utc)
        return make_db(self.dir / f"{name}.sqlite", devices=devices, sections=list(sections),
                       imported_at=iso(now - timedelta(days=days - 1)), source_timestamp=iso(now - timedelta(days=days)),
                       meta_overrides={"region": country, "source_provider": "Geofabrik", "source_file": f"{name}.pbf",
                                       "source_url": f"https://download.geofabrik.de/{name}.osm.pbf"})

    def merged(self, name, polish, german, days=1):
        pl = self.region_db(f"{name}-pl", "PL", [device(i) for i in range(1, polish + 1)], [section(1)], days)
        de = self.region_db(f"{name}-de", "DE", [device(1000 + i, lat=42.0, lon=9.0) for i in range(1, german + 1)],
                            days=days + 1)
        output = self.dir / f"{name}.sqlite"
        merge_regions.merge([("PL", pl), ("DE", de)], output,
                            iso(datetime.now(timezone.utc) - timedelta(days=days - 1)))
        return r.read_database(output)

    def test_merged_database_passes_checks_and_keeps_counts(self):
        db = self.merged("m", 10, 30)
        quality = quality_for("PL", "DE")
        self.assertEqual(r.check_content(db, quality), [])
        self.assertEqual(r.check_against_previous(db, None, quality, False), [])
        self.assertEqual(r.counts(db), (40, 1))
        self.assertEqual(r.region_counts(db), {"PL": (10, 1), "DE": (30, 0)})
        self.assertEqual(db["meta"]["region"], "PL,DE")
        oldest = min(v["source_timestamp"] for v in json.loads(db["meta"]["region_counts"]).values())
        self.assertEqual(db["meta"]["source_timestamp"], oldest)

    SUPPLEMENTS = {"match_radius_m": 250, "devices": [
        {"id": "own-a", "region": "PL", "lat": 52.5, "lon": 20.0, "direction_deg": 90.0, "direction_kind": "travel",
         "maxspeed_kmh": None, "source": "https://example.com", "added": "2026-12-30"}]}

    def supplemented(self, *near):
        """Baza Polski z podanymi fotoradarami OSM: (przesunięcie na północ w stopniach, rodzaj, kierunek)."""
        rows = [device(1)] + [device(0, lat=52.5 + north, kind=kind, direction=direction)
                              for north, kind, direction in near]
        path = self.region_db("pl", "PL", rows)
        merge_regions.merge([("PL", path)], self.dir / "out.sqlite", supplements=self.SUPPLEMENTS)
        path.unlink()
        db = r.read_database(self.dir / "out.sqlite")
        self.assertEqual(r.check_content(db, quality_for("PL")), [])
        self.assertEqual(r.check_against_previous(db, None, quality_for("PL"), False), [])
        return "own-a" in {row["id"] for row in db["devices"]}

    def test_supplement_stays_until_same_camera_is_in_osm(self):
        self.assertTrue(self.supplemented())
        self.assertFalse(self.supplemented((0.001, "travel", 100.0)), "ten sam fotoradar ok. 110 m dalej")
        self.assertFalse(self.supplemented((0.001, "axis", 280.0)), "zgodna oś drogi")
        self.assertFalse(self.supplemented((0.001, "unknown", None)))
        self.assertTrue(self.supplemented((0.001, "travel", 270.0)), "przeciwny kierunek to inny fotoradar")
        self.assertTrue(self.supplemented((0.001, "axis", 0.0)), "droga poprzeczna")
        self.assertTrue(self.supplemented((0.005, "travel", 90.0)), "ok. 560 m dalej")

    def test_repository_supplements_are_valid(self):
        data = json.loads((Path(r.__file__).resolve().parent.parent / "supplements.json").read_text())
        ids = [item["id"] for item in data["devices"]]
        self.assertEqual(len(ids), len(set(ids)))
        for item in data["devices"]:
            self.assertTrue(item["id"].startswith("own-") and item["source"].startswith("https://"))
            self.assertIn(item["region"], REPOSITORY_QUALITY["regions"])
            self.assertEqual(item["direction_kind"] == "unknown", item["direction_deg"] is None)
            self.assertEqual(len(merge_regions.supplement_rows(data, item["region"], [])),
                             sum(other["region"] == item["region"] for other in data["devices"]))

    def test_red_lights_are_separate_from_speed_cameras(self):
        cameras = [device(i) for i in range(1, 11)]
        lights = [red_light(i) for i in range(1, 41)]
        merged = {}
        for name, rows, days in (("old", cameras, 15), ("first", cameras + lights, 8), ("lost", cameras + lights[:10], 1)):
            merge_regions.merge([("PL", self.region_db(f"{name}-pl", "PL", rows, days=days))], self.dir / f"{name}.sqlite",
                                iso(datetime.now(timezone.utc) - timedelta(days=days)))
            merged[name] = r.read_database(self.dir / f"{name}.sqlite")
        quality = quality_for("PL")
        first = merged["first"]
        self.assertEqual(r.check_content(first, quality), [])
        self.assertEqual((r.counts(first), r.region_red_lights(first)), ((10, 0), {"PL": 40}))
        self.assertEqual(r.check_against_previous(first, merged["old"], quality, False), [], "pierwsze dodanie")
        self.assertNotEqual(r.content_digest(first), r.content_digest(merged["old"]))
        changes = r.diff(merged["old"], first)
        self.assertEqual((changes["devices"]["added"], changes["redLights"]["added"]), (0, 40))
        errors = r.check_against_previous(merged["lost"], first, quality, False)
        self.assertTrue(any("spadek liczby kamer na czerwone światło (PL)" in e for e in errors), errors)

    def test_adding_country_to_polish_release_is_not_suspicious_growth(self):
        now = datetime.now(timezone.utc)
        previous = r.read_database(make_db(self.dir / "old.sqlite", imported_at=iso(now - timedelta(days=7)),
                                           source_timestamp=iso(now - timedelta(days=8))))
        self.assertEqual(r.check_against_previous(self.merged("m", 10, 500), previous, quality_for("PL", "DE"), False), [])

    def test_loss_in_small_country_is_not_hidden_by_large_one(self):
        previous = self.merged("p", 20, 500, days=7)
        current = self.merged("c", 10, 500)
        errors = r.check_against_previous(current, previous, quality_for("PL", "DE"), False)
        self.assertTrue(any("spadek liczby fotoradarów (PL)" in e for e in errors), errors)

    def test_missing_country_blocks_release(self):
        previous = self.merged("p", 10, 30, days=7)
        only_poland = r.read_database(make_db(self.dir / "pl.sqlite"))
        errors = r.check_against_previous(only_poland, previous, quality_for("PL", "DE"), True)
        self.assertTrue(any("DE: kraj z ostatniego wydania zniknął" in e for e in errors), errors)
        with self.assertRaises(SystemExit):
            merge_regions.merge([("DE", self.dir / "nie-ma.sqlite")], self.dir / "x.sqlite")

    def test_wrong_country_is_rejected_and_duplicate_object_is_kept_once(self):
        pl = self.region_db("pl", "PL", [device(1)])
        same = self.region_db("de", "DE", [device(1)])
        with self.assertRaises(SystemExit):
            merge_regions.merge([("DE", pl)], self.dir / "x.sqlite")
        # Ten sam obiekt w dwóch krajach (bazy z różnych dni): zostaje jeden, a liczby się zgadzają.
        merge_regions.merge([("PL", pl), ("DE", same)], self.dir / "x.sqlite")
        db = r.read_database(self.dir / "x.sqlite")
        self.assertEqual((r.counts(db), r.region_counts(db)), ((1, 0), {"PL": (1, 0), "DE": (0, 0)}))

    def test_countries_from_different_days_have_their_own_age_limit(self):
        quality = quality_for("PL", "DE", max_region_age_days=45.5)
        self.assertEqual(r.check_against_previous(self.merged("a", 10, 30, days=20), None, quality, False), [])
        errors = r.check_against_previous(self.merged("b", 10, 30, days=45), None, quality, False)
        self.assertTrue(any(e.startswith("DE: dane OSM mają") for e in errors), errors)
        self.assertFalse(any(e.startswith("PL: dane OSM mają") for e in errors), errors)

    def test_region_gate_keeps_previous_database_after_bad_import(self):
        quality = self.dir / "q.json"
        quality.write_text(json.dumps(quality_for("PL", "DE")))
        old = self.region_db("old", "PL", [device(i) for i in range(1, 41)], days=7)
        good = self.region_db("good", "PL", [device(i) for i in range(1, 40)])
        bad = self.region_db("bad", "PL", [device(i) for i in range(1, 21)])
        abroad = self.region_db("abroad", "DE", [device(1, lat=40.0, lon=9.0)])
        def gate(db, *extra):
            return r.main(["validate-region", "--db", str(db), "--quality", str(quality), "--previous", str(old), *extra])
        self.assertEqual(gate(good), 0)
        self.assertEqual(gate(bad), 1)
        self.assertEqual(gate(bad, "--allow-drop"), 0)
        self.assertEqual(gate(abroad), 1)

    def test_repository_configuration_is_consistent(self):
        raw = json.loads(merge_regions.osm_download.DEFAULT_CONFIG.read_text())
        codes = {raw["regions"][key]["country_code"] for key in raw["publish"]}
        self.assertEqual(codes, REPOSITORY_QUALITY["regions"].keys())


class RegionPlanTests(unittest.TestCase):
    CONFIG = {"publish": ["a", "b", "c"], "regions": {"a": {"weekday": 1}, "b": {"weekday": 2}, "c": {"weekday": 3}}}
    TUESDAY = datetime(2026, 12, 22, 5, tzinfo=timezone.utc)

    def test_day_plan_includes_missing_and_overdue_countries(self):
        fresh = {"a": "2026-12-21T05:00:00Z", "b": "2026-12-15T05:00:00Z", "c": "2026-12-16T05:00:00Z"}
        plan = region_artifacts.plan
        self.assertEqual(plan(self.CONFIG, "", fresh, self.TUESDAY), ["b"])
        self.assertEqual(plan(self.CONFIG, "", {**fresh, "a": None, "c": "2026-12-15T23:00:00Z"}, self.TUESDAY),
                         ["a", "b", "c"])
        self.assertEqual(plan(self.CONFIG, "wszystkie", fresh, self.TUESDAY), ["a", "b", "c"])
        self.assertEqual(plan(self.CONFIG, "c, a", fresh, self.TUESDAY), ["c", "a"])
        with self.assertRaises(SystemExit):
            plan(self.CONFIG, "x", fresh, self.TUESDAY)

    def test_failed_country_returns_next_day_even_when_its_data_is_recent(self):
        # Kraj „b” (wtorek) był importowany ręcznie w niedzielę, a we wtorek się nie udał.
        created = {"a": "2026-12-21T05:00:00Z", "b": "2026-12-20T20:00:00Z", "c": "2026-12-16T05:00:00Z"}
        config = {**self.CONFIG, "publish": ["a", "b"]}
        thursday = datetime(2026, 12, 24, 5, tzinfo=timezone.utc)
        self.assertEqual(region_artifacts.plan(config, "", created, thursday), ["b"])
        created["b"] = "2026-12-24T05:30:00Z"
        self.assertEqual(region_artifacts.plan(config, "", created, datetime(2026, 12, 25, 5, tzinfo=timezone.utc)), [])

    def test_only_countries_without_database_from_this_run_are_retried(self):
        artifacts = [{"name": "region-a", "expired": False}, {"name": "region-b", "expired": True},
                     {"name": "candidate", "expired": False}]
        self.assertEqual(region_artifacts.remaining(["a", "b", "c"], artifacts), ["b", "c"])
        self.assertEqual(region_artifacts.remaining(["a"], artifacts), [])

    def test_alert_only_after_repeated_failures(self):
        created = {"a": "2026-12-14T05:00:00Z", "b": "2026-12-09T05:00:00Z"}
        self.assertEqual(region_artifacts.overdue(created, self.TUESDAY), ["b"])

    def test_artifacts_from_forks_and_other_branches_are_ignored(self):
        def artifact(number, branch, day, head=1, expired=False):
            return {"id": number, "expired": expired, "created_at": f"2026-12-{day:02}T00:00:00Z",
                    "workflow_run": {"head_branch": branch, "repository_id": 1, "head_repository_id": head}}
        artifacts = [artifact(1, "main", 10), artifact(2, "main", 12), artifact(3, "main", 20, head=9),
                     artifact(4, "main", 21, expired=True), artifact(5, "ue", 11)]
        self.assertEqual(region_artifacts.pick(artifacts, "main")["id"], 2)
        self.assertEqual(region_artifacts.pick(artifacts, "ue")["id"], 5)
        self.assertEqual(region_artifacts.pick(artifacts, "inna")["id"], 2)
        self.assertIsNone(region_artifacts.pick(artifacts[2:4], "main"))


class SigningAndRelease(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.private = base64.b64encode(TEST_SEED).decode()
        key = r.load_private_key(self.private)
        self.public = r.public_bytes(key)
        self.keys_dir = self.dir / "keys"
        self.keys_dir.mkdir()
        (self.keys_dir / f"{r.key_id_for(self.public)}.pub").write_text(base64.b64encode(self.public).decode())

    def publish(self, release_dir: Path) -> dict:
        """Ta sama ścieżka co w workflow: validate → manifest → sign."""
        release_dir.mkdir()
        db = make_db(release_dir / "radars.sqlite")
        summary = self.dir / "summary.json"
        quality = self.dir / "quality.json"
        quality.write_text(json.dumps(QUALITY))
        self.assertEqual(r.main(["validate", "--db", str(db), "--quality", str(quality), "--summary", str(summary)]), 0)
        public_file = next(self.keys_dir.glob("*.pub"))
        self.assertEqual(r.main(["manifest", "--db", str(db), "--summary", str(summary), "--public-key",
                                 str(public_file), "--out", str(release_dir / "manifest.json")]), 0)
        with mock.patch.dict(os.environ, {r.KEY_ENV: self.private}):
            self.assertEqual(r.main(["sign", "--manifest", str(release_dir / "manifest.json"),
                                     "--out", str(release_dir / "manifest.sig")]), 0)
        return json.loads((release_dir / "manifest.json").read_text())

    def test_full_release_verifies(self):
        release_dir = self.dir / "release"
        manifest = self.publish(release_dir)
        for key in ("formatVersion", "dataVersion", "schemaVersion", "minAppVersion", "osmDataTimestamp",
                    "generatedAt", "deviceCount", "sectionCount", "sizeBytes", "sha256", "keyId"):
            self.assertIn(key, manifest)
        self.assertEqual(r.main(["verify", "--dir", str(release_dir), "--keys", str(self.keys_dir)]), 0)

    def test_tampered_manifest_database_or_key_is_rejected(self):
        release_dir = self.dir / "release"
        self.publish(release_dir)
        manifest_path = release_dir / "manifest.json"
        original = manifest_path.read_bytes()

        manifest_path.write_bytes(original.replace(b'"deviceCount": 10', b'"deviceCount": 11'))
        self.assertEqual(r.main(["verify", "--dir", str(release_dir), "--keys", str(self.keys_dir)]), 1)
        manifest_path.write_bytes(original)

        with open(release_dir / "radars.sqlite", "ab") as handle:
            handle.write(b"\0")
        self.assertEqual(r.main(["verify", "--dir", str(release_dir), "--keys", str(self.keys_dir)]), 1)

        other_keys = self.dir / "other"
        other_keys.mkdir()
        self.assertEqual(r.main(["verify", "--dir", str(release_dir), "--keys", str(other_keys)]), 1)

    def test_signing_refuses_key_that_does_not_match_manifest(self):
        release_dir = self.dir / "release"
        self.publish(release_dir)
        other = base64.b64encode(hashlib.sha256(b"inny klucz").digest()).decode()
        with mock.patch.dict(os.environ, {r.KEY_ENV: other}), self.assertRaises(SystemExit):
            r.main(["sign", "--manifest", str(release_dir / "manifest.json"), "--out", str(self.dir / "x.sig")])

    def test_unchanged_content_is_not_published_again(self):
        first = self.dir / "first"
        self.publish(first)
        candidate = make_db(self.dir / "candidate.sqlite",
                            imported_at=iso(datetime.now(timezone.utc) + timedelta(minutes=5)))
        summary = self.dir / "s2.json"
        quality = self.dir / "quality.json"
        code = r.main(["validate", "--db", str(candidate), "--quality", str(quality), "--previous-dir", str(first),
                       "--keys", str(self.keys_dir), "--summary", str(summary)])
        self.assertEqual(code, 0)
        self.assertFalse(json.loads(summary.read_text())["changed"])

    def test_cross_language_fixture(self):
        """Ten sam plik sprawdza test w Swift (RadarUpdateSignatureTests) — podpis Ed25519 jest deterministyczny."""
        message = (FIXTURES / "manifest.json").read_bytes()
        signature = (FIXTURES / "manifest.sig").read_text()
        public = base64.b64decode((FIXTURES / "test-public-key.txt").read_text())
        self.assertEqual(public, self.public)
        self.assertTrue(r.verify_signature(public, message, signature))
        self.assertEqual(base64.b64encode(r.load_private_key(self.private).sign(message)).decode(), signature.strip())
        self.assertFalse(r.verify_signature(public, message + b" ", signature))
        self.assertEqual(json.loads(message)["keyId"], r.key_id_for(public))


if __name__ == "__main__":
    unittest.main()
