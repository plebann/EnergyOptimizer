# Zachowanie poranne (start `night_buy_next_window`) — Opis akcji

## Semantyka planu

`night_buy_next_window` oznacza zapisany plan nocny 22:00 dnia poprzedniego–06:00
dnia poranka. Wybór planu odbywa się po dacie planu, nie po północy ani po
godzinie wykonania akcji. O 06:01 następuje atomowa rotacja planów `next` do
`window`; brak kompletnego planu pozostawia sensor niedostępny.

## Cel

Zapewnienie wystarczającej ilości energii w magazynie na pokrycie zapotrzebowania gospodarstwa domowego w godzinach wysokiej taryfy energii elektrycznej poprzez ładowanie z sieci w tańszej taryfie nocnej.

## Aktualna granica horyzontu zapotrzebowania

Bilans jest liczony od końca `night_buy_next_window` do wcześniejszej z pierwszej
godziny samowystarczalności PV oraz początku `day_buy_window`. Gdy
samowystarczalność nie wystąpi, koniec stanowi początek `day_buy_window`.
Przy niedostępnych sensorach okien zachowany jest fallback `06:00` do końca
wysokiej taryfy.

Jeżeli cena aktualnego `night_buy_next_window` jest niższa od ceny
chronologicznie następnego `day_buy_window` o więcej niż `0.001 PLN/kWh`,
Morning Charge przełącza się na rozszerzony horyzont. Wtedy bilans obejmuje
ciągły okres od końca aktualnego okna nocnego do początku następnego okna
nocnego. Następne ładowanie dzienne nie jest zakładane jako źródło energii w
tym obliczeniu — Afternoon Charge pozostaje niezależną akcją zabezpieczającą.

Porównanie korzysta z atrybutu `price` obu okien. Przy braku ceny, błędnej
cenie lub braku możliwości rozstrzygnięcia kolejnego okna nocnego zachowane
jest obecne zachowanie, z wyjątkiem potwierdzonego przypadku tańszej nocy bez
pełnych danych: wtedy Program 2 otrzymuje `max_soc`, a prąd ładowania jest
ustawiany na maksymalną bezpieczną wartość.

## Wyzwalacz

- Konkretny, timezone-aware `start_time` trwałego planu
  `night_buy_next_window`. Scheduler odzyskuje pominięty start dokładnie
  raz, jeżeli Home Assistant uruchomi się w trakcie okna.
- Możliwość ręcznego wywołania przez serwis `energy_optimizer.morning_grid_charge`

## Wejścia (koncepcyjne)

- Aktualny SOC baterii i dostępna pojemność magazynu
- Polityki SOC (limity minimalne/maksymalne)
- Docelowy SOC programu 2 (ładowanie z sieci)
- Przewidywane zużycie energii w godzinach wysokiej taryfy:
  - Zużycie domowe (z czujników w okienkach 4-godzinnych)
  - Zużycie Pompy Ciepła (integracja zewnętrzna)
  - Zużycie CWU (integracja zewnętrzna) - tymczasowo niedostępne
- Przewidywana produkcja fotowoltaiczna (z integracją Solcast)
- Współczynnik wydajności PV (domyślnie 0.9)
- Współczynnik kompensacji PV (sensor: PV Forecast Compensation)
- Straty dzienne falownika
- Sprawność magazynu (domyślnie 90%)
- Margines bezpieczeństwa (domyślnie 1.1 = +10%)
- Sensor godziny końca wysokiej taryfy: `high_tariff_end_hour_sensor` (używany do wyznaczenia okna obliczeń)
- `min_arbitrage_price` (PLN/kWh) – minimalny **Arbitrage Margin**
- Arbitrage Buy Reference: cena `night_buy_next_window` (średnia cena
   zaplanowanego nocnego okna zakupu)
- Cena kolejnego dziennego okna zakupu (`day_buy_window` lub
  `day_buy_next_window`) — wyłącznie do decyzji o rozszerzeniu horyzontu
- Cena i granice następnego nocnego okna — wymagane do pełnego horyzontu w
  przypadku tańszej nocy
- Ustawienie włączenia Pompy Ciepła (jeśli wyłączone, zużycie PC = 0)
- Godzinowe ceny zakupu z `buy_price_sensor` w horyzoncie zapotrzebowania
  oraz cena `night_buy_next_window` — do bramki ceny (patrz „Praca z sieci”)
- Encje SOC i startu Programów 3 i 4 — opcjonalne; potrzebne do zamrożenia
  programów w trybie pracy z sieci

## Przebieg decyzji (wysoki poziom)

1. **Walidacja konfiguracji**: Sprawdź czy wszystkie wymagane sensory są skonfigurowane i dostępne
2. **Sprawdzenie balansowania**: Jeśli trwa balansowanie, pomiń akcję i wyloguj stan „balancing ongoing”.
3. **Obliczenie rezerwy energii**: Ile energii użytecznej jest obecnie w magazynie (ponad minimalny SOC)
4. **Obliczenie zapotrzebowania**: Ile energii będzie potrzebne w godzinach wysokiej taryfy (6:00–koniec taryfy z sensora)
   - Suma zużycia domowego z czujników
   - Zapytanie serwisu `heat_pump_predictor.calculate_forecast_energy` o zużycie Pompy Ciepła
   - Dodanie strat falownika proporcjonalnie do czasu (straty_dzienne / 24 × liczba_godzin) **z marginesem**
   - Korekta na margines bezpieczeństwa
5. **Obliczenie produkcji PV**: Suma prognozy PV z integracji Solcast dla godzin wysokiej taryfy, skorygowana kompensacją PV oraz współczynnikiem wydajności (domyślnie 0.9).
6. **Porównanie zapotrzebowanie vs dostępne źródła**:
   - Jeśli **rezerwa + prognoza PV >= zapotrzebowanie**: Brak akcji, energia wystarczy
   - Jeśli **deficyt > 0**: Oblicz ile energii załadować uwzględniając sprawność magazynu i zaplanuj doładowanie
7. **Opcjonalny arbitraż**:
    - liczony jest tylko, gdy `Arbitrage Margin = morning_sell_price - night_buy_next_window_price`
    **ściśle przekracza** `min_arbitrage_price`
   - brak ceny sprzedaży albo brak ceny Arbitrage Buy Reference → arbitraż jest wyłączony (fail-closed)
    - próg działa wyłącznie jako bramka on/off; nie skaluje wolumenu `arbitrage_kwh`

   Przed obliczeniem horyzontu wykonywane jest porównanie ceny nocnego i
   następnego dziennego okna. Gdy `night_price + 0.001 < day_price`, kroki
   4–6 są liczone dla okresu do początku następnego `night_buy_window`.
   Gdy pełnej prognozy lub granicy następnego okna nie można wiarygodnie
   ustalić, bezpieczny fallback ustawia target Programu 2 na `max_soc`.

8. **Bramka ceny okna zapotrzebowania** (tylko przy deficycie): jeśli
   `cena_okna_nocnego / η² >= Demand Window Price`, energia na zużycie nie
   jest kupowana, a programy SOC do końca horyzontu trzymają bieżący SOC —
   wynik `running_from_grid` (patrz „Praca z sieci”). Arbitraż z kroku 7
   nie podlega tej bramce.

## Diagram (Mermaid)

```mermaid
flowchart TD
   MC_start([Run morning charge]) --> MC_balancing{Balancing ongoing?}
   MC_balancing -->|yes| MC_exit_balancing[No action]
   MC_balancing -->|no| MC_inputs[Compute inputs]
   MC_inputs --> MC_deficit{Deficit > 0?}
   MC_deficit -->|no| MC_no_action[No action]
   MC_deficit -->|yes| MC_gate{"Buy price / η² below Demand Window Price?"}
   MC_gate -->|yes, price missing or hold unavailable| MC_charge[Charge scheduled]
   MC_gate -->|no| MC_arb{Arbitrage energy?}
   MC_arb -->|yes| MC_charge_hold[Charge scheduled, programs held]
   MC_arb -->|no| MC_rfg[Running from grid]
   MC_gate -.-> MC_gate_note[Note: Demand Window Price is the average hourly buy price over the demand horizon]
   MC_charge_hold -.-> MC_charge_hold_note[Note: only arbitrage energy is bought, programs hold the target to Demand Window end]
   MC_rfg -.-> MC_rfg_note[Note: programs up to Demand Window end hold current SOC, restored at Demand Window end]
   MC_exit_balancing -.-> MC_exit_balancing_note[Note: log no-action, balancing ongoing]
   MC_inputs -.-> MC_inputs_note[Note: reserve, forecasts till sufficiency window or tarrif end]
   MC_deficit -.-> MC_deficit_note[Note: deficit is max of full vs sufficiency]
   MC_no_action -.-> MC_no_action_note[Note: log no-action, deficit <= 0]
   MC_charge -.-> MC_charge_note[Note: set prog2 SOC and charge current]
```

### Szczegóły decyzyjne

**Algorytm obliczania deficytu:**
1. Bazowe zapotrzebowanie = zużycie_domowe + zużycie_PC
2. Zapotrzebowanie skorygowane = bazowe × margines_bezpieczeństwa (1.1)
3. Zapotrzebowanie całkowite = skorygowane + straty_falownika (również z marginesem)
4. Deficyt przed sprawnością = zapotrzebowanie_całkowite - rezerwa - prognoza_PV
5. Deficyt do załadowania = deficyt / sprawność (np. 15.4 / 0.9 = 17.1 kWh)

**Sprawność magazynu**: W praktyce energia do załadowania uwzględnia straty na ładowaniu i rozładowaniu: `wymagane / (0.9 × 0.9)`.

**Prognoza PV**: Suma prognozy z `detailedHourly` (lub fallback `detailedForecast`) jest liczona dla okna 6:00–koniec taryfy, korygowana kompensacją PV (średnia z kompensacji „dzisiejszej” i z sensora PV Forecast Compensation), a następnie mnożona przez współczynnik wydajności PV.

**Godzina wystarczalności PV (nowe)**:
1. Dla każdej godziny okna 6:00–koniec taryfy wyznacz godzinowe zapotrzebowanie: zużycie_domowe + zużycie_PC + straty (z marginesem).
2. Wyznacz godzinową produkcję PV z prognozy (z uwzględnieniem współczynnika wydajności).
3. Znajdź pierwszą godzinę, w której produkcja PV w tej godzinie pokrywa zapotrzebowanie (godzina wystarczalności).
4. Oblicz deficyt dla okna 6:00–koniec taryfy **oraz** 6:00–godzina wystarczalności.
5. Jeżeli deficyt do godziny wystarczalności jest większy — **to on** jest używany do planowania ładowania.

Ta poprawka zapobiega sytuacji, w której późny wzrost PV maskuje deficyt wczesnych godzin.

**Obliczanie prądu ładowania** (algorytm zaawansowany z ograniczeniami prądu):

Magazyn ma różne limity prądu ładowania w zależności od zakresu SOC:
- 0-50% SOC: max 23A
- 50-70% SOC: max 18A
- 70-90% SOC: max 9A
- 90-100% SOC: max 5A

Wyznaczony docelowy SOC jest zaokrąglany w górę do pełnego procenta, a następnie podlega **Charge Target Safety Margin** (patrz `GLOSSARY.md`): dokleja się 1 punkt procentowy, a wynik jest cięty do `max_soc` — np. wyliczenie 41.0 daje 42, a 99.5 przy `max_soc` 100 daje 100.

Algorytm:
1. Oblicz docelowy SOC na podstawie deficytu energii
2. Podziel ładowanie na fazy odpowiadające zakresom SOC
3. Dla każdej fazy oblicz ile energii będzie ładowane oraz czas przy maksymalnym prądzie
4. Sprawdź czy można załadować całość w czasie pełnego, rozstrzygniętego okna `night_buy_next_window` przy maksymalnych prądach:
   - **Jeśli TAK**: oblicz wymagany średni prąd = `(deficyt × 1000) / (czas_okna × napięcie)`
     - Wybierz mniejszą wartość z: wymagany średni prąd lub maksymalny prąd dla aktualnego zakresu SOC
   - **Jeśli NIE**: ustaw maksymalny prąd (23A) - ładowanie zajmie więcej niż bieżące okno
5. Zaokrąglij do pełnego ampera w górę

Ten algorytm zapewnia:
- Bezpieczne ładowanie z poszanowaniem limitów dla różnych zakresów SOC
- Optymalizację czasu ładowania (nie ładuje za szybko jeśli nie jest to potrzebne)
- Możliwość dopasowania prądu do rzeczywistej długości nocnego okna zakupu

**Uwaga**: wynik prądu może się różnić od prostego wzoru $(kWh/czas\_okna \times 1000)/V$ ze względu na ograniczenia prądu w poszczególnych fazach SOC.

## Praca z sieci (Running From Grid)

Gdy cena zakupu jest płaska (np. taryfa weekendowa od piątku 22:00 do
poniedziałku 06:00), ładowanie magazynu na potrzeby zużycia przynosi stratę:
z 1 kWh kupionej do magazynu dom odbiera tylko η² kWh (`battery_efficiency`
jest sprawnością w jedną stronę). Decyzja i jej uzasadnienie:
`docs/adr/0005-charge-for-consumption-is-gated-by-the-round-trip-price.md`;
pojęcia **Demand Window**, **Demand Window Price** i **Running From Grid**
definiuje `GLOSSARY.md`.

**Bramka ceny.** Uruchamia się tylko wtedy, gdy decyzja ma deficyt na zużycie
(albo działa awaryjny rozszerzony horyzont):

- **Demand Window** = horyzont prognozy tej decyzji: od końca
  `night_buy_next_window` do końca horyzontu zapotrzebowania, nie dalej
  niż do 22:00 — od 22:00 Programami 6, 1 i 2 zarządza Evening Behavior,
  więc rozszerzony horyzont nie jest wyceniany po 22:00, a jego zamrożenie
  kończy się o 21:59, tuż przed uruchomieniem Evening Behavior (21:59:01).
- **Demand Window Price** = zwykła średnia godzinowych cen zakupu
  (`buy_price_sensor`) z tego okresu; cena każdej godziny jest najpierw
  uśredniana z jej punktów. Godzina musi mieć jeden punkt o :00 albo
  komplet czterech punktów kwadransowych — godzina niekompletna oznacza
  brak ceny.
- Zakup jest zablokowany, gdy `cena_okna_nocnego / η² >= Demand Window Price`.
  Przykład: cena 0,60 i η = 0,9 dają koszt energii oddanej 0,741 — zakup jest
  blokowany dla średniej ceny zapotrzebowania do 0,74, a dozwolony od 0,741.
- Bramka nie jest stosowana (ładowanie jak dotąd), gdy brakuje ceny okna
  nocnego albo ceny choć jednej godziny Demand Window (`demand_price_gate:
  unavailable`) oraz gdy któregoś programu z zakresu zamrożenia nie da się
  odczytać albo czas startu któregokolwiek z sześciu programów jest
  nieczytelny lub nieskonfigurowany (`demand_price_gate: hold_unavailable`).

**Zamrożenie programów.** Po zablokowaniu zakupu każdy program, którego
przedział czasu nachodzi na okres od decyzji do końca Demand Window, dostaje
bieżący SOC baterii zaokrąglony w górę (nie niżej niż podłoga SOC, nie wyżej
niż `max_soc`). Przy udokumentowanych godzinach programów są to Programy 6, 1,
2 i 3. Magazyn zachowuje energię, dom pobiera ją z sieci, a PV nadal może
ładować magazyn. Godziny startu programów nie są zmieniane. Program, który
już ma wartość celu, nie jest zapisywany i po zakończeniu zachowuje tę wartość.
Gdy nic nie jest kupowane, prąd ładowania jest zapisywany jako 0 A, co
zatrzymuje ładowanie z sieci włączone przez wcześniejsze uruchomienie tego dnia.

**Arbitraż mimo blokady.** Bramka dotyczy tylko energii na zużycie. Gdy
arbitraż jest aktywny, jego energia jest nadal kupowana: prąd ładowania jest
liczony na okno nocne i ustawiany jak zwykle, a programy trzymają cel
ładowania do końca Demand Window. Typ decyzji to wtedy `charge`;
`running_from_grid` oznacza, że nic nie zostało kupione.

**Zakończenie.** Na końcu Demand Window (a nie na końcu okna nocnego) jedno
zakończenie przywraca każdemu programowi jego **Normal SOC Target** i zeruje
prąd ładowania. Nie dochodzi żadna dodatkowa akcja w ciągu dnia.
Prąd ładowania należy do ładowania, które zapisało go jako ostatnie: jeśli
po Morning Charge prąd ustawił Afternoon Charge, zakończenie Morning Charge
(także ponawiane po błędzie) już go nie zeruje; ponowne uruchomienie
Morning Charge bez zapisu prądu tego nie zmienia. Zakończenie zeruje własny
prąd także wtedy, gdy żaden program nie wymaga przywrócenia (jest planowane
nawet dla samego prądu), a nieudane zerowanie jest ponawiane. Program nadal trzymany
przez Afternoon Charge wraca do wartości zapisanej przez Afternoon Charge.
Program 4 solar reset nie zapisuje Programu 4, dopóki trzyma go oczekujące
zakończenie.

**Sprzedaż w trakcie zamrożenia.** Morning Sell może sprzedawać; jeśli jego
program jest objęty oczekującym planem zakończenia, po sprzedaży SOC tego
programu nie jest przywracany — zostaje na celu sprzedaży do czasu
zakończenia, które ustawi Normal SOC Target.

**Diagnostyka.** Szczegóły decyzji zawierają `buy_window_price`,
`demand_window_price`, `delivered_price` (`cena / η²`) i `demand_price_gate`
(`passed`, `blocked`, `unavailable`, `hold_unavailable`). W historii
optymalizacji `running_from_grid` ma kod akcji `g`.

## Wpływ na maszynę stanów

- NORMAL → CHARGING_FROM_GRID, gdy wymagane jest ładowanie magazynu z sieci

## Efekty sterowania (koncepcyjne)

- Przy rzeczywistej zmianie SOC najpierw ustaw start programu 2 na początek
   rozstrzygniętego `night_buy_next_window`, a następnie ustaw docelowy SOC programu 2.
- Jeśli zapis SOC nie powiedzie się po zmianie czasu, przywróć poprzedni czas
  programu 2 i nie planuj zakończenia.
- Ustaw prąd ładowania z sieci na obliczoną wartość (2h okno ładowania)
- Falownik automatycznie rozpocznie ładowanie do osiągnięcia docelowego SOC
- Zgłoszone zakończenie akcji zeruje prąd ładowania (`grid_charge_current_entity`)
  na **0 A** i trwale resetuje tymczasowy cel Programu 2 do `min_soc` na końcu
   `night_buy_next_window`; reset przetrwa restart Home Assistant i wykona się po
  starcie, jeśli termin już minął.
- W ścieżce bez deficytu (luka ≤ 0,001 kWh) wynik to `secure_energy` albo `no_action`.
  `secure_energy` wymaga potrzebnej rezerwy (`needed_reserve > 0,001 kWh`) oraz celu SOC
  powyżej bieżącego SOC (margines bezpieczeństwa może go podbić); zapisuje tylko SOC programu 2 (bez ładowania z sieci i bez
  zmiany prądu), a log ma `grid_charge_kwh = 0`. Cel SOC powyżej bieżącego bez
  potrzebnej rezerwy powyżej progu to `no_action`.
- `no_action` nie jest pustą operacją: zapis podłogi SOC programu 2 (`min_soc`)
  nadal następuje, gdy różni się od bieżącej wartości, a `entities_changed` zawiera
  tę zmianę. Typ decyzji opisuje klasyfikację biznesową, nie to, czy coś zapisano.

## Zakończenie akcji (reset)

Po osiągnięciu zakończenia rozstrzygniętego okna `night_buy_next_window`
zakończona akcja ładowania trwale przywraca stan bazowy:

1. **Prąd ładowania na 0 A** — jeśli skonfigurowano `grid_charge_current_entity`,
   encja `number` jest ustawiona na 0 bez wcześniejszego odczytu bieżącej
   wartości (zapis ślepy, idempotentny).
2. **SOC programu 2 do `min_soc`** — po pomyślnym zerowaniu prądu.

Kolejność jest istotna: prąd jest zerowany **przed** przywróceniem docelowego
SOC, a oba zapisy leżą w ramach tej samej ścieżki ponownych prób — gdy któryś
zapis zakończy się awarią falownika, zapisany plan zakończenia jest zachowany
i po ok. 5 minutach podjęta jest kolejna próba (oba zapisy są powtarzane, zero
jest idempotentne). Gdy SOC programu 2 jest już równe celowi (różnica ≤ 0,01 pp),
wynik to `no_action` i żadna encja nie jest modyfikowana — prąd również nie
jest wtedy zerowany. Zapis prądu na 0 A jest pomijany, gdy
`grid_charge_current_entity` nie jest skonfigurowany (stan prądu pozostaje bez zmian).
Akceptowane ograniczenie: jeśli akcja nie zarejestrowała planu zakończenia
(np. wynik `no_action`, brak deficytu), ostatnio ustawiony prąd ładowania
pozostaje niewyzerany do czasu następnego udanego zapisu akcji ładowania.

## Obsługa błędów

**UWAGA**: Do ustalenia w przyszłości.

Należy określić zachowanie systemu w przypadku:
- Serwis `heat_pump_predictor.calculate_forecast_energy` nie odpowiada lub zwraca błąd
- Sensor `solcast_pv_forecast_forecast_today` jest niedostępny lub brak atrybutu prognozy
- Sensor godziny końca taryfy ma nieprawidłową wartość lub jest niedostępny
- Sensor `average_daily_losses` jest niedostępny

Możliwe strategie:
- Użycie wartości domyślnych/historycznych
- Pominięcie akcji ładowania (bezpieczne podejście)
- Zalogowanie ostrzeżenia i kontynuacja z częściowymi danymi

**Aktualny stan (implementacja)**:
- Brak sensora końca taryfy → domyślnie 13:00 (z logiem warning)
- Brak PV forecast → PV = 0 kWh (warning)
- Brak serwisu HP → HP = 0 kWh (warning)
- Brak sensora PV w konfiguracji → używany jest fallback do `pv_forecast_today` jeśli dostępny
- Wyłączona Pompa Ciepła → HP = 0 kWh (informacja debug)
- Brak szczegółowej prognozy PV (`detailedHourly` i `detailedForecast`) → PV = 0 kWh (warning)
- Trwa balansowanie → akcja poranna pomijana, log „balancing ongoing”

## Logowanie i powiadomienia

- Zaloguj typ decyzji: brak akcji / ładowanie zaplanowane / praca z sieci
  (`running_from_grid`)
- Zapisz kluczowe wejścia (rezerwa, zapotrzebowanie, deficyt, prognoza PV, docelowy SOC, prąd ładowania)
- Logi zawierają także: zużycie Pompy Ciepła i prognozę PV (jeśli dostępne)
- Podaj krótkie uzasadnienie widoczne dla użytkownika
- Użyj ujednoliconego systemu logowania `log_decision_unified` z pełnym kontekstem

## Przykład działania

### Scenariusz: Niewystarczająca rezerwa

**Wejścia:**
- Aktualny SOC: 45%, Min SOC: 20%, Max SOC: 100%
- Pojemność: 37 Ah × 576V = 21.3 kWh
- Sprawność: 90%, Margines: 1.1
- Przewidywane zużycie domowe 6:00-13:00: 6 kWh
- Przewidywane zużycie PC: 14 kWh
- Straty dzienne: 2.4 kWh
- Przewidywana produkcja PV: 2 kWh

**Decyzja:**
1. Rezerwa: (45% - 20%) × 21.3 = 5.3 kWh
2. Zapotrzebowanie: (6 + 14) × 1.1 + 0.7 = 22.7 kWh
3. Deficyt: (22.7 - 5.3 - 2.0) / 0.9 = 17.1 kWh do załadowania
4. Target SOC: 100% (deficyt przekracza możliwości)
5. Prąd: (17.1 / 2 × 1000) / 576 = 15 A

**Akcja:**
- Ustaw Program 2 SOC na 100%
- Ustaw prąd ładowania na 15 A
- Log: "Battery charging to 100%, deficit 17.1 kWh, reserve 5.3 kWh, required 22.7 kWh, PV 2.0 kWh, current 15 A"
