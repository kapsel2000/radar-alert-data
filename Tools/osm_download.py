#!/usr/bin/env python3
"""Pobieranie ekstraktu OSM z twardymi limitami czasu, ponawianiem, wznawianiem i postępem.

Polecenia (każde to osobny, widoczny krok workflow; parametry w ``pipeline.json``):

    python -u Tools/osm_download.py diagnose --plan-dir DIR    # DNS, IPv4/IPv6, TCP 443, nagłówki HTTP
    python -u Tools/osm_download.py checksum --plan-dir DIR    # wybór źródła, suma MD5, pomiar prędkości
    python -u Tools/osm_download.py fetch    --plan-dir DIR    # pobranie z limitami, MD5 przy każdej próbie
    python -u Tools/osm_download.py verify   --plan-dir DIR    # niezależna kontrola MD5, rozmiaru, nagłówka PBF

Dlaczego nie ``urllib``: przy wielu adresach serwera ``socket.create_connection`` zgłasza tylko błąd
ostatniego adresu. Na runnerach GitHub nie ma trasy IPv6, więc każdy błąd połączenia wyglądał jak
„[Errno 101] Network is unreachable”, choć prawdziwa przyczyna dotyczyła IPv4. Tu połączenie jest
nawiązywane jawnie (domyślnie tylko IPv4), z osobnym limitem czasu, a komunikat zawiera wynik
dla każdego adresu.

Kody wyjścia: 0 — sukces, 1 — błąd (z jednoznacznym komunikatem; w GitHub Actions także jako adnotacja).
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).resolve().parent.parent
# Repozytorium danych: pipeline.json w katalogu głównym; projekt aplikacji: kopia w Tools/.
DEFAULT_CONFIG = next((p for p in (ROOT / "pipeline.json", Path(__file__).resolve().parent / "pipeline.json")
                       if p.is_file()), ROOT / "pipeline.json")
PLAN_FILE = "source.json"
CHUNK = 1 << 20  # 1 MiB


# --------------------------------------------------------------------------- konfiguracja


@dataclass
class NetworkConfig:
    ip_version: str = "4"  # "4", "6" albo "any"
    connect_timeout_s: float = 30
    checksum_timeout_s: float = 60
    stall_timeout_s: float = 120
    download_budget_s: float = 1200
    attempts: int = 3
    retry_delays_s: list[float] = field(default_factory=lambda: [20, 60])
    progress_interval_s: float = 15
    probe_bytes: int = 16 * 1024 * 1024
    probe_timeout_s: float = 30
    max_share_of_budget: float = 0.5
    max_redirects: int = 5
    user_agent: str = "radar-alert-data-builder"
    require_https: bool = True  # wyłączane tylko w testach (lokalny serwer HTTP)

    def retry_delay(self, attempt: int) -> float:
        """Przerwa po nieudanej próbie ``attempt`` (rosnąca)."""
        delays = self.retry_delays_s or [0]
        return float(delays[min(attempt - 1, len(delays) - 1)])


@dataclass
class Source:
    name: str
    url: str
    checksum_urls: list[str]


@dataclass
class Region:
    key: str
    name: str
    country_code: str
    quality: str
    max_extract_bytes: int
    sources: list[Source]
    boundary_iso: str = ""  # kod ISO3166-1 relacji granicy, gdy inny niż kod regionu (np. Wyspy Kanaryjskie)
    partial_boundary: bool = False  # kraj ma terytoria poza ekstraktem — ich brak w granicy nie jest błędem


def load_config(path: Path, region_key: str | None = None) -> tuple[Region, NetworkConfig, dict]:
    raw = json.loads(Path(path).read_text())
    key = region_key or raw["region"]
    if key not in raw["regions"]:
        raise SystemExit(f"Błąd: w {path} nie ma regionu „{key}”.")
    data = raw["regions"][key]
    region = Region(
        key=key,
        name=data["name"],
        country_code=data["country_code"],
        quality=data["quality"],
        max_extract_bytes=int(data["max_extract_bytes"]),
        sources=[Source(s["name"], s["url"], list(s["checksum_urls"])) for s in data["sources"]],
        boundary_iso=data.get("boundary_iso", data["country_code"]),
        partial_boundary=data.get("partial_boundary", False),
    )
    network = NetworkConfig(**raw.get("network", {}))
    return region, network, raw.get("processing", {})


# --------------------------------------------------------------------------- błędy i komunikaty


class DownloadError(Exception):
    """Błąd, po którym warto spróbować ponownie (sieć, przerwany transfer, niezgodna suma)."""


class ChecksumMismatch(DownloadError):
    """Plik pobrany w całości, ale suma MD5 się nie zgadza — kolejna próba zaczyna od zera."""


class FatalDownloadError(Exception):
    """Błąd, którego ponawianie nie naprawi (limit czasu, za duży plik, HTTP 4xx, brak HTTPS)."""


def now_text() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S UTC")


def duration_text(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds} s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {secs:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


def mb(value: float) -> str:
    return f"{value / 1e6:,.1f} MB".replace(",", " ")


def annotate_error(message: str, title: str = "Generowanie bazy") -> None:
    """Komunikat błędu w logu i — w GitHub Actions — jako adnotacja widoczna w podsumowaniu."""
    print(f"BŁĄD: {message}", flush=True)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error title={title}::{message}", flush=True)


class Stage:
    """Raportuje początek, koniec i czas trwania etapu (w logu i w podsumowaniu GitHub Actions)."""

    def __init__(self, name: str):
        self.name = name

    def __enter__(self) -> "Stage":
        self.start = time.monotonic()
        print(f"▶ {self.name} — start {now_text()}", flush=True)
        return self

    def __exit__(self, kind, error, traceback) -> None:
        elapsed = time.monotonic() - self.start
        status = "zakończony" if kind is None else "PRZERWANY"
        print(f"■ {self.name} — {status} po {duration_text(elapsed)} ({now_text()})", flush=True)
        record_timing(self.name, elapsed, kind is None)


def record_timing(name: str, seconds: float, ok: bool) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"- {'✅' if ok else '❌'} {name}: {duration_text(seconds)}\n")


# --------------------------------------------------------------------------- HTTP


def resolve_addresses(host: str, port: int, ip_version: str) -> list[tuple]:
    family = {"4": socket.AF_INET, "6": socket.AF_INET6}.get(ip_version, socket.AF_UNSPEC)
    try:
        return socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
    except OSError as error:
        raise DownloadError(f"DNS: nie udało się ustalić adresu {host} (IPv{ip_version}): {error}") from error


def open_socket(host: str, port: int, config: NetworkConfig, deadline: float) -> socket.socket:
    """Łączy się z kolejnymi adresami; cała faza łączenia mieści się w ``connect_timeout_s``.
    W razie porażki komunikat zawiera wynik dla każdego adresu, a nie tylko ostatniego."""
    addresses = resolve_addresses(host, port, config.ip_version)
    connect_deadline = min(time.monotonic() + config.connect_timeout_s, deadline)
    errors = []
    for family, kind, proto, _, address in addresses:
        remaining = connect_deadline - time.monotonic()
        if remaining <= 0:
            errors.append(f"{address[0]}: nie sprawdzono (minął limit {config.connect_timeout_s:.0f} s)")
            continue
        sock = socket.socket(family, kind, proto)
        sock.settimeout(remaining)
        try:
            sock.connect(address)
            return sock
        except OSError as error:
            sock.close()
            errors.append(f"{address[0]}: {error}")
    raise DownloadError(f"brak połączenia z {host}:{port} — " + "; ".join(errors))


class _Connection(http.client.HTTPSConnection):
    """HTTPS (albo HTTP w testach) z własnym nawiązywaniem połączenia."""

    def __init__(self, scheme: str, host: str, port: int | None, config: NetworkConfig, deadline: float):
        super().__init__(host, port or (443 if scheme == "https" else 80), timeout=config.connect_timeout_s,
                         context=ssl.create_default_context())
        self.scheme = scheme
        self.config = config
        self.deadline = deadline

    def connect(self) -> None:
        sock = open_socket(self.host, self.port, self.config, self.deadline)
        if self.scheme == "https":
            sock.settimeout(min(self.config.connect_timeout_s, max(0.1, self.deadline - time.monotonic())))
            try:
                sock = self._context.wrap_socket(sock, server_hostname=self.host)
            except (OSError, ssl.SSLError) as error:
                sock.close()
                raise DownloadError(f"TLS z {self.host}: {error}") from error
        self.sock = sock


@dataclass
class Response:
    connection: _Connection
    response: http.client.HTTPResponse
    url: str  # adres po przekierowaniach

    def header(self, name: str) -> str | None:
        return self.response.getheader(name)

    def set_timeout(self, seconds: float) -> None:
        if self.connection.sock is not None:
            self.connection.sock.settimeout(max(0.05, seconds))

    def close(self) -> None:
        self.response.close()
        self.connection.close()


def request(url: str, config: NetworkConfig, deadline: float, method: str = "GET",
            headers: dict[str, str] | None = None, read_timeout: float | None = None) -> Response:
    """Wysyła żądanie i podąża za przekierowaniami (wyłącznie HTTPS, najwyżej ``max_redirects``)."""
    for _ in range(config.max_redirects + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" and (config.require_https or parts.scheme != "http"):
            raise FatalDownloadError(f"odrzucono adres bez HTTPS: {url}")
        if time.monotonic() >= deadline:
            raise FatalDownloadError("minął limit czasu przed wysłaniem żądania")
        connection = _Connection(parts.scheme, parts.hostname or "", parts.port, config, deadline)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            connection.connect()
            timeout = read_timeout if read_timeout is not None else config.stall_timeout_s
            connection.sock.settimeout(max(0.05, min(timeout, deadline - time.monotonic())))
            connection.request(method, path, headers={"User-Agent": config.user_agent, **(headers or {})})
            response = connection.getresponse()
        except DownloadError:
            connection.close()
            raise
        except (OSError, http.client.HTTPException) as error:
            connection.close()
            raise DownloadError(f"{parts.hostname}: {describe(error)}") from error
        if response.status in (301, 302, 303, 307, 308):
            location = response.getheader("Location")
            response.close()
            connection.close()
            if not location:
                raise DownloadError(f"przekierowanie HTTP {response.status} bez adresu docelowego")
            url = urljoin(url, location)
            continue
        return Response(connection, response, url)
    raise FatalDownloadError(f"za dużo przekierowań (> {config.max_redirects})")


def describe(error: BaseException) -> str:
    if isinstance(error, socket.timeout):
        return "brak odpowiedzi w wyznaczonym czasie (timeout)"
    return f"{type(error).__name__}: {error}" if not str(error) else str(error)


def check_status(response: Response, accepted: tuple[int, ...] = (200,)) -> None:
    status = response.response.status
    if status in accepted:
        return
    response.close()
    message = f"HTTP {status} z {response.url}"
    if status in (408, 425, 429) or status >= 500:
        raise DownloadError(message + " (błąd przejściowy serwera)")
    raise FatalDownloadError(message)


# --------------------------------------------------------------------------- plan pobierania


@dataclass
class Plan:
    source: str
    url: str
    final_url: str
    file_name: str
    md5: str
    checksum_url: str
    size: int | None
    etag: str | None
    last_modified: str | None
    accept_ranges: bool
    probe_bytes_per_s: float | None
    resolved_at: str

    def save(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / PLAN_FILE
        path.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False) + "\n")
        return path

    @classmethod
    def load(cls, directory: Path) -> "Plan":
        path = Path(directory) / PLAN_FILE
        if not path.is_file():
            raise SystemExit(f"Błąd: brak {path} — najpierw uruchom polecenie „checksum”.")
        return cls(**json.loads(path.read_text()))


MD5_LINE = re.compile(r"^\s*([0-9a-fA-F]{32})(?:\s+\*?(\S+))?")


def parse_md5(text: str, expected_names: set[str]) -> str:
    match = MD5_LINE.match(text)
    if not match:
        raise DownloadError("plik sumy kontrolnej ma nieoczekiwany format")
    name = match.group(2)
    if name and name not in expected_names:
        raise DownloadError(f"suma kontrolna dotyczy innego pliku ({name})")
    return match.group(1).lower()


def head(url: str, config: NetworkConfig) -> Response:
    deadline = time.monotonic() + config.checksum_timeout_s
    response = request(url, config, deadline, method="HEAD", read_timeout=config.checksum_timeout_s)
    check_status(response)
    response.response.read()
    return response


def fetch_checksum(url: str, config: NetworkConfig, expected_names: set[str]) -> str:
    """Pobiera plik ``.md5``; całość (łączenie, przekierowania, odczyt) mieści się w ``checksum_timeout_s``."""
    deadline = time.monotonic() + config.checksum_timeout_s
    response = request(url, config, deadline, read_timeout=config.checksum_timeout_s)
    try:
        check_status(response)
        try:
            response.set_timeout(deadline - time.monotonic())
            body = response.response.read(4096).decode("ascii", "replace")
        except (OSError, http.client.HTTPException) as error:
            raise DownloadError(f"odczyt sumy kontrolnej: {describe(error)}") from error
    finally:
        response.close()
    return parse_md5(body, expected_names)


def probe_speed(url: str, config: NetworkConfig) -> float | None:
    """Krótki pomiar prędkości (pierwsze ``probe_bytes`` pliku) — do wyboru źródła."""
    deadline = time.monotonic() + config.probe_timeout_s
    start = time.monotonic()
    received = 0
    try:
        response = request(url, config, deadline, headers={"Range": f"bytes=0-{config.probe_bytes - 1}"},
                           read_timeout=config.probe_timeout_s)
    except (DownloadError, FatalDownloadError):
        return None
    try:
        if response.response.status not in (200, 206):
            return None
        while received < config.probe_bytes and time.monotonic() < deadline:
            response.set_timeout(deadline - time.monotonic())
            chunk = response.response.read1(CHUNK)
            if not chunk:
                break
            received += len(chunk)
    except (OSError, http.client.HTTPException):
        pass
    finally:
        response.close()
    elapsed = time.monotonic() - start
    return received / elapsed if received and elapsed > 0 else None


def plan_source(source: Source, config: NetworkConfig, max_bytes: int) -> Plan:
    """Ustala plik (po przekierowaniu, np. latest → plik z datą), jego sumę MD5 i rozmiar."""
    response = head(source.url, config)
    final_url = response.url
    size_header = response.header("Content-Length")
    size = int(size_header) if size_header and size_header.isdigit() else None
    if size is not None and size > max_bytes:
        raise FatalDownloadError(f"ekstrakt ma {mb(size)} — więcej niż limit {mb(max_bytes)}")
    names = {Path(urlsplit(source.url).path).name, Path(urlsplit(final_url).path).name}
    errors = []
    for template in source.checksum_urls:
        checksum_url = template.format(url=source.url, final_url=final_url)
        print(f"  suma kontrolna: {checksum_url}", flush=True)
        try:
            md5 = fetch_checksum(checksum_url, config, names)
        except (DownloadError, FatalDownloadError) as error:
            errors.append(f"{checksum_url}: {error}")
            print(f"    niedostępna: {error}", flush=True)
            continue
        return Plan(
            source=source.name, url=source.url, final_url=final_url,
            file_name=Path(urlsplit(final_url).path).name, md5=md5, checksum_url=checksum_url, size=size,
            etag=response.header("ETag"), last_modified=response.header("Last-Modified"),
            accept_ranges=(response.header("Accept-Ranges") or "").lower() == "bytes",
            probe_bytes_per_s=None, resolved_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    raise DownloadError("brak sumy kontrolnej: " + " | ".join(errors))


def choose_source(region: Region, config: NetworkConfig, sleep: Callable[[float], None] = time.sleep) -> Plan:
    """Wybiera źródło: pierwsze z listy, które ma sumę MD5 i — według krótkiego pomiaru prędkości —
    zmieści pobieranie w ``max_share_of_budget`` limitu (z zapasem na ponowienia). Gdy żadne się nie
    mieści, wybiera najszybsze. Źródło bez sumy kontrolnej nigdy nie jest używane."""
    candidates: list[Plan] = []
    for source in region.sources:
        print(f"Źródło: {source.name} ({source.url})", flush=True)
        plan = None
        for attempt in range(1, config.attempts + 1):
            try:
                plan = plan_source(source, config, region.max_extract_bytes)
                break
            except FatalDownloadError as error:
                print(f"  pominięte: {error}", flush=True)
                break
            except DownloadError as error:
                print(f"  próba {attempt}/{config.attempts} nieudana: {error}", flush=True)
                if attempt < config.attempts:
                    delay = config.retry_delay(attempt)
                    print(f"  ponowienie za {duration_text(delay)}", flush=True)
                    sleep(delay)
        if plan is None:
            continue
        print(f"  plik: {plan.final_url}", flush=True)
        print(f"  MD5: {plan.md5}; rozmiar: {mb(plan.size) if plan.size else 'nieznany'}; "
              f"wznawianie: {'tak' if plan.accept_ranges else 'nie'}", flush=True)
        plan.probe_bytes_per_s = probe_speed(plan.final_url, config)
        if plan.probe_bytes_per_s:
            line = f"  pomiar prędkości: {mb(plan.probe_bytes_per_s)}/s"
            if plan.size:
                estimate = plan.size / plan.probe_bytes_per_s
                line += f" → szacowany czas pobierania {duration_text(estimate)}"
                if estimate <= config.download_budget_s * config.max_share_of_budget:
                    print(line + " — mieści się w limicie, wybrane.", flush=True)
                    return plan
                line += (f" — za wolno (limit {duration_text(config.download_budget_s)}, "
                         f"wymagany zapas {int(100 * (1 - config.max_share_of_budget))}% na ponowienia)")
            print(line, flush=True)
        else:
            print("  pomiar prędkości nieudany", flush=True)
        candidates.append(plan)
    if not candidates:
        raise FatalDownloadError("żadne źródło ekstraktu nie udostępnia pliku wraz z sumą kontrolną")
    best = max(candidates, key=lambda p: p.probe_bytes_per_s or 0)
    print(f"Żadne źródło nie mieści się z zapasem w limicie — wybieram najszybsze: {best.source}", flush=True)
    return best


# --------------------------------------------------------------------------- pobieranie


class Progress:
    """Co ``interval`` sekund: procent, MB, rozmiar, bieżąca prędkość, szacowany pozostały czas."""

    def __init__(self, total: int | None, interval: float, clock: Callable[[], float] = time.monotonic,
                 out: Callable[[str], None] = lambda line: print(line, flush=True)):
        self.total = total
        self.interval = interval
        self.clock = clock
        self.out = out
        self.last_time = clock()
        self.last_bytes = 0
        self.started_at = self.last_time
        self.started_bytes = 0

    def start(self, done: int) -> None:
        self.last_time = self.started_at = self.clock()
        self.last_bytes = self.started_bytes = done

    def finish(self, done: int) -> None:
        elapsed = max(self.clock() - self.started_at, 1e-6)
        speed = (done - self.started_bytes) / elapsed
        self.out(f"  pobrano {mb(done)} — ta próba: {mb(done - self.started_bytes)} w {duration_text(elapsed)}, "
                 f"średnio {mb(speed)}/s")

    def update(self, done: int, force: bool = False) -> None:
        now = self.clock()
        if not force and now - self.last_time < self.interval:
            return
        elapsed = max(now - self.last_time, 1e-6)
        speed = (done - self.last_bytes) / elapsed
        self.last_time, self.last_bytes = now, done
        self.out(self.line(done, speed))

    def line(self, done: int, speed: float) -> str:
        if self.total:
            percent = 100 * done / self.total
            eta = (self.total - done) / speed if speed > 0 else None
            eta_text = duration_text(eta) if eta is not None else "nieznany"
            return (f"  {percent:5.1f}% — {mb(done)} z {mb(self.total)}, {mb(speed)}/s, "
                    f"pozostało ok. {eta_text}")
        return f"  {mb(done)} (rozmiar nieznany), {mb(speed)}/s"


def md5_of(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as source:
        while chunk := source.read(8 * CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def download_attempt(plan: Plan, partial: Path, config: NetworkConfig, deadline: float, max_bytes: int,
                     progress: Progress) -> None:
    """Jedna próba: dopisuje do ``partial`` (wznawianie przez Range + If-Range) albo zaczyna od zera."""
    have = partial.stat().st_size if partial.exists() else 0
    headers = {}
    if have and plan.accept_ranges and (plan.etag or plan.last_modified):
        headers = {"Range": f"bytes={have}-", "If-Range": plan.etag or plan.last_modified}
    elif have:
        partial.unlink()
        have = 0
    response = request(plan.final_url, config, deadline, headers=headers)
    try:
        status = response.response.status
        if headers and status == 206:
            content_range = response.header("Content-Range") or ""
            if not content_range.startswith(f"bytes {have}-"):
                raise DownloadError(f"serwer wznowił od innego miejsca ({content_range})")
            print(f"  wznawiam od {mb(have)}", flush=True)
            mode = "ab"
        elif headers and status == 416:
            partial.unlink(missing_ok=True)
            raise DownloadError("serwer odrzucił wznowienie (HTTP 416) — kolejna próba od początku")
        else:
            check_status(response)
            if headers:
                print("  serwer nie wznowił pobierania (plik się zmienił albo brak obsługi) — od początku", flush=True)
            have = 0
            mode = "wb"
        length = response.header("Content-Length")
        total = have + int(length) if length and length.isdigit() else plan.size
        if plan.size is not None and total is not None and total != plan.size:
            raise FatalDownloadError(
                f"plik źródłowy zmienił się po pobraniu sumy kontrolnej ({total} B zamiast {plan.size} B) — "
                "suma MD5 jest nieaktualna; uruchom workflow ponownie")
        if total is not None and total > max_bytes:
            raise FatalDownloadError(f"ekstrakt ma {mb(total)} — więcej niż limit {mb(max_bytes)}")
        progress.total = total
        progress.start(have)
        done = have
        with open(partial, mode) as out:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FatalDownloadError("przekroczono łączny limit czasu pobierania")
                response.set_timeout(min(config.stall_timeout_s, remaining))
                try:
                    chunk = response.response.read1(CHUNK)
                except socket.timeout as error:
                    if deadline - time.monotonic() <= 0:
                        raise FatalDownloadError("przekroczono łączny limit czasu pobierania") from error
                    raise DownloadError(
                        f"brak postępu pobierania przez {config.stall_timeout_s:.0f} s (połączenie zawieszone)"
                    ) from error
                except (OSError, http.client.HTTPException) as error:
                    raise DownloadError(f"połączenie przerwane: {describe(error)}") from error
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if done > max_bytes:
                    raise FatalDownloadError("pobierany plik przekroczył limit rozmiaru")
                progress.update(done)
        progress.finish(done)
        if total is not None and done != total:
            raise DownloadError(f"pobieranie przerwane ({mb(done)} z {mb(total)})")
    finally:
        response.close()


def fetch(plan: Plan, directory: Path, config: NetworkConfig, max_bytes: int,
          sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> Path:
    """Pobiera plik z planu. Limit ``download_budget_s`` obejmuje wszystkie próby i przerwy między nimi.
    Każda próba kończy się kontrolą rozmiaru i MD5; plik trafia pod docelową nazwę dopiero po zgodnej sumie.
    Niekompletny plik ``.part`` jest usuwany po ostatecznej porażce."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / plan.file_name
    partial = directory / (plan.file_name + ".part")
    target.unlink(missing_ok=True)
    deadline = clock() + config.download_budget_s
    print(f"Pobieranie {plan.final_url} ({plan.source}); limit łączny {duration_text(config.download_budget_s)}, "
          f"bez postępu {config.stall_timeout_s:g} s, połączenie {config.connect_timeout_s:g} s, "
          f"próby: {config.attempts}", flush=True)
    last_error: BaseException | None = None
    try:
        for attempt in range(1, config.attempts + 1):
            print(f"Próba {attempt}/{config.attempts} — {now_text()}", flush=True)
            try:
                download_attempt(plan, partial, config, deadline, max_bytes,
                                 Progress(plan.size, config.progress_interval_s))
                print(f"Kontrola MD5 pobranego pliku (oczekiwana {plan.md5})…", flush=True)
                actual = md5_of(partial)
                if actual != plan.md5:
                    partial.unlink(missing_ok=True)
                    raise ChecksumMismatch(f"suma MD5 {actual} ≠ {plan.md5} (plik uszkodzony lub podmieniony)")
                print(f"  suma MD5 zgodna: {actual}", flush=True)
                os.replace(partial, target)
                return target
            except ChecksumMismatch as error:
                partial.unlink(missing_ok=True)
                last_error = error
            except DownloadError as error:
                last_error = error
            print(f"Próba {attempt}/{config.attempts} nieudana: {last_error}", flush=True)
            if attempt == config.attempts:
                break
            delay = config.retry_delay(attempt)
            left = deadline - clock()
            if left <= delay:
                raise FatalDownloadError(
                    f"do końca limitu pobierania zostało {duration_text(left)} — za mało na kolejną próbę "
                    f"(ostatni błąd: {last_error})")
            print(f"Kolejna próba za {duration_text(delay)} (do końca limitu: {duration_text(left)})", flush=True)
            sleep(delay)
        raise FatalDownloadError(f"nie udało się pobrać ekstraktu w {config.attempts} próbach: {last_error}")
    except BaseException:
        partial.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        raise


def verify(plan: Plan, directory: Path, check_pbf: bool = True) -> Path:
    """Niezależna kontrola przed importem: plik istnieje, rozmiar i MD5 zgodne, nagłówek PBF czytelny."""
    target = directory / plan.file_name
    if not target.is_file():
        raise FatalDownloadError(f"brak pliku {target}")
    leftovers = list(directory.glob("*.part"))
    for leftover in leftovers:
        leftover.unlink()
    size = target.stat().st_size
    if plan.size is not None and size != plan.size:
        target.unlink()
        raise FatalDownloadError(f"rozmiar {size} B ≠ {plan.size} B — plik usunięty")
    print(f"Rozmiar: {mb(size)} — zgodny", flush=True)
    print(f"Kontrola MD5 (oczekiwana {plan.md5} z {plan.checksum_url})…", flush=True)
    actual = md5_of(target)
    if actual != plan.md5:
        target.unlink()
        raise FatalDownloadError(f"suma MD5 {actual} ≠ {plan.md5} — plik usunięty")
    print(f"  suma MD5 zgodna: {actual}", flush=True)
    if check_pbf:
        import osmium

        header = osmium.io.Reader(str(target), osmium.osm.NOTHING).header()
        stamp = header.get("osmosis_replication_timestamp")
        if not stamp:
            raise FatalDownloadError("nagłówek PBF nie zawiera daty danych (osmosis_replication_timestamp)")
        print(f"Nagłówek PBF czytelny; stan danych OSM: {stamp}", flush=True)
    return target


# --------------------------------------------------------------------------- diagnostyka


def diagnose(region: Region, config: NetworkConfig) -> bool:
    """Raport połączeń: DNS (IPv4 i IPv6), TCP 443 do każdego adresu, nagłówki HTTP. Zwraca True,
    gdy co najmniej jedno źródło odpowiada przez wybraną wersję IP."""
    reachable = False
    for source in region.sources:
        host = urlsplit(source.url).hostname or ""
        print(f"{source.name}: {host}", flush=True)
        for version, family in (("4", socket.AF_INET), ("6", socket.AF_INET6)):
            try:
                addresses = sorted({a[4][0] for a in socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)})
            except OSError as error:
                print(f"  DNS IPv{version}: {error}", flush=True)
                continue
            for address in addresses:
                sock = socket.socket(family, socket.SOCK_STREAM)
                sock.settimeout(min(config.connect_timeout_s, 10))
                start = time.monotonic()
                try:
                    sock.connect((address, 443))
                    print(f"  IPv{version} {address}: TCP 443 OK ({1000 * (time.monotonic() - start):.0f} ms)",
                          flush=True)
                except OSError as error:
                    print(f"  IPv{version} {address}: {error}", flush=True)
                finally:
                    sock.close()
        try:
            response = head(source.url, config)
            print(f"  HTTP HEAD (IPv{config.ip_version}): {response.response.status}, plik {response.url}, "
                  f"rozmiar {response.header('Content-Length')}, zmieniony {response.header('Last-Modified')}",
                  flush=True)
            reachable = True
        except (DownloadError, FatalDownloadError) as error:
            print(f"  HTTP HEAD (IPv{config.ip_version}): {error}", flush=True)
    return reachable


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pobieranie ekstraktu OSM dla bazy Radar Alert.")
    parser.add_argument("command", choices=["diagnose", "checksum", "fetch", "verify"])
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--region", help="klucz regionu z pliku konfiguracji (domyślnie pole „region”)")
    parser.add_argument("--plan-dir", required=True, help="katalog na plan (source.json) i pobrany plik")
    args = parser.parse_args(argv)
    region, config, _ = load_config(Path(args.config), args.region)
    directory = Path(args.plan_dir)
    titles = {
        "diagnose": "Diagnostyka połączenia",
        "checksum": "Pobranie sumy kontrolnej",
        "fetch": "Pobranie ekstraktu OSM",
        "verify": "Weryfikacja integralności",
    }
    try:
        with Stage(f"{titles[args.command]} ({region.name})"):
            if args.command == "diagnose":
                if not diagnose(region, config):
                    raise FatalDownloadError("żadne źródło ekstraktu nie odpowiada — sprawdź komunikaty powyżej")
            elif args.command == "checksum":
                plan = choose_source(region, config)
                plan.save(directory)
                print(f"Plan zapisany: {directory / PLAN_FILE}", flush=True)
            elif args.command == "fetch":
                path = fetch(Plan.load(directory), directory, config, region.max_extract_bytes)
                print(f"Ekstrakt: {path} ({mb(path.stat().st_size)})", flush=True)
            else:
                verify(Plan.load(directory), directory)
    except (DownloadError, FatalDownloadError) as error:
        annotate_error(str(error))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
