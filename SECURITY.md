# Klucz podpisujący wydania

Każde wydanie ma `manifest.sig` — podpis Ed25519 pliku `manifest.json`. Manifest zawiera
SHA-256 i rozmiar bazy, więc podpis chroni całe wydanie. Aplikacja zawiera klucz publiczny i odrzuca
wydania podpisane innym kluczem, zmienione lub uszkodzone.

## Gdzie jest klucz

| Element | Miejsce |
|---|---|
| Klucz publiczny | `keys/<keyId>.pub` (Base64, 32 bajty) oraz w kodzie aplikacji iOS |
| Klucz prywatny | sekret **`RADAR_SIGNING_KEY`** środowiska **`release`** w GitHub Actions |
| Kopia zapasowa klucza prywatnego | u właściciela, poza GitHub (np. menedżer haseł / pęk kluczy) |

Klucz prywatny nigdy nie trafia do repozytorium, logów ani artefaktów workflow. Workflow
przekazuje go narzędziu wyłącznie przez zmienną środowiskową kroku „Podpis Ed25519”; GitHub
maskuje go w logach. Środowisko `release` jest dostępne tylko dla gałęzi `main`, a workflow
publikacji nie uruchamia się dla pull requestów.

## Generowanie nowego klucza

Na zaufanym komputerze:

```bash
python Tools/release.py keygen --private-out ~/radar-signing-key.txt --public-dir keys
gh secret set RADAR_SIGNING_KEY --env release --repo <właściciel>/radar-alert-data < ~/radar-signing-key.txt
```

Następnie zrób kopię zapasową pliku `~/radar-signing-key.txt` w bezpiecznym miejscu i usuń plik
z dysku. Polecenie `keygen` wypisuje tylko dane publiczne.

## Rotacja (planowa wymiana klucza)

1. Wygeneruj nowy klucz (jak wyżej, ale jeszcze **bez** ustawiania sekretu).
2. Dodaj nowy klucz publiczny do aplikacji (lista zaufanych kluczy) obok starego i zainstaluj
   tę wersję aplikacji na iPhonie.
3. W repozytorium zamień plik w `keys/` na nowy klucz publiczny (workflow wymaga dokładnie jednego)
   i ustaw nowy sekret `RADAR_SIGNING_KEY`.
4. Uruchom workflow ręcznie z opcją **force_publish** i sprawdź aktualizację w aplikacji.
5. W kolejnej wersji aplikacji usuń stary klucz z listy zaufanych.

## Utrata klucza

Nowych wydań nie da się podpisać starym kluczem. Aplikacja **nadal działa** na ostatniej
pobranej bazie (oraz bazie fabrycznej), ale nie przyjmie nowych wydań, dopóki nie zainstalujesz
wersji aplikacji z nowym kluczem publicznym. Postępuj jak przy rotacji (kroki 1–4).

## Przejęcie klucza

Osoba z kluczem mogłaby podpisać fałszywą bazę, ale musiałaby też opublikować ją w tym
repozytorium (aplikacja pobiera wyłącznie z niego). Natychmiast:

1. usuń sekret `RADAR_SIGNING_KEY` i sprawdź dostęp do konta GitHub (hasło, 2FA, tokeny),
2. przejrzyj wydania i usuń podejrzane,
3. wygeneruj nowy klucz, usuń stary klucz publiczny z aplikacji (nie tylko dodaj nowy)
   i zainstaluj nową wersję aplikacji,
4. jeśli aplikacja zdążyła pobrać podejrzaną bazę: Ustawienia → Baza fotoradarów →
   „Przywróć poprzednią bazę”.

## Zgłaszanie problemów

Problemy z bezpieczeństwem zgłaszaj prywatnie (zakładka *Security* → *Report a vulnerability*),
nie w publicznym zgłoszeniu.
