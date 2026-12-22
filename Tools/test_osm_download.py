"""Testy pobierania ekstraktu: limity czasu, przerwane i zawieszone połączenia, błędna suma MD5,
niedostępny serwer, wznawianie, wybór źródła. Lokalny serwer HTTP symuluje zachowania serwera."""

from __future__ import annotations

import hashlib
import json
import http.server
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

import osm_download as dl

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB
MD5 = hashlib.md5(PAYLOAD).hexdigest()


class Behaviour:
    """Zachowanie serwera dla ścieżek; zmieniane w testach."""

    def __init__(self):
        self.routes: dict[str, dict] = {}
        self.requests: list[tuple[str, str, str | None]] = []  # (metoda, ścieżka, Range)
        self.lock = threading.Lock()

    def route(self, path: str, **options) -> None:
        self.routes[path] = options


class Handler(http.server.BaseHTTPRequestHandler):
    behaviour: Behaviour

    def log_message(self, *args) -> None:  # cisza w testach
        pass

    def do_HEAD(self) -> None:
        self.serve(head=True)

    def do_GET(self) -> None:
        self.serve(head=False)

    def serve(self, head: bool) -> None:
        b = self.behaviour
        with b.lock:
            b.requests.append((self.command, self.path, self.headers.get("Range")))
            count = sum(1 for method, path, _ in b.requests if path == self.path and method == "GET")
        options = b.routes.get(self.path)
        if options is None:
            self.send_error(404)
            return
        if "redirect" in options:
            self.send_response(307)
            self.send_header("Location", options["redirect"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        statuses = options.get("statuses")  # kolejne odpowiedzi, np. [503, 200]
        if statuses:
            status = statuses[min(count, len(statuses)) - 1] if not head else 200
            if status != 200:
                self.send_error(status)
                return
        if options.get("delay") and not head:
            time.sleep(options["delay"])
        body = options.get("body", b"")
        start = 0
        range_header = self.headers.get("Range")
        if range_header and options.get("ranges", True) and not head:
            start = int(range_header.split("=")[1].split("-")[0])
            end = range_header.split("-")[1]
            stop = int(end) + 1 if end else len(body)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{stop - 1}/{len(body)}")
            self.send_header("Content-Length", str(stop - start))
            payload = body[start:stop]
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            payload = body
        self.send_header("ETag", '"v1"')
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        if head:
            return
        cut = options.get("cut_after")  # przerwij połączenie po tylu bajtach (tylko pierwsze N razy)
        if cut is not None and count <= options.get("cut_times", 10**9) and start == 0:
            self.wfile.write(payload[:cut])
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        stall = options.get("stall_after")  # wyślij część i zamilknij
        if stall is not None:
            self.wfile.write(payload[:stall])
            self.wfile.flush()
            time.sleep(options.get("stall_for", 5))
            return
        trickle = options.get("trickle")  # (bajty, przerwa) — powolne, ale ciągłe wysyłanie
        if trickle:
            size, pause = trickle
            for offset in range(0, len(payload), size):
                try:
                    self.wfile.write(payload[offset:offset + size])
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(pause)
            return
        self.wfile.write(payload)


class Server:
    def __init__(self):
        self.behaviour = Behaviour()
        handler = type("H", (Handler,), {"behaviour": self.behaviour})
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def config(**overrides) -> dl.NetworkConfig:
    values = dict(
        ip_version="4", connect_timeout_s=2, checksum_timeout_s=1, stall_timeout_s=0.5, download_budget_s=10,
        attempts=3, retry_delays_s=[0.05, 0.1], progress_interval_s=0.0, probe_bytes=65536, probe_timeout_s=2,
        max_share_of_budget=0.5, max_redirects=5, user_agent="test", require_https=False,
    )
    values.update(overrides)
    return dl.NetworkConfig(**values)


def region(*sources: dl.Source) -> dl.Region:
    return dl.Region("test", "Test", "PL", "quality.json", 10 * len(PAYLOAD), list(sources))


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.dir = Path(tempfile.mkdtemp())
        b = self.server.behaviour
        b.route("/latest.pbf", redirect="/x-261214.pbf")
        b.route("/x-261214.pbf", body=PAYLOAD)
        b.route("/x-261214.pbf.md5", body=f"{MD5}  x-261214.pbf\n".encode())
        b.route("/latest.pbf.md5", body=f"{MD5}  latest.pbf\n".encode())
        self.source = dl.Source("Lokalny", self.server.url("/latest.pbf"), ["{final_url}.md5", "{url}.md5"])

    def tearDown(self):
        self.server.stop()

    def plan(self, cfg=None) -> dl.Plan:
        return dl.plan_source(self.source, cfg or config(), 10 * len(PAYLOAD))

    def fetch(self, cfg=None, plan=None) -> Path:
        return dl.fetch(plan or self.plan(cfg), self.dir, cfg or config(), 10 * len(PAYLOAD))

    def test_plan_follows_redirect_and_uses_checksum_of_dated_file(self):
        plan = self.plan()
        self.assertEqual(plan.final_url, self.server.url("/x-261214.pbf"))
        self.assertEqual(plan.file_name, "x-261214.pbf")
        self.assertEqual(plan.checksum_url, self.server.url("/x-261214.pbf.md5"))
        self.assertEqual(plan.md5, MD5)
        self.assertEqual(plan.size, len(PAYLOAD))
        self.assertTrue(plan.accept_ranges)

    def test_successful_download_verifies_md5_and_leaves_no_partial_file(self):
        path = self.fetch()
        self.assertEqual(path.read_bytes(), PAYLOAD)
        self.assertEqual(list(self.dir.glob("*.part")), [])
        dl.verify(self.plan(), self.dir, check_pbf=False)

    def test_interrupted_download_resumes_with_range(self):
        self.server.behaviour.route("/x-261214.pbf", body=PAYLOAD, cut_after=300_000, cut_times=1)
        path = self.fetch()
        self.assertEqual(path.read_bytes(), PAYLOAD)
        ranges = [r for m, p, r in self.server.behaviour.requests if p == "/x-261214.pbf" and m == "GET"]
        self.assertIn("bytes=300000-", ranges, "druga próba wznawia od przerwanego miejsca")

    def test_stalled_connection_is_aborted_and_retried_then_fails_clearly(self):
        self.server.behaviour.route("/x-261214.pbf", body=PAYLOAD, stall_after=1000, stall_for=3)
        plan = self.plan()
        start = time.monotonic()
        with self.assertRaises(dl.FatalDownloadError) as context:
            self.fetch(plan=plan)
        self.assertIn("3 próbach", str(context.exception))
        self.assertIn("brak postępu", str(context.exception))
        self.assertLess(time.monotonic() - start, 3 * 0.5 + 2, "każda próba przerwana po limicie bez postępu")
        self.assertEqual(list(self.dir.iterdir()), [], "niekompletny plik usunięty")

    def test_total_budget_covers_all_attempts(self):
        # Powolne, ale ciągłe wysyłanie: limit „bez postępu” nie zadziała, zadziała limit łączny.
        self.server.behaviour.route("/x-261214.pbf", body=PAYLOAD, trickle=(1024, 0.02))
        cfg = config(download_budget_s=1.5, stall_timeout_s=1)
        plan = self.plan(cfg)
        start = time.monotonic()
        with self.assertRaises(dl.FatalDownloadError) as context:
            self.fetch(cfg, plan)
        elapsed = time.monotonic() - start
        self.assertIn("łączny limit", str(context.exception))
        self.assertLess(elapsed, 1.5 + 1.2, "ponowienia nie przedłużają limitu łącznego")
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_wrong_checksum_is_retried_then_rejected_and_file_removed(self):
        self.server.behaviour.route("/x-261214.pbf.md5", body=("0" * 32 + "  x-261214.pbf\n").encode())
        plan = self.plan()
        with self.assertRaises(dl.FatalDownloadError) as context:
            self.fetch(plan=plan)
        self.assertIn("suma MD5", str(context.exception))
        downloads = [p for m, p, _ in self.server.behaviour.requests if m == "GET" and p == "/x-261214.pbf"]
        self.assertEqual(len(downloads), 3, "trzy pełne próby")
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_transient_server_error_is_retried(self):
        self.server.behaviour.route("/x-261214.pbf", body=PAYLOAD, statuses=[503, 200])
        self.assertEqual(self.fetch().read_bytes(), PAYLOAD)

    def test_server_unavailable_fails_with_per_address_report(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed_port = probe.getsockname()[1]
        source = dl.Source("Wyłączony", f"http://127.0.0.1:{closed_port}/x.pbf", ["{url}.md5"])
        with self.assertRaises(dl.FatalDownloadError) as context:
            dl.choose_source(region(source), config(), sleep=lambda _: None)
        self.assertIn("żadne źródło", str(context.exception))
        with self.assertRaises(dl.DownloadError) as context:
            dl.plan_source(source, config(), 10**9)
        self.assertIn("127.0.0.1:", str(context.exception), "komunikat podaje wynik dla adresu")

    def test_checksum_request_has_its_own_timeout(self):
        self.server.behaviour.route("/x-261214.pbf.md5", body=f"{MD5}\n".encode(), delay=3)
        self.server.behaviour.route("/latest.pbf.md5", body=f"{MD5}\n".encode(), delay=3)
        start = time.monotonic()
        with self.assertRaises(dl.DownloadError) as context:
            self.plan(config(checksum_timeout_s=0.5))
        self.assertLess(time.monotonic() - start, 2.5)
        self.assertIn("timeout", str(context.exception))

    def test_falls_back_to_next_source_when_primary_unavailable(self):
        self.server.behaviour.route("/mirror.pbf", body=PAYLOAD)
        self.server.behaviour.route("/mirror.pbf.md5", body=f"{MD5}  mirror.pbf\n".encode())
        broken = dl.Source("Główne", self.server.url("/missing.pbf"), ["{url}.md5"])
        mirror = dl.Source("Zapasowe", self.server.url("/mirror.pbf"), ["{url}.md5"])
        plan = dl.choose_source(region(broken, mirror), config(), sleep=lambda _: None)
        self.assertEqual(plan.source, "Zapasowe")

    def test_slow_source_is_skipped_when_faster_one_fits_budget(self):
        self.server.behaviour.route("/mirror.pbf", body=PAYLOAD)
        self.server.behaviour.route("/mirror.pbf.md5", body=f"{MD5}  mirror.pbf\n".encode())
        self.server.behaviour.route("/x-261214.pbf", body=PAYLOAD, trickle=(4096, 0.05))
        mirror = dl.Source("Zapasowe", self.server.url("/mirror.pbf"), ["{url}.md5"])
        cfg = config(download_budget_s=4, probe_timeout_s=0.5)
        plan = dl.choose_source(region(self.source, mirror), cfg, sleep=lambda _: None)
        self.assertEqual(plan.source, "Zapasowe", "główne źródło za wolne na limit czasu")

    def test_source_without_checksum_is_never_used(self):
        self.server.behaviour.route("/nosum.pbf", body=PAYLOAD)
        source = dl.Source("Bez sumy", self.server.url("/nosum.pbf"), ["{url}.md5"])
        with self.assertRaises(dl.FatalDownloadError):
            dl.choose_source(region(source), config(), sleep=lambda _: None)

    def test_checksum_for_other_file_is_rejected(self):
        with self.assertRaises(dl.DownloadError):
            dl.parse_md5(f"{MD5}  germany-latest.osm.pbf", {"poland-latest.osm.pbf"})
        self.assertEqual(dl.parse_md5(f"{MD5.upper()} *poland.osm.pbf\n", {"poland.osm.pbf"}), MD5)

    def test_https_required_outside_tests(self):
        with self.assertRaises(dl.FatalDownloadError):
            dl.request(self.server.url("/latest.pbf"), config(require_https=True), time.monotonic() + 5)

    def test_verify_rejects_and_removes_corrupted_file(self):
        plan = self.plan()
        (self.dir / plan.file_name).write_bytes(PAYLOAD[:-1] + b"\0")
        with self.assertRaises(dl.FatalDownloadError):
            dl.verify(plan, self.dir, check_pbf=False)
        self.assertFalse((self.dir / plan.file_name).exists())

    def test_progress_line_reports_percent_size_speed_and_eta(self):
        clock = iter([0.0, 15.0])
        lines: list[str] = []
        progress = dl.Progress(2_000_000_000, 15, clock=lambda: next(clock), out=lines.append)
        progress.update(150_000_000)
        self.assertEqual(lines, ["    7.5% — 150.0 MB z 2 000.0 MB, 10.0 MB/s, pozostało ok. 3 min 05 s"])

    def test_retry_delays_grow(self):
        cfg = dl.NetworkConfig(retry_delays_s=[20, 60])
        self.assertEqual([cfg.retry_delay(n) for n in (1, 2, 3)], [20, 60, 60])

    def test_repository_configuration_matches_required_limits(self):
        region_cfg, network, processing = dl.load_config(dl.DEFAULT_CONFIG)
        self.assertEqual(region_cfg.country_code, "PL")
        self.assertEqual((network.connect_timeout_s, network.checksum_timeout_s, network.stall_timeout_s,
                          network.download_budget_s, network.attempts), (30, 60, 120, 1200, 3))
        self.assertEqual(processing["budget_s"], 1200)
        self.assertTrue(all(s.url.startswith("https://") for s in region_cfg.sources))

    def test_every_published_region_is_complete(self):
        raw = json.loads(dl.DEFAULT_CONFIG.read_text())
        self.assertEqual(set(raw["publish"]), raw["regions"].keys())
        regions = [dl.load_config(dl.DEFAULT_CONFIG, key)[0] for key in raw["publish"]]
        eu = "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE".split()
        self.assertEqual({r.country_code for r in regions if "-" not in r.country_code}, set(eu))
        self.assertTrue(all(s.url.startswith("https://") for r in regions for s in r.sources))
        self.assertEqual({raw["regions"][key]["weekday"] for key in raw["publish"]}, set(range(1, 8)))


if __name__ == "__main__":
    unittest.main()
