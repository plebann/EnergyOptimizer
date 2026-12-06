# Zachowanie popołudniowe (start `day_buy_window`) — Opis akcji

## Semantyka planu

Ładowanie używa bieżącego `day_buy_window`, wyznaczanego w zakresie niskiej
taryfy od `high_tariff_end_hour_sensor` do `high_tariff_start_hour_sensor`
(domyślnie 13:00-15:00). Bez planu `day_buy_window` na dziś akcja nie jest
planowana, a ręczne wywołanie jest pomijane. Granicą ochronnego horyzontu jest
start planu `night_buy_next_window`; gdy plan nie jest jeszcze dostępny, używana
jest stała granica 22:00. Planowanie następnego dnia startuje po 14:00, a
rotacja obu typów planów jest atomowa o 06:01.

## Cel

1. **Ładowanie ochronne**: doładować magazyn z sieci w `day_buy_window` tak, aby
   do startu następnego okna nocnego dom nie musiał pobierać energii z sieci.
2. **Arbitraż**: opcjonalnie doładować dodatkową energię, która zostanie
   sprzedana w `evening_sell_window`.

Obie wielkości wynikają z godzinowej symulacji fizycznej magazynu, a nie z
bilansu sumarycznego.

## Aktualna granica horyzontu zapotrzebowania

Symulacja obejmuje godziny od **początku** `day_buy_window` do początku
`night_buy_next_window`. Samowystarczalność PV nie skraca tego horyzontu.
Gdy okno nocne jest oknem domyślnym (brak planu), horyzont kończy się o 22:00.

## Wyzwalacz

- Scheduler: początek `day_buy_window` (pełna godzina, sekunda 1). Bez
  `day_buy_window` na dziś akcja nie jest planowana.
- Ręcznie: serwis `energy_optimizer.afternoon_grid_charge` (opcjonalne
  `entry_id` i `margin`, domyślnie 1.1).

## Wejścia (koncepcyjne)

- Aktualny SOC baterii
- Parametry magazynu: pojemność, napięcie, `min_soc`, `max_soc`, `min_soc_pv`,
  sprawność w jedną stronę (`battery_efficiency`), maksymalny prąd ładowania
- Encje Programu 4: SOC i czas startu (obie wymagane)
- Encja prądu ładowania z sieci `grid_charge_current_entity` (wymagana)
- Prognozy godzinowe w horyzoncie:
  - zużycie domowe (z czujników w okienkach 4-godzinnych)
  - zużycie Pompy Ciepła (integracja zewnętrzna; 0, gdy Pompa Ciepła wyłączona)
  - straty falownika
  - produkcja PV z kompensacją prognozy (bez `pv_efficiency`)
- Margines bezpieczeństwa zapotrzebowania (domyślnie 1.1)
- `day_buy_window`: godziny ładowania i cena (Arbitrage Buy Reference)
- `evening_sell_window` (okno główne): godzina startu i cena sprzedaży
- `min_arbitrage_price` (PLN/kWh) – minimalny próg **Arbitrage Margin**
- Godzinowe ceny zakupu z `buy_price_sensor` od początku `day_buy_window` do
  22:00 — do bramki ceny (patrz „Praca z sieci”)
- Encja SOC Programu 5 — opcjonalna; potrzebna do zamrożenia w trybie pracy
  z sieci
- Sensor wsparcia z sieci po południu (afternoon grid assist) — wyjście

## Przebieg decyzji (wysoki poziom)

1. **Warunki wstępne**:
   - brak `day_buy_window` na dziś → `no_action`, nic nie jest zapisywane
   - brak encji prądu ładowania z sieci albo czasu startu Programu 4 →
     `charge_failed`
2. **Prognozy**: zebranie prognoz godzinowych dla horyzontu.
3. **Ładowanie ochronne**: symulacja bez ładowania z sieci. Jeśli dom nie
   pobiera w niej energii z sieci, a SOC nie jest poniżej `min_soc`, ochrona
   wynosi 0. W przeciwnym razie szukana jest **najmniejsza** równomierna stawka
   ładowania (kWh z sieci na godzinę okna), przy której prognozowany pobór domu
   z sieci spada do zera i odbudowana jest ewentualna strata poniżej `min_soc`.
   Gdy nawet największa stawka przyjmowana przez magazyn nie wystarcza, używana
   jest ta największa, a brakująca energia trafia do
   `uncovered_reserve_deficit_kwh`.
4. **Bramka ceny okna zapotrzebowania** (tylko gdy ochrona > 0): jeśli
   `cena_day_buy_window / η² >= Demand Window Price` (średnia do 22:00),
   ochrona nie jest kupowana, plan jest liczony ponownie bez niej, a Programy
   4 i 5 trzymają magazyn do 22:00 (patrz „Praca z sieci”).
5. **Arbitraż**: po przejściu bramki marży szukana jest **największa**
   równomierna stawka dodatkowego ładowania, która w symulacji nie pogarsza
   planu ochronnego (patrz „Arbitraż”).
6. **Sterowanie**: z końcowej symulacji wynikają cel SOC Programu 4 i prąd
   ładowania. Sensor wsparcia z sieci jest włączany, gdy ochrona > 0.
7. **Typ decyzji**:
   - planowane ładowanie z sieci > 0,001 kWh → `charge`
   - zakup zablokowany bramką ceny i brak ładowania → `running_from_grid`
   - brak ładowania, ale PV podnosi SOC w oknie ładowania → `secure_energy`
   - w pozostałych przypadkach → `no_action`

## Diagram (Mermaid)

```mermaid
flowchart TD
   AC_start([Run afternoon charge]) --> AC_window{Day Buy Window planned?}
   AC_window -->|no| AC_skip[No action]
   AC_window -->|yes| AC_inputs[Gather hourly forecasts]
   AC_inputs --> AC_base[Find minimal protection charge by simulation]
   AC_base --> AC_gate{"Protection > 0 and buy price / η² not below Demand Window Price?"}
   AC_gate -->|no, price missing or Program 5 unreadable| AC_arb[Find maximal arbitrage charge by simulation]
   AC_gate -->|yes| AC_blocked[Drop protection, hold Programs 4 and 5 to 22:00]
   AC_blocked --> AC_arb
   AC_arb --> AC_total{Planned grid charge > 0?}
   AC_total -->|yes| AC_charge[Charge scheduled]
   AC_total -->|no, purchase blocked| AC_rfg[Running from grid]
   AC_total -->|no, PV raises SOC in the charge window| AC_secure[Secure energy]
   AC_total -->|no, otherwise| AC_reset[No action]
   AC_inputs -.-> AC_inputs_note[Note: usage, heat pump, losses and PV per hour from Day Buy start to next Night Buy start]
   AC_base -.-> AC_base_note[Note: protection covers forecast load grid import and an SOC below min_soc; grid assist on when protection > 0]
   AC_gate -.-> AC_gate_note[Note: Demand Window Price is the average hourly buy price from Day Buy start to 22:00]
   AC_arb -.-> AC_arb_note[Note: needs Arbitrage Margin above min_arbitrage_price; must not reduce stored PV or raise load grid import]
   AC_charge -.-> AC_charge_note[Note: set Program 4 start, SOC and grid charge current]
   AC_rfg -.-> AC_rfg_note[Note: Programs 4 and 5 hold the battery, restored at 22:00]
   AC_reset -.-> AC_reset_note[Note: Program 4 start and SOC still written when they differ, grid charge current set to 0]
```

### Symulacja godzinowa

Każda godzina horyzontu jest przeliczana w tej kolejności:

1. **Sprzedaż wirtualna** (tylko w godzinie startu okna sprzedaży, przy
   arbitrażu): z magazynu schodzi energia arbitrażowa, najwyżej tyle, ile jest
   ponad `min_soc`.
2. **Ładowanie ochronne z sieci** (tylko w godzinach `day_buy_window`):
   ograniczone godzinową zdolnością przyjęcia energii przy planowanym prądzie
   (profil prądu zależny od SOC) oraz `max_soc`.
3. **Zużycie domu**: `(zużycie_domowe + Pompa Ciepła + straty) × margines`.
   Najpierw pokrywa je PV, potem magazyn (do `min_soc`), reszta to pobór domu
   z sieci.
4. **Nadwyżka PV** trafia do magazynu do `max_soc`; reszta to eksport.
5. **Ładowanie arbitrażowe z sieci** (tylko w godzinach `day_buy_window`):
   w miejsce i zdolność prądową, które zostały po punktach 2 i 4.

**Sprawność magazynu** (`η`, w jedną stronę) jest liczona osobno przy każdym
przepływie: z 1 kWh pobranej z sieci lub z nadwyżki PV magazyn zapisuje `η`
kWh, a z 1 kWh zapisanej dom albo sprzedaż dostaje `η` kWh. Energia kupiona z
sieci i oddana później ma więc sprawność `η²`.

Stawki ładowania są wyrażone po stronie sieci (kWh na godzinę okna). Górna
granica stawki to `max_charge_current × napięcie / 1000 / η`.

### Arbitraż

Arbitraż jest wyłączony, gdy zachodzi którykolwiek z warunków (pole
`arbitrage_reason` w szczegółach decyzji):

- `protection_infeasible` — ładowanie ochronne nie pokrywa zapotrzebowania
- `missing_sell_price` — brak ceny `evening_sell_window`
- `missing_buy_reference_price` — brak ceny `day_buy_window`
- `margin_below_threshold` — `cena_sprzedaży − cena_day_buy_window <=
  min_arbitrage_price`
- `sell_window_outside_horizon` — okno sprzedaży leży poza horyzontem albo nie
  po ostatniej godzinie ładowania
- `missing_charge_window` — `day_buy_window` nie ma żadnej godziny ładowania
- `no_physical_capacity` — symulacja nie przyjmuje żadnej dodatkowej energii

Próg marży działa tylko jako bramka on/off i nie skaluje wolumenu.

Po przejściu bramki szukana jest największa równomierna stawka arbitrażu, dla
której symulacja spełnia wszystkie warunki:

- cała zaplanowana energia z sieci (ochrona i arbitraż) zostaje przyjęta przez
  magazyn
- w żadnej godzinie magazyn nie przyjmuje mniej PV niż w planie bez arbitrażu
  — arbitraż nie wypycha PV na eksport
- prognozowany pobór domu z sieci nie rośnie
- sprzedaż wirtualna `stawka × liczba_godzin_ładowania × η²` jest w całości
  zrealizowana w godzinie startu okna sprzedaży

Nie ma osobnego limitu z dziennej prognozy PV: prognoza godzinowa ogranicza
arbitraż wyłącznie przez drugi warunek. Duża nadwyżka PV przed oknem sprzedaży
zmniejsza arbitraż, mała go nie ogranicza.

### Cel SOC i prąd ładowania

- **Docelowy SOC Programu 4** = najwyższy SOC osiągany w symulacji w godzinach
  ładowania, zaokrąglony w górę do pełnego procenta, plus **Charge Target
  Safety Margin** (1 pp, patrz `GLOSSARY.md`), cięty do `max_soc`.
- **Prąd ładowania z sieci** = `(stawka_ochrony + stawka_arbitrażu) × η × 1000
  / napięcie`, zaokrąglony w górę do pełnego ampera i cięty do maksymalnego
  prądu ładowania; 0 A, gdy nic nie jest planowane.

### Typ decyzji

Planowane ładowanie z sieci > 0,001 kWh to `charge`. Przy braku ładowania
wynik to `secure_energy`, gdy niezaokrąglony prognozowany szczyt SOC w oknie
ładowania przekracza bieżący SOC o więcej niż 0,001 kWh, a zapisany cel jest
powyżej bieżącego SOC — np. słoneczne popołudnie podnosi baterię. Log ma wtedy
`program_number = 4` i `grid_charge_kwh = 0`. Zakup zablokowany bramką ceny
daje `running_from_grid`. W przeciwnym razie wynik to `no_action`; zapis SOC
Programu 4 nadal następuje, a `entities_changed` zawiera go zgodnie z prawdą.

## Praca z sieci (Running From Grid)

Zasada jest ta sama co w Morning Charge: gdy energia kupiona do magazynu
kosztuje po stratach nie mniej niż energia pobrana wprost z sieci, zakup na
zużycie nie ma sensu. Decyzja i jej uzasadnienie:
`docs/adr/0005-charge-for-consumption-is-gated-by-the-round-trip-price.md`;
pojęcia **Demand Window**, **Demand Window Price** i **Running From Grid**
definiuje `GLOSSARY.md`.

**Bramka ceny.** Uruchamia się tylko wtedy, gdy plan zawiera ładowanie
ochronne (deficyt bazowy > 0):

- **Demand Window Price** = zwykła średnia godzinowych cen zakupu
  (`buy_price_sensor`) od początku `day_buy_window` do 22:00. Godziny po 22:00
  nie są ani uśredniane, ani zamrażane — od 22:00 Programami 6, 1 i 2 zarządza
  Evening Behavior.
- Zakup jest zablokowany, gdy `cena_day_buy_window / η² >= Demand Window Price`
  (cena 0,60 i η = 0,9 → blokada do średniej 0,74).
- Bramka nie jest stosowana (ładowanie jak dotąd), gdy brakuje ceny
  `day_buy_window` albo ceny choć jednej godziny — także gdy godzina ma
  niekompletny zestaw punktów kwadransowych (`demand_price_gate:
  unavailable`) oraz gdy SOC Programu 5 nie da się odczytać lub encja nie jest
  skonfigurowana (`demand_price_gate: hold_unavailable`).

**Zamrożenie Programów 4 i 5.** Po zablokowaniu zakupu plan jest liczony
ponownie bez ładowania ochronnego, a symulacja do 22:00 pozwala magazynowi
zasilać dom tylko energią ponad trzymany poziom (energia początkowa,
podniesiona o ładowanie z sieci) — czyli PV zmagazynowanym w trakcie
zamrożenia; po 22:00 magazyn znów zasila dom bez ograniczeń. Programy 4 i 5 dostają ten sam cel: wyliczony cel Programu 4, nie niższy
niż bieżący SOC zaokrąglony w górę (i nie niższy niż `min_soc`). Magazyn
zachowuje energię do 22:00, dom pobiera ją z sieci, PV nadal może ładować.

**Arbitraż mimo blokady.** Energia arbitrażowa jest nadal kupowana: prąd
ładowania jest liczony na `day_buy_window` i ustawiany jak zwykle, a Programy
4 i 5 trzymają cel ładowania do 22:00. Typ decyzji to wtedy `charge`;
`running_from_grid` oznacza, że nic nie zostało kupione.

**Zakończenie.** Przy blokadzie zakończenie następuje o 22:00 zamiast na końcu
`day_buy_window`: Programy 4 i 5 wracają do wartości sprzed zamrożenia
(**Normal SOC Target**), a prąd ładowania jest zerowany tym samym
zakończeniem. Zwykły reset Programu 4 do `min(SOC baterii, min_soc_pv)` na
końcu `day_buy_window` wtedy nie występuje.

**Sprzedaż w trakcie zamrożenia.** Evening Sell może sprzedawać z Programu 5.
Sprzedaż, która zastaje swój program w oczekującym planie zakończenia, nie
przywraca potem jego SOC: program zostaje na celu sprzedaży, a o 22:00
zakończenie ustawia Normal SOC Target. Przykład: P4 = 20, P5 = 12 →
zamrożenie na 50 → Evening Sell ustawia P5 = 12 → po 22:00 P4 = 20, P5 = 12,
niezależnie od kolejności przywrócenia sprzedaży i zakończenia.

**Ponowne uruchomienie tego samego dnia.**

- Zakup po wcześniejszej blokadzie: zamrożone programy trafiają do zakończenia
  tego zakupu i są zwalniane na końcu `day_buy_window`.
- Blokada po wcześniejszym zakupie: jako Normal SOC Target Programu 4
  zapisywane jest `min(SOC baterii, min_soc_pv)`, a nie tymczasowy cel
  wcześniejszego ładowania.
- Program nadal objęty oczekującym zakończeniem Morning Charge zachowuje
  Normal SOC Target zapisany przez Morning Charge.
- Nieudane zamrożenie (błąd zapisu Programu 5 albo prądu ładowania) po
  czystym wycofaniu zapisów przywraca plan
  zakończenia sprzed zamrożenia (wcześniejsze ładowanie zachowuje swoje
  zakończenie na końcu `day_buy_window`); gdy planu nie było, plan jest usuwany.

**Diagnostyka.** Szczegóły decyzji zawierają `buy_window_price`,
`demand_window_price`, `delivered_price` (`cena / η²`) i `demand_price_gate`
(`passed`, `blocked`, `unavailable`, `hold_unavailable`). W historii
optymalizacji `running_from_grid` ma kod akcji `g`.

## Wpływ na maszynę stanów

- NORMAL → CHARGING_FROM_GRID, gdy wymagane jest ładowanie magazynu z sieci

## Efekty sterowania (koncepcyjne)

Zapisy następują w tej kolejności, także w ścieżce bez ładowania:

1. **Czas startu Programu 4** na początek `day_buy_window` — tylko gdy godzina
   lub minuta różni się od bieżącej wartości. Ustawienie jest trwałe i nie jest
   przywracane. Zapis następuje przed SOC i prądem, aby falownik nie czekał na
   wcześniejszy, przyszły start programu.
2. **Docelowy SOC Programu 4** — tylko gdy różni się od bieżącej wartości.
3. **Prąd ładowania z sieci** — zapisywany zawsze (0 A, gdy nic nie jest
   planowane).
4. **SOC Programu 5** — tylko przy zakupie zablokowanym bramką ceny (patrz
   „Praca z sieci”).

Dodatkowo:

- Gdy limit prądu ładowania magazynu (`charge_current_entity`) jest niższy od
  wyliczonego prądu ładowania z sieci, jest podnoszony do maksymalnego prądu
  ładowania.
- Sensor wsparcia z sieci po południu jest włączony, gdy ładowanie ochronne
  > 0 (arbitraż go nie włącza), w przeciwnym razie wyłączony.
- Zakończenie jest planowane, gdy zmieniono SOC Programu 4, ustawiono prąd
  ładowania > 0 albo zakup został zablokowany. Przy zablokowanym zakupie plan
  jest zapisywany przed pierwszym zapisem SOC.
- Akcja i jej zakończenie wykonują się pod blokadą wspólną z Morning Charge
  i jego zakończeniem, więc ręczne i zaplanowane uruchomienia oraz
  zakończenie Morning Charge na początku `day_buy_window` nie nakładają się.
  Tę samą blokadę bierze Evening Behavior.
- Prąd ładowania należy do ładowania, które zapisało go jako ostatnie:
  gdy Morning Charge startuje o 22:00 i ustawia prąd, zakończenie
  zamrożenia Afternoon Charge o 22:00 przywraca Programy 4 i 5, ale prądu
  już nie zeruje.

## Zakończenie akcji (reset)

Po osiągnięciu zakończenia rozstrzygniętego okna `day_buy_window`
zakończona akcja ładowania trwale przywraca stan bazowy:

1. **Prąd ładowania na 0 A** — jeśli skonfigurowano `grid_charge_current_entity`,
   encja `number` jest ustawiana na 0 bez wcześniejszego odczytu bieżącej
   wartości (zapis ślepy, idempotentny).
2. **SOC programu 4 do `min(SOC baterii, min_soc_pv)`** — po pomyślnym
   zerowaniu prądu.

Kolejność jest istotna: prąd jest zerowany **przed** przywróceniem docelowego
SOC, a oba zapisy leżą w ramach tej samej ścieżki ponownych prób — gdy któryś
zapis zakończy się awarią falownika, zapisany plan zakończenia jest zachowany i
po ok. 5 minutach podjęta jest kolejna próba (oba zapisy są powtarzane, zero
jest idempotentne). Gdy SOC programu 4 jest już równy celowi (różnica
≤ 0,01 pp), wynik to `no_action` i żadna encja nie jest modyfikowana — prąd
również nie jest wtedy zerowany. Zapis prądu na 0 A jest pomijany, gdy
`grid_charge_current_entity` nie jest skonfigurowany. Akceptowane ograniczenie:
jeśli akcja nie zarejestrowała planu zakończenia, ostatnio ustawiony prąd
ładowania pozostaje niewyzerany do czasu następnego udanego zapisu akcji
ładowania.

Czasu startu Programu 4 zakończenie nie przywraca. Plan zakończenia przetrwa
restart Home Assistant. Przy zakupie zablokowanym bramką ceny zakończenie
przebiega inaczej — patrz „Praca z sieci”.

## Obsługa błędów

- Brak `day_buy_window` na dziś → `no_action` „Afternoon charge skipped: no Day
  Buy Window”, bez zapisów
- Brak odczytu SOC Programu 4 albo SOC baterii → akcja jest przerywana bez
  zapisów
- Brak `grid_charge_current_entity` albo encji czasu startu Programu 4 →
  `charge_failed`
- Czas startu Programu 4 nieczytelny albo błąd jego zapisu → `charge_failed`,
  kolejne zapisy nie są wykonywane
- Błąd zapisu prądu ładowania → zapis SOC Programu 4 jest wycofywany, wynik
  `charge_failed`
- Błąd zapisu SOC Programu 5 przy zamrożeniu → prąd ładowania jest zerowany,
  a zapis Programu 4 wycofywany (każdy zapis osobno), wynik `charge_failed`.
  Plan zakończenia, zapisany przed pierwszym zapisem zamrożenia, jest usuwany
  po udanym wycofaniu; gdy wycofanie się nie powiedzie, plan zostaje i
  zakończenie o 22:00 przywraca programy
- Ładowanie ochronne niewykonalne w `day_buy_window` → ładowanie z największą
  przyjmowaną stawką, brak arbitrażu (`protection_infeasible`), brakująca
  energia w `uncovered_reserve_deficit_kwh`
- Braki danych cenowych → brak arbitrażu (fail-closed) i niestosowanie bramki
  ceny okna zapotrzebowania (ładowanie jak dotąd)

## Logowanie i powiadomienia

- Typ decyzji: `charge` / `running_from_grid` / `secure_energy` / `no_action` /
  `charge_failed`
- Uzasadnienie: wolumen ochrony, wolumen arbitrażu i prognozowany pobór domu
  z sieci
- Szczegóły decyzji:
  - sterowanie: `current_soc`, `target_soc`, `program_soc`, `charge_current_a`
  - plan: `planned_grid_charge_kwh`, `protection_grid_charge_kwh`,
    `arbitrage_grid_charge_kwh`, `grid_charge_stored_kwh`,
    `uncovered_reserve_deficit_kwh`
  - prognoza z symulacji: `forecast_consumption_kwh`,
    `forecast_pv_surplus_kwh`, `pv_stored_kwh`, `forecast_export_kwh`,
    `projected_load_grid_import_kwh`, `projected_end_soc`,
    `physical_free_space_end_kwh`
  - okna: `window_start_hour`, `window_end_hour` (horyzont), `window_start`,
    `window_end` (`day_buy_window`)
  - arbitraż: `arbitrage_reason`, `sell_price`, `buy_reference_price`,
    `buy_reference_source`, `arbitrage_margin`, `min_arbitrage_price`
  - bramka ceny: `buy_window_price`, `demand_window_price`, `delivered_price`,
    `demand_price_gate`
- Diagnostyka: `virtual_arbitrage_sale_kwh` i `hourly_trace` (przebieg
  symulacji godzina po godzinie)
- Ujednolicony system logowania `log_decision_unified` z pełnym kontekstem
