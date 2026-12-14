# Sprzedaż w szczycie wieczornym — Opis akcji

## Cel

Zarządzanie sprzedażą energii z magazynu wieczorem z użyciem dwóch okien sprzedaży:

- **okno `A`** — wyższa cena wieczorna (Primary Market Window),
- **okno `B`** — niższa cena wieczorna (Secondary Market Window), jeśli ranking je wyznaczył.

Logika działa niezależnie od kolejności czasowej okien (`A First` albo `B First`) i dla każdego wywołania rozstrzyga:

- czy sprzedaż w bieżącym oknie jest dozwolona,
- do której godziny trzeba zachować rezerwę energii w magazynie,
- ile energii można sprzedać w jednej pełnej godzinie według `max_export_power`,
- czy sprzedaż ma zostać rozpoczęta, kontynuowana, czy zakończona przez `sell_restore`.

## Źródło okien i cen

Wszystkie okna są czytane z jednej migawki Market Window Resolvera na początku przebiegu:

- **Okna sprzedaży `A`/`B`**: pełne godziny z cenami `sell_price_sensor` w lokalnym zakresie `[12:00, 22:00)`, z wykluczeniem każdej godziny nachodzącej na Day Buy Window (sensor `evening_sell_window`). Brak kandydatów oznacza brak okna sprzedaży; jeden kandydat jest oknem `A`, a przy co najmniej dwóch najwyższe ceny wyznaczają `A` i `B` w kolejności rankingu. Domyślne okno 17:00 może pozostać odniesieniem prognozy dla innych akcji, ale nie upoważnia do sprzedaży.
- **Cena jutrzejszego poranka**: Primary Market Window jutrzejszego Morning Sell (`morning_sell_window_tomorrow`).
- **Okienko Morning Charge**: Night Buy Window (`night_buy_next_window`), czyli plan nocy 22:00–06:00 identyfikowany datą poranka. Jego początek to start Morning Charge, a jego cena to cena odkupu nocnego.
- **Jutrzejsze Day Buy Window** (`day_buy_next_window`): okno dziennego zakupu dnia, w którym kończy się Night Buy Window.
- **Stan taniej taryfy**: encje `high_tariff_end_hour_sensor` i `high_tariff_start_hour_sensor` (patrz niżej).

## Stan taniej taryfy

Stan taniej taryfy pochodzi z dwóch opcjonalnych encji drogiej taryfy, bo tania taryfa zaczyna się tam, gdzie droga się kończy:

- `high_tariff_end_hour_sensor` — początek kolejnego okresu taniej taryfy,
- `high_tariff_start_hour_sensor` — koniec kolejnego okresu taniej taryfy.

Stan z pełną datą i godziną jest używany wprost. Sama godzina oznacza jej najbliższe wystąpienie.

Jeśli początek wypada przed końcem, trwa droga taryfa. Jeśli koniec wypada przed początkiem, tania taryfa trwa teraz.

Przykłady: w piątek o 21:00 początek to piątek 22:00, a koniec to poniedziałek 06:00. W sobotę o 17:00 koniec to poniedziałek 06:00, a początek to poniedziałek 13:00.

Gdy którakolwiek encja nie jest skonfigurowana, jest niedostępna albo nie zawiera ani daty z godziną, ani godziny, przyjmowane jest, że trwa droga taryfa, a tania zaczyna się dziś o 22:00.

Weekendy i święta nie mają osobnej reguły: wynikają z wartości tych encji i z cen.

## Wyzwalacz

- Godzina okna `A` i opcjonalnie okna `B` z rankingu okien sprzedaży; scheduler uruchamia akcję o pełnej godzinie każdego z nich. Manualne wywołanie może nastąpić o dowolnej porze, ale wymaga niepustego rankingu tego dnia i nadal podlega zabezpieczeniom braku kandydata oraz Running From Grid. Używa ceny i horyzontu wybranego okna z istniejącego kontekstu manualnego, a nie godziny zegarowej wywołania.
- Ręczne wywołanie przez serwis `energy_optimizer.evening_peak_sell`.

## Wejścia

- Aktualny SOC baterii i parametry magazynu (pojemność, napięcie, sprawność, `min_soc`)
- Docelowy SOC programu 5 (rozładowanie do sieci)
- Cena bieżącego okna sprzedaży, cena jutrzejszego Morning Sell
- Cena i początek Night Buy Window, cena i początek jutrzejszego Day Buy Window
- Godzinowe ceny zakupu z `buy_price_sensor`
- Stan taniej taryfy
- `min_arbitrage_price` (PLN/kWh) — próg marży dla godziny arbitrażu
- Przewidywane zużycie w horyzoncie rezerwy:
  - zużycie domowe (czujniki w okienkach 4-godzinnych),
  - zużycie pompy ciepła (integracja zewnętrzna)
- Przewidywana produkcja PV z `pv_efficiency` i kompensacją prognozy
- Rzeczywista produkcja PV (`pv_production_sensor`) do ograniczenia nadwyżki
- Opcjonalny `daily_grid_export_sensor` — eksport do sieci od lokalnej północy, w kWh
- Straty falownika
- Margines bezpieczeństwa (domyślnie 1.1 = +10%)
- Godzina końca wysokiej taryfy `high_tariff_end_hour_sensor` (domyślnie 13:00) — używana tylko jako koniec jutrzejszego okna, gdy nie ma planu Day Buy Window
- `max_export_power` — limit mocy eksportu i cap energii jednej godziny sprzedaży: `hourly_cap_kwh = max_export_power / 1000`
- `max_discharge_power` — limit mocy rozładowania DC
- Encja trybu pracy falownika (`work_mode_entity`) i encja limitu mocy eksportu (`export_power_entity`)
- Tryb testowy (`test_mode`)

## Reguły decyzji

Reguły są stosowane osobno dla każdego okna `A`/`B`, z ceną tego okna.

### 0. Wybór godzin i Running From Grid

- Kandydatem jest każda pełna lokalna godzina w zakresie `[12:00, 22:00)` z dostępną ceną, o ile nie nachodzi na rozstrzygnięte Day Buy Window. Godziny 12:00–13:00 i 21:00–22:00 należą do zakresu; godzina zaczynająca się o 22:00 nie.
- Brak kandydatów oznacza brak sprzedaży, jeden kandydat tworzy tylko okno `A`, a co najmniej dwa tworzą okna `A` i `B` jako dwie najwyższe ceny. Domyślne okno 17:00 nie jest autoryzacją sprzedaży.
- Gdy dla bieżącego planu aktywne jest Running From Grid, dodatkowo obliczana jest średnia cena zakupu z aktualnych danych w zakresie od końca wybranego okna sprzedaży do 22:00. Sprzedaż jest dozwolona tylko, gdy `sell_price > average_future_buy_price * 1.2`. Równość, pusty zakres lub brak ceny którejkolwiek wymaganej godziny blokują tę sesję. Średnia nie jest zapisywana w planie i jest wyliczana ponownie dla każdej decyzji.
- Ta bramka jest dodatkowym warunkiem dla Running From Grid; nie zmienia istniejących reguł arbitrażu, sprzedaży nadwyżki, rezerwy ani Safety SOC Floor.

### Ciągłość sesji i przywracanie

Przywrócenie ustawień falownika jest planowane na koniec każdego ciągłego bloku wybranych godzin sprzedaży. Nieprzylegające do siebie okna są oddzielnymi sesjami, więc ustawienia zostają przywrócone pomiędzy nimi. Odświeżenie rankingu nie przerywa już rozpoczętej jednogodzinnej sesji; po jej końcu sprzedaż jest kontynuowana tylko wtedy, gdy ranking po odświeżeniu zawiera przyległą wybraną godzinę. W przeciwnym razie wykonywane jest przywrócenie.

### 1. Warunek ceny jutrzejszego poranka

Cena bieżącego okna musi być wyższa niż cena jutrzejszego Morning Sell. W przeciwnym razie:

- w **pierwszym** oknie → `no_action`,
- w **drugim** oknie przy aktywnej sprzedaży → `sell_restore`.

Warunek jest pomijany, gdy cena jutrzejszego poranka jest nieznana, gdy brakuje ceny bieżącego okna albo gdy `buy_price_sensor` nie jest skonfigurowany.

### 2. Warunek ceny odkupu nocnego

Sprawdzane jest, czy cena bieżącego okna jest wyższa niż `1.2 ×` cena Night Buy Window. Bez ceny Night Buy Window warunek jest niespełniony.

### 3. Warunek 2 spełniony — sprzedaż z odkupem (`high_sell`)

- Rezerwa jest liczona od końca okna sprzedaży do startu Morning Charge (początek Night Buy Window).
- Arbitraż może ją skrócić: rezerwa kończy się na pierwszej godzinie, w której `cena zakupu + min_arbitrage_price < cena sprzedaży`.
- Godzina arbitrażu jest szukana od początku taniej taryfy, a gdy tania taryfa już trwa, od końca okna sprzedaży. Szukanie kończy się przed startem Morning Charge.
- Jeśli w przeszukiwanym zakresie brakuje ceny którejkolwiek godziny, arbitraż nie skraca rezerwy.
- Gdy godzina arbitrażu wypada zaraz po oknie sprzedaży, rezerwa wynosi zero.
- Nadwyżka bazowa: `max(0, rezerwa_magazynu + prognoza_PV - zapotrzebowanie)`.

### 4. Warunek 2 niespełniony — sprzedaż samej nadwyżki (`sell`)

Odkup w nocy się nie opłaca, więc sprzedawana jest tylko energia niepotrzebna do czasu, gdy jutro pojawi się PV albo tani zakup dzienny:

- **Jutro PV osiąga samowystarczalność**: rezerwa jest liczona do godziny samowystarczalności.
- **Nie osiąga, a cena bieżącego okna jest wyższa niż `1.2 ×` cena jutrzejszego Day Buy Window**: rezerwa jest liczona do początku Day Buy Window.
- **W pozostałych przypadkach**: brak sprzedaży. Bez ceny Day Buy Window warunek jest niespełniony.

Bilans jest liczony w dwóch oknach: dziś od godziny po bieżącej do 24:00 oraz jutro od 00:00 do końca rezerwy. Nadwyżka bazowa: `max(0, rezerwa_magazynu - (today_net + tomorrow_net))`.

### 5. Podział energii między okna

`hourly_cap_kwh = max_export_power / 1000` ogranicza energię jednej godziny sprzedaży.

#### `A First`

- W pierwszym oknie `A` sprzedawane jest `min(surplus_kwh, hourly_cap_kwh)`.
- W drugim oknie `B` sprzedawana jest tylko pozostałość.
- Jeśli w drugim oknie nie ma już nadwyżki, a sprzedaż jest aktywna, uruchamiany jest `sell_restore`.

#### `B First`

- W pierwszym oknie `B` zachowywana jest energia na późniejsze lepsze okno `A`:
  - `reserved_for_A = min(surplus_kwh, hourly_cap_kwh)`
  - `overflow_for_B = max(0, surplus_kwh - reserved_for_A)`
- `B` sprzedaje tylko `overflow_for_B`.
- Późniejsze okno `A` sprzedaje `min(surplus_kwh, hourly_cap_kwh)`.
- Jeśli w późniejszym `A` nie ma już nic do sprzedaży, a sprzedaż jest aktywna, uruchamiany jest `sell_restore`.

## Ścieżki awaryjne

- **Brak ceny bieżącego okna**: sprzedaż samej nadwyżki bez warunków cenowych. Rezerwa do jutrzejszej samowystarczalności PV, a gdy jej nie ma, do godziny końca wysokiej taryfy.
- **Brak `buy_price_sensor`**: gdy `cena okna - cena Night Buy Window > min_arbitrage_price`, sprzedaż `high_sell` z rezerwą do 22:00; w przeciwnym razie sprzedaż samej nadwyżki jak wyżej.
- **`buy_price_sensor` skonfigurowany, ale bez danych cenowych**: jak przy niespełnionym warunku 2.

## Diagram (Mermaid)

```mermaid
graph TD
   A[Run evening peak sell window] --> B[Resolve window metadata]
   B --> C{Selected sell candidate exists}
   C -->|no| D[No action]
   C -->|yes| C1{Running From Grid active}
   C1 -->|yes| C2{Sell price > 1.2 x future average buy price}
   C2 -->|no or incomplete| D
   C1 -->|no| E{Price above tomorrow morning price}
   C2 -->|yes| E
   E -->|no, first window| D
   E -->|no, second window, sell active| F[Sell restore]
   E -->|yes| G{Price above 1.2 x Night Buy price}

   G -->|yes| H[Search arbitrage hour from low tariff start to Morning Charge start]
   H -->|found| I[Reserve to arbitrage hour]
   H -->|not found| J[Reserve to Morning Charge start]

   G -->|no| K{PV sufficiency tomorrow}
   K -->|yes| L[Reserve to PV sufficiency hour]
   K -->|no| M{Price above 1.2 x Day Buy price}
   M -->|yes| N[Reserve to Day Buy start]
   M -->|no| D

    I --> O[Compute surplus above reserve]
    J --> O
    L --> O
    N --> O
    O --> P[Apply A/B window order rules]
    P --> Q[Apply Daily Export Budget or legacy production clamp, then inverter limits]
    Q --> R[No action when target SOC is below min_soc or not below current SOC]
    Q --> S[Persist restore and write inverter settings]
```

## Wykonanie sprzedaży

**Ograniczenia nadwyżki:**

- Gdy `daily_grid_export_sensor` ma poprawny odczyt, nadwyżka jest ograniczana do pozostałego dobowego budżetu eksportu (Daily Export Budget):
  `max(0, pv_production_sensor + pv_forecast_remaining - export_dziś)`. Ten budżet zastępuje
  wcześniejsze ograniczenie wyłącznie do aktualnej produkcji PV i jest stosowany przed limitami falownika.
- Brakująca, niepoprawna, ujemna lub nieskończona składowa produkcji albo pozostałej prognozy
  wnosi `0 kWh` do dobowego budżetu eksportu.
- Brak sensora eksportu albo jego odczyt `unknown`, `unavailable`, nienumeryczny, ujemny lub
  nieskończony pomija stosowanie dobowego budżetu eksportu, ale zachowuje dotychczasowe ograniczenie do `pv_production_sensor`.
- Decyzja projektowa: `docs/adr/0006-sells-are-capped-by-the-daily-export-budget-read-from-an-external-meter.md`.
- Do limitu DC: `max(0, max_discharge_power × sprawność × czas_okna - zużycie_w_oknie)`. Gdy limit nie zostawia energii do sprzedaży → `no_action`.
- Do limitu eksportu: `max_export_power × czas_okna / 1000`.

**Docelowy SOC:**

- Energia pobierana z magazynu: `(eksport + zużycie_w_oknie_sprzedaży) / sprawność`.
- `raw_target_soc = current_soc - kwh_to_soc(energia)`; wynik jest zaokrąglany w dół do pełnego procenta.
- Gdy zaokrąglony wynik wypada poniżej `min_soc`, sprzedaż jest pomijana (`no_action`, „insufficient battery energy above minimum SOC").
- Gdy docelowy SOC nie jest niższy od bieżącego → `no_action`.

**Moc eksportu:**

- `min(ceil(eksport_kwh / czas_okna × 100) × 10, max_export_power)` W.

## Wpływ na maszynę stanów

- `NORMAL → SELLING_TO_GRID`, gdy bieżące okno uruchamia sprzedaż (`Export First` + docelowy SOC programu 5).
- `SELLING_TO_GRID → NORMAL`, gdy drugie okno wywoła `sell_restore` albo gdy zadziała fallback restore z harmonogramu.

## Efekty sterowania

- Ustawienie trybu pracy falownika na `Export First`
- Ustawienie docelowego SOC programu 5
- Ustawienie limitu mocy eksportu dla wyliczonej ilości energii w danym oknie
- Zapis danych do przywrócenia ustawień po zakończeniu ciągłej sesji sprzedaży
- Jeśli program sprzedaży jest objęty oczekującym planem zakończenia ładowania
  (Running From Grid, ADR 0005), dane przywrócenia dostają `skip_prog_soc` i
  `sell_restore` nie zapisuje SOC tego programu — zostaje on na celu sprzedaży
  do zakończenia ładowania, które ustawia Normal SOC Target
- Wywołanie `sell_restore` na końcu sesji, również pomiędzy nieprzylegającymi oknami
- Przy błędzie zapisu do falownika wycofanie zmian i wynik `sell_failed`
- W trybie testowym (`test_mode`) zapisy do falownika są pomijane

## Obsługa błędów

- Brak wymaganych encji SOC → zakończenie na etapie walidacji wejścia
- Brak ceny Night Buy Window → warunek 2 niespełniony
- Brak ceny Day Buy Window → warunek ceny Day Buy niespełniony
- Brak encji taniej taryfy → przyjęcie drogiej taryfy do 22:00
- Brak nadwyżki → `no_action` albo `sell_restore` w drugim oknie przy aktywnej sprzedaży
- Brak prognozy PV/HP lub strat → przyjmowane wartości 0 zgodnie z helperami
- Brak użytecznego licznika eksportu → pominięcie stosowania dobowego budżetu eksportu i zachowanie dotychczasowego ograniczenia do produkcji PV
- Z poprawnym licznikiem brak `pv_production_sensor` albo pozostałej prognozy → ta składowa wnosi `0 kWh`
- Wyczerpany budżet → `no_action` z powodem
  `Daily Export Budget exhausted: {pv_budget:.3f} kWh of PV energy today, {exported_today:.3f} kWh already exported`
  i bez zapisów do falownika

## Logowanie i diagnostyka

- Typ decyzji: `high_sell` / `sell` / `no_action` / `sell_restore` / `sell_failed`
- Metadane okna: `A/B`, godzina bieżącego okna, źródło okna
- `sell_horizon_mode`: `arbitrage` (rezerwa do godziny arbitrażu), `night_buy_window` (rezerwa do startu Morning Charge), `normal` (sprzedaż samej nadwyżki), `static_fallback` (brak `buy_price_sensor`)
- Warunek 2: `buy_window_reference_price`, `buy_window_reference_source`, `buy_window_price_limit`
- Warunek ceny Day Buy: `day_buy_reference_price`, `day_buy_reference_source`, `day_buy_price_limit`
- Arbitraż: `arbitrage_hour`, `arbitrage_buy_price`, `arbitrage_margin`, `arbitrage_reason`
- Dla `high_sell`: `reserve_kwh`, `required_kwh`, `pv_forecast_kwh`, `heat_pump_kwh`, `losses_kwh`, okno godzinowe
- Dla `sell`: `today_net_kwh`, `tomorrow_net_kwh`, `total_needed_kwh`, `sufficiency_hour`
- Diagnostyka dobowego budżetu eksportu: `daily_pv_generation_kwh`, `daily_grid_exported_today_kwh`,
  `daily_pv_remaining_budget_kwh`, `daily_export_cap_applied`, `daily_export_cap_reduced`
- Ujednolicony system logowania `log_decision_unified`
