# radar-alert-data

Automatycznie generowana baza stacjonarnych fotoradarów i odcinkowych pomiarów prędkości (OPP)
w 27 krajach Unii Europejskiej dla prywatnej aplikacji iOS **Radar Alert**. Repozytorium zawiera wyłącznie narzędzia
importu, testy, konfigurację GitHub Actions, dokumentację i publiczne wydania bazy.
Kodu aplikacji iOS tu nie ma.

Baza zawiera też kamery na czerwone światło (relacje `enforcement=traffic_signals`) jako osobny typ urządzenia
`red_light_camera` w tabeli `device`. Nie są fotoradarami: `device_count` i `deviceCount` ich nie liczą, a wersje
aplikacji czytające tylko `speed_camera` ich nie widzą. Ich liczba jest w metadanych `red_light_count`, a kontrola jakości
pilnuje w każdym kraju, żeby nie spadła nagle.

Fotoradary, których nie ma jeszcze w OpenStreetMap, są w [`supplements.json`](supplements.json) (pole `source` podaje źródło,
w bazie mają `source = 'own'` i identyfikator `own-…`). Dopisuje je łączenie krajów, więc aktualizacje ich nie usuwają.
Wpis jest pomijany automatycznie, gdy do 250 m od niego jest w OSM fotoradar dla tego samego kierunku.

Dane: **© OpenStreetMap contributors**, ekstrakty krajów z [Geofabrik](https://download.geofabrik.de/)
albo — gdy Geofabrik jest niedostępny lub zbyt wolny — z [OpenStreetMap France](https://download.openstreetmap.fr/extracts/europe/)
(źródło każdego wydania jest zapisane w jego manifeście).
Baza jest udostępniana na licencji **ODbL 1.0** — szczegóły w [DATA_LICENSE.md](DATA_LICENSE.md).

## Jak to działa

1. Workflow [Generowanie bazy](.github/workflows/build-database.yml) uruchamia się codziennie o 04:17 UTC
   albo ręcznie: zakładka *Actions* → *Generowanie bazy* → *Run workflow* (pole `regions`: puste = plan dnia,
   `wszystkie` albo klucze krajów po przecinku). Zadanie **plan** wybiera kraje, które mają dziś swój dzień
   (`weekday` w `pipeline.json`), oraz zaległe: te, które nie mają bazy ze swojego ostatniego dnia (nieudany import wraca więc następnego dnia).
2. Zadanie **import** (bez sekretów, tylko odczyt repozytorium) działa po kolei dla każdego kraju:
   - uruchamia testy narzędzi,
   - **diagnostyka połączenia**: DNS (IPv4 i IPv6), połączenie TCP z każdym adresem serwera, nagłówki HTTP,
   - **suma kontrolna i wybór źródła** ([`Tools/osm_download.py`](Tools/osm_download.py)): rozwiązuje
     przekierowanie `poland-latest` → plik z datą, pobiera jego `.md5`, mierzy prędkość pobierania
     (pierwsze 16 MB) i wybiera pierwsze źródło z [`pipeline.json`](pipeline.json), które zmieści pobranie
     w połowie limitu czasu; źródło bez sumy kontrolnej nigdy nie jest używane,
   - **pobranie ekstraktu** (od 9 MB dla Malty do ok. 5–6 GB dla Niemiec i Francji) z postępem co 15 s (procent, MB, prędkość, pozostały czas),
     wznawianiem przerwanego transferu i kontrolą MD5 po każdej próbie,
   - **weryfikacja integralności**: ponownie MD5 i rozmiar, czytelny nagłówek PBF z datą danych,
   - **import fotoradarów**, **import OPP**, **generowanie SQLite** — trzy osobne kroki importera
     [`Tools/build_radar_db.py`](Tools/build_radar_db.py) z postępem każdego przebiegu po pliku,
   - **kontrola jakości kraju**: progi i porównanie z jego poprzednią bazą. Dopiero po niej baza zostaje
     artefaktem `region-<klucz>` (90 dni), z którego korzystają wydania do następnego importu.
3. Zadanie **build** pobiera najnowsze poprawne bazy wszystkich krajów ([`Tools/region_artifacts.py`](Tools/region_artifacts.py))
   i łączy je w jedną ([`Tools/merge_regions.py`](Tools/merge_regions.py)):
   - nieudany import kraju nie wstrzymuje wydania: zostaje jego poprzednia baza, a import jest ponawiany,
   - kraj bez żadnej bazy albo z danymi starszymi niż 45 dni wstrzymuje wydanie,
   - sprawdza bazę: integralność SQLite, schemat, wymagane tabele, metadane, współrzędne,
     geometrię OPP, zgodność liczby rekordów z metadanymi, wiek danych OSM i progi jakości,
   - porównuje **znormalizowaną treść rekordów** z ostatnim wydaniem (bez dat edycji w OSM
     i bez metadanych importu — sam hash pliku zmienia się przy każdym imporcie).
4. Zadanie **publish** działa tylko z gałęzi `main`, tylko po udanej kontroli i tylko wtedy,
   gdy dane się zmieniły. W środowisku `release` (z kluczem podpisującym) tworzy `manifest.json`,
   podpisuje go Ed25519, ponownie sprawdza całe wydanie tak jak aplikacja i publikuje nowe
   GitHub Release `data-<wersja>`. Istniejące wydania nigdy nie są nadpisywane.
5. Aplikacja co 7 dni (albo na żądanie) sprawdza najnowsze wydanie przez publiczne GitHub
   Releases API, weryfikuje podpis, rozmiar, SHA-256 i zawartość, po czym aktywuje bazę,
   gdy nie trwa monitorowanie ani pomiar.

Nieudane łączenie, kontrola lub publikacja kończy workflow błędem — nic nie jest publikowane, a ostatnie
poprawne wydanie zostaje bez zmian. Zadanie **notify** otwiera wtedy zgłoszenie
„Automatyczne generowanie bazy nie powiodło się” w *Issues* (powiadomienie GitHub do właściciela;
kolejne niepowodzenia dopisują komentarz), a pierwsze udane uruchomienie je zamyka.
Ręcznie anulowane uruchomienie nie wywołuje powiadomienia.
Sam nieudany import kraju (np. serwer z mapami odrzucił połączenie) nie otwiera zgłoszenia: jest ponawiany
do trzech razy tego samego dnia (po 5, 15 i 30 minutach, za każdym razem na nowej maszynie, bo serwery odrzucają
tylko część adresów GitHub), potem codziennie, i nie oznacza uruchomienia jako błędnego. Zgłoszenie pojawia się, gdy baza któregoś kraju ma ponad 12 dni.

## Limity czasu i pobieranie

Wszystkie wartości są w [`pipeline.json`](pipeline.json) (sekcje `network` i `processing`; źródła
i limit rozmiaru osobno dla każdego regionu w `regions`):

| Parametr | Wartość | Znaczenie |
|---|---|---|
| `connect_timeout_s` | 30 s | nawiązanie połączenia (TCP + TLS) ze wszystkimi adresami serwera łącznie |
| `checksum_timeout_s` | 60 s | całe pobranie pliku `.md5` (z przekierowaniami) |
| `stall_timeout_s` | 120 s | najdłuższy czas bez żadnych nowych danych w trakcie pobierania |
| `download_budget_s` | 20 min | łączny czas pobierania ekstraktu **wraz z ponowieniami i przerwami** |
| `attempts`, `retry_delays_s` | 3; 20 s, 60 s | liczba prób i rosnące przerwy między nimi |
| `ip_version` | `4` | runnery GitHub nie mają trasy IPv6 (tylko adres lokalny łącza) |
| `processing.budget_s` | 20 min | łączny czas trzech kroków importu (czas startu zapisany w katalogu roboczym) |
| zadanie `import` | 60 min | `timeout-minutes` importu jednego kraju |
| zadanie `build` | 15 min | łączenie krajów i kontrola jakości |

Przekroczenie limitu kończy krok jednoznacznym komunikatem (także jako adnotacja w podsumowaniu
uruchomienia), niekompletne pliki są usuwane, a podsumowanie uruchomienia pokazuje czas każdego etapu.
Ponowienie nie zeruje łącznego limitu.

**Dlaczego (diagnoza z 15.12.2026):** wcześniejsze uruchomienia kończyły się błędem
`[Errno 101] Network is unreachable`. Runnery GitHub nie mają trasy IPv6, a `urllib` przy wielu adresach
serwera zgłasza tylko błąd ostatniego (IPv6) — ukrywając, że w tym czasie serwery Geofabrik odrzucały też
połączenia IPv4 (`curl -4`: *Couldn't connect to server* po 0,7 s, zmiennie w czasie). Gdy połączenie się
udawało, Geofabrik wysyłał dane bardzo wolno (ok. 0,8 MB/s, czyli ok. 45 min na 2,1 GB) — stąd ponad
52 minuty kroku bez żadnego wpisu w logu (Python buforował wyjście). Zapasowe źródło OpenStreetMap France
pobierało ten sam region z runnera z prędkością ok. 23,6 MB/s.

**Inny kraj:** dodaj wpis w `regions` (źródła z adresami `.md5`, kod kraju), klucz regionu w `publish`
oraz progi kraju w `regions` pliku `quality.json`. Publikowane są wszystkie kraje UE z Wyspami
Kanaryjskimi, Maderą i Azorami, bez zamorskich departamentów Francji.
Importer odrzuca obiekty poza granicą kraju odczytaną z tego samego ekstraktu.
Zanim dodasz kraj, sprawdź jego przepisy o ostrzeganiu przed fotoradarami.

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
  "source": "OpenStreetMap — ekstrakty (PL, LT, …): Geofabrik (download.geofabrik.de)",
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
| `min_devices` | osobno dla kraju | Około 75% liczby z pierwszego importu (22.12.2026: 26 432 fotoradary w UE); 0 dla krajów z mniej niż 20 rekordami. Spadek poniżej ~75% oznacza raczej błąd importu (np. brak relacji granicy) niż rzeczywistość. |
| `min_sections` | osobno dla kraju | Jak wyżej (22.12.2026: 1065 zweryfikowanych OPP w UE, w tym 218 w Polsce). W Niemczech OSM ma 16 relacji, ale żadna nie ma kompletnej trasy, więc nie są używane. |
| `max_device_drop_percent` | 10 | Tygodniowe zmiany w OSM to pojedyncze urządzenia. Spadek o >10% w tydzień to prawie zawsze masowa edycja lub wandalizm. |
| `max_section_drop_percent` | 15 | OPP jest mniej, a jedna edycja relacji może unieważnić kilka odcinków — próg nieco luźniejszy. |
| `max_device_growth_percent`, `max_section_growth_percent` | 50 | Nagły wzrost zwykle oznacza błąd filtra granicy (urządzenia z krajów sąsiednich). |
| `max_region_age_days` | 45 | Najstarsze dane kraju w wydaniu (kraj, którego import długo się nie udaje). |
| `max_osm_age_days` | 10 | Wiek danych przy imporcie kraju. Oba źródła aktualizują ekstrakt codziennie. Starszy plik oznacza problem po stronie źródła. |
| `min_section_length_m` / `max_section_length_m` | 200 / 60000 | Te same granice co walidator OPP w importerze. |
| `max_database_bytes` | 20 MiB | Baza całej UE ma ok. 6,4 MB; aplikacja nie pobierze większego pliku. |
| `bounding_box` | osobno dla kraju | Prostokąt otaczający kraj; importer dodatkowo filtruje według granicy z OSM. |

Minimalne liczby, dopuszczalne spadki i wzrosty są sprawdzane **osobno dla każdego kraju** (w sumie ubytek
w Polsce byłby niewidoczny przy dużo większej liczbie urządzeń w Niemczech). Procentów nie liczymy, gdy
rekordów jest mniej niż `min_records_for_percent`. Kraj nie może zniknąć z bazy bez zmiany konfiguracji.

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
- Nieudane uruchomienie otwiera zgłoszenie w *Issues* (zadanie `notify`); dodatkowo GitHub wysyła
  e-mail o nieudanym uruchomieniu zgodnie z ustawieniami powiadomień konta.

## Koszty

Publiczne repozytorium korzysta ze standardowych runnerów GitHub (`ubuntu-24.04`: 4 CPU, 16 GB RAM,
14 GB SSD) bezpłatnie i bez limitu minut. Zadanie importu ma limit 45 minut. Wydania (kilka MB
tygodniowo) mieszczą się w darmowym hostingu GitHub Releases. Ekstrakty Geofabrik i OpenStreetMap France
są udostępniane bezpłatnie; workflow pobiera jeden plik raz w tygodniu, jednym połączeniem.

## Bezpieczeństwo

- Klucz prywatny jest wyłącznie sekretem `RADAR_SIGNING_KEY` środowiska `release`; workflow nigdy
  nie zapisuje go na dysk ani do logów. Szczegóły, kopia zapasowa i rotacja: [SECURITY.md](SECURITY.md).
- `GITHUB_TOKEN` ma domyślnie brak uprawnień; build — tylko odczyt, publish — zapis treści,
  notify — wyłącznie zgłoszenia (Issues).
- Ekstrakt jest pobierany wyłącznie przez HTTPS (także po przekierowaniach) i odrzucany bez zgodnej sumy MD5.
- Zewnętrzne akcje są przypięte do zweryfikowanych commitów (komentarz obok podaje wersję).
- Workflow generowania nie reaguje na pull requesty; testy PR działają bez sekretów.
- Zależności Python mają przypięte wersje i są instalowane wyłącznie z gotowych pakietów binarnych.

## Lokalnie

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s Tools -p "test_*.py"
.venv/bin/python Tools/build_radar_db.py --refresh          # pobiera ~2 GB, wynik w Tools/out/
.venv/bin/python Tools/osm_download.py diagnose --plan-dir /tmp/osm   # sama diagnostyka połączenia
.venv/bin/python Tools/release.py validate --db Tools/out/radars.sqlite --quality quality.json --summary Tools/out/summary.json
```

Importer jest wspólny z projektem aplikacji (tam w katalogu `Tools/`); źródłem prawdy dla
automatycznych wydań jest to repozytorium.
