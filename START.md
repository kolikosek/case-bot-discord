# Jak zacząć na WispByte

1. Zatrzymaj bota i zrób kopię całego katalogu `data`. Zachowaj własny `.env` i `data/bot.sqlite3`.
2. Podmień całe katalogi `commands`, `utils`, `tests` oraz główne pliki z paczki, w tym `bot.py` i `requirements.txt`. Nie mieszaj nowego kodu ze starymi modułami. Nie kasuj bazy.
3. Ustaw **Python 3.13**, plik startowy **`bot.py`** i instalowanie pakietów z `requirements.txt`. Uruchamiaj jedną instancję bota.
4. W swoim `.env` zachowaj token i ustaw `DISCORD_GUILD_ID` na ID serwera oraz `DISCORD_SYNC_COMMANDS=true`. **Ponownie zainstaluj aktualny `requirements.txt`** — poprawka ciszy wymaga `davey==0.1.7` wraz z `discord.py==2.7.1`; poprzednie `davey==0.2.0` jest niezgodne. Zatrzymaj i uruchom proces ponownie. W logu sprawdź `music.voice.dependencies` i `compatible=True`. Domyślny dostawca Samplecut działa bez klucza API; opcjonalne ustawienia muzyki są w `.env.example`. Dla potwierdzeń ogłoszeń włącz istniejące `DISCORD_MEMBERS_INTENT=true` i Server Members Intent w Developer Portal.
5. Uruchom bota. Przy starcie zsynchronizuje komendy. `/help` otwiera wybór modułu i komendy z opisem oraz parametrami; `/config setup ekonomia:true skrzynki:true` włącza ekonomię i skrzynki, gdy były wyłączone.

Większość działań obsługują przyciski i formularze. Dokładne uprawnienia i ustawienia opisuje `README.md`.

## Nowe funkcje serwera

- Ustaw kanał zasad w `/config start`, kanał ekip i opcjonalną rolę w `/config gramy`, a miejsce głosowania w `/pomysl kanal`.
- `/start` otwiera przewodnik także bezpośrednio po weryfikacji. `/moje` pokazuje prywatne odnośniki do bieżących spraw.
- Gracze tworzą rekrutację do CS2 przez `/gramy` i zgłaszają pomysły przez `/pomysl dodaj`. Wydarzenia z zapisami otworzysz przez `/wydarzenia utworz`, jeśli masz uprawnienie **Zarządzanie serwerem**.
- Administrator publikuje zapisy przez `/turniej utworz`, edytuje turniej w `/turniej panel` i ustawia domyślną pulę map w `/turniej lista` → **Ustawienia serwera**. Instrukcja zapisów, veto i terminarza jest w `README.md`.

## Muzyka

1. Nadaj botowi **View Channel, Connect i Speak** na zwykłym kanale głosowym oraz dostęp do kanału tekstowego. WispByte musi pozwalać na połączenia głosowe UDP.
2. Wejdź na kanał głosowy. Użyj `/music link` z adresem YouTube lub bezpośrednim linkiem HTTPS do MP3, albo `/music plik` z załącznikiem MP3.
3. Używaj przycisków odtwarzacza lub `/music kolejka`, `/music pauza`, `/music wznow`, `/music pomin`, `/music stop` i `/music status`.

Domyślny Samplecut nie wymaga konta ani klucza API. Jego udokumentowane limity to **10 wywołań na 10 minut na IP** i materiał do **60 minut**; usługa nie gwarantuje dostępności każdego filmu. Lokalny MP3 jest usuwany po zakończeniu, pominięciu, zatrzymaniu lub błędzie. Kolejka nie przetrwa restartu. Domyślnie bot rozłącza się po 120 sekundach bezczynności. Instalację, ustawienia i rozwiązania problemów opisuje [MUZYKA_WISPBYTE.md](MUZYKA_WISPBYTE.md).

## Portfel, plecak i skrzynki

1. `/ekonomia` — dostajesz jednorazowo **1 000 monet** na tym serwerze. W jednym panelu są **Nagroda dzienna**, **Praca**, **Przelew**, **Ranking**, **Historia**, podgląd portfela gracza, **Sklep**, **Kasyno**, **Napady** i **Pożyczki**. Administrator ma też **Korektę salda**.
2. `/skrzynki lista` — wybierz jedną z **40 skrzynek**, korzystając z dwóch rozwijanych menu, sprawdź dropy i otwórz ją przyciskiem. Nowe kolekcje to m.in. ekonomiczna, pistoletowa, Szmaragd, Rubin, Szafir, Smoczy skarbiec i Legenda. `/skrzynki otworz` pozwala wskazać od 1 do 10 sztuk. Dziesięć najdroższych skrzynek kosztuje od **125 000 do 3 000 000 monet**. Zwalniająca animacja trwa około **10,6 sekundy**.
3. `/plecak` — przeglądaj strony i filtry, wybierz skina, zablokuj go lub sprzedaj. Każdy ma własny numer.
4. **Sprzedaj wszystko** obejmuje wszystkie strony plecaka i pomija zablokowane skiny. Przed sprzedażą pokazuje liczbę oraz wartość i prosi o potwierdzenie konkretnego zestawu. Nowo zdobyte przedmioty nie dołączają do tego potwierdzenia.

Waluta i skiny są wirtualne i osobne dla każdego serwera. Salda, przedmioty i wyniki przetrwają restart.

## Kontrakty, ulepszanie i sklep

`/warsztat` albo przyciski w `/plecak` otwierają kontrakty i ulepszanie. **Kontrakt** wymienia dokładnie 5 różnych odblokowanych skinów na jeden nowy. Jego wartość to 60/80/100/130/180% sumy wkładu, z szansami 20/30/25/20/5%. Przed potwierdzeniem zobaczysz dokładną pulę i informację, że wszystkie wskazane skiny zostaną zużyte.

**Ulepszanie** zużywa jednego skina i pozwala wybrać cel 1,5×/2×/3×/5×. Szansa wynosi 90% × wartość wkładu / wartość celu, zaokrąglona w dół do 0,01 punktu procentowego. Skin za 100 → cel za 200 to 45% szans. Sukces daje nowego skina, porażka zabiera wkład bez nagrody. Cel zaokrągla się w górę do całej monety. Blokady chronią przed zużyciem, a wynik zapisuje się przed około 6-sekundową animacją.

`/sklep` albo **Sklep** w portfelu pokazuje nagrody i rangi za monety. Administrator używa **Dodaj nagrodę** lub **Dodaj rangę**, wpisuje opis i cenę, a później może edytować lub wyłączać oferty. Nagrodę spoza automatycznej rangi wydaje administracja i potwierdza w **Nagrody do wydania**. Gracz ma numer zakupu i **Moje zakupy**.

Dla rang bot potrzebuje **Zarządzania rolami**, a jego najwyższa rola musi być ponad sprzedawaną rangą. Administrator konfigurujący ofertę może wybierać rangi poniżej własnej najwyższej roli; właściciel serwera ma wyjątek. Nie są dopuszczone role integracji, `@everyone` ani Administrator. Ranga jest nadawana automatycznie; posiadanie jej wcześniej nie pobiera monet. Oczekujące nadania przetrwają restart; pewna odmowa kończy się pojedynczym zwrotem, a niepewny błąd sieci ponownym sprawdzeniem rangi.

## Bitwy

Są tylko trzy komendy: `/skrzynki bitwy stworz`, `/skrzynki bitwy lista` i `/skrzynki bitwy historia`. Tworząc bitwę, wpisz np. `starter*3`, wybierz **1v1, 1v1v1, 1v1v1v1, 2v2, 3v3 lub 2v2v2** oraz jeden z ośmiu trybów: **Standard, Underdog, Terminal, Under Terminal, Point Rush, Crazy Rush, Jackpot lub Under Jackpot**.

**Point Rush** liczy wygrane rundy: najwyższa suma wartości dropów drużyny w rundzie daje jej 1 punkt. **Crazy Rush** przyznaje punkt za najniższą sumę w rundzie. W obu trybach wygrywa największa liczba punktów; łączna wartość skinów nie rozstrzyga. Remisujące w rundzie drużyny dostają po punkcie, a końcowy remis punktowy rozstrzyga zapisane losowanie. Panel pokazuje punkty po każdej rundzie.

**Jackpot** kończy się losowaniem: większa suma wartości dropów drużyny daje więcej procent szans. **Under Jackpot** daje więcej szans niższej sumie, według jej odwrotności. Dla wartości 100 i 300 szanse wynoszą odpowiednio **25%/75%** w Jackpot i **75%/25%** w Under Jackpot. Tak samo liczone są odwrotności przy trzech lub czterech drużynach. Panel pokazuje narastające szanse, a finał ma dodatkowe 3,8 sekundy animacji losowania. Nawet mniejsza szansa może wygrać całą pulę.

Do gry solo ustaw `boty:true` albo kliknij **Uzupełnij botami** w lobby, a potem **Start**. Lista drużyn służy do dołączania; pozostałe przyciski pozwalają opuścić lub anulować lobby, dodawać i usuwać boty oraz przeglądać rundy. Start i zarządzanie botami należą do organizatora lub administratora. Nagrody przypadające botom przepadają.

Animacja pokazuje kolejno dropy graczy i wyniki rund: około **1,2 sekundy wstępu + 6,9 sekundy na rundę**, zależnie także od odpowiedzi Discorda. Cała pierwotna pula trafia do zwycięskiej drużyny. Gdy całych skinów nie da się równo podzielić, bot dodaje osobne **skiny wyrównujące** do niższych udziałów. Przykład: 1 100 i 900 → dodatkowy skin wart 200 dla drugiego zwycięzcy → oboje po 1 100. Oryginalne dropy pozostają bez zmian; bonus powiększa łączną nagrodę. Można go sprzedać lub zablokować w plecaku.

## Napady

Wybierz **Napady** w `/ekonomia`, wskaż miejsce i potwierdź start. Jest osiem miejsc od Sklepu za **10 000 monet** z jednym zadaniem w 72 s po Skarbiec za **800 000 monet** z ośmioma zadaniami w 59 s. Łup trafia do portfela po wykonaniu wszystkich etapów. Koszt, plan, wypłatę i czas odnowienia widać przed startem.

## Kasyno i pożyczki

`/kasyno` otwiera prywatny panel dziesięciu gier. Nowe pozycje to **bakarat, keno, wyścigi i koło fortuny**. Możesz postawić **dowolną dodatnią, całkowitą kwotę od 1 monety**, na którą wystarcza saldo, albo wpisać `max`, `all` lub `wszystko`. Blackjack przyjmuje też nieparzyste stawki. Kasyno nie ma osobnego górnego limitu zakładu; bot zachowuje zabezpieczenie zakresu liczb bazy dla możliwej wypłaty i oczekujących zwrotów. Gry mają około **8,3 sekundy animacji**. Wszystkie mnożniki wypłat zawierają zwrot stawki, a ułamkowe monety są zaokrąglane w dół:

- **Blackjack:** wygrana 2×, remis 1×, naturalny blackjack 2,5×, zaokrąglone w dół przy nieparzystej stawce. As to 1 lub 11, krupier stoi na 17 także z miękkim asem. Dobieraj kartę lub wybierz Pas. Zapisana ręka wraca po otwarciu `/kasyno` po restarcie; po 5 minutach bez decyzji bot automatycznie wykonuje Pas. Jedna aktywna ręka blokuje inną grę.
- **Ruletka:** pola 0–36; kolor/parzystość 2×, pojedynczy numer 36×. Zero przegrywa zakłady na kolor i parzystość.
- **Automaty:** wygrywają trzy identyczne symbole: 🍒 10×, 🍋 15×, 🔔 20×, ⭐ 25×, 💎 30×. Każdy bęben ma pięć równych symboli.
- **Rzut monetą:** wybierz Orzeł lub Reszka; obie strony mają po 50% szans, trafienie wypłaca 2×.
- **Kości:** dwie kości; suma poniżej lub powyżej 7 wypłaca 2×, dokładnie 7 wypłaca 5×. Obstawiony warunek musi się zgadzać z sumą obu kości.
- **Plinko:** osiem losowych kroków w lewo/prawo i dziewięć pól: 5×, 2×, 1×, 0,5×, 0×, 0,5×, 1×, 2×, 5×. Środkowe pola wypadają częściej niż skrajne.

W `/ekonomia` wybierz **Pożyczki**: **100–5 000 monet**, stała opłata **10% zaokrąglona w górę**, termin **7 dni**. Możesz mieć jedną aktywną pożyczkę, a następną dostać po spłacie poprzedniej i co najmniej 24 godziny od jej przyznania. Spłacaj ręcznie część lub całość przyciskami. Po terminie opłata nie rośnie i nie ma automatycznego pobierania monet. Dług pozostaje po restarcie.

## Tickety i oceny graczy

Administrator dodaje kategorię przez `/ticket category` i publikuje `/ticket panel`. Przycisk **Nowe zgłoszenie** za każdym razem otwiera świeży prywatny wybór kategorii. Po zamknięciu ticketu można wybrać tę samą kategorię bez resetowania Discorda. Nadal obowiązuje limit otwartych zgłoszeń. Bot sam aktualizuje zapisane stare panele po starcie i ponawia odświeżanie co 5 minut, jeżeli ma dostęp do wiadomości.

Dla plusów i minusów utwórz kanał tekstowy, daj botowi dostęp, wysyłanie wiadomości, osadzanie linków, czytanie historii oraz **Zarządzanie kanałami (Manage Channels)** i **Zarządzanie uprawnieniami (Manage Permissions/Manage Roles)**. Wykonaj `/config oceny kanal:#oceny-graczy wlaczone:true`. Bot ustawi pisanie i wątki jako wyłączone dla zwykłych członków, zachowując widoczność kanału. Administratorzy nadal mają prawa wynikające z uprawnienia Administrator Discorda.

Administrator używa `/ocena gracz:osoba typ:Plus powod:opis` lub `typ:Minus`. Powód jest obowiązkowy. Bot publikuje ocenę, gracza, administratora, czas, powód i aktualny bilans. Oceny zapisują się w bazie. `/config oceny` pokazuje stan, `wlaczone:false` wstrzymuje publikowanie, a `wlaczone:true` po poprawieniu problemów wznawia oczekujące wpisy.

## Potwierdzanie ogłoszeń i automatyczne rangi

1. Włącz **Server Members Intent** w Discord Developer Portal → Bot, ustaw `DISCORD_MEMBERS_INTENT=true` na WispByte i zrestartuj bota. Bot musi pobrać pełną listę członków, a nie zgadywać z pamięci.
2. Daj botowi **Zarządzanie rolami** i umieść jego rolę powyżej rang, którymi ma zarządzać. Na kanale ogłoszenia potrzebuje widoczności, historii i dodawania reakcji; na kanale raportów widoczności, historii, wysyłania i osadzania linków.
3. Otwórz `/config odczyt`, kliknij **Przygotuj role postępu**, wybierz **Drabinkę rang** i **Zapisz i włącz**. Bot przygotuje Warn 1/3 i 2/3, Minus 1/3 i 2/3 oraz Plus 1/3 i 2/3. Możesz zamiast nich wybrać swoje role. Każdy oceniany członek powinien mieć rangę z drabinki. Drabinka ma co najmniej dwie rangi, uporządkowane według pozycji na serwerze; żadna nie może mieć Administratora.
4. Skopiuj link do wiadomości z kanału tekstowego lub ogłoszeniowego i użyj `/odczyt start wiadomosc:link kanal:#raporty emotka:✅`. W samym ogłoszeniu poinformuj o wymaganej reakcji. Opcjonalna `rola` ogranicza listę odbiorców. Lista jest zapisywana przy starcie, bez późniejszych nowych członków. Boty, właściciel i osoby z rangą nie niższą od bota są pomijane.

Po **24 h** bot oznacza osoby bez reakcji na kanale raportów i przypomina im na PV. Mają **2 h od próby wysłania przypomnienia**. Zablokowane PV nie zatrzymuje terminu; stan jest zapisany, a oznaczenie publiczne pozostaje powiadomieniem. Po dodatkowych 2 h bot sprawdza reakcje ponownie, nalicza konsekwencje i publikuje oznaczenie z wynikiem. Nieudana zmiana rangi pozostaje do ponowienia, bez podwójnego naliczania. Restart zachowuje postępy i terminy. Gdy nie można sprawdzić wiadomości lub reakcji, rozliczenie jest wstrzymane.

**3 warny → 1 minus; 3 minusy → degradacja o jedną rangę.** Plus od administratora usuwa najpierw jeden aktywny minus. Bez minusów daje postęp plusa; **3 plusy → awans o jedną rangę**, najwyżej do skonfigurowanej rangi bez Administratora. Trzeci krok zeruje dany licznik. Plus nie usuwa warnów, a minus nie zeruje wcześniejszych plusów. Bot zmienia wyłącznie role postępu i wskazaną drabinkę; na jej granicy zgłasza brak dalszej rangi. Historyczne sumy ocen pozostają dziennikiem, a wcześniejsze stare oceny nie są automatycznie przerabiane na zaległe awanse i kary.

`/odczyt lista` pokazuje stan i numery śledzonych ogłoszeń po pięć na stronę; użyj np. `strona:2` dla kolejnych. `/odczyt anuluj numer:ID` zatrzymuje dalsze konsekwencje, ale nie cofa już naliczonych wpisów. Kanał raportów powinien być widoczny dla odbiorców. Konfigurację samego kanału ocen nadal obsługuje `/config oceny`, a ręczne oceny dodaje `/ocena`.
## Giveawaye, logi i własny kanał głosowy

Giveawaye tworzy `/giveaway create` lub formularz `/giveaway form`. Przycisk **Uczestnicy** pokazuje aktualną listę. Zapisy, terminy, wyniki i przyciski są odzyskiwane po restarcie.

Administrator ustawia prywatny kanał przez `/config logs kanal:#logi-serwera` i nadaje botowi **View Audit Log**. Logi obejmują m.in. głos, edycje i usunięcia wiadomości oraz moderację, bez zwykłego wysyłania wiadomości. Pełne wymagania intentów i zasady dostępu są w README.

Administrator ustawia `/config voice kanal:wybrany_kanał kategoria:wybrana_kategoria wlaczone:true`. Po wejściu na ten kanał powstanie Twój pokój. Otwórz czat przy jego nazwie, aby zarządzać nim z panelu. Bot potrzebuje tworzenia i zarządzania kanałami, zarządzania uprawnieniami, przenoszenia członków oraz dostępu do czatu. Szczegóły są w README.

Po aktualizacji sprawdź drugą stronę katalogu, kontrakt i ulepszenie na tanich skinach oraz zakup skonfigurowanej nagrody i rangi. Sprawdź też sprzedaż z blokadą, bitwę z botami, punktację Rush, procenty Jackpot, sześć gier kasyna oraz stawki 1 i ponad 10 000 monet. Pożyczka, tickety, oceny i zachowanie danych po restarcie powinny nadal działać. Polecenie `python bot.py --check` sprawdza ładowanie kodu i migracje bez logowania na Discorda; działanie paneli na żywym serwerze wymaga osobnej próby.









