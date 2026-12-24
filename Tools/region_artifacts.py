#!/usr/bin/env python3
"""Które kraje importować dziś i skąd wziąć ostatnie poprawne bazy pozostałych (GitHub Actions).

    python Tools/region_artifacts.py plan  --regions "" >> "$GITHUB_OUTPUT"
    python Tools/region_artifacts.py remaining --regions '["malta"]' >> "$GITHUB_OUTPUT"
    python Tools/region_artifacts.py fetch --out katalog [--only klucz] [--optional]

Każdy kraj ma w pipeline.json dzień tygodnia („weekday”, 1 = poniedziałek). Jego baza, po przejściu
kontroli jakości, zostaje artefaktem „region-<klucz>” przez 90 dni. Wydanie powstaje z najnowszych
artefaktów wszystkich krajów, więc nieudany import jednego nie wstrzymuje pozostałych.
Do planu dnia dochodzą kraje bez bazy z ich ostatniego dnia tygodnia (nieudany lub pominięty import), więc
nieudany kraj wraca następnego dnia. W ciągu dnia „remaining” podaje kraje do ponowienia: te z planu,
które nie mają jeszcze bazy z bieżącego uruchomienia.

Artefakty są brane wyłącznie z uruchomień tego repozytorium (nie z forków) na bieżącej gałęzi albo main.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import osm_download  # noqa: E402

# Serwery z mapami bywają niedostępne przez dzień lub dwa; zgłoszenie dopiero po kilku nieudanych ponowieniach.
ALERT_DAYS = 12
DATABASE = "radars.sqlite"


def gh_api(path: str) -> bytes:
    return subprocess.run(["gh", "api", path], check=True, stdout=subprocess.PIPE, timeout=120).stdout


def pick(artifacts: list[dict], branch: str) -> dict | None:
    """Najnowszy ważny artefakt: z bieżącej gałęzi, a gdy go nie ma — z main."""
    own = [a for a in artifacts if not a["expired"]
           and a["workflow_run"]["head_repository_id"] == a["workflow_run"]["repository_id"]]
    for name in dict.fromkeys([branch, "main"]):
        matching = [a for a in own if a["workflow_run"]["head_branch"] == name]
        if matching:
            return max(matching, key=lambda a: a["created_at"])
    return None


def newest(repository: str, key: str, branch: str) -> dict | None:
    raw = gh_api(f"repos/{repository}/actions/artifacts?name=region-{key}&per_page=50")
    return pick(json.loads(raw)["artifacts"], branch)


def plan(config: dict, requested: str, created: dict[str, str | None], now: datetime) -> list[str]:
    """Klucze regionów do importu. ``created``: data ostatniej poprawnej bazy każdego regionu."""
    keys = config["publish"]
    if requested.strip() == "wszystkie":
        return list(keys)
    if requested.strip():
        chosen = [key.strip() for key in requested.split(",") if key.strip()]
        unknown = [key for key in chosen if key not in keys]
        if unknown:
            raise SystemExit(f"Błąd: nieznane regiony: {', '.join(unknown)}. Dostępne: {', '.join(keys)}")
        return chosen
    def due(key: str) -> bool:
        days_ago = (now.isoweekday() - config["regions"][key]["weekday"]) % 7
        own_day = (now - timedelta(days=days_ago)).strftime("%Y-%m-%d")
        return days_ago == 0 or (created.get(key) or "") < own_day
    return [key for key in keys if due(key)]


def remaining(planned: list[str], artifacts: list[dict]) -> list[str]:
    """Kraje z planu bez bazy wśród artefaktów bieżącego uruchomienia (import nieudany)."""
    done = {a["name"] for a in artifacts if not a["expired"]}
    return [key for key in planned if f"region-{key}" not in done]


def overdue(created: dict[str, str], now: datetime) -> list[str]:
    """Regiony, których ostatnia poprawna baza jest starsza niż ALERT_DAYS."""
    limit = (now - timedelta(days=ALERT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [key for key, date in created.items() if date < limit]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["plan", "remaining", "fetch"])
    parser.add_argument("--config", default=str(osm_download.DEFAULT_CONFIG))
    parser.add_argument("--regions", default="", help="plan: puste (plan dnia), „wszystkie” albo klucze po przecinku; remaining: lista JSON z planu")
    parser.add_argument("--out", help="fetch: katalog na bazy (podkatalog na region)")
    parser.add_argument("--only", help="fetch: tylko ten region")
    parser.add_argument("--optional", action="store_true", help="fetch: brak bazy nie jest błędem")
    args = parser.parse_args(argv)
    config = json.loads(Path(args.config).read_text())
    repository, branch = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REF_NAME"]

    if args.command == "plan":
        artifacts = {key: newest(repository, key, branch) for key in config["publish"]}
        created = {key: artifact and artifact["created_at"] for key, artifact in artifacts.items()}
        print("regions=" + json.dumps(plan(config, args.regions, created, datetime.now(timezone.utc))))
        return 0

    if args.command == "remaining":
        raw = gh_api(f"repos/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}/artifacts?per_page=100")
        print("regions=" + json.dumps(remaining(json.loads(args.regions), json.loads(raw)["artifacts"])))
        return 0

    missing, created = [], {}
    for key in [args.only] if args.only else config["publish"]:
        artifact = newest(repository, key, branch)
        if artifact is None:
            missing.append(key)
            continue
        created[key] = artifact["created_at"]
        archive = zipfile.ZipFile(io.BytesIO(gh_api(f"repos/{repository}/actions/artifacts/{artifact['id']}/zip")))
        directory = Path(args.out) / key
        directory.mkdir(parents=True, exist_ok=True)
        (directory / DATABASE).write_bytes(archive.read(DATABASE))
        print(f"{key}: baza z {artifact['created_at']} ({artifact['workflow_run']['head_branch']})")
    if missing:
        print(f"Brak poprawnej bazy: {', '.join(missing)}")
        return 0 if args.optional else 1
    late = overdue(created, datetime.now(timezone.utc))
    if late and not args.only:
        print(f"Bazy starsze niż {ALERT_DAYS} dni: {', '.join(late)}")
    if not args.only and os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write(f"overdue={', '.join(late)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
