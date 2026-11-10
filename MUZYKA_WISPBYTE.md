# Muzyka na WispByte

Bot korzysta z zewnętrznego API do przygotowania MP3 z linku YouTube, pobiera plik i odtwarza go na kanale głosowym. Domyślnym dostawcą jest Samplecut. Nie trzeba zakładać konta ani dodawać klucza API. Można również podać bezpośredni link HTTPS do MP3 lub załącznik MP3.

## Instalacja i pierwsze odtworzenie

**Poprawka ciszy z 8 listopada 2026:** poprzednia paczka zawierała niezgodny zestaw `discord.py==2.7.1` i `davey==0.2.0`. W nowej wersji wymagane jest **`davey==0.1.7`**. Samo podmienienie plików `.py` nie wymieni już zainstalowanych bibliotek. Zatrzymaj proces i pozwól hostingowi ponownie zainstalować aktualny `requirements.txt`.

1. Zatrzymaj bota. Zachowaj `.env` i wykonaj kopię katalogu `data` z bazą.
2. Wgraj całą aktualną paczkę, zastępując katalogi `commands`, `utils` i `tests`. Nie mieszaj nowych i starych modułów.
3. W WispByte otwórz **Startup**. Wybierz **Python 3.13**, plik startowy **`bot.py`**, a jako plik zależności **`requirements.txt`**, jeśli panel pokazuje takie pole. Umieść ten plik w głównym katalogu obok `bot.py`; standardowy start WispByte instaluje go przed uruchomieniem bota. Usuń z **Additional Python Packages** stare wpisy przypinające `davey==0.2.0`; korzystaj z wersji w paczce. Uruchamiaj jeden proces bota na token i bazę. Ustawienia opisuje [instrukcja WispByte](https://wispbyte.com/kb/startup-settings), a instalację pliku wymagań — [poradnik wdrożenia](https://wispbyte.com/how-to-host-discord-bot-wispbyte).
4. Zachowaj token, ustaw `DISCORD_GUILD_ID` i `DISCORD_SYNC_COMMANDS=true`. Dla domyślnej muzyki nie musisz dopisywać zmiennych `MUSIC_*`.
5. Na kanale głosowym nadaj botowi **View Channel, Connect i Speak**. Na kanale tekstowym potrzebuje widoczności, wysyłania wiadomości i osadzania linków. Wejdź na **zwykły kanał głosowy**, nie Stage.
6. Uruchom bota i wykonaj `/music link` z adresem YouTube. Przygotowanie pliku może zająć kilkadziesiąt sekund. Do sprawdzenia samego głosu możesz użyć `/music plik` z krótkim MP3.

Po uruchomieniu w logu ma pojawić się:

```text
music.voice.dependencies {'discord.py': '2.7.1', 'davey': '0.1.7', 'PyNaCl': '1.5.0'} compatible=True
```

Jeżeli nadal pojawia się `davey: 0.2.0` albo `compatible=False`, hosting nie zainstalował nowego pliku wymagań. Sprawdź ścieżkę tego pliku i wynik instalacji w logu. Nie usuwaj katalogu danych, bazy ani tokenu. Przy własnej komendzie startowej musi ona instalować wymagania przed uruchomieniem bota.

Jeżeli masz dostęp do prawdziwego terminala (pole wejściowe logu bota nie jest terminalem):

```sh
python -m pip install --no-cache-dir -r requirements.txt
python -m pip check
python bot.py --check
python -u bot.py
```

W pakietach znajdują się `discord.py[voice]`, PyNaCl, obsługa DAVE przez `davey` oraz FFmpeg dostarczany przez `imageio-ffmpeg`. Nie trzeba uruchamiać osobnego bota muzycznego, instalować lokalnej biblioteki Opus DLL ani `ffprobe`. Gdy hosting ma już własny FFmpeg, można wskazać go przez `FFMPEG_PATH`.

## Dlaczego bot mógł pokazywać mówienie bez dźwięku

`discord.py 2.7.1` korzysta ze starszego API DAVE: po otrzymaniu wiadomości MLS oczekuje automatycznego uaktualnienia kluczy. `davey 0.2.0` wymaga osobnych wywołań przygotowania i wykonania przejścia. Nie ma ich w tej wersji biblioteki Discord. Jest to potwierdzona niezgodność w poprzedniej paczce, opisana w [oficjalnej migracji davey](https://github.com/Snazzah/davey/wiki/Migrating-to-0.2.0). Zależności `discord.py` nie miały górnej granicy wersji `davey`, dlatego samo `pip check` nie wykrywa tego błędu.

Nowy zestaw przypina zgodne `davey 0.1.7`. Bot sprawdza wersje przed pobieraniem MP3 i połączeniem z kanałem, czeka na gotowość kluczy przed odtwarzaniem i zgłasza czytelny błąd zamiast uruchamiać odtwarzacz z niegotową sesją. DAVE pozostaje włączone, jeśli wynegocjuje je Discord.

Zielona obwódka oznacza aktywność odtwarzacza; sama nie potwierdza odszyfrowania audio przez słuchaczy. Komunikat o zabiciu procesu FFmpeg kodem `-9` podczas stopu lub rozłączenia również nie wskazuje samodzielnie źródła ciszy. Wersji bibliotek na Twoim hostingu nie odczytano, dlatego powiązanie tego konkretnego objawu z niezgodnością wymaga potwierdzenia po aktualizacji.

## Komendy i pliki tymczasowe

| Komenda | Działanie |
| --- | --- |
| `/music link` | Dodaje YouTube albo bezpośredni adres HTTPS do MP3. |
| `/music plik` | Dodaje załącznik MP3. |
| `/music kolejka` | Pokazuje oczekujące pozycje. |
| `/music pauza` | Wstrzymuje bieżące odtwarzanie. |
| `/music wznow` | Wznawia odtwarzanie. |
| `/music pomin` | Kończy bieżący utwór i przechodzi dalej. |
| `/music stop` | Kończy sesję, czyści kolejkę i rozłącza bota. |
| `/music status` | Pokazuje stan odtwarzacza i jego panel. |

Te same podstawowe działania są dostępne przyciskami odtwarzacza. Dla każdego serwera działa osobna kolejka. Bot odtwarza z lokalnego pliku; link dostawcy jest wykorzystywany do natychmiastowego pobrania, a nie przechowywany jako trwałe źródło.

Plik jest usuwany po zakończeniu, pominięciu, zatrzymaniu lub błędzie. Przy starcie bot sprząta pozostałości własnych plików tymczasowych po poprzedniej sesji. Nie umieszczaj własnych dokumentów w katalogu muzyki. Kolejka i bieżący utwór nie są wznawiane po restarcie. Domyślnie po 120 sekundach bezczynności bot opuszcza kanał.

## Ustawienia opcjonalne

Wartości ustawione w panelu hostingu mają pierwszeństwo przed `.env`.

| Zmienna | Domyślnie | Znaczenie |
| --- | --- | --- |
| `MUSIC_PROVIDER` | `samplecut` | Dostawca konwersji YouTube. |
| `MUSIC_MAX_MEDIA_MB` | `50` | Maksymalny rozmiar pobieranego MP3 w MB; najwyżej 250. |
| `MUSIC_MAX_MEDIA_SECONDS` | `3600` | Maksymalna długość materiału w sekundach; dostawca może mieć niższy limit. |
| `MUSIC_QUEUE_LIMIT` | `20` | Limit pozycji oczekujących w kolejce. |
| `MUSIC_IDLE_SECONDS` | `120` | Czas bezczynności przed rozłączeniem. |
| `MUSIC_TEMP_DIR` | `./data/music_tmp` | Katalog tymczasowych plików muzyki; bot musi mieć możliwość zapisu. |
| `FFMPEG_PATH` | puste | Opcjonalna ścieżka do FFmpeg. Bez niej bot szuka FFmpeg w systemie i korzysta z wersji dołączonej przez `imageio-ffmpeg`. |

Domyślny limit pliku 50 MB może odrzucić dłuższy utwór, mimo że mieści się on w limicie czasu dostawcy. Zwiększaj limit tylko przy wystarczającym miejscu na dysku; kolejka może przechowywać wiele pobranych plików.

## Dostawcy i ich ograniczenia

**Samplecut — domyślny.** [Dokumentacja dostawcy](https://samplecut.app/developers) opisuje `POST https://api.samplecut.app/v1/downloads`, JSON z `url`, `format: "mp3"` i `response: "url"` oraz odpowiedź z `download_url` i `expires_at`. API nie wymaga uwierzytelnienia. Udokumentowany limit wynosi **10 wywołań na 10 minut na adres IP**, długość źródła do **60 minut**, a link pobrania wygasa po około godzinie. Usługa działa bez gwarantowanego SLA. Bot pobiera plik zaraz po otrzymaniu linku. Te same zasady przedstawia [przewodnik API](https://samplecut.app/guides/free-audio-api).

Na hostingu współdzielonym limit IP może być wspólny z innymi użytkownikami. HTTP 429 oznacza czasowe wyczerpanie limitu; należy odczekać czas wskazany przez `Retry-After`. Utworzenie nowej komendy nie odnawia limitu. Filmy prywatne, usunięte, ograniczone wiekowo lub regionalnie mogą być niedostępne.

**YTMP3.GE — wyłącznie ręczny wybór.** Ustawienie `MUSIC_PROVIDER=ytmp3ge` wybiera alternatywę opisaną w [dokumentacji YTMP3.GE](https://ytmp3.ge/api/docs): `POST /api/convert`, dane formularza `youtube_url` i odpowiedź z `downloadUrl`. Dostawca deklaruje brak klucza i dziennego limitu, ale oznacza usługę jako przeznaczoną do użytku osobistego. Oceń jej warunki przed wybraniem. Bot nie przełącza się automatycznie między dostawcami po błędzie lub limicie.

**Konwersja Samplecut została sprawdzona na żywo.** Z krótkiego publicznego filmu użytego w dokumentacji usługi pobrano 762 285 bajtów MP3. Lokalny FFmpeg potwierdził 19,01 s audio, a plik został usunięty po próbie. Inny film testowy został odrzucony jako niedostępny, więc pojedyncza udana próba nie oznacza obsługi każdego linku. Alternatywne YTMP3.GE odpowiedziało poprawnym JSON z adresem pobierania; samego audio z tej alternatywy nie sprawdzano. Logowanie na Discorda, rzeczywisty głos i działanie z sieci WispByte pozostają próbą wdrożeniową; wyniki testów są w `WYNIKI_TESTOW.md`.

## Gdy nie słychać muzyki

- **Bot nie dołącza:** sprawdź View Channel i Connect oraz limit miejsc kanału. Użyj zwykłego kanału głosowego. WispByte musi zezwalać na połączenia głosowe UDP; przy blokadzie poproś obsługę hostingu o ich udostępnienie.
- **Bot dołącza, lecz milczy:** najpierw sprawdź w `/music status` wersje bibliotek: `discord.py 2.7.1`, `davey 0.1.7`, `PyNaCl 1.5.0`. Przy aktywnym odtwarzaniu sprawdź gotowość DAVE oraz licznik odczytanych pakietów. DAVE powinno mieć gotową sesję i szyfrowanie (chyba że serwer wynegocjował protokół 0). Licznik powinien rosnąć po ponownym wykonaniu statusu. Następnie sprawdź Speak i wyciszenie serwerowe. Nie zmieniaj dostawcy YouTube, jeżeli tak samo milczy własny MP3.
- **Brakuje PyNaCl, DAVE lub FFmpeg:** zatrzymaj bota, ponownie zainstaluj aktualny `requirements.txt` i uruchom go raz. Stare środowisko pakietów nie wystarczy. Przy własnym FFmpeg sprawdź `FFMPEG_PATH`.
- **Dostawca zwraca limit lub błąd:** odczekaj wskazany czas; spróbuj publicznego, krótkiego materiału. Możesz użyć załącznika MP3 albo bezpośredniego linku HTTPS do MP3. Nie każdy adres prowadzi do pliku — strona odtwarzacza lub strona z reklamami nie zastępuje bezpośredniego MP3.
- **Plik jest za duży lub za długi:** wybierz krótszy materiał albo dostosuj `MUSIC_MAX_MEDIA_MB` i `MUSIC_MAX_MEDIA_SECONDS` w granicach obsługiwanych przez dostawcę.
- **Nie widać `/music`:** pozostaw `DISCORD_SYNC_COMMANDS=true`, sprawdź `DISCORD_GUILD_ID`, uruchom bota ponownie i odśwież Discorda. Zaproszenie musi obejmować `applications.commands`.

Po wgraniu sprawdź kolejno: krótki MP3, link YouTube, dwa utwory w kolejce, pauzę i wznowienie, pominięcie, zatrzymanie oraz usunięcie lokalnych plików. `python bot.py --check` sprawdza ładowanie kodu i komend; nie potwierdza połączenia głosowego ani dostępności zewnętrznego dostawcy.

Próba potwierdzająca tę poprawkę: zatrzymaj bota, wgraj paczkę, zainstaluj wymagania i uruchom go ponownie. Sprawdź `compatible=True` w logu. Na zwykłym kanale uruchom `/music plik` z krótkim, sprawnym MP3. W trakcie odtwarzania wykonaj `/music status` i potwierdź dźwięk także u drugiej osoby. Następnie sprawdź `/music link`. Jeżeli nadal jest cisza, zachowaj status i linie `music.voice.dependencies`, `music.voice.ready`, `music.play`, `music.track.end` oraz ewentualne błędy; nie przesyłaj tokenu ani całego `.env`. Rosnący licznik Opus potwierdza odczyt audio, ale nie dostarczenie ani odszyfrowanie pakietów przez klienta Discord.
