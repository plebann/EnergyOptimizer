# Daily Grid Export Cap — Design

**Status:** zatwierdzony

## Cel

Ograniczyć planowaną energię sprzedawaną przez Morning Sell i Evening Sell do
pozostałego dziennego budżetu energii PV. Celem jest uwzględnienie energii już
wyeksportowanej danego dnia, podanej przez licznik HA.

## Zakres

- Dodać opcjonalne pole konfiguracji wybierające zewnętrzny sensor HA z
  **łącznym eksportem energii od początku bieżącego dnia**, w kWh. Pole trafi
  zarówno do config flow, jak i options flow.
- Przy poprawnym odczycie licznika ograniczać plan sprzedaży wspólną bramką
  używaną przez Morning Sell i Evening Sell, przed zapisem nastaw falownika.
- Nadal stosować istniejące ograniczenia mocy eksportu i rozładowania po capie
  dobowym.

Nie tworzymy własnego licznika eksportu: faktyczny eksport musi dostarczyć
zewnętrzna encja HA. Integracja ogranicza plan energii sprzedaży, nie mierzy
energii oddanej przez falownik.

## Reguły

Przy poprawnym odczycie sensora eksportu:

- Morning Sell: `pozostały budżet = max(0, prognoza PV na dziś − eksport dziś)`.
- Evening Sell: `pozostały budżet = max(0, produkcja PV dziś + pozostała prognoza PV − eksport dziś)`.
- Sprzedaż dla danego uruchomienia nie przekracza mniejszej z wartości:
  obliczonej nadwyżki i pozostałego budżetu.

Brak wybranego sensora eksportu albo jego stan `unknown`/`unavailable` oznacza
pominięcie nowego capu i zachowanie dotychczasowego zachowania sprzedaży —
zgodnie z decyzją użytkownika. Niepoprawny, nienumeryczny, nieskończony lub
ujemny odczyt traktujemy tak samo jak niedostępny odczyt; zapisujemy
ostrzeżenie i nie stosujemy capu.

Gdy licznik eksportu jest poprawnie odczytany, wspólny cap Evening Sell
zastępuje dotychczasowe ograniczenie wyłącznie do produkcji PV. Gdy licznika
eksportu nie ma lub jego odczyt jest niedostępny albo niepoprawny, Evening Sell
zachowuje ten dotychczasowy limit.

Składowa PV, której nie można odczytać, wnosi `0 kWh` do budżetu. Dotyczy to
rzeczywistej produkcji i pozostałej prognozy w Evening Sell. Poranny limit
korzysta z dziennej prognozy PV używanej już przez integrację.

## Podejścia

1. **Wspólna bramka w bazowej strategii sprzedaży — wybrane.** Strategie
   dostarczają dzienny budżet PV; wspólna ścieżka ogranicza `SellRequest`.
   Zapewnia to jedno miejsce egzekwowania reguły dla wywołań z harmonogramu i
   serwisów.
2. **Osobny cap w każdej strategii.** Mniejsza zmiana wspólnej bazy, ale
   duplikacja logiki i ryzyko rozbieżności.
3. **Szacowanie eksportu z historii poleceń sprzedaży.** Odrzucone, ponieważ
   polecenie falownikowi nie jest pomiarem rzeczywistej energii oddanej do
   sieci.

## Ograniczenia i poza zakresem

- Sensor eksportu jest opcjonalny; bez poprawnego odczytu nie ma nowego capu.
- Wartość sensora eksportu jest w kWh i oznacza dobową energię eksportu,
  resetowaną zgodnie z lokalnym dniem Home Assistant.
- Przy brakujących danych PV przyjęcie zera jest konserwatywne i może
  zmniejszyć sprzedaż.
- Nie zmieniamy strategii cenowej, prognoz zapotrzebowania, sposobu sterowania
  falownikiem ani nie dodajemy osobnego sensora wyjściowego.
- Gdy cap jest pominięty z powodu braku/niedostępności licznika eksportu,
  integracja nie może zagwarantować zgodności z limitem dobowym.

## Pozostawione wykonawcy

- Umieścić pole w istniejącej sekcji PV/load config i options flow oraz dodać
  opis jednostki kWh do tłumaczeń.
- Użyć nazwy zgodnej ze słownikiem projektu (np. `daily_grid_export_sensor` /
  „Daily Grid Export Today”), zamiast dosłownego „daily greed sell”.
- Dodać testy limitu dla obu strategii, zachowania przy braku/niedostępności
  sensora eksportu oraz zerowania brakujących składowych PV.
- Zaktualizować dokumentację Morning Sell i Evening Sell.
