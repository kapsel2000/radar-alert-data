# Licencja danych

## Baza w wydaniach (`radars.sqlite`)

Plik `radars.sqlite` publikowany w GitHub Releases tego repozytorium jest **bazą pochodną**
(*Derivative Database*) bazy OpenStreetMap i jest udostępniany na licencji
**Open Data Commons Open Database License 1.0 (ODbL)**:
<https://opendatacommons.org/licenses/odbl/1-0/>.

**Atrybucja:** © OpenStreetMap contributors — <https://www.openstreetmap.org/copyright>

**Źródło:** codziennie aktualizowane ekstrakty Polski i Niemiec z danych OpenStreetMap, pobierane z jednego z dwóch
bezpłatnych serwerów (kolejność i adresy w `pipeline.json`; dostawca każdego wydania jest zapisany
w polu `source` jego `manifest.json` i w metadanych bazy `source_provider`, `source_url`):

- Geofabrik GmbH — `poland-latest.osm.pbf` i `germany-latest.osm.pbf` (<https://download.geofabrik.de/europe.html>),
- OpenStreetMap France — `poland.osm.pbf` i `germany.osm.pbf` (<https://download.openstreetmap.fr/extracts/europe/>),
  używany, gdy Geofabrik jest niedostępny albo zbyt wolny.

Żaden z dostawców nie jest autorem danych; dane pozostają © OpenStreetMap contributors (ODbL).

**Sposób wygenerowania:** baza powstaje automatycznie, bez ręcznych zmian, skryptem
[`Tools/build_radar_db.py`](Tools/build_radar_db.py) (z modułem `Tools/osm_sections.py`) uruchamianym
przez workflow [`.github/workflows/build-database.yml`](.github/workflows/build-database.yml):

- punkty `highway=speed_camera` i relacje `type=enforcement` (`enforcement=maxspeed`,
  `enforcement=average_speed`) z OSM,
- wyłącznie obiekty w granicach Polski i Niemiec (relacja granicy z tego samego ekstraktu),
- punkty bliżej niż 25 m są łączone w jedno urządzenie,
- kierunek i ograniczenie prędkości pochodzą wyłącznie z tagów i ról w OSM,
- odcinkowe pomiary są walidowane (ciągłość trasy, kierunek, długość) — status `verified`
  albo `incomplete`.

Do bazy nie są dodawane żadne dane spoza OpenStreetMap (w szczególności nie korzystamy
z danych Yanosika, Radarbota ani innych komercyjnych serwisów).

## Obowiązki przy dalszym wykorzystaniu

Jeśli publicznie używasz tej bazy albo udostępniasz ją dalej, ODbL wymaga m.in.:

1. **Atrybucji** — informacji „© OpenStreetMap contributors” i o licencji ODbL w miejscu,
   w którym użytkownik zwykle szuka takich informacji (aplikacja Radar Alert pokazuje ją w Ustawieniach).
2. **Udostępniania na tych samych warunkach** — bazę pochodną (np. zmodyfikowaną wersję `radars.sqlite`)
   udostępnianą publicznie trzeba oferować na licencji ODbL.
3. **Zachowania otwartości** — nie wolno ograniczać dostępu technicznymi zabezpieczeniami
   bez jednoczesnego udostępnienia wersji bez takich ograniczeń. Podpis cyfrowy wydań niczego nie
   ogranicza: pliki są publicznie dostępne do pobrania, a podpis służy wyłącznie do sprawdzenia
   ich pochodzenia.

To streszczenie nie zastępuje pełnego tekstu licencji.

## Zastrzeżenie

Dane mogą być niekompletne, nieaktualne lub błędne. Brak urządzenia w bazie nie oznacza,
że w danym miejscu nie ma fotoradaru ani pomiaru odcinkowego. Baza jest dostarczana
„tak jak jest”, bez jakichkolwiek gwarancji.

## Kod

Narzędzia w tym repozytorium (skrypty, testy, workflow) są objęte licencją z pliku [LICENSE](LICENSE).
