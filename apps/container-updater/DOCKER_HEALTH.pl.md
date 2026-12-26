# Stan Dockera: konflikty i automatyczna naprawa

[English](DOCKER_HEALTH.md)

**Stan Dockera** wykrywa konflikty sieci, portów i projektów Compose, wyjaśnia je i naprawia po Twojej zgodzie. Diagnostyka tylko odczytuje dane. Silnik należy do DCC Container Updater; DCC Web od wersji 0.4.0 używa tego samego kodu w **Ustawienia → Administracja i bezpieczeństwo → Stan Dockera**.

## Co wykrywa

| Konflikt | Naprawa przez DCC |
| --- | --- |
| Podsieć Dockera nakłada się na LAN, VPN, sieć hosta lub podsieć zarezerwowaną (IPv4 i IPv6) | Przenosi sieć do wolnej podsieci |
| Dwie sieci Dockera nakładają się | Przenosi nowszą |
| Port TCP lub UDP hosta zajmuje inny kontener albo usługa hosta, także w zakresach i na wybranych adresach | Wybiera wolny port hosta. Port w kontenerze się nie zmienia |
| Dwie usługi mają ten sam stały adres | Wybiera wolny adres |
| Błędna brama lub zakres adresów | Formularz ręczny |
| Zdublowana nazwa kontenera, brak sieci lub wolumenu zewnętrznego, brak katalogu, brak zmiennej, błędny plik Compose | Tylko wyjaśnienie |

Własny port kontenera, usługi we wspólnej sieci projektu oraz sieci macvlan i ipvlan w LAN nie są konfliktami. Zatrzymany kontener, który kolidowałby dopiero po uruchomieniu, jest pokazany osobno w sekcji **Zatrzymane kontenery**, bez powiadomienia. Stare kopie możesz zostawić bez zmian.

DCC odczytuje interfejsy, trasy i nasłuchujące porty hosta krótkim kontenerem tylko do odczytu, z lokalnego obrazu DCC i w sieci hosta. Nie ma on uprawnień ani montowań.

## Naprawa

1. **Napraw automatycznie** przygotowuje plan. **Ustaw ręcznie** pozwala wpisać podsieci, bramy, adresy, porty, zmienne i wolumeny ze sprawdzaniem na żywo.
2. Plan pokazuje stare i nowe wartości, różnice w pliku, ryzyko i wszystkie kontenery do odtworzenia.
3. Po zgodzie DCC sprawdza, czy nic się nie zmieniło, zapisuje kopię z sumami kontrolnymi, wprowadza zmianę, odtwarza tylko potrzebne usługi, kontroluje ich działanie i skanuje ponownie.
4. Gdy dowolny krok zawiedzie, DCC przywraca poprzednią konfigurację. Restart w trakcie naprawy także kończy się wycofaniem.

| Ryzyko | Znaczenie |
| --- | --- |
| Niskie | Usługa już nie działa z powodu konfliktu |
| Średnie | Odtwarzane są działające kontenery |
| Wysokie | Proxy, VPN, DNS lub baza danych, stały adres, sieć współdzielona, port użyty w innych ustawieniach, zmienne lub wolumeny. Zgoda wymaga wpisania nazwy aplikacji |

W projektach Compose DCC zapisuje `compose.override.yaml` obok Twojego pliku albo `compose.dcc-conflicts.yaml`, jeśli masz już własny override. Twoje pliki pozostają bez zmian. Późniejsze aktualizacje i zwykłe `docker compose up` zachowują naprawione wartości.

DCC nigdy nie usuwa wolumenów, obcych sieci ani kontenerów, nie wykonuje prune i nie zmienia konfiguracji demona Docker ani sieci hosta.

**Historia napraw → Przywróć poprzednią konfigurację** cofa zakończoną naprawę. Jeśli plik override został później zmieniony, DCC odmówi, aby nie utracić Twoich zmian.

## Harmonogram

W **Harmonogram → Harmonogram wykrywania konfliktów i automatycznej naprawy** wybierz, co może robić DCC. Automatyczna naprawa jest domyślnie **wyłączona**.

| Tryb | Działanie |
| --- | --- |
| Tylko diagnozuj | Odświeża listę |
| Diagnozuj i powiadamiaj | Wysyła też powiadomienia |
| Diagnozuj i przygotuj plan | Zostawia plany do zatwierdzenia |
| Naprawiaj konflikty o niskim ryzyku | Naprawia usługi już zatrzymane przez konflikt |
| Naprawiaj niskie i średnie ryzyko według zasad | Odtwarza też działające kontenery |

Naprawy mogą działać po aktualizacjach kontenerów, z opóźnieniem, oraz o wyznaczonej godzinie w wybrane dni i w Twojej strefie czasowej. Ustawisz okno serwisowe, liczbę prób na konflikt, liczbę napraw w przebiegu oraz aplikacje objęte i wykluczone. Naprawy i aktualizacje nigdy nie działają jednocześnie. Aktualizacja kontenera z aktywnym konfliktem jest pomijana i trafia do raportu. Wysokie ryzyko zawsze czeka na zgodę.

## Powiadomienia

Powiadomienia używają dotychczasowych ustawień. Wyłączysz je całkowicie albo dla zdarzenia, rodzaju konfliktu, aplikacji lub hosta. Wykrywanie działa dalej. Jeden konflikt jest zgłaszany raz.

## Wymagania i ograniczenia

- **Katalogi projektów.** Naprawa projektu Compose wymaga prawa zapisu do tego jednego katalogu pod tą samą ścieżką. Typowe montowania tylko do odczytu pozwalają na samą diagnostykę, o czym panel informuje. Przykład: zachowaj `/srv:/srv:ro` i dodaj `/srv/shop:/srv/shop`.
- **Docker Desktop** działa w maszynie wirtualnej, więc DCC nie widzi sieci LAN systemu Windows lub macOS. Dodaj LAN i VPN do **podsieci zarezerwowanych**.
- Domyślna sieć `bridge` i pule adresów demona wymagają ręcznej zmiany w `daemon.json`.
- Updater nie odtwarza samodzielnych kontenerów w sieciach własnych. Przenieś sieć albo zmień kontener ręcznie.
- Usługi Swarm są tylko diagnozowane.
- Po zmianie portu lub adresu zaktualizuj zakładki, reverse proxy i klientów używających starej wartości.

## API

Wszystkie ścieżki wymagają sesji panelu, a zmiany także nagłówka CSRF.

| Żądanie | Zastosowanie |
| --- | --- |
| `GET /api/conflicts/overview`, `history`, `form/<konflikt>`, `operation/<id>` | Odczyt |
| `POST /api/conflicts/scan`, `plan`, `manual`, `validate` | Diagnostyka i plan |
| `POST /api/conflicts/execute`, `safe`, `rollback` | Naprawa. Wymaga `confirm`, a przy wysokim ryzyku także `typed` |
| `POST /api/conflicts/status`, `schedule`, `cancel`, `close`, `settings` | Zarządzanie |

Dłuższe operacje zwracają zadanie dla `GET /api/job?id=…`. Dane są w `/data/conflicts`; aktualizacja z 1.1.x utworzy je automatycznie.
