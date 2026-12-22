"""Testy etapów importu: wspólny limit czasu przetwarzania i komunikaty postępu."""

from __future__ import annotations

import json
import signal
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import build_radar_db as importer


class ProcessingBudgetTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp())

    def test_budget_is_shared_between_stages(self):
        first = importer.ProcessingBudget(self.work, 1200)
        marker = json.loads((self.work / "processing.json").read_text())
        # Kolejny krok workflow (nowy proces) odczytuje ten sam czas startu.
        marker["started_at"] -= 1000
        (self.work / "processing.json").write_text(json.dumps(marker))
        second = importer.ProcessingBudget(self.work, 1200)
        self.assertAlmostEqual(second.remaining(), 200, delta=2)
        self.assertGreater(first.remaining(), 1100, "pierwszy etap liczył od swojego startu")

    def test_exhausted_budget_stops_next_stage_immediately(self):
        (self.work / "processing.json").write_text(json.dumps({"started_at": time.time() - 1300}))
        budget = importer.ProcessingBudget(self.work, 1200)
        with self.assertRaises(importer.ProcessingTimeout) as context:
            budget.arm()
        self.assertIn("limit czasu przetwarzania", str(context.exception))

    @unittest.skipUnless(hasattr(signal, "setitimer"), "wymaga SIGALRM")
    def test_alarm_interrupts_long_processing(self):
        budget = importer.ProcessingBudget(self.work, 0.3)
        start = time.monotonic()
        with self.assertRaises(importer.ProcessingTimeout):
            budget.arm()
            try:
                while time.monotonic() - start < 5:
                    sum(range(1000))
            finally:
                budget.disarm()
        self.assertLess(time.monotonic() - start, 2)

    def test_disarmed_budget_does_not_fire(self):
        budget = importer.ProcessingBudget(self.work, 0.2)
        budget.arm()
        budget.disarm()
        time.sleep(0.3)  # brak wyjątku


class StageFileTests(unittest.TestCase):
    def test_missing_previous_stage_is_reported(self):
        with self.assertRaises(SystemExit) as context:
            importer.load_stage(Path(tempfile.mkdtemp()) / "devices.pkl", "devices")
        self.assertIn("devices", str(context.exception))

    def test_stage_data_round_trip(self):
        path = Path(tempfile.mkdtemp()) / "x.pkl"
        boundary = importer.Boundary([[(50.0, 19.0), (50.0, 20.0), (51.0, 20.0), (51.0, 19.0), (50.0, 19.0)]])
        importer.save_stage(path, {"boundary": boundary})
        self.assertTrue(importer.load_stage(path, "x")["boundary"].contains(50.5, 19.5))


class WriteDatabaseTests(unittest.TestCase):
    def test_direction_just_below_360_is_stored_as_zero(self):
        device = importer.Device(node_ids=[1], lat=50.0, lon=10.0, travel_bearings=[359.97],
                                 updated_at="2026-12-01T00:00:00Z")
        output = Path(tempfile.mkdtemp()) / "radars.sqlite"
        importer.write_database([device], [], output, {}, importer.Counter())
        connection = sqlite3.connect(output)
        self.assertEqual(connection.execute("SELECT direction_deg, direction_kind FROM device").fetchone(), (0.0, "travel"))
        connection.close()


class BoundaryRingTests(unittest.TestCase):
    NODES = {1: (50.0, 19.0), 2: (50.0, 20.0), 3: (51.0, 20.0), 4: (51.0, 19.0)}
    WAYS = {10: [1, 2], 11: [3, 2], 12: [3, 4], 13: [4, 1]}

    def test_complete_boundary_is_closed(self):
        rings = importer.assemble_rings(self.WAYS, self.NODES)
        self.assertEqual(len(rings), 1)
        self.assertTrue(importer.Boundary(rings).contains(50.5, 19.5))

    def test_missing_line_is_error_unless_country_is_partial(self):
        for missing in self.WAYS:
            ways = {k: v for k, v in self.WAYS.items() if k != missing}
            with self.assertRaises(SystemExit):
                importer.assemble_rings(ways, self.NODES)
            boundary = importer.Boundary(importer.assemble_rings(ways, self.NODES, partial=True))
            self.assertEqual(boundary.ring_count, 1)
            self.assertTrue(boundary.contains(50.5, 19.5))
            self.assertFalse(boundary.contains(50.5, 20.5))

    def test_long_gap_is_never_closed(self):
        far = {**self.NODES, 3: (55.0, 20.0), 4: (55.0, 19.0)}
        with self.assertRaises(SystemExit):
            importer.assemble_rings({10: [1, 2], 12: [3, 4], 13: [4, 1]}, far, partial=True)


class PassProgressTests(unittest.TestCase):
    def test_reports_found_objects_periodically(self):
        pbf = Path(tempfile.mkdtemp()) / "x.osm.pbf"
        pbf.write_bytes(b"\0" * 1000)
        lines: list[str] = []
        original = importer.PassProgress.interval
        importer.PassProgress.interval = 0.05
        try:
            import builtins
            real_print = builtins.print
            builtins.print = lambda *a, **k: lines.append(" ".join(map(str, a)))
            try:
                with pbf.open("rb"), importer.PassProgress("Przebieg testowy", pbf, "obiektów") as progress:
                    progress.found = 7
                    time.sleep(0.2)
            finally:
                builtins.print = real_print
        finally:
            importer.PassProgress.interval = original
        self.assertTrue(any("dotąd 7 obiektów" in line for line in lines), lines)
        self.assertTrue(lines[-1].startswith("  Przebieg testowy: 7 obiektów"), lines)


if __name__ == "__main__":
    unittest.main()
