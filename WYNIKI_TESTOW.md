# Tickety i saldo sklepu — 10 listopada 2026

Odtworzono błąd starego tworzenia ticketu. Odmowa HTTP403 pozostawiała rezerwację creating bez kanału i blokowała limit kolejnego formularza. Trwały błąd zwalnia teraz rezerwację, a stare wpisy są uzgadniane przed ponowną próbą. Niepewny wynik po błędzie sieci odzyskuje kanał według znacznika. Kod pierwszego rzeczywistego błędu WispByte wymaga sprawdzenia w jego logu.

Generator uprawnień dodatkowo ustawiał bit MANAGE_ROLES w nadpisaniu kanału bota. Dokumentacja Discorda dopuszcza takie nadpisanie tylko administratorowi serwera. Usunięto bit i sprawdzono tworzenie przy samym Manage Channels w kategorii. Starsze kanały z tym nadpisaniem są rozpoznawane przy odzyskiwaniu. Źródło [Discord Create Guild Channel](https://docs.discord.com/developers/resources/guild#create-guild-channel).

Saldo sklepowe i zmiany jego kwalifikowanej części są zapisane w SQLite. Migracja odtwarza je z historii, a dodatnie korekty i przelewy zwiększają saldo ogólne. Zakup wymaga wystarczającego salda sklepowego. Refundy sklepu i anulowanie bitwy przywracają oryginalną kwalifikowaną część. Wygrane i sprzedaż skinów są sklasyfikowane jako zarobek.

Celowane testy przeszły. Obejmują naprawę starych rezerwacji ticketów, odmowę tworzenia, utracone potwierdzenie i równoległe formularze oraz saldo sklepu, odtworzenie historii, refundy, przelewy, anulowanie bitwy i równoczesne wydatki. bot.py --check ładuje wszystkie moduły. Próby wykonano lokalnie.

---
# Dłuższy czas na droższe napady — 9 listopada 2026

Nowe limity od Kasyna do Skarbca to 63, 62, 61, 60 i 59 sekund. Największa zmiana wynosi 15 sekund, czyli około 34%. Limity maleją w kolejności rosnącej ceny. Zapisane próby mają własny termin, a nowe korzystają z aktualnego katalogu.

Trzy testy napadów przeszły. Skarbiec ukończony po 50 sekundach wypłacił nagrodę jeden raz. Sprawdzono także wygasanie Banku po nowym terminie i zapis dawnej próby Muzeum.

---
# Rozbudowane napady — 9 listopada 2026

Katalog ma osiem miejsc. Wpisowe rośnie od 10 000 do 800 000 monet, liczba minigier od 1 do 8, a czas całej próby maleje od 72 do 44 sekund. Panel ma wybór miejsca, plan akcji, osobne potwierdzenie startu, pasek etapów i odczyt pozostałego czasu.

Trzy celowane testy przeszły. Sprawdzono przejście wszystkich etapów Skarbca po ponownym otwarciu bazy, jednokrotne rozliczenie, limit Banku oraz zgodność ze starszą próbą w Muzeum. Lokalna symulacja panelu potwierdziła bezpłatny wybór miejsca, pobranie kosztu dopiero przy starcie, układ siatki 3×3 i przejście do następnej minigry. Bot poprawnie ładuje moduły i komendy w trybie --check.

---
# Napady i rozbudowa kasyna — 9 listopada 2026

Panel Napady w /ekonomia zawiera sklep, muzeum i bank. Każde miejsce ma minigrę, animację, wpisowe, wypłatę i osobny czas odnowienia. Stan próby jest zapisywany w SQLite. Do /kasyno doszły bakarat, keno, wyścigi i koło fortuny, razem dziesięć gier.

Przeszło pięć celowanych testów. Obejmują wznowienie po ponownym otwarciu bazy, jednokrotną wypłatę, upływ czasu, rezerwę wypłaty, cztery nowe gry i limity paneli. Osobna symulacja z SQLite potwierdziła przejście przyciskami przez minigrę w Muzeum. Polecenie bot.py --check załadowało nowe moduły i 43 operacje w 13 głównych wpisach. Próby wykonano lokalnie.

---
# Katalog: dwa menu jednocześnie — 8 listopada 2026

Panel /skrzynki lista pokazuje jednocześnie 2 rozwijane menu po 20 skrzynek, uporządkowane rosnąco ceną. Usunięto przełączanie stron. Wybranie pozycji odświeża zaznaczenie obu menu i przyciski otwierają aktualnie wybraną skrzynkę.

Jeden wymagany test katalogu przeszedł: sprawdzono wszystkie 40 pozycji, brak duplikatów, limity komponentów Discorda, sortowanie, wybór eco i singularity z obu menu oraz przekazanie wyboru do otwierania. Nie powtarzano pozostałych testów. Nie testowano prawdziwego Discorda.

Po wgraniu całej paczki i restarcie wywołaj NOWE /skrzynki lista. Wcześniej wysłane wiadomości nie przebudują się automatycznie. Wgraj również commands/case_catalog.py, zawierający wszystkie 40 skrzynek, a nie tylko bot.py.

---
# Aktualizacja /help i 40 skrzynek — 8 listopada 2026

Dodano prywatne menu /help: kategoria → komenda → opis, użycie, parametry i wskazówki. Zastępuje /pomoc bez zwiększania liczby głównych komend. Dostępne pozycje uwzględniają moduły, administratora i organizatora giveawayów.

Dodano 10 skrzynek za 125 000–3 000 000 monet, każda droższa od wcześniejszej najdroższej (100 000). Razem 40 skrzynek, automatycznie dostępnych w katalogu, autouzupełnianiu i bitwach; nowe skiny korzystają ze wspólnego ekwipunku i warsztatu.

5/5 istotnych testów przeszło: 2 testy menu pomocy (widoczność, wybór, pola, paginacja, autor panelu), losowanie i ceny 40 skrzynek, obie strony katalogu i limity Discorda oraz zgodność katalogu z panelem bitwy. Początkowo fixture pomocy przekraczał limit 25 bezpośrednich dzieci grupy; poprawiono dane testowe i oba testy przeszły ponownie. bot.py --check potwierdził 16 rozszerzeń i 42 operacje w 13 głównych wpisach, w tym /help zamiast /pomoc. Nie uruchamiano pełnego zestawu ani prawdziwego bota na Discordzie.

Wgraj paczkę przy zatrzymanym bocie, zachowaj własne .env i data. Uruchom z DISCORD_SYNC_COMMANDS=true, aby zaktualizować listę poleceń. Poniżej zachowano wyniki wcześniejszej, niezależnej poprawki muzyki.

---
# Poprawka ciszy w muzyce — 8 listopada 2026

## Ustalony błąd

Poprzedni requirements.txt łączył discord.py==2.7.1 z davey==0.2.0. Z lokalnego kodu discord/gateway.py i discord/voice_state.py wynika, że ta wersja biblioteki Discord nie wywołuje nowych metod prepare_transition i execute_transition. Od davey 0.2 są one wymagane do prawidłowego przełączania kluczy DAVE. Potwierdza to [oficjalna instrukcja migracji](https://github.com/Snazzah/davey/wiki/Migrating-to-0.2.0).

Nowa paczka przypina **davey 0.1.7**, zgodne z dotychczasowym API. Kontrola wersji działa przed pobraniem pliku i połączeniem głosowym. Przy braku gotowości kluczy bot czeka do 10 sekund, a następnie wyświetla błąd. Status i logi pokazują wersje, gotowość DAVE i liczbę odczytanych pakietów Opus. Pozostałe moduły mogą działać także przy błędnych bibliotekach muzyki.

To potwierdzona niezgodność poprzedniej paczki, pasująca do zgłoszonej ciszy dla MP3 i YouTube u wszystkich słuchaczy. Nie odczytano jednak zainstalowanych bibliotek z WispByte i nie wykonano tam próby po aktualizacji. Log połączenia oraz zielona obwódka nie potwierdzają odszyfrowania audio przez klientów. Kod -9 przy zamykaniu FFmpeg nie jest samodzielnym dowodem przyczyny ciszy.

## Wyniki bieżącej próby

Środowisko: Windows, Python 3.13.18, discord.py 2.7.1, PyNaCl 1.5.0, **davey 0.1.7**, imageio-ffmpeg 0.8.1 i FFmpeg 9.0.2.

**12/12 istotnych testów przeszło:**

- 3 testy zgodności bibliotek i bezpiecznego raportu DAVE, w tym odrzucenie davey 0.2, oczekiwanie na klucze, timeout oraz prawidłowy protokół 0.
- 1 rzeczywista próba pełnego sygnału: wygenerowane MP3 → obecny silnik → wszystkie pakiety Opus → dekodowanie PCM. Wynik: **21 pakietów, 0,420 s, stereo 48 kHz, każdy pakiet 20 ms, RMS 1899,3/32768**. Audio nie jest ciszą. Wszystkie pakiety są identyczne z podstawowym FFmpegOpusAudio po odfiltrowaniu nagłówków.
- 6 testów istniejącego silnika: kolejka FIFO, równoczesne zgłoszenia, jeden właściciel głosu, przejście dalej po błędzie, pauza/wznowienie, skip, stop podczas pobierania, rozłączenie, zachowanie pliku przez cały czas odczytu i sprzątanie. Obejmują też rzeczywiste kodowanie MP3 do Opus.
- 2 testy panelu: limity embedów i ochrona podpisanych URL, kontrola serwera oraz potwierdzenie interakcji przed długim pobieraniem.

Wykonano:

```sh
python -m unittest tests.test_music_voice tests.test_music_audio_signal tests.test_music_engine tests.test_music_ui -v
python bot.py --check
python -m pip check
```

bot.py --check załadował 16 rozszerzeń i 42 operacje slash w 13 głównych wpisach. Nie łączył się z Discordem i korzystał z bazy w pamięci. pip check nie wykrył konfliktów. Nie uruchamiano ponownie pełnego zestawu testów innych modułów ani niezmienionego dostawcy pobierania. Niegroźne ostrzeżenie DeprecationWarning pochodzi z discord.utils; nie zatrzymało żadnej próby.

## Wcześniej potwierdzone pobieranie

Przed tą poprawką API Samplecut rzeczywiście pobrało 762 285 bajtów MP3 z publicznego filmu jNQXAC9IVRw, a FFmpeg potwierdził 19,01 s audio. Plik został usunięty po próbie. Drugi film został odrzucony jako niedostępny, dlatego nie oznacza to obsługi każdego adresu. YTMP3.GE sprawdzono tylko do odpowiedzi JSON z linkiem, bez pobierania audio. Kod tych dostawców w obecnej poprawce nie został zmieniony.

## Próba wymagana na Discordzie

Nie uruchamiano bota na tokenie użytkownika. Rzeczywiste odtwarzanie przez DAVE i UDP na WispByte pozostaje do sprawdzenia:

1. Zatrzymać bota i wgrać aktualną paczkę, zachowując .env oraz data.
2. Ponownie zainstalować requirements.txt, uruchomić proces i sprawdzić w logu wersje 2.7.1 / 0.1.7 / 1.5.0 oraz compatible=True.
3. Uruchomić krótki MP3 przez /music plik, sprawdzić /music status podczas odtwarzania i potwierdzić słyszalność u dwóch osób.
4. Sprawdzić link YouTube, dwa utwory w kolejce, skip i stop.

Jeżeli problem pozostanie, potrzebny jest aktualny /music status i logi music.voice.dependencies, music.voice.ready, music.play, music.track.end. Licznik pakietów potwierdza ich odczyt ze źródła, nie dotarcie do Discorda ani słyszalność. Instrukcja instalacji jest w MUZYKA_WISPBYTE.md.







