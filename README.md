# radar-alert-data

Automatycznie generowana baza stacjonarnych fotoradarów i odcinkowych pomiarów prędkości (OPP)
w Polsce dla prywatnej aplikacji iOS **Radar Alert**. Repozytorium zawiera wyłącznie narzędzia
importu, testy, konfigurację GitHub Actions, dokumentację i publiczne wydania bazy.
Kodu aplikacji iOS tu nie ma.

Dane: **© OpenStreetMap contributors**, ekstrakt Polski z [Geofabrik](https://download.geofabrik.de/).
Baza jest udostępniana na licencji **ODbL 1.0** — szczegóły w [DATA_LICENSE.md](DATA_LICENSE.md).

## Jak to działa

1. Workflow [Generowanie bazy](.github/workflows/build-database.yml) uruchamia się raz w tygodniu
   (poniedziałek, 04:17 UTC) albo ręcznie: zakładka *Actions* → *Generowanie bazy* → *Run workflow*.
2. Zadanie **build** (bez sekretów, tylko odczyt repozytorium):
   - uruchamia testy narzędzi,
   - pobiera `poland-latest.osm.pbf` (ok. 2 GB) i sprawdza go sumą MD5 publikowaną przez Geofabrik,
   - uruchamia importer [`Tools/build_radar_db.py`](Tools/build_radar_db.py),
   - sprawdza bazę: integralność SQLite, schemat, wymagane tabele, metadane, współrzędne,
     geometrię OPP, zgodność liczby rekordów z metadanymi, wiek danych OSM i progi jakości,
   - porównuje **znormalizowaną treść rekordów** z ostatnim wydaniem (bez dat edycji w OSM
     i bez metadanych importu — sam hash pliku zmienia się przy każdym imporcie).
3. Zadanie **publish** działa tylko z gałęzi `main`, tylko po udanej kontroli i tylko wtedy,
   gdy dane się zmieniły. W środowisku `release` (z kluczem podpisującym) tworzy `manifest.json`,
   podpisuje go Ed25519, ponownie sprawdza całe wydanie tak jak aplikacja i publikuje nowe
   GitHub Release `data-<wersja>`. Istniejące wydania nigdy nie są nadpisywane.
4. Aplikacja co 7 dni (albo na żądanie) sprawdza najnowsze wydanie przez publiczne GitHub
   Releases API, weryfikuje podpis, rozmiar, SHA-256 i zawartość, po czym aktywuje bazę,
   gdy nie trwa monitorowanie ani pomiar.

Nieudany import lub kontrola kończy workflow błędem — nic nie jest publikowane, a ostatnie
poprawne wydanie zostaje bez zmian. GitHub wysyła wtedy e-mail do właściciela repozytorium.

## Wydanie

Każde wydanie zawiera trzy pliki:

| Plik | Zawartość |
|---|---|
| `radars.sqlite` | baza SQLite (schemat 2: `meta`, `device`, `section`) |
| `manifest.json` | opis wydania (poniżej) |
| `manifest.sig` | Base64 podpisu Ed25519 dokładnie bajtów pliku `manifest.json` |

```json
{
  "formatVersion": 1,
  "dataVersion": 20261215043512,
  "schemaVersion": 2,
  "minAppVersion": "1.0",
  "osmDataTimestamp": "2026-12-14T21:21:00Z",
  "generatedAt": "2026-12-15T04:35:12Z",
  "deviceCount": 612,
  "sectionCount": 218,
  "fileName": "radars.sqlite",
  "sizeBytes": 585728,
  "sha256": "…",
  "contentDigest": "…",
  "keyId": "radar-ed25519-…",
  "source": "OpenStreetMap — ekstrakt Polski z Geofabrik (download.geofabrik.de)",
  "license": "ODbL-1.0",
  "attribution": "© OpenStreetMap contributors"
}
```

`dataVersion` to chwila wygenerowania (UTC) zapisana jako `RRRRMMDDGGMMSS`; rośnie z każdym
wydaniem i służy aplikacji do odrzucania starszych baz (ochrona przed downgrade'em).
`contentDigest` to SHA-256 znormalizowanej treści rekordów.

Ręczna kontrola pobranego wydania:

```bash
python Tools/release.py verify --dir katalog_z_plikami_wydania --keys keys
```

## Progi kontroli jakości

Plik [`quality.json`](quality.json). Liczba fotoradarów nie musi rosnąć — urządzenia są
w OSM usuwane i scalane — dlatego progi dotyczą tylko zmian podejrzanie dużych.

| Próg | Wartość | Uzasadnienie |
|---|---|---|
| `min_devices` | 450 | Ostatni import: 612. Spadek poniżej ~75% oznacza raczej błąd importu (np. brak relacji granicy) niż rzeczywistość. |
| `min_sections` | 150 | Ostatni import: 218 zweryfikowanych OPP. |
| `max_device_drop_percent` | 10 | Tygodniowe zmiany w OSM to pojedyncze urządzenia. Spadek o >10% w tydzień to prawie zawsze masowa edycja lub wandalizm. |
| `max_section_drop_percent` | 15 | OPP jest mniej, a jedna edycja relacji może unieważnić kilka odcinków — próg nieco luźniejszy. |
| `max_device_growth_percent`, `max_section_growth_percent` | 50 | Nagły wzrost zwykle oznacza błąd filtra granicy (urządzenia z krajów sąsiednich). |
| `max_osm_age_days` | 10 | Geofabrik aktualizuje ekstrakt codziennie. Starszy plik oznacza problem po stronie źródła. |
| `min_section_length_m` / `max_section_length_m` | 200 / 60000 | Te same granice co walidator OPP w importerze. |
| `max_database_bytes` | 20 MiB | Obecna baza ma ok. 0,6 MB; aplikacja nie pobierze większego pliku. |
| `bounding_box` | 48,9–55,0° N, 14,0–24,3° E | Prostokąt otaczający Polskę; importer dodatkowo filtruje według granicy z OSM. |

Dodatkowo każde wydanie musi mieć dane OSM nie starsze niż poprzednie wydanie.

Jeśli spadek jest prawdziwy (np. zlikwidowano wiele fotoradarów), uruchom workflow ręcznie
z opcją **allow_drop**. Opcja **force_publish** publikuje bazę mimo braku zmian w danych
(np. po rotacji klucza).

## Harmonogram — ograniczenia GitHub

- GitHub **nie gwarantuje** uruchomienia o zadanej godzinie: przy dużym obciążeniu uruchomienia
  bywają opóźnione, a niektóre mogą zostać pominięte.
- W publicznym repozytorium GitHub **automatycznie wyłącza harmonogram po 60 dniach bez aktywności
  w repozytorium**. Każda publikacja nowej bazy dopisuje wiersz do [DATA_CHANGELOG.md](DATA_CHANGELOG.md)
  (commit z prawdziwą informacją o zmianach w danych), więc przy normalnym tempie zmian w OSM repozytorium
  pozostaje aktywne. Celowo **nie** robimy pustych commitów „podtrzymujących”.
- Jeśli dane nie zmienią się przez dłuższy czas lub harmonogram zostanie wyłączony:
  - aplikacja pokazuje w Ustawieniach ostrzeżenie, gdy dane OSM w bazie są starsze niż 30 dni — to jest
    główny sygnał, że trzeba zajrzeć do repozytorium;
  - zakładka *Actions* pokaże baner o wyłączonym workflow; włączenie: *Actions* → *Generowanie bazy* →
    *Enable workflow* albo `gh workflow enable build-database.yml --repo <właściciel>/radar-alert-data`;
  - po włączeniu warto od razu uruchomić workflow ręcznie (*Run workflow*).
- Nieudane uruchomienie (np. błąd importu) GitHub zgłasza e-mailem właścicielowi.

## Koszty

Publiczne repozytorium korzysta ze standardowych runnerów GitHub (`ubuntu-24.04`: 4 CPU, 16 GB RAM,
14 GB SSD) bezpłatnie i bez limitu minut. Pojedyncze zadanie może trwać do 6 godzin; import trwa
kilkanaście minut. Wydania (kilka MB tygodniowo) mieszczą się w darmowym hostingu GitHub Releases.
Ekstrakty Geofabrik są udostępniane bezpłatnie; workflow pobiera jeden plik raz w tygodniu.

## Bezpieczeństwo

- Klucz prywatny jest wyłącznie sekretem `RADAR_SIGNING_KEY` środowiska `release`; workflow nigdy
  nie zapisuje go na dysk ani do logów. Szczegóły, kopia zapasowa i rotacja: [SECURITY.md](SECURITY.md).
- `GITHUB_TOKEN` ma domyślnie brak uprawnień; build — tylko odczyt, publish — zapis treści.
- Zewnętrzne akcje są przypięte do zweryfikowanych commitów (komentarz obok podaje wersję).
- Workflow generowania nie reaguje na pull requesty; testy PR działają bez sekretów.
- Zależności Python mają przypięte wersje i są instalowane wyłącznie z gotowych pakietów binarnych.

## Lokalnie

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s Tools -p "test_*.py"
.venv/bin/python Tools/build_radar_db.py --refresh          # pobiera ~2 GB, wynik w Tools/out/
.venv/bin/python Tools/release.py validate --db Tools/out/radars.sqlite --quality quality.json --summary Tools/out/summary.json
```

Importer jest wspólny z projektem aplikacji (tam w katalogu `Tools/`); źródłem prawdy dla
automatycznych wydań jest to repozytorium.
