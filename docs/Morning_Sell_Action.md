# Sprzedaż w szczycie porannym — Opis akcji

## Semantyka planu

`day_buy_window` i `day_buy_next_window` są wybierane po dacie docelowego planu,
a nie po zegarze. To samo dzienne okno dostarcza granicę horyzontu i cenę
referencyjną arbitrażu. `morning_sell_buy_reference` pozostaje niezależną
średnią ceną w przedziale `[restore_hour, tariff_end_hour)`.

## Cel

Sprzedaż nadwyżki energii z magazynu w oknie porannego szczytu cenowego, gdy bateria dysponuje
energią powyżej poziomu niezbędnego do pokrycia zapotrzebowania w pełnym horyzoncie porannym
oraz (w gałęzi pomocniczej) do zachodu słońca.

Akcja operuje jedną główną ścieżką nadwyżki, ale zawiera rozgałęzienie decyzyjne po relacji ceny
porannej do wieczornej, **Arbitrage Margin**, oraz bramki pojemności (`free_space_kwh`
i `surplus_to_sunset_kwh`). Sprzedaż następuje tylko przy dodatnim `selected_surplus_kwh`
i możliwości obniżenia SOC.

## Aktualna granica horyzontu zapotrzebowania

Godzina arbitrage to pierwsza godzina po sprzedaży, w której średnia cena
zakupu jest ściśle niższa od ceny sprzedaży pomniejszonej o
`min_arbitrage_margin`. Koniec bilansu to wcześniejsza z niej i godziny
samowystarczalności PV. Bez obu granic bilans kończy się na `day_buy_window`,
gdy marża jest osiągalna; w przeciwnym razie jest liczony do zachodu słońca
(fallback 19:00) i pozwala sprzedać wyłącznie nadwyżkę przepełnienia.

## Wyzwalacz

- Godzina z sensora porannego szczytu cenowego: `morning_max_price_hour_sensor` (domyślnie 07:00)
- Możliwość ręcznego wywołania przez serwis `energy_optimizer.morning_peak_sell`

## Wejścia (koncepcyjne)

- Aktualny SOC baterii i parametry magazynu (pojemność, napięcie, sprawność)
- Polityki SOC (limity minimalne/maksymalne)
- Docelowy SOC programu 3 (rozładowanie do sieci)
- Cena porannego szczytu (`morning_max_price_sensor`)
- Minimalna cena arbitrażu (`min_arbitrage_price`, PLN/kWh) — minimalny próg **Arbitrage Margin**
- Arbitrage Buy Reference: sensor `morning_sell_buy_reference`, liczony jako średnia cena zakupu w oknie
  `[restore_hour, tariff_end_hour)`
- Przewidywane zużycie energii w oknie od teraz+1h do końca taryfy dziennej:
  - Zużycie domowe (z czujników w okienkach 4-godzinnych)
  - Zużycie Pompy Ciepła (integracja zewnętrzna)
- Przewidywana produkcja PV (Solcast) z efektywnością PV (w tej akcji bez kompensacji prognozy)
- Opcjonalny `daily_grid_export_sensor` — eksport do sieci od lokalnej północy, w kWh
- Straty dzienne falownika
- Margines bezpieczeństwa (domyślnie 1.1 = +10%)
- Sensor godziny końca wysokiej taryfy dziennej: `high_tariff_end_hour_sensor` (domyślnie 13:00)
- Encja trybu pracy falownika (`work_mode_entity`)
- Encja limitu mocy eksportu (`export_power_entity`)
- Tryb testowy sprzedaży (`test_sell_mode`)

## Przebieg decyzji (wysoki poziom)

1. **Walidacja wejść**: SOC baterii i encja Prog3 SOC muszą być dostępne; brak ceny porannej → wyjście bez akcji.
2. **Obliczenie okna**: `start = now+1h`, `end = tariff_end_hour`.
3. **Zebranie prognoz**: zużycie domowe, HP, PV (z efektywnością, bez kompensacji), straty — dla okna godzinowego.
4. **Obliczenie nadwyżki bazowej (pełne okno)**:
  - `required_kwh` liczony jest dla pełnego okna `now+1h -> tariff_end_hour`.
  - `pv_forecast_kwh` liczony jest dla pełnego tego samego okna.
  - `surplus_kwh = max(reserve_kwh + pv_forecast_kwh - required_kwh, 0)`.
5. **Sufficiency jako diagnostyka/safety**:
  - wyznaczane są `sufficiency_hour`, `sufficiency_reached`, `required_sufficiency_kwh`, `pv_sufficiency_kwh`.
  - wartości sufficiency nie zastępują bazowego `required_kwh`/`pv_forecast_kwh` dla decyzji sell.
6. **Gałąź free-space, cen i Arbitrage Margin**:
  - jeśli `surplus_kwh > free_space_kwh`, `morning_price > evening_price` oraz
    `morning_price - morning_sell_buy_reference_price > min_arbitrage_price`
    → sprzedaż pełnego `surplus_kwh`.
  - w przeciwnym razie przy `surplus_kwh > free_space_kwh` → sprzedaż overflow:
    `selected_surplus_kwh = max(surplus_kwh - free_space_kwh, 0)`.
7. **Gałąź do zachodu (gdy `surplus_kwh <= free_space_kwh` lub `price_unavailable = true`)**:
  - liczony jest pełny `surplus_to_sunset_kwh` dla okna `now+1h -> sunset`.
  - gdy `surplus_to_sunset_kwh > free_space_kwh`, sprzedaj:
    `min(surplus_kwh, surplus_to_sunset_kwh - free_space_kwh)`.
8. **Brak dodatniego `selected_surplus_kwh`** → `no_action`.
9. **Dobowy budżet eksportu (Daily Export Budget)** ogranicza nadwyżkę przed limitami falownika.
10. **Obliczenie target SOC** i sterowanie falownikiem jak dotychczas.

## Diagram (Mermaid)

```mermaid
flowchart TD
  MS_start([Run morning peak sell]) --> MS_forecasts[Collect forecasts: now+1h to tariff_end]
  MS_no_action[No action]

  MS_forecasts --> MS_base_full[Compute full-window required and PV]
  MS_base_full --> MS_suff[Compute sufficiency diagnostics]
  MS_suff --> MS_base_surplus{Base surplus > 0?}
  MS_base_surplus -->|no| MS_no_action
  MS_base_surplus -->|yes| MS_space{Base surplus > free_space?}

  MS_space -->|yes| MS_price{Morning price > evening price?}
  MS_price -->|yes| MS_sel_base[select_surplus = base surplus]
  MS_price -->|no| MS_sel_fit[select_surplus = base surplus minus free_space; floor at 0]

  MS_space -->|no| MS_to_sunset[Compute full surplus to sunset]
  MS_to_sunset --> MS_to_sunset_gate{surplus_to_sunset > free_space?}
  MS_to_sunset_gate -->|no| MS_no_action
  MS_to_sunset_gate -->|yes| MS_sel_22[select_surplus = smaller of base surplus and surplus_to_sunset minus free_space]

  MS_sel_base --> MS_sel_check{selected surplus > 0?}
  MS_sel_fit --> MS_sel_check
  MS_sel_22 --> MS_sel_check
  MS_sel_check -->|no| MS_no_action
  MS_sel_check -->|yes| MS_cap[Apply Daily Export Budget]
  MS_cap --> MS_budget{Daily Export Budget > 0?}
  MS_budget -->|no| MS_no_action
  MS_budget -->|yes| MS_target[Calculate target_soc and export_power]

  MS_target --> MS_target_check{target_soc < current_soc?}
  MS_target_check -->|no| MS_no_action
  MS_target_check -->|yes| MS_sell[Sell scheduled]
```

### Szczegóły decyzyjne

**Model Sufficiency Window (diagnostyka/safety):**

Algorytm wyznacza punkt, od którego PV samo pokrywa godzinowe zapotrzebowanie,
ale traktuje te metryki jako diagnostykę i kontekst bezpieczeństwa:

1. Dla każdej godziny `h` w oknie oblicz: `demand[h] = (usage[h] + hp[h] + losses_hourly) × margin`.
2. Znajdź pierwszą godzinę `sufficiency_hour`, dla której `pv_forecast[h] >= demand[h]`.
3. Jeśli `sufficiency_reached`:
  - `required_sufficiency_kwh = Σ demand[h]` dla `h < sufficiency_hour`
  - `pv_sufficiency_kwh = Σ pv_forecast[h]` dla `h < sufficiency_hour`
4. Bazowe `required_kwh` i `pv_forecast_kwh` dla decyzji sell pozostają pełnymi sumami okna.

Cel modelu: pokazać moment samowystarczalności PV oraz kontekst bezpieczeństwa,
bez zaniżania metryk sprzedażowych pełnego horyzontu.

**Wybór regulatora w godzinie sprzedaży:**
- Prognoza PV i Pompy Ciepła jest odczytywana od `sell_hour` do końca horyzontu
  bazowego, a następnie rozdzielana na godzinę sprzedaży i okres po sprzedaży.
- Wartości z `sell_hour` określają regulator: gdy PV pokrywa godzinowe
  zapotrzebowanie z marginesem, używany jest `discharge_current`; w przeciwnym
  razie `export_power`.
- Brak rekordu prognozy PV dla `sell_hour` powoduje `no_action`; jawna prognoza
  `0.0 kWh` jest poprawną wartością i wybiera `export_power`.

**Nadwyżka energii:**
- Formula: `surplus_kwh = max(reserve_kwh + pv_forecast_kwh - required_kwh, 0)`
- `reserve_kwh = (current_soc - min_soc) / 100 × capacity_ah × voltage / 1000 × efficiency`

**Gałąź overflow przy `surplus_kwh > free_space_kwh`:**
- Jeśli `morning_price > evening_price`: `selected_surplus_kwh = surplus_kwh`
- W przeciwnym razie: `selected_surplus_kwh = max(surplus_kwh - free_space_kwh, 0)`

**Dobowy budżet eksportu:**
- Gdy skonfigurowany jest poprawny `daily_grid_export_sensor`, nadwyżka jest przed limitami
  falownika ograniczana do `max(0, MorningPVForecast.aggregate_kwh - export_dziś)`.
- Budżet wykorzystuje pełnodzienną prognozę PV, nie tylko prognozę w horyzoncie sprzedaży.
- Brak sensora albo odczyt `unknown`, `unavailable`, nienumeryczny, ujemny lub nieskończony
  pomija stosowanie dobowego budżetu eksportu i zachowuje dotychczasowe zachowanie morning sell (w tym brak ograniczenia
  do `pv_production_sensor`). Niepoprawny składnik pełnodziennej prognozy PV liczy się jako `0 kWh`.
- Nowe pola diagnostyczne: `daily_pv_generation_kwh`, `daily_grid_exported_today_kwh`,
  `daily_pv_remaining_budget_kwh`, `daily_export_cap_applied`, `daily_export_cap_reduced`.
- Wyczerpany budżet daje `no_action` z powodem
  `Daily Export Budget exhausted: {pv_budget:.3f} kWh of PV energy today, {exported_today:.3f} kWh already exported`
  i nie zapisuje żadnych ustawień falownika.
- Decyzja projektowa: `docs/adr/0006-sells-are-capped-by-the-daily-export-budget-read-from-an-external-meter.md`.

**Brak kompensacji forecastu PV w morning sell:**
- Dla obu okien (bazowego i do zachodu) prognoza PV liczona jest z `apply_efficiency=True`
  oraz `compensate=False`.

**Rola ceny i progu arbitrażu:**
- Cena poranna (`morning_max_price_sensor`) jest **wymagana** dla gałęzi high-price.
- `min_arbitrage_price` jest nadal logowany do danych decyzji jako `threshold_price`, ale
  semantycznie oznacza minimalny **Arbitrage Margin**.
- Gałąź high-price jest aktywna tylko, gdy
  `morning_price - morning_sell_buy_reference_price > min_arbitrage_price`.
- Brak ceny porannej albo brak ceny `morning_sell_buy_reference` nie blokuje całej akcji:
  decyzja przechodzi przez gałąź overflow / sunset (fail-closed tylko dla high-price).
- Warunki aktywacji eksportu: `selected_surplus_kwh > 0` ORAZ `target_soc < current_soc`.

**Docelowy SOC:**
- Formula (wspólna baza sell):
  `target_soc = max(current_soc - kwh_to_soc(selected_surplus_kwh) - 5, target_soc_floor)`
- `target_soc_floor = min_soc_pv` gdy `sufficiency_reached=true`, w przeciwnym razie `min_soc`.
- Zaokrąglany w górę do pełnego procentu przed zapisem do encji.

**Moc eksportu:**
- Formula: `round((surplus_kwh × 1000 + 250) / 100) × 100` W.
- Minimum: 100 W.

**Godzina przywrócenia (restore_hour):**
- `restore_hour = (morning_max_price_hour + 1) % 24`
- Domyślnie: sell_hour = 7 → restore o 8:00.

## Wpływ na maszynę stanów

- NORMAL → SELLING_TO_GRID dla akcji `sell`, gdy aktywowany jest eksport energii (`Export First`)
  i ustawiony docelowy SOC programu 3.

## Efekty sterowania (koncepcyjne)

- Ustawienie trybu pracy falownika na `Export First`
- Zapis danych przywrócenia (`sell_restore`) do pamięci runtime i trwałego storage HA:
  - Oryginalny tryb pracy, encja i wartość Prog3 SOC, `restore_hour`, `sell_type = "morning"`
- Jeśli program sprzedaży jest objęty oczekującym planem zakończenia ładowania
  (Running From Grid, ADR 0005), dane przywrócenia dostają `skip_prog_soc` i
  `sell_restore` nie zapisuje SOC tego programu — zostaje on na celu sprzedaży
  do zakończenia ładowania, które ustawia Normal SOC Target
- Ustawienie docelowego SOC programu 3
- Ustawienie limitu mocy eksportu
- W trybie testowym (`test_sell_mode`) wyłącznie logowanie decyzji bez zapisu do falownika

## Obsługa błędów

- Brak SOC baterii lub encji Prog3 SOC → zakończenie na etapie walidacji wejścia
- Brak ceny porannej (`morning_max_price_sensor`) → fallback z `price_unavailable=true` i
  kontynuacja decyzji przez gałąź pojemności/sunset
- Brak `high_tariff_end_hour_sensor` → fallback do 13:00 (z logiem warning)
- Brak `morning_max_price_hour_sensor` → fallback do 7:00 (z logiem warning); restore_hour = 8
- Brak prognozy PV / serwisu HP / strat → przyjmowane wartości 0 zgodnie z helperami
- Nadwyżka = 0 → `no_action` z logiem powodu
- `target_soc >= current_soc` → `no_action` z logiem „target SOC does not require discharge"

## Logowanie i powiadomienia

- Zaloguj typ decyzji: `sell` / `no_action`
- Zaloguj kluczowe parametry: `current_soc`, `target_soc`, `surplus_kwh`, `export_power_w`,
  `morning_price`, `threshold_price`
- Zaloguj parametry okna: `start_hour`, `end_hour`, `reserve_kwh`, `required_kwh`,
  `pv_forecast_kwh`, `heat_pump_kwh`, `losses_kwh`
- Dodaj informacje o sufficiency: `sufficiency_hour`, `sufficiency_reached`,
  `required_sufficiency_kwh`, `pv_sufficiency_kwh`
- Dodaj pełne metryki horyzontu i selekcji: `base_required_kwh_full`,
  `base_pv_forecast_kwh_full`, `surplus_to_sunset_kwh`, `free_space_kwh`, `selected_surplus_kwh`
- Dodaj informację o `test_sell_mode`
- Użyj ujednoliconego systemu logowania `log_decision_unified`
