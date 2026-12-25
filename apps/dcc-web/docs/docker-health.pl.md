# Stan Dockera: konflikty i automatyczna naprawa

Otwórz **Ustawienia → Administracja i bezpieczeństwo → Stan Dockera**. Widok dotyczy profilu wybranego na górze DCC Web i jest dostępny dla administratorów.

Wykrywa podsieci Dockera nakładające się na LAN, VPN lub inną sieć Dockera, zajęte porty TCP i UDP, zdublowane stałe adresy oraz problemy Compose. Używa tego samego silnika co DCC Container Updater. [Konflikty, poziomy ryzyka, wycofanie i ograniczenia](https://github.com/hattimon/DCC/blob/main/apps/container-updater/DOCKER_HEALTH.pl.md)

## Użycie

1. Wybierz **Skanuj teraz**. DCC Web skanuje też po instalacji aplikacji, zmianie konfiguracji kontenera, uruchomieniu projektu Compose i aktualizacji obrazu.
2. Wybierz **Napraw automatycznie** lub **Ustaw ręcznie** i sprawdź plan, różnice oraz kontenery do odtworzenia.
3. Zatwierdź. DCC zapisze kopię, wprowadzi zmianę, sprawdzi usługi i przeskanuje ponownie. Nieudana naprawa jest wycofywana.

Aktualizacja obrazu kontenera z aktywnym konfliktem jest odrzucana z wyjaśnieniem.

## Uprawnienia

| Operacja | Uprawnienie profilu |
| --- | --- |
| Podgląd, skan i plan | `read` |
| Sprawdzenie interfejsów, tras i portów hosta | `containers.write`, ponieważ Docker uruchamia krótki kontener tylko do odczytu |
| Naprawa, wycofanie, ignorowanie | `containers.write`, `networks.write` i `compose.write` |

Naprawa wymaga jednorazowego potwierdzenia i trafia do dziennika audytu. Klienci MCP mogą otrzymać narzędzie tylko do odczytu `list_conflicts`, które zwraca ostatni skan i nie uruchamia napraw. Istniejące dostępy się nie zmieniają.

## Ograniczenia

- Obsługiwane są profile lokalne, TLS, SSH, Balena i tunel localhost. Profile WSL nie są obsługiwane.
- Pliki Compose są naprawiane tylko w profilu lokalnym i tylko dla projektów zapisanych w DCC Web lub dostępnych pod tą samą ścieżką z prawem zapisu dla UID 10001, czyli użytkownika DCC Web. Dla pozostałych użyj DCC Container Updater na danym hoście. DCC Web nadal zgłasza ich konflikty.
- Sieci hosta są sprawdzane tylko wtedy, gdy host ma kontener z obrazem DCC Container Updater lub DCC Web. DCC nie pobiera obrazu na potrzeby diagnostyki.
- Harmonogramy i powiadomienia działają w DCC Container Updater na każdym hoście.
- Każdy profil ma własne ustawienia i historię w wolumenie danych DCC Web.
