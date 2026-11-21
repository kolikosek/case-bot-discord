# Bot Discord — ekonomia, skrzynki, bitwy i muzyka

Kompletny bot w Pythonie 3.13 z ekonomią serwerową, 40 skrzynkami, kolekcją skinów, kontraktami, ulepszaniem, sklepem, bitwami na skrzynki, kasynem, pożyczkami, ocenami graczy, muzyką, własnymi kanałami głosowymi, giveawayami, ticketami i logami. Wszystkie konta i przedmioty są wirtualne i przypisane do konkretnego serwera. Portfele, ekwipunki, wyniki i lobby zapisują się w SQLite.

## Uruchomienie na WispByte

1. Zatrzymaj bota. Zachowaj swój `.env` i cały katalog `data`, szczególnie `data/bot.sqlite3`. Zrób kopię bazy przy wyłączonym bocie.
2. Podmień **całe** katalogi `commands`, `utils` i `tests` na te z paczki. Nie łącz ich ze starymi wersjami. W głównym katalogu wgraj `bot.py`, `requirements.txt` i dokumentację. Nowa instalacja wymaga tylko plików tej paczki oraz własnego `.env` i danych.
3. Wybierz Python 3.13 i plik startowy `bot.py`. Włącz instalację `requirements.txt` w standardowym poleceniu startowym hostingu. Bot działa jako jeden proces Python.
4. W istniejącym `.env` ustaw `TOKEN`, `DISCORD_GUILD_ID` i `DISCORD_SYNC_COMMANDS=true`. Przykład znajduje się w `.env.example` oraz `_env.example`. Wartości w ustawieniach hostingu mają pierwszeństwo przed `.env`. `DEBUG_TOKEN`, `TOKEN`, `DISCORD_TOKEN` są odczytywane w tej kolejności.
5. Uruchom bota. Aktualne komendy synchronizują się przy starcie. Domyślnie ekonomia i skrzynki są włączone. `/config setup ekonomia:true skrzynki:true` włącza je na wybranym serwerze, a `/help` pokazuje komendy.

```sh
python -m pip install -r requirements.txt
python bot.py --check
python -u bot.py
```

Uruchamiaj jedną instancję na token i bazę. Domyślna baza to `data/bot.sqlite3`, można zmienić ją przez `BOT_DB_PATH`. Migracja zachowuje istniejące giveawaye, tickety, ustawienia i logi, a nowe tabele dodaje obok nich. Nie usuwaj bazy przy aktualizacji.

Ta aktualizacja wymaga ponownej instalacji aktualnego `requirements.txt`, również przy istniejącym bocie: dochodzą pakiety obsługi głosu i FFmpeg. Muzyka domyślnie używa Samplecut bez klucza API; zmienne `MUSIC_*` są opcjonalne i opisane w [MUZYKA_WISPBYTE.md](MUZYKA_WISPBYTE.md). Potwierdzanie ogłoszeń wymaga włączenia istniejącego `DISCORD_MEMBERS_INTENT=true` i Server Members Intent w Developer Portal. Migracje uruchamiają się automatycznie i zachowują salda, historię oraz aktywne rozdania blackjacka. Kasyno, sklep i pożyczki korzystają z włączonej ekonomii, a bitwy, plecak i warsztat z modułu skrzynek.

## Uprawnienia i komendy

Zaproś bota z zakresami `bot` oraz `applications.commands`. Do paneli potrzebuje View Channel, Send Messages, Embed Links i Read Message History. Do ticketów również Manage Channels, Manage Roles i Attach Files na kanale archiwum. Logi moderacji wymagają View Audit Log. Dla transkryptów włącz Message Content Intent, dla dołączeń członków Server Members Intent oraz `DISCORD_MEMBERS_INTENT=true`.

Komendy są zebrane w grupach i dostępne w `/help`. Pozostałe działania obsługują przyciski i formularze. Przy starcie bot synchronizuje komendy. Pozostaw `DISCORD_SYNC_COMMANDS=true`, aby zobaczyć nowe po aktualizacji.

| Moduł | Komendy |
| --- | --- |
| Ekonomia | `/ekonomia` — portfel i przyciski nagrody dziennej, pracy, przelewu, rankingu, historii, sklepu, kasyna i pożyczek; opcjonalnie `gracz` |
| Korekty monet | **Korekta salda** w panelu `/ekonomia` — tylko administrator; dodatnia kwota dodaje, ujemna odejmuje |
| Skrzynki | `/skrzynki lista`, `/skrzynki otworz` — podgląd dropów i pozostałe działania w panelu |
| Ekwipunek | `/plecak` — strony, filtry, podgląd, sprzedaż, blokady, statystyki i **Sprzedaj wszystko** |
| Kontrakty i ulepszanie | `/warsztat` — jeden panel; dostępny także przyciskami w plecaku |
| Sklep | `/sklep` — nagrody i rangi za monety; administrator konfiguruje oferty przyciskami |
| Bitwy | `/skrzynki bitwy stworz`, `/skrzynki bitwy lista`, `/skrzynki bitwy historia` — dołączanie i zarządzanie przyciskami |
| Kasyno | `/kasyno` — dziesięć gier w prywatnym panelu |
| Napady | `/ekonomia` → **Napady** — osiem miejsc z minigrami i łupem w monetach |
| Oceny graczy | `/ocena gracz:osoba typ:Plus powod:tekst` lub `typ:Minus` — tylko administrator |
| Potwierdzenia ogłoszeń | `/odczyt start`, `/odczyt lista`, `/odczyt sprawdz`, `/odczyt anuluj` — tylko administrator |
| Przewodnik i pulpit | `/start` — zasady, ekipy, pomoc i ustawienia powiadomień. `/moje` — prywatna lista Twoich zgłoszeń, bitew w poczekalni i ogłoszeń do potwierdzenia |
| Ekipy CS2 | `/gramy` — utwórz kartę ekipy lub otwórz ustawienia powiadomień. `/config gramy` — kanał i rola powiadomień |
| Kalendarz | `/wydarzenia lista`, `/wydarzenia utworz`, `/wydarzenia odwolaj` — zapisy i lista rezerwowa z karty wydarzenia |
| Turnieje | `/turniej utworz`, `/turniej lista`, `/turniej panel` i `/veto` |
| Pomysły | `/pomysl dodaj` — publikacja i głosy. `/pomysl kanal` oraz `/pomysl status` — administracja |
| Muzyka | `/music link`, `/music plik`, `/music kolejka`, `/music pauza`, `/music wznow`, `/music pomin`, `/music stop`, `/music status` — także przyciski odtwarzacza |
| Ustawienia | `/config setup`, `/config show`, `/config logs`, `/config voice`, `/config oceny`, `/config odczyt`, `/config weryfikacja` — administrator |

Panel plecaka ma strony, filtry wszystkich/zablokowanych/odblokowanych skinów, wybór skina oraz przyciski sprzedaży, blokady i warsztatu. **Sprzedaj wszystko** obejmuje odblokowane przedmioty ze wszystkich stron, niezależnie od bieżącego filtra. Najpierw pokazuje liczbę i sumę oraz wymaga potwierdzenia. Katalog 40 skrzynek pokazuje od razu dwa rozwijane menu po 20 pozycji, posortowanych ceną i pozwala otwierać 1/3/5 sztuk. Po otwarciu można sprzedać tylko te dropy, zablokować najlepszy lub otworzyć ponownie. Prywatne panele należą do osoby, która je otworzyła. Panel bitwy jest publiczny.

`/help` otwiera prywatny przewodnik. Wybierz moduł i komendę lub kliknij **Szukaj komendy**, żeby przefiltrować wyniki po nazwie albo opisie. Menu uwzględnia uprawnienia i włączone moduły serwera.

Katalog skrzynek podaje koszt całej serii i szansę na drop wart co najmniej tyle, ile kosztuje otwarcie. Plecak można sortować według ceny, a lobby pokazuje wolne miejsca w drużynach. Kasyno umożliwia ponowienie zakładu po potwierdzeniu stawki, a w historii napadów widać koszt i wynik netto.

Portfel ma filtry historii, a pożyczki pokazują pełną kwotę do spłaty przed potwierdzeniem. Warsztat pozwala wybrać skiny i mnożnik w menu. W `/music kolejka` można usunąć własny oczekujący utwór. Użytkownicy z uprawnieniem **Zarządzanie serwerem** mogą usunąć dowolny oczekujący utwór.

## Weryfikacja członków

Użyj `/config weryfikacja` z kanałem w polu `kanal` i zwykłą rolą w polu `rola`. Bot opublikuje panel, a kliknięcie przycisku nada skonfigurowaną rolę. Możesz zmienić `tytul`, `opis` i tekst pola `przycisk`. Wywołanie bez pól pokazuje stan. `wlaczone:false` wyłącza nadawanie roli, a `wlaczone:true` wznawia weryfikację z zapisanymi ustawieniami. Konfiguracja i przycisk działają po restarcie.

Bot potrzebuje uprawnienia **Zarządzanie rolami**, roli wyżej od nadawanej oraz możliwości wysyłania wiadomości z embedami na wybranym kanale. Udostępnij kanał weryfikacji nowym członkom. Jeśli rola ma odblokować resztę serwera, ustaw jej dostęp w uprawnieniach kanałów Discorda.

## Przewodnik, ekipy i kalendarz

- Po weryfikacji bot pokazuje przycisk do przewodnika. `/start` otwiera ten sam panel. Wybierz kanał zasad przez `/config start kanal_zasad:#zasady` albo ustaw go w Discordzie. `/moje` pokazuje prywatne odnośniki do otwartych zgłoszeń, bitew w poczekalni i ogłoszeń z oczekującą reakcją.
- `/config gramy kanal:#szukam-ekipy rola:@Powiadomienia-CS2` ustawia miejsce publikacji i opcjonalną rolę. Użyj osobnej roli bez dodatkowych dostępów. Bot potrzebuje **Zarządzania rolami**, pozycji wyżej na liście ról i możliwości wzmiankowania tej roli w kanale ekip. Członkowie zapisują się na powiadomienia w `/start` lub `/gramy` bez opcji. Bez ustawionego kanału bot publikuje karty w kanale użycia komendy.
- Przykład rekrutacji to `/gramy tryb:Premier miejsca:3 za_minut:30`. Po zapełnieniu składu dołączanie się zamyka. Gdy ktoś się wypisze, miejsce jest ponownie dostępne. Przycisk **Pokój głosowy** prowadzi do pokoju organizatora lub wskazuje kanał wejściowy z `/config voice`. Organizator udostępnia prywatny pokój przez jego panel.
- Osoba z uprawnieniem **Zarządzanie serwerem** tworzy wydarzenie przez `/wydarzenia utworz`. Podaj termin względny, np. `2h`, albo pełną datę z przesunięciem strefy, np. `2027-01-15T20:00:00+01:00`. `/wydarzenia lista` pokazuje karty dostępne dla danej osoby. Gdy zwolni się miejsce, bot zapisuje pierwszą osobę z rezerwy i próbuje ją powiadomić. Zapisani dostają przypomnienie na PV około 15 min przed startem, jeśli przyjmują wiadomości od bota.
- Ustaw tekstowy kanał pomysłów lub forum bez wymaganych tagów przez `/pomysl kanal`. Członkowie publikują przez `/pomysl dodaj` i mogą zmienić lub wycofać głos. Administrator używa `/pomysl status`, wybierając status i podając powód. Wdrożenie lub odrzucenie zamyka głosowanie.

## Turnieje CS2

Samodzielne veto map bez turnieju uruchamia administrator komendą `/veto`. Wybierz serię BO1/BO3/BO5 oraz kapitanów stron A i B. Domyślnie bot użyje puli map serwera; pole `mapy` pozwala podać własną listę oddzieloną przecinkami. Kapitanowie na zmianę banują mapy, a następnie wybierają kolejność. Panel zapisuje stan w bazie i działa po restarcie.

1. Domyślną pulę map i kategorię głosową ustawisz w `/turniej lista` → **Ustawienia serwera**. Pula może zawierać np. Mirage, Inferno, Nuke, Ancient, Dust II, Anubis i Train. BO1, BO3 i BO5 wymagają odpowiednio co najmniej 1, 3 i 5 map.
2. `/turniej utworz` publikuje zapisy na wybranym kanale. Wybierz **1v1–5v5** i **BO1/BO3/BO5**. Godziny można podać jako np. `3h` lub `2027-01-15T20:00+01:00`. Przykład pól to `nazwa:Puchar tryb:2v2 format:BO3 start:3h zapisy_do:2h druzyny:8`. Limit to 32 drużyny. Nowa drabinka planuje do dwóch meczów na ten sam termin. Bloki są oddalone domyślnie o 45, 120 lub 180 minut zależnie od długości serii. Opcja `odstep_min` pozwala ustawić własny odstęp.
3. Gracze klikają **Moja drużyna**. W 1v1 zapisują się sami. W pozostałych formatach kapitan nazywa drużynę i wybiera zawodników do zaproszenia. Zaproszony akceptuje lub odrzuca zaproszenie na PV. Do drabinki trafiają kompletne drużyny.
4. **Informacje** na publicznej karcie pokazują opis, terminy, mapy, drużyny i podium. W menu wybierz drużynę, aby zobaczyć graczy i kapitana. Przy ponad 20 drużynach są dwa menu. Ten sam podgląd otworzysz przez `/turniej panel` lub wybór turnieju w `/turniej lista`. Przy nieparzystej liczbie pełnych drużyn bot po zapisach publikuje ogłoszenie **Rozpocznij losowanie**. Po kliknięciu przez administratora ogłoszenie pokazuje wolne losy i odnośnik do drabinki. Administrator ma też przyciski **Zamknij zapisy**, **Zmień termin** wybranego meczu oraz **Zamień drużyny** przed pierwszym meczem.
5. **Edytuj turniej** zmienia nazwę i opis w aktywnym turnieju. Przed pierwszym meczem zmienisz datę startu z przesunięciem terminarza o ten sam czas. Gdy zapisy są otwarte, możesz zmienić ich termin i limit drużyn. Przez **Format i mapy** ustawisz format BO, pulę i mecz o brąz przed pierwszym meczem. Przykładowe formaty rund to `r1=BO1,polfinal=BO3,final=BO5,braz=BO3`. Nazwy etapów mają pierwszeństwo przed numerem rundy.
6. Około 10 minut przed meczem bot wysyła kapitanom przycisk **Gotowi** na PV i publikuje kartę zapasową na kanale turnieju. Przy auto-starcie mecz rusza po obu potwierdzeniach, gdy nadejdzie jego termin i jest wolne miejsce. Jeden turniej może mieć dwa aktywne mecze, licząc veto. Administrator wybiera konkretne spotkanie w panelu i może otworzyć gotowość, przesunąć termin albo przyznać walkower.
7. Uczestnicy otwierają własne prywatne lobby z `/turniej panel`. Administrator wybiera aktywny mecz w panelu i używa **Dane połączenia**, aby przekazać dane w wątku. Po wyniku bot sprząta lobby zakończonego meczu.
8. Kapitanowie na zmianę banują i wybierają mapy. Menu **Sędzia** jest dla administratora spoza obu drużyn. Administrator zapisuje rundy i zatwierdza wyniki map. Zatwierdzenie serii aktualizuje drabinkę, a po rozegraniu odpowiednich meczów bot pokazuje podium.

Prywatne lobby wymaga na kanale turnieju uprawnień **Tworzenie prywatnych wątków**, **Zarządzanie wątkami**, **Wysyłanie wiadomości we wątkach**, **Osadzanie linków** i **Czytanie historii**. Kategorię głosową wybierzesz w **Ustawieniach serwera** na liście turniejów. Daj w niej botowi **Zarządzanie kanałami**, **Zarządzanie rolami**, **Połącz** i **Mów**. Przy braku uprawnień do prywatnego wątku zwykła karta meczu może pozostać na kanale turnieju. Dane połączenia są przyjmowane tylko dla prywatnego lobby.

## Muzyka na kanale głosowym

Wejdź na zwykły kanał głosowy i użyj `/music link`, podając adres YouTube albo bezpośredni adres HTTPS do MP3. `/music plik` przyjmuje załącznik MP3. Bot pobiera plik, odtwarza go na Twoim kanale i usuwa lokalną kopię po zakończeniu, pominięciu, zatrzymaniu lub błędzie. Kolejne pozycje trafiają do kolejki. Panel i komendy pozwalają wstrzymać, wznowić, pominąć utwór, wyświetlić kolejkę i zakończyć sesję.

Bot potrzebuje **View Channel, Connect i Speak**, dostępu do kanału tekstowego oraz połączeń głosowych UDP z hostingu. Domyślny dostawca [Samplecut](https://samplecut.app/developers) deklaruje bezpłatne API bez klucza, **10 wywołań na 10 minut na adres IP** i źródła do **60 minut**. Hosting ze współdzielonym adresem IP może dzielić ten limit z innymi użytkownikami. Dostępność konkretnego filmu i samej usługi nie jest gwarantowana. Szczegóły konfiguracji, ograniczeń i diagnostyki zawiera [MUZYKA_WISPBYTE.md](MUZYKA_WISPBYTE.md).

## Ekonomia

Pierwsze użycie konta daje **1 000 monet**. Otwórz `/ekonomia` i używaj przycisków. **Nagroda dzienna** działa co 24 godziny, daje 500 monet na początku, a regularna seria podnosi nagrodę o 50 dziennie do 800. Przerwa ponad 48 godzin zeruje serię. **Praca** daje od 75 do 175 monet raz na godzinę.

Przelewy nie mają opłaty i działają między graczami tego samego serwera. Nie można przesłać monet sobie ani botowi. Ranking uwzględnia dostępne saldo. Portfel osobno pokazuje wartość skinów i wpisowe zarezerwowane w lobby. Historia zapisuje kwoty, czas i wykonawcę korekty administracyjnej.

Otwieranie, przelewy, sprzedaż i nagrody są transakcjami. Ponowienie tej samej interakcji nie nalicza ponownie monet lub skinów. Brak środków anuluje całą operację. Blokada skina chroni sprzedaż pojedynczą i zbiorczą. Sprzedaż zbiorcza wymaga potwierdzenia konkretnego zestawu; nowo zdobyte przedmioty nie zostają do niego dopisane.

### Sklep z nagrodami i rangami

Portfel i sklep pokazują **Dostępne w sklepie**. Ta kwota uwzględnia zarobione monety. Przelewy oraz dodatnie korekty administracji zwiększają saldo ogólne. Przy pierwszym uruchomieniu tej wersji bot odtwarza saldo sklepowe z historii operacji. Zwroty zakupu i wpisowego bitew przywracają właściwy rodzaj monet. Zwykłe wydatki wykorzystują najpierw część przelewową i administracyjną.

Wygrane w kasynie, łupy z napadów i sprzedaż skinów są traktowane jako zarobek. Ta reguła klasyfikuje wpływy do portfela.

`/sklep` albo przycisk **Sklep** w `/ekonomia` otwiera oferty na tym serwerze. Gracz wybiera ofertę, sprawdza opis i cenę, a potem potwierdza zakup. **Moje zakupy** pokazuje zapisane potwierdzenia oraz stan realizacji. Edycja lub wyłączenie oferty unieważnia stare potwierdzenie, więc zakup wymaga odświeżenia aktualnych warunków.

Administrator konfiguruje sklep w tym samym panelu:

1. **Dodaj nagrodę** — wpisz nazwę, opis, cenę oraz dokładną nagrodę i sposób odbioru u administracji. Po zakupie monety są pobierane, a gracz dostaje zapisany numer zakupu. Nagrodę wydaje administrator, który oznacza ją jako zrealizowaną w **Nagrody do wydania**. Bot sam nie realizuje nagród spoza Discorda.
2. **Dodaj rangę** — wybierz rolę, a potem nazwę, opis i cenę oferty. Bot potrzebuje **Zarządzania rolami**, a jego najwyższa rola musi znajdować się ponad sprzedawaną rangą. Administrator konfigurujący ofertę również musi mieć rangę wyższą od oferowanej; to ograniczenie nie dotyczy właściciela serwera. Nie można sprzedawać `@everyone`, ról zarządzanych przez integracje ani ról z uprawnieniem Administrator.
3. Po wybraniu istniejącej oferty użyj **Edytuj** lub **Wyłącz ofertę**. Wyłączone oferty nie są widoczne dla kupujących, ale historia wcześniejszych zakupów pozostaje.

Ranga jest nadawana automatycznie. Gdy gracz już ją ma, zakup nie pobiera monet. Oczekujący zakup zachowuje cenę i rangę z chwili potwierdzenia; późniejsze zmiany oferty nie zmieniają jego warunków. Po restarcie bot sprawdza oczekujące nadania. Przy pewnej odmowie, np. braku uprawnień lub usunięciu rangi, zwraca monety raz. Po niepewnym błędzie sieci najpierw sprawdza, czy ranga została nadana, a następnie ponawia realizację bez kolejnego obciążenia.

### Pożyczki

W `/ekonomia` wybierz **Pożyczki**. Możesz pożyczyć **100–5 000 monet**. Stała opłata wynosi **10% kwoty, zaokrąglone w górę do pełnej monety**, a termin spłaty to **7 dni**. Przykładowo 101 monet oznacza opłatę 11 monet i 112 do oddania. Masz jedną aktywną pożyczkę na serwerze; kolejną dostaniesz po jej pełnej spłacie i najwcześniej 24 godziny od przyznania poprzedniej.

Spłatę wykonujesz ręcznie przyciskiem **Spłać część** lub **Spłać całość**. Panel pokazuje pozostały dług, termin i przekroczenie terminu. Po terminie opłata nie narasta i bot nie pobiera monet automatycznie. Dług i wpłaty pozostają zapisane po restarcie.

### Napady

Otwórz `/ekonomia` i kliknij **Napady**. Wybierz miejsce w menu, obejrzyj plan zadań i potwierdź rozpoczęcie. Przyciski pozwalają odpowiadać na kolejne minigry. Jeden licznik obejmuje całą próbę, a panel pokazuje aktualny etap i pozostały czas przy każdej odpowiedzi.

| Miejsce | Koszt | Wypłata | Minigry | Czas | Odnowienie |
| --- | ---: | ---: | ---: | ---: | ---: |
| Sklep | 10 000 | 17 000 | 1 | 72 s | 30 min |
| Magazyn | 25 000 | 42 000 | 2 | 68 s | 45 min |
| Muzeum | 60 000 | 105 000 | 3 | 64 s | 90 min |
| Kasyno | 125 000 | 225 000 | 4 | 63 s | 2 h |
| Pociąg pancerny | 220 000 | 400 000 | 5 | 62 s | 3 h |
| Bank | 350 000 | 650 000 | 6 | 61 s | 4 h |
| Centrum danych | 550 000 | 1 000 000 | 7 | 60 s | 6 h |
| Skarbiec królewski | 800 000 | 1 500 000 | 8 | 59 s | 8 h |

Zadania obejmują zapamiętywanie symboli i sekwencji, wyszukiwanie obcego znaku, kod liczbowy, dobór przewodu, sortowanie kart, szyfr symboli i mapę 3×3. Możesz prowadzić jedną próbę naraz na serwerze. Koszt jest pobierany po potwierdzeniu startu, a wypłata trafia do portfela po zaliczeniu wszystkich etapów. Błąd, przerwanie lub upływ czasu kończy próbę bez łupu. Aktywną próbę można wznowić z panelu także po restarcie, jeśli termin jeszcze trwa.

### Kasyno

Otwórz `/kasyno` albo przycisk **Kasyno** w portfelu. W jednym panelu jest dziesięć gier na wirtualne monety serwera. **Stawka to dowolna dodatnia, całkowita liczba monet od 1**, na którą wystarcza saldo. Możesz też wpisać `max`, `all` albo `wszystko`, żeby postawić dostępne saldo. Blackjack przyjmuje również nieparzyste stawki. Bot sprawdza, czy największa możliwa wypłata i oczekujące zwroty mieszczą się w zakresie liczb bazy.

Stawka jest pobierana przed grą; podane niżej wypłaty **zawierają jej zwrot**. Wypłata 2× przy stawce 100 to 200 monet na konto, czyli 100 zysku netto. Wypłaty ułamkowe są zaokrąglane w dół do pełnych monet. Przegrana wypłaca zero.

| Gra | Zasady i wypłaty |
| --- | --- |
| Blackjack | As to 1 lub 11; celem jest wynik najbliżej 21 bez przekroczenia. **Dobierz** bierze kartę, **Pas** kończy dobieranie. Krupier dobiera do 17 i stoi także na miękkim 17. Wygrana: **2×**, remis: **1×**, naturalny blackjack: **2,5×**, zaokrąglone w dół przy nieparzystej stawce. Dwa naturalne blackjacki dają remis. Brak splitu, podwojenia i ubezpieczenia. |
| Ruletka europejska | Każde pole **0–36** ma szansę 1/37. Czerwone/czarne i parzyste/nieparzyste: **2×**. Trafienie wybranego numeru: **36×**. Zero przegrywa zakłady na kolor i parzystość; można obstawić sam numer 0. |
| Automaty | Trzy niezależne bębny po pięć równych symboli. Wygrywają tylko trzy identyczne: 🍒 **10×**, 🍋 **15×**, 🔔 **20×**, ⭐ **25×**, 💎 **30×**. Szansa konkretnej trójki wynosi 1/125. |
| Rzut monetą | Wybierz **Orzeł** lub **Reszka**. Obie strony mają po 50% szans. Trafienie wypłaca **2×**. |
| Kości | Dwie niezależne sześcienne kości. Obstaw sumę **poniżej 7**, **powyżej 7** albo **dokładnie 7**. Trafienie niższej lub wyższej sumy wypłaca **2×**, a siódemki **5×**. Suma 7 przegrywa zakłady poniżej/powyżej. |
| Plinko | Kulka przechodzi przez osiem rzędów, za każdym razem wybierając lewo lub prawo z szansą 50%. Dziewięć pól od lewej ma mnożniki **5×, 2×, 1×, 0,5×, 0×, 0,5×, 1×, 2×, 5×**. Wypłata jest iloczynem stawki i mnożnika, zaokrąglonym w dół. Pola nie są jednakowo prawdopodobne: środek wypada częściej niż skraje. |
| Bakarat | W uproszczonej wersji każda strona dostaje dwie karty, a o wyniku decyduje ostatnia cyfra sumy. Gracz lub bankier płaci **2×**, przy remisie zwraca stawkę. Trafiony zakład na remis płaci **8×**. |
| Keno | Wybierz liczbę od 1 do 20. Bot losuje trzy różne liczby. Trafienie wypłaca **6×**. |
| Wyścigi | Wybierz jednego z czterech zawodników o równych szansach. Trafiony zwycięzca wypłaca **3,5×**. |
| Koło fortuny | Dwanaście równych pól. Sześć płaci **0×**, po dwa płacą **0,5×** i **1×**, a po jednym **3×** i **5×**. |

Rozdanie i wyniki pokazują odrębne animacje dla każdej gry, trwające około **8,3 sekundy**, a podsumowanie zawiera stawkę, wypłatę, wynik netto i saldo. Trwający blackjack blokuje rozpoczęcie innej gry. Po restarcie otwórz `/kasyno`, aby wrócić do zapisanej ręki; po **5 minutach bez decyzji** bot wykonuje automatyczny **Pas**. Zakończone gry są dostępne pod **Historia gier**. Wynik i rozliczenie są zapisane przed animacją, więc przerwana animacja ani ponowienie interakcji nie przyznaje wygranej drugi raz.

## Skrzynki

Można otwierać od 1 do 10 skrzynek jednocześnie. Każdy drop otrzymuje unikalny numer w ekwipunku, rzadkość, stan, float, pattern oraz ewentualny StatTrak. Nazwy wykończeń i ceny monet są autorskimi parametrami gry. Nie są cenami rynkowymi ani przedmiotami na koncie gracza poza botem.

| ID | Skrzynka | Cena |
| --- | --- | ---: |
| `starter` | 📦 Pierwszy drop | 100 🪙 |
| `bronze` | 🥉 Brązowa | 200 🪙 |
| `silver` | 🥈 Srebrna | 400 🪙 |
| `gold` | 🥇 Złota | 750 🪙 |
| `neon` | 🌃 Neonowe miasto | 1 100 🪙 |
| `desert` | 🏜️ Pustynny rajd | 1 300 🪙 |
| `arctic` | ❄️ Arktyczny front | 1 500 🪙 |
| `toxic` | ☢️ Strefa skażenia | 1 800 🪙 |
| `ocean` | 🌊 Głębia oceanu | 2 200 🪙 |
| `inferno` | 🔥 Ognista kuźnia | 2 700 🪙 |
| `cyber` | 🤖 Cybernetyczna | 3 300 🪙 |
| `royal` | 👑 Królewska | 4 000 🪙 |
| `ak` | ⚔️ Arsenał AK | 4 800 🪙 |
| `m4` | 🛡️ Arsenał M4 | 5 500 🪙 |
| `awp` | 🎯 Jedno trafienie | 6 500 🪙 |
| `gloves` | 🧤 Warsztat rękawic | 9 000 🪙 |
| `blades` | 🗡️ Galeria ostrzy | 12 000 🪙 |
| `diamond` | 💎 Diamentowa korona | 20 000 🪙 |
| `eco` | 🪙 Runda ekonomiczna | 50 🪙 |
| `pistols` | 🔫 Pistoletowa | 300 🪙 |
| `smg` | ⚡ Szybka seria | 600 🪙 |
| `shotgun` | 💥 Bliski kontakt | 900 🪙 |
| `sniper` | 🔭 Punkt obserwacyjny | 2 200 🪙 |
| `emerald` | 💚 Szmaragdowy szlak | 7 500 🪙 |
| `ruby` | ❤️ Rubinowy żar | 10 000 🪙 |
| `sapphire` | 💙 Szafirowa noc | 15 000 🪙 |
| `dragon` | 🐉 Smoczy skarbiec | 30 000 🪙 |
| `galaxy` | 🌌 Galaktyczna | 40 000 🪙 |
| `abyss` | 🕳️ Otchłań | 60 000 🪙 |
| `legend` | 🏆 Legenda | 100 000 🪙 |
| `titan` | 🦾 Tytanowa | 125 000 🪙 |
| `obsidian` | 🖤 Obsydianowa | 175 000 🪙 |
| `phoenix` | 🦅 Odrodzenie Feniksa | 250 000 🪙 |
| `celestial` | ☁️ Niebiańska | 350 000 🪙 |
| `imperial` | 🏯 Cesarski skarbiec | 500 000 🪙 |
| `relic` | 🏺 Pradawna relikwia | 750 000 🪙 |
| `nova` | ☄️ Supernowa | 1 000 000 🪙 |
| `eternity` | ⌛ Wieczność | 1 500 000 🪙 |
| `sovereign` | 🔱 Korona władcy | 2 000 000 🪙 |
| `singularity` | 🌀 Osobliwość | 3 000 000 🪙 |

Każda skrzynka ma sześć modeli z szansami **50%, 30%, 15%, 4,5%, 0,49%, 0,01%**. Podgląd pokazuje konkretną zawartość i bazową wartość każdego modelu. Losowanie stanu jest osobne.

| Stan | Szansa | Mnożnik wartości |
| --- | ---: | ---: |
| FN — prosto z fabryki | 8% | ×1,15 |
| MW — lekkie zużycie | 20% | ×1,05 |
| FT — po testach bojowych | 45% | ×1,00 |
| WW — mocne zużycie | 15% | ×0,85 |
| BS — po ciężkich walkach | 12% | ×0,70 |

StatTrak ma 10% szansy dla modeli, które go obsługują, i mnoży wartość przez 1,2. Rękawice i kolekcja ostrzy nie mają tej opcji. W pozostałych skrzynkach opcja jest wyłączona dla ostatniego modelu. Wartość jest zaokrąglana w dół do całych monet. Pattern ma zakres 0–999. Stan wyznacza zakres floatu.

Wynik otwarcia zawiera zapisane ziarno i SHA-256, dzięki czemu można odtworzyć wynik. Kod używa nowego losowego ziarna dla każdej operacji. Sposób odtwarzania opisano w `commands/game_store.py`.

## Kontrakty i ulepszanie skinów

Otwórz `/warsztat` albo użyj przycisków **Kontrakty** i **Ulepszanie** w `/plecak`. Podaj numery przedmiotów widoczne w plecaku. Możesz używać wyłącznie własnych, niesprzedanych i odblokowanych skinów z tego serwera. Zablokowane przedmioty pozostają chronione.

**Kontrakt** zużywa dokładnie **5 różnych skinów** i daje jeden nowy przedmiot. Jego wartość zależy od sumy wkładu:

| Wartość nowego skina | Szansa |
| --- | ---: |
| 60% sumy wkładu | 20% |
| 80% sumy wkładu | 30% |
| 100% sumy wkładu | 25% |
| 130% sumy wkładu | 20% |
| 180% sumy wkładu | 5% |

Wartości są zaokrąglane w dół do pełnych monet, co najmniej do 1. Podgląd pokazuje konkretne wartości i szanse przed zużyciem przedmiotów. Kontrakt zawsze daje nowego skina, lecz może być on tańszy niż łączny wkład.

**Ulepszanie** zużywa jeden skin. Wybierz cel **1,5×, 2×, 3× albo 5×** jego wartości. Wartość celu jest zaokrąglana w górę do pełnej monety. Szansa powodzenia wynosi `wartość wkładu / wartość celu × 90%`, zaokrąglona w dół do 0,01 punktu procentowego. Przykładowo skin za 100 i cel za 200 dają **45%** szans. Przy sukcesie otrzymujesz nowy skin o docelowej wartości; przy porażce wkład przepada bez nowego przedmiotu.

Każda operacja wymaga osobnego potwierdzenia, które pokazuje zużywane skiny i wynikające z tego ryzyko. Zmiana przedmiotów lub ich blokad przed potwierdzeniem zatrzymuje operację. Zużyte skiny znikają z plecaka, a ich dane pozostają w historii operacji; nie są liczone jako sprzedaż i nie wypłacają monet. Nowego skina można sprzedać, zablokować albo użyć ponownie. Wynik zapisuje się przed około **6-sekundową animacją**, więc jej przerwanie lub restart nie losuje go drugi raz.

## Bitwy

Obsługiwane formaty to **1v1, 1v1v1, 1v1v1v1, 2v2, 3v3 i 2v2v2**. Każdy uczestnik otwiera te same skrzynki w tej samej kolejności. Wpisz ID rozdzielone przecinkami i opcjonalną liczbę powtórzeń. Przykład `starter*3,bronze*2` oznacza pięć rund, a wpisowe jednej osoby wynosi sumę cen tych skrzynek.

```text
/skrzynki bitwy stworz skrzynki:starter*3,bronze*2 format:2v2 tryb:Terminal
```

Organizator zajmuje pierwsze miejsce w drużynie 1. Pozostali wybierają wolną drużynę z listy na publicznym panelu. `/skrzynki bitwy lista` i `historia` mają wybór bitwy otwierający jej panel lub wynik. Możesz też grać samodzielnie z wirtualnymi botami.

- Przy tworzeniu bitwy ustaw **`boty:true`**, żeby od razu wypełnić wszystkie pozostałe miejsca.
- W istniejącym lobby użyj **Uzupełnij botami**, aby zająć wszystkie pozostałe miejsca.
- Lista **Organizator: dodaj bota do drużyny** dodaje po jednym bocie do wybranej drużyny.
- **Usuń boty** zwalnia ich miejsca w lobby.
- Botami zarządza organizator lub administrator. Po starcie nie można zmieniać składu.

Start wymaga pełnego lobby i decyzji organizatora albo administratora. Do pojedynku solo wystarczy np. utworzyć `1v1` ze skrzynkami `starter*3`, ustawić `boty:true` i kliknąć Start.

Na tym samym panelu są **Opuść**, **Start**, **Anuluj** oraz **Wynik i rundy**. Organizator lub administrator może rozpoczynać i anulować bitwę. Pozostali mogą dołączać i opuszczać lobby. Te działania nie zajmują dodatkowych komend slash.

Boty są wirtualnymi uczestnikami oznaczonymi 🤖. Nie musisz dodawać żadnych kont Discord ani instalować dodatkowego bota. Każdy gracz płaci tylko swoje wpisowe, a boty nie mają portfeli i nie pobierają nagród startowych. Losują takie same skrzynki z tymi samymi szansami.

W zwycięskiej drużynie podział obejmuje wszystkie jej miejsca. **Skiny przypadające botom przepadają**, również gdy bot jest Twoim partnerem. Nie zostają przekazane pozostałym graczom. Gdy wygra drużyna samych botów, cała pula przepada. Podsumowanie pokazuje nagrody graczy i część puli przypadającą botom.

| Tryb | Kto wygrywa |
| --- | --- |
| Standard | Drużyna z najwyższą sumą wartości ze wszystkich rund |
| Underdog | Drużyna z najniższą sumą ze wszystkich rund |
| Terminal | Drużyna z najwyższą sumą w ostatniej rundzie |
| Under Terminal | Drużyna z najniższą sumą w ostatniej rundzie |
| Point Rush | Drużyna z największą liczbą wygranych rund; rundę wygrywa najwyższa suma wartości dropów drużyny |
| Crazy Rush | Drużyna z największą liczbą wygranych rund; rundę wygrywa najniższa suma wartości dropów drużyny |
| Jackpot | Drużyna wyłoniona w finale; szansa rośnie proporcjonalnie do łącznej wartości jej dropów |
| Under Jackpot | Drużyna wyłoniona w finale; szansa rośnie proporcjonalnie do odwrotności łącznej wartości jej dropów |

W **Point Rush** i **Crazy Rush** wygrana runda daje **1 punkt**. Przy remisie w rundzie każda remisująca drużyna dostaje punkt. Zwycięża drużyna z największą liczbą punktów; przy remisie punktowym decyduje zapisane losowanie, bez dodatkowego porównywania łącznej wartości dropów. W drużynach porównywana jest suma dropów wszystkich jej graczy z danej rundy. Animacja i wynik pokazują punkty po kolejnych rundach.

Przykład Point Rush: wygrane rundy 2:1 dają zwycięstwo drużynie z dwoma punktami, nawet gdy przeciwnicy zdobyli łącznie droższe skiny. W Crazy Rush punkty dostaje drużyna z tańszymi dropami danej rundy. W obu trybach do rozdania pozostają wszystkie skiny ze wszystkich rund, z dotychczasowym wyrównywaniem nagród i zasadami udziałów botów.

**Jackpot** i **Under Jackpot** kończą się losowaniem całej puli, a nie wyborem najwyższego lub najniższego wyniku. Każda runda aktualizuje szanse według sumy wartości wszystkich dotychczasowych dropów drużyny. Jackpot używa udziału jej wartości w całej sumie; Under Jackpot udziału odwrotności jej wartości w sumie odwrotności. Przykład: wartości 100 i 300 dają szanse **25% i 75%** w Jackpot oraz **75% i 25%** w Under Jackpot. Przy trzech lub czterech drużynach obowiązuje ten sam wzór odwrotności, a nie odejmowanie wartości od całej puli.

W finale bot pokazuje zwalniające losowanie. Nawet najmniejsza szansa może wygrać. Szanse i los są obliczane dokładnie na liczbach całkowitych; procenty na panelu są zaokrąglone wyłącznie do wyświetlania. Wynik zawiera wylosowany bilet, zakresy biletów oraz ziarno, dzięki czemu można go odtworzyć. Podział i wyrównanie nagród pozostają takie same jak w pozostałych trybach.

Cała pula skinów ze wszystkich rund trafia do zwycięskiej drużyny. W trybach solo wygrywający gracz zgarnia wszystko; wygrana bota oznacza przepadek jego części. Drużynowo całe skiny są przydzielane kolejno miejscu z najniższą otrzymaną wartością. **Każde zwycięskie miejsce otrzymuje następnie dokładnie taką samą łączną wartość nagród**: do niższych udziałów bot dodaje osobny **Skin wyrównujący** o brakującej wartości. Przykładowo podział 1 100 i 900 monet daje drugiemu zwycięzcy dodatkowy skin wart 200, więc oboje otrzymują po 1 100.

Oryginalne dropy, ich wartości i przydział pozostają bez zmian. Wyrównanie jest dodatkową nagrodą, zwiększającą wartość całego rozdania; podsumowanie pokazuje pierwotną pulę i bonus osobno. Skin wyrównujący trafia do plecaka i można go sprzedać lub zablokować. Wyrównanie obejmuje również miejsca botów, ale wszystkie ich nagrody nadal przepadają.

Zasada wyrównania dotyczy bitew rozliczanych od tej aktualizacji. Wcześniej zakończone wyniki i nagrody pozostają zapisane bez dodatkowego rozdawania.

W trybach innych niż Jackpot remis rozstrzyga losowanie spośród drużyn z tym samym wynikiem. Lobby pokazuje SHA-256 ziarna przed startem, a po rozstrzygnięciu ujawnia ziarno. Wyniki każdej rundy, odbiorcy i przyznane numery przedmiotów pozostają w bazie. Do rund można przejść przyciskiem **Wynik i rundy**.

Wpisowe jest pobierane przy zapisie. Opuszczenie lub anulowanie lobby daje pełny zwrot. Organizator opuszcza lobby przez jego anulowanie. Zapisy wygasają po 15 minutach, a zwrot następuje przy najbliższym sprawdzeniu, zwykle do minuty. Można czekać w maksymalnie trzech lobby, a na jednym serwerze może czekać dziesięć bitew. Wyłączenie skrzynek przez administratora od razu anuluje oczekujące lobby i oddaje wpisowe.

Po restarcie oczekujące lobby odzyskują przyciski. Bot ponawia publikację zapisanych wyników. Nagrody zostają rozdzielone w jednej transakcji przed aktualizacją panelu, więc restart lub błąd Discorda nie powoduje ponownego przyznania. Gdy nowego lobby nie da się opublikować, bot od razu anuluje je i zwraca wpisowe.

## Animacje otwierania i bitew

Otwarcie skrzynki pokazuje pięć przewijających się dropów ze środkowym wskaźnikiem, stopniowo zwalnia i zatrzymuje się na faktycznym dropie. Dziewięć klatek trwa łącznie około **10,6 sekundy**, po czym pojawia się wynik oraz przyciski plecaka, sprzedaży i kolejnego otwarcia. Przy otwieraniu kilku skrzynek jedna animacja obejmuje cały zestaw, a wskaźnik pokazuje najlepszy drop z zestawu; podsumowanie zawiera wszystkie przedmioty.

Start bitwy uruchamia animację na jej publicznym panelu. Bot pokazuje wstęp, zwalniające losowanie dla każdego uczestnika oraz dropy i wyniki kolejnych rund. Wstęp trwa około **1,2 sekundy**, a każda runda około **6,9 sekundy**; czas edycji wiadomości przez Discorda może go wydłużyć. Tryby Terminal i Under Terminal wyraźnie oznaczają, że rozstrzyga ostatnia runda. Point Rush i Crazy Rush pokazują zwycięzców rundy i narastającą punktację. Jackpot i Under Jackpot pokazują procenty po rundach i dodatkowe **3,8 sekundy** finałowego losowania. Na końcu pojawiają się zwycięzcy i podział nagród z wyrównaniem. Bot edytuje ten sam panel. Zapisane rundy można potem przeglądać przyciskiem **Wynik i rundy**.

Animacja jest prezentacją zapisanego wyniku i nie losuje nagród ponownie. Restart, błąd edycji wiadomości lub ponowienie interakcji nie zabiera zdobytych skinów i nie przyznaje ich drugi raz. Po przerwaniu animacji wynik bitwy jest odtwarzany z bazy. Skiny z otwarcia są dostępne w `/plecak`.

Podczas otwierania można mieć jedną aktywną animację na gracza i serwer. Aktualizacje wiadomości są rozłożone w czasie. Nie są potrzebne dodatkowe zależności ani ustawienia środowiska.

## Własne kanały głosowe

Administrator wybiera jeden kanał wejściowy na serwerze. Gdy gracz na niego wejdzie, bot utworzy osobny kanał, przeniesie tam gracza i opublikuje panel **w czacie nowego kanału głosowego**. Aby zobaczyć panel, otwórz czat ikoną dymku przy tym kanale. Osobny kanał tekstowy nie jest tworzony.

### Konfiguracja

1. Utwórz zwykły kanał głosowy, np. **➕ Stwórz swój kanał**, i kategorię na pokoje użytkowników.
2. Nadaj botowi w kanale wejściowym i kategorii uprawnienia **View Channel, Connect, Manage Channels, Manage Permissions/Manage Roles, Move Members, Send Messages, Embed Links, Read Message History**. Bot musi również móc mówić w tworzonej kategorii. Nie wystarczy sama możliwość tworzenia kanałów, ponieważ panel potrzebuje czatu, a przeniesienie użytkownika osobnego uprawnienia.
3. Wykonaj `/config voice kanal:wybrany_kanał kategoria:wybrana_kategoria wlaczone:true`.
4. Opcjonalnie ustaw `limit` od 0 do 99 oraz `prywatny:true`, aby nowe pokoje od początku miały zamknięte wejście. Zero oznacza brak limitu. Domyślnie pokoje zachowują widoczność kategorii i są otwarte dla jej uprawnionych członków. Bez wskazania kategorii używana jest kategoria kanału wejściowego.
5. `/config voice` pokazuje ustawienia. `wlaczone:false` zatrzymuje tworzenie kolejnych pokoi; istniejące nadal mają panel i automatyczne sprzątanie.

Konfiguracja jest dostępna administratorom. Funkcja używa włączonego już intentu stanów głosowych i nie wymaga nowych zmiennych `.env` ani dodatkowego procesu. Bot zarządza kanałami przez API Discorda.

### Panel właściciela

Panel pozwala zmienić nazwę i limit osób, zamknąć lub otworzyć wejście, ukryć lub pokazać pokój, przyznać dostęp wybranej osobie, zablokować ją lub cofnąć blokadę, rozłączyć uczestnika oraz przekazać własność obecnemu uczestnikowi. Usunięcie kanału wymaga osobnego potwierdzenia, ponieważ rozłączy osoby w środku.

Przyciskami zarządza aktualny właściciel lub administrator. Właściciel nie otrzymuje roli Administrator ani uprawnień do zarządzania cudzymi kanałami. Stare przyciski i formularze sprawdzają aktualną własność ponownie. Administratorzy zachowują dostęp wynikający z uprawnień Discorda. Panel nie pozwala właścicielowi rozłączać ani blokować administracji.

Gdy właściciel opuści zajęty kanał, własność przechodzi na odpowiedniego obecnego uczestnika. Pusty pokój jest automatycznie usuwany. Wejście do kanału tworzącego po raz kolejny przenosi gracza do jego istniejącego pokoju. Jeden gracz może posiadać jeden pokój na serwerze, a limit serwera wynosi 25 pokoi. Tworzenie nowego po skasowaniu poprzedniego ma 30 sekund przerwy.

Ustawienia, własność, dostęp i numery paneli są zapisane w SQLite. Po restarcie bot odzyskuje zarządzanie istniejącymi pokojami, odtwarza brakujące panele i sprząta puste kanały. Sprzątanie dotyczy wyłącznie pokoi zapisanych jako utworzone przez ten moduł. Nie usuwa zwykłych kanałów serwera.

## Giveawaye

`/giveaway create` przyjmuje nagrodę, liczbę zwycięzców i koniec. Alternatywnie użyj `/giveaway form`. Terminy wpisuj jako `15m`, `2h`, `3d` lub w ISO 8601 ze strefą, np. `2027-01-15T20:00:00+01:00`. Możesz ustawić kanał, późniejszy start, wymagane i wykluczone role oraz minimalny wiek konta i staż na serwerze. Maksymalnie 20 zwycięzców, 180 dni i 10 ról na listę. Uczestnik musi mieć wszystkie wymagane role i żadnej wykluczonej.

Wynik trafia do SQLite przed publikacją. Po restarcie bot rozlicza zaległe konkursy, a w razie błędu ponawia publikację zapisanego wyniku. Ponowne losowanie wyklucza wcześniejszych zwycięzców. Wyniki pozostają w historii także wtedy, gdy zwycięzca ma zablokowane wiadomości prywatne.

Na aktywnym panelu **👥 Uczestnicy** otwiera prywatną listę aktualnych zapisów. Strony po 12 osób można przełączać i odświeżać. Po restarcie bot aktualizuje istniejące panele i w razie potrzeby odtwarza usunięte panele aktywnych oraz zaplanowanych konkursów, jeśli ma dostęp do kanału. Zapisy, terminy i zapisane wyniki zachowuje w SQLite.

## Logi serwera

1. Utwórz kanał tekstowy, np. `#logi-serwera`. Ukryj go przed rolą `@everyone`. Daj botowi bezpośrednio dostęp do kanału, wysyłania wiadomości i osadzania linków. Pozostałe jawne zezwolenia na widoczność mogą należeć do ról z uprawnieniem Administrator.
2. Nadaj roli bota na serwerze uprawnienie **Wyświetlanie dziennika audytu** (*View Audit Log*). Dzięki temu logi banów, wyrzuceń i przerw mogą pokazywać wykonawcę oraz powód zapisany przez Discorda.
3. Jako administrator użyj `/config logs kanal:#logi-serwera`. Wybór kanału włącza logi. `/config logs` pokazuje stan, a `/config logs wlaczone:false` wyłącza wysyłanie.
4. Dla logów dołączeń i wyjść **z serwera** włącz **Server Members Intent** w Discord Developer Portal → **Bot**, dodaj `DISCORD_MEMBERS_INTENT=true` do `.env` i zrestartuj bota. Zdarzenia z kanałów głosowych korzystają z osobnego intentu włączanego automatycznie.

Logi obejmują zmiany na głosie, edycje i usuwanie wiadomości, zbiorcze usuwanie, reakcje oraz działania dostępne w dzienniku audytu. Wpis może zawierać identyfikatory, kanał, czas, fragmenty tekstu przed i po oraz nazwy i rozmiary załączników. Zwykłe wysłanie wiadomości nie tworzy wpisu. Poprzednia treść jest dostępna tylko wtedy, gdy Discord ją udostępnił i bot ma ją jeszcze w pamięci. Włączenie **Message Content Intent** i `DISCORD_MESSAGE_CONTENT=true` pozwala pobierać treść potrzebną też do transkryptów. [Intenty Discorda](https://support-dev.discord.com/hc/en-us/articles/6207308062871-What-are-Privileged-Intents) · [Dziennik audytu Discorda](https://docs.discord.com/developers/resources/audit-log)

Wykonawca w logu moderacji pochodzi z wpisu audytu Discorda. Zdarzenie surowe, np. usunięcie wiadomości, może pojawić się osobno od wpisu moderacyjnego. Logi zaczynają się po włączeniu i są wysyłane na bieżąco. Przy dużej serii zdarzeń lub przerwie w dostępie do kanału część wpisów może być pominięta.

## Tickety

Dodaj kategorię przez `/ticket category`, wybierając rolę supportu, kategorię kanałów, prywatny kanał logów i pytania formularza. W kanale logów odbierz `View Channel` roli `@everyone` i przyznaj dostęp odpowiednim rolom. Użyj `/ticket panel`, żeby opublikować nowy wygląd panelu lub odświeżyć listę kategorii.

Publiczny panel ma przycisk **Nowe zgłoszenie**. Każde kliknięcie otwiera świeży, prywatny wybór kategorii, a potem formularz. Można ponownie wybrać tę samą kategorię bez resetowania Discorda, z zachowaniem limitu otwartych zgłoszeń. Bot aktualizuje zapisane stare panele po uruchomieniu i ponawia ich odświeżanie co 5 minut, jeśli ma dostęp do wiadomości. Operacje przejęcia, przekazania, uczestników, priorytetu, zamknięcia i ponownego otwarcia są dostępne w przyciskach panelu danego ticketu.

Domyślnie jedna osoba może mieć jedno otwarte zgłoszenie na kategorię. Ostrzeżenie przychodzi po 48 godzinach bezczynności, a automatyczne zamykanie jest wyłączone. Zamknięte zgłoszenie można otworzyć ponownie przez 7 dni. Transkrypty pozostają na kanale logów przez 30 dni. Zmień te wartości w `/ticket settings`.

Zapis transkryptu obejmuje do 20 000 wiadomości i do trzech części HTML. Zawiera odnośniki do oryginalnych załączników, które mogą wygasnąć. Gdy zapis się nie powiedzie, popraw uprawnienia lub ustawienia i ponów zamknięcie. Usunięcie kanału wymaga udanego zapisu, uprawnionej osoby i osobnego potwierdzenia.

## Plusy i minusy

1. Utwórz zwykły kanał tekstowy, np. `#oceny-graczy`. Nadaj botowi **View Channel, Send Messages, Embed Links, Read Message History**, **Manage Channels (Zarządzanie kanałami)** oraz **Manage Permissions/Manage Roles (Zarządzanie uprawnieniami)** na tym kanale.
2. Jako administrator wykonaj `/config oceny kanal:#oceny-graczy wlaczone:true`. Bot zapisze kanał i ustawi go do odczytu dla zwykłych członków: odbierze pisanie, tworzenie wątków, pisanie w nich i zarządzanie webhookami także w istniejących indywidualnych zezwoleniach ról i osób. Zachowa pozostałe ustawienia, w tym widoczność kanału. Nie udostępni automatycznie kanału osobom, przed którymi był ukryty.
3. Dodaj ocenę przez `/ocena gracz:osoba typ:Plus powod:Pomoc przy wydarzeniu` albo `typ:Minus` z odpowiednim powodem. Powód jest obowiązkowy i ma od 1 do 500 znaków. Komenda jest dostępna wyłącznie administratorom.

Bot publikuje embed z ocenianym graczem, plusem lub minusem, powodem, administratorem, czasem oraz sumą plusów, minusów i bilansem. Oceny i licznik są osobne dla każdego serwera. Autor komendy otrzymuje prywatne potwierdzenie, a treść nie wywołuje pingów. **Administratorzy zachowują możliwość pisania wynikającą z uprawnienia Administrator Discorda**, które omija ograniczenia kanału.

`/config oceny` pokazuje stan, a `wlaczone:false` wstrzymuje publikowanie. Zapisane oceny i oczekujące wysyłki przetrwają restart. Gdy kanał zostanie usunięty, publikowanie jest wyłączane bez usuwania ocen. Po poprawieniu uprawnień lub wybraniu nowego kanału uruchom `/config oceny wlaczone:true`, aby wznowić oczekujące wpisy. Bot sprawdza ograniczenia pisania przed publikacją; nie usuwa wiadomości członków.

## Potwierdzanie ogłoszeń, warny i automatyczne rangi

Bot sprawdza **reakcję**, nie faktyczne przeczytanie tekstu. Administrator wybiera wiadomość, a członkowie potwierdzają zapoznanie się ustaloną emotką.

### Pierwsza konfiguracja

1. W Discord Developer Portal → **Bot** włącz **Server Members Intent**. Ustaw `DISCORD_MEMBERS_INTENT=true` w `.env` lub panelu WispByte i zrestartuj bota. Pełna lista odbiorców jest pobierana przez API; sam cache nie wystarcza. [Wymagania intentów dla HTTP Discorda](https://docs.discord.com/developers/events/gateway#http-restrictions).
2. Nadaj botowi **Zarządzanie rolami**. Umieść jego rolę powyżej wszystkich rang postępu i drabinki. Na kanale ogłoszenia bot potrzebuje **View Channel, Read Message History, Add Reactions**; na kanale raportów również **Send Messages, Embed Links i Read Message History**.
3. Uruchom `/config odczyt`. **Przygotuj role postępu** tworzy albo wykorzystuje sześć zwykłych ról: **Warn 1/3, Warn 2/3, Minus 1/3, Minus 2/3, Plus 1/3, Plus 2/3**. Z listy zmiany roli można wskazać własne odpowiedniki dla każdej pozycji. Role przygotowują się bez uprawnień administracyjnych.
4. Wybierz **Drabinkę rang**: od 2 do 25 zwykłych rang. Bot układa je od najwyższej do najniższej według pozycji na serwerze. Każdy oceniany członek powinien mieć rangę z tej drabinki. Wybierz wyłącznie rangi, między którymi mają działać awanse i degradacje; nie dodawaj ról postępu do drabinki. Każda musi być poniżej bota i administratora konfigurującego, z wyjątkiem właściciela serwera. Rangi z uprawnieniem **Administrator**, role integracji i `@everyone` są niedostępne.
5. Kliknij **Zapisz i włącz**. Wybory są szkicem do momentu zapisania. Przycisk **Wyłącz automatyczne rangi** wstrzymuje działanie, zachowując zapisane postępy i konfigurację.

### Ogłoszenie wymagające potwierdzenia

Skopiuj odnośnik do istniejącej wiadomości z kanału tekstowego lub ogłoszeniowego tego serwera i użyj:

```text
/odczyt start wiadomosc:odnośnik_do_wiadomości kanal:#potwierdzenia emotka:✅
```

Opcja `rola` ogranicza odbiorców do wybranej roli. Bez niej bot obejmuje członków z dostępem do źródłowego kanału, z pominięciem botów, właściciela oraz osób z najwyższą rangą nie niższą od rangi bota. Lista odbiorców jest zapisywana przy starcie; osoby dołączające później nie dostają kary za starsze ogłoszenie.

- Przez **24 godziny** można potwierdzić wskazaną reakcją. Reakcja zapisana jako potwierdzenie nie jest cofana po jej późniejszym usunięciu.
- Po terminie bot publikuje na wybranym kanale osoby bez potwierdzenia, oznacza je i wysyła każdej przypomnienie na PV z linkiem do ogłoszenia. Duże listy są dzielone na wiadomości.
- Każda przypomniana osoba ma **kolejne 2 godziny od rzeczywistej próby wysłania przypomnienia**. Restart lub dłuższa przerwa bota nie skraca tego czasu. Gdy PV jest zablokowane, stan zostaje zapisany, a publiczne oznaczenie na kanale raportów pozostaje powiadomieniem; termin nadal biegnie od próby wysłania PV.
- Po tych 2 godzinach bot ponownie sprawdza reakcje. Osoba nadal bez potwierdzenia otrzymuje warn; raport z oznaczeniem pokazuje, czy naliczono warn, minus lub degradację. Jeśli Discord odmówi zmiany rangi, raport i stan wskazują oczekującą realizację zamiast udawać zakończoną zmianę.

`/odczyt lista` pokazuje identyfikatory, terminy i stan ogłoszeń, po pięć na stronę. Kolejne strony wybierasz parametrem `strona`, np. `/odczyt lista strona:2`. Użyj `/odczyt sprawdz numer:ID`, aby od razu sprawdzić reakcje w aktywnym odczycie. Osoby bez reakcji mają pełne **2 godziny** od próby wysłania przypomnienia na PV. `/odczyt anuluj numer:ID` zatrzymuje dalsze przypomnienia i konsekwencje danego ogłoszenia. Każde śledzone ogłoszenie może naliczyć danej osobie tylko jeden warn.

Obsługa terminów działa co minutę i przetwarza przypomnienia oraz konsekwencje partiami. Przy dużej liczbie odbiorców wysyłka potrwa dłużej; każda osoba otrzymuje własne pełne okno dwóch godzin. W treści ogłoszenia poinformuj członków, że wymagane jest potwierdzenie wskazaną reakcją.

Terminy, potwierdzenia, próby PV i konsekwencje zapisują się w SQLite i są odzyskiwane po restarcie. Gdy wiadomość lub lista reakcji nie jest dostępna do sprawdzenia, bot wstrzymuje rozliczenie, zamiast naliczać karę na podstawie niepełnych danych. Usunięcie ogłoszenia kończy jego śledzenie. Osoby, które wyszły z serwera lub straciły dostęp do ogłoszenia, są pomijane przy rozliczeniu. Wybierz kanał raportów dostępny dla odbiorców, szczególnie gdy mają zablokowane PV.

### Przeliczanie warnów, minusów i plusów

- Pierwszy i drugi warn nadają odpowiednio **Warn 1/3** oraz **Warn 2/3**. Trzeci zeruje warny i dodaje jeden minus.
- Pierwszy i drugi aktywny minus nadają **Minus 1/3** oraz **Minus 2/3**. Trzeci zeruje minusy i zleca zejście o jedną pozycję w skonfigurowanej drabince.
- Plus z `/ocena` najpierw usuwa jeden aktywny minus. Gdy minusów nie ma, dodaje postęp **Plus 1/3**, potem **Plus 2/3**. Trzeci zeruje plusy i zleca awans o jedną pozycję.
- Plus nie usuwa warnów. Minus nie zeruje wcześniej zebranych plusów. Historyczne sumy na kanale ocen pozostają dziennikiem; bieżący postęp rang jest odrębny.

Ręczne plusy i minusy używają tego samego postępu co konsekwencje ogłoszeń. Nowe wpisy są zapisywane do realizacji; gdy automatyczne rangi są wyłączone, oczekują na ich konfigurację i włączenie. Wcześniejszych historycznych ocen sprzed aktualizacji bot nie zamienia w zaległe kary ani awanse.

Bot zarządza tylko skonfigurowanymi rolami. Nie odbiera pozostałych rang użytkownika. Brak członkostwa w drabince lub wymaganych uprawnień jest widoczny jako problem do poprawienia. Na najwyższej/najniższej pozycji ranga pozostaje bez zmiany, a raport podaje granicę drabinki; późniejsza zmiana w przeciwną stronę nadal działa. Ponowienie po błędzie nie nalicza kolejnej kary ani kolejnego ruchu w drabince.
## Docker i testy

Opcjonalnie użyj dołączonych `Dockerfile` i `compose.yaml`. Utwórz `.env`, a potem uruchom `docker compose up -d --build`. Dane trafiają do wolumenu `bot-data`, którego nie należy usuwać podczas aktualizacji.

```sh
python -m pip install -r requirements.txt
python bot.py --check
python -m unittest tests.test_discipline tests.test_acknowledgements -q
```

`--check` ładuje rozszerzenia, migracje i definicje komend na bazie w pamięci. Testy sprawdzają rzeczywisty SQLite, równoczesne operacje i logikę interakcji, ale nie logują bota na Discorda. Po wgraniu sprawdź `/ekonomia`, nagrodę, pożyczkę i jej częściową spłatę, otwarcie skrzynki oraz `/plecak`. Zablokuj jednego skina i użyj **Sprzedaj wszystko**, sprawdzając potwierdzenie i pozostawienie blokady. Rozegraj bitwę z innym graczem oraz solo z botami; obserwuj kolejne rundy i podział z dodatkowymi skinami wyrównującymi.

W `/kasyno` sprawdź sześć gier, animacje, saldo, stawkę 1 monety i stawkę powyżej 10 000 oraz wznowienie blackjacka po restarcie i automatyczny Pas po bezczynności. Rozegraj Point Rush i Crazy Rush, sprawdzając punkty rund oraz wynik końcowy. Otwórz ticket, zamknij go i ponownie wybierz tę samą kategorię bez restartowania Discorda. Skonfiguruj kanał ocen, nadaj plusa i minusa z powodem oraz sprawdź brak możliwości pisania przez zwykłego członka. Po ponownym uruchomieniu sprawdź ten sam portfel, dług, ekwipunek, istniejący giveaway i panele. Dla kanałów tymczasowych wejdź na skonfigurowany kanał wejściowy, otwórz czat utworzonego pokoju, sprawdź przyciski i wyjdź z pustego pokoju. W zajętym pokoju sprawdź przekazanie własności oraz panel po restarcie.

Dla nowych modułów wystarczy krótka próba na tanich przedmiotach: druga strona katalogu, podgląd i potwierdzenie kontraktu, udane lub nieudane ulepszenie oraz zakup skonfigurowanej nagrody i rangi. W Jackpot sprawdź zmianę procentów po rundzie i finałowe losowanie. Próby automatyczne nowych funkcji skupiają się na zużyciu skinów, rozliczeniu monet, rolach i trwałości po restarcie.






