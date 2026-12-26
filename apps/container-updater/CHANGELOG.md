# DCC Container Updater 1.2.1

**Docker Health** no longer reports the default `bridge` network as missing. Docker gives it a new ID on every start, so each stopped container caused a false alarm. Existing false entries close with the next scan.

**Stan Dockera** nie zgłasza już braku domyślnej sieci `bridge`. Docker nadaje jej nowy identyfikator przy każdym uruchomieniu, więc każdy zatrzymany kontener wywoływał fałszywy alarm. Dotychczasowe błędne wpisy zamkną się przy najbliższym skanie.

Entries that concern only stopped containers, such as old copies and backups, have their own counter and a collapsed list. "Active conflicts" now counts only problems that matter now. For a removed network, the advice now says to recreate the container.

Pozycje dotyczące tylko zatrzymanych kontenerów, np. starych kopii, mają osobny licznik i zwiniętą listę. „Aktywne konflikty” obejmują teraz tylko bieżące problemy. Przy usuniętej sieci porada zaleca odtworzenie kontenera.

# DCC Container Updater 1.2.0

The new **Docker Health** tab finds Docker networks that overlap a LAN, VPN or each other, taken TCP/UDP ports, duplicate static addresses and Compose problems. Automatic and manual repair show a plan with differences and risk, save a verified backup, recreate only the affected services, check their health and roll back a failed or interrupted change. Your Compose files are not edited; DCC writes a separate override that later updates keep.

Nowa karta **Stan Dockera** wykrywa sieci Dockera nakładające się na LAN, VPN lub siebie nawzajem, zajęte porty TCP/UDP, zdublowane stałe adresy oraz problemy Compose. Naprawa automatyczna i ręczna pokazuje plan z różnicami i ryzykiem, zapisuje zweryfikowaną kopię, odtwarza tylko potrzebne usługi, sprawdza ich działanie i wycofuje zmianę nieudaną lub przerwaną. Pliki Compose użytkownika pozostają bez zmian; DCC zapisuje osobny override, który zachowują późniejsze aktualizacje.

The schedule can repair conflicts after container updates or at a set hour. Automatic repair is off by default, never runs together with updates, and high-risk changes always wait for approval. Conflict alerts can be turned off separately; detection keeps working. An update of a container with an active conflict is skipped and reported.

Harmonogram może naprawiać konflikty po aktualizacjach kontenerów lub o wyznaczonej godzinie. Automatyczna naprawa jest domyślnie wyłączona, nie działa równocześnie z aktualizacjami, a zmiany wysokiego ryzyka zawsze czekają na zgodę. Powiadomienia o konfliktach można wyłączyć osobno, bez wyłączania wykrywania. Aktualizacja kontenera z aktywnym konfliktem jest pomijana i trafia do raportu.

Repairing a Compose project requires write access to that project folder; read-only mounts allow diagnosis only. Existing settings and data are kept. / Naprawa projektu Compose wymaga prawa zapisu do jego katalogu; montowania tylko do odczytu pozwalają na samą diagnostykę. Dotychczasowe ustawienia i dane pozostają zachowane.

The image updates krb5 (CVE-2026-155441) and builds SQLite without the unused FTS5 module (CVE-2026-154739, CVE-2026-154740). / Obraz aktualizuje krb5 (CVE-2026-155441) i zawiera SQLite bez nieużywanego modułu FTS5 (CVE-2026-154739, CVE-2026-154740).

[Docker Health guide](DOCKER_HEALTH.md) · [Instrukcja: Stan Dockera](DOCKER_HEALTH.pl.md)

# DCC Container Updater 1.1.12

Docker Compose 5.8.1 is built from verified upstream source with Go 1.27.5 and golang.org/x/net 0.64.0. Native images include SBOM and build provenance. Stable tags are assigned after both platform digests pass the Grype audit.

Docker Compose 5.8.1 jest kompilowany ze zweryfikowanego kodu źródłowego z Go 1.27.5 i golang.org/x/net 0.64.0. Obrazy natywne zawierają SBOM i metadane pochodzenia. Przypisanie tagów stabilnych następuje po zaliczeniu audytu Grype przez obrazy obu architektur.

The runtime uses the official Python 3.12.16 image on Alpine Linux 3.24 with musl. DCC Web settings and read-only SSH mounts can be reapplied using the installed image's verified ID.

Środowisko uruchomieniowe korzysta z oficjalnego obrazu Python 3.12.16 na Alpine Linux 3.24 z musl. Odtworzenie ustawień DCC Web i montowania SSH tylko do odczytu używa zweryfikowanego identyfikatora zainstalowanego obrazu.

DCC Web updates now require a verified backup before replacing the container. Updater checks free space, takes a consistent SQLite snapshot including committed WAL data, and verifies a final copy of /data after Web stops. If the replacement fails to start or pass health checks, Updater restores the verified backup to the original exclusive local volume before restarting the old image. Backups preserve the database, settings, SSH profiles and encryption key files.

Aktualizacja DCC Web wymaga zweryfikowanej kopii przed podmianą kontenera. Updater sprawdza wolne miejsce, kopiuje SQLite ze zmianami zatwierdzonymi w WAL i weryfikuje końcową kopię /data po zatrzymaniu Web. Jeśli nowy kontener nie wystartuje lub nie przejdzie kontroli zdrowia, Updater przygotuje poprzednie dane na wyłącznym wolumenie lokalnym, a następnie uruchomi poprzedni obraz. Kopia zachowuje bazę, ustawienia, profile SSH i pliki kluczy szyfrujących.

Self-update retries archive the previous helper's exit code and safe diagnostics before removing an owned, confirmed finished helper. Active, unknown and unrelated containers are preserved. / Ponowienie SELF-UPDATE zapisuje kod zakończenia i bezpieczną diagnostykę poprzedniego pomocnika przed usunięciem własnego, potwierdzonego zakończonego pomocnika. Aktywne, nieznane i obce kontenery pozostają nienaruszone.

This automatic data restore is scoped to official DCC Web images using the panel's own local Docker volume at /data. / Automatyczne odtwarzanie danych dotyczy oficjalnych obrazów DCC Web z własnym lokalnym wolumenem Dockera pod /data.

# DCC Container Updater 1.1.11

Fix startup when an installation mounts /opt read-only. Check the image for the running platform on Docker's classic and containerd stores. Preserve panel data across replacement and persist failed update digests so refreshes and schedules do not retry them automatically.

Naprawiono start z montowaniem /opt do odczytu. Panel sprawdza obraz właściwej architektury w magazynach Docker classic i containerd. Dane pozostają w istniejących montowaniach, a zapis nieudanego digestu wstrzymuje automatyczne ponowienie po odświeżeniu lub restarcie.

[Procedura aktualizacji i odzyskiwania z 1.1.9 oraz 1.1.10](UPGRADE_1.1.11.pl.md)

# DCC Container Updater 1.1.10

Standalone updates now compare the old image defaults with inspected container environment and the target defaults. Custom values (including PATH and empty values) remain intact. Missing or malformed origin metadata and ambiguous credential-like defaults are preserved with a diagnostic containing counts only. Docker cannot distinguish an explicit value identical to an image default; Compose-managed services retain their explicit settings through Compose. The installed image platform is retained and platform-specific defaults are read when available. Update Container Updater first when changing base images.

Aktualizacja standalone porównuje domyślne wartości starego obrazu, konfigurację kontenera i wartości docelowe. Zachowuje własne wartości, w tym PATH oraz puste wartości. Nieznane pochodzenie i niejednoznaczne wartości podobne do sekretów zachowuje z diagnostyką bez wartości. Docker nie rozróżnia jawnego ustawienia identycznego z domyślnym; usługi Compose używają konfiguracji Compose. Zachowana zostaje platforma zainstalowanego obrazu, a domyślne wartości właściwej architektury są odczytywane, gdy to możliwe. Przy zmianie obrazu bazowego zalecana jest wcześniejsza aktualizacja Updatera.

Linux AMD64/ARM64 uses Wolfi, Python 3.12 and Docker Compose 5.8.1. Existing update, scheduling, rollback and data-volume behavior is retained. The separate zrok sidecar remains an unresolved security blocker.

Obraz Linux AMD64/ARM64 korzysta z Wolfi, Pythona 3.12 oraz Docker Compose 5.8.1. Zachowano mechanizmy aktualizacji, harmonogramów, wycofania i wolumenów danych. Osobny obraz zrok pozostaje nierozwiązanym blokerem bezpieczeństwa.

Linux amd64 / arm64 · `ghcr.io/hattimon/dcc-container-updater:1.1.10` · `latest`

# DCC Container Updater 1.1.9

Cinema Hub started with Docker Compose on Windows shows an update action in its container row. The local PowerShell procedure verifies an isolated copy of the existing SQLite database before deployment. The updater recognizes the pinned version on later scans.

Cinema Hub uruchomiony przez Docker Compose na Windows pokazuje akcję aktualizacji przy kontenerze. Procedura PowerShell sprawdza kopię SQLite w izolowanym kontenerze przed wdrożeniem. Przy kolejnych skanach aktualizator rozpoznaje przypiętą wersję.

Linux amd64 / arm64 · `ghcr.io/hattimon/dcc-container-updater:1.1.9` · `latest`

# DCC Container Updater 1.1.8

During compatible DCC Web updates, the updater transfers saved tunnel recovery consent even when zrok is already stopped. After the replacement becomes healthy it can recover consent from a verified older Web container before removing the backup.

Podczas zgodnej aktualizacji DCC Web Updater przenosi zapisaną zgodę na wznowienie także wtedy, gdy tunel zrok jest już zatrzymany. Po sprawdzeniu nowego kontenera może przenieść zgodę ze zweryfikowanej starszej instalacji Web przed usunięciem kopii.

Linux amd64 / arm64 · `ghcr.io/hattimon/dcc-container-updater:1.1.8` · `latest`

# DCC Container Updater 1.1.7

When the old container uses its image's default command or entrypoint, the replacement now uses the target image's defaults. Explicit runtime overrides remain intact. This fixes updates where an image removed or renamed its default startup script, including Cinema Hub 1.3.5 to 1.3.15. The updater also waits through Docker's `restarting` state and includes bounded, sanitized startup logs if rollback is still needed. Existing data mounts remain attached to the replacement and are never deleted during rollback.

Jeśli stary kontener używa domyślnej komendy lub punktu wejścia obrazu, nowy dostaje ustawienia domyślne nowego obrazu. Ręczne nadpisania są zachowane. Naprawia to aktualizacje, w których obraz zmienił skrypt startowy, w tym Cinema Hub 1.3.5 do 1.3.15. Updater czeka też na zakończenie stanu `restarting` i przy dalszej awarii pokazuje ograniczone, oczyszczone logi startowe. Podłączone wolumeny z danymi pozostają dołączone i nie są usuwane podczas wycofania.

Linux amd64 / arm64 · `ghcr.io/hattimon/dcc-container-updater:1.1.7` · `latest`

# DCC Container Updater 1.1.6

When an update fails and the previous container is restored, the result now includes a short, sanitized description of the underlying Docker error. Common credentials and authorization headers are redacted.

Jeśli aktualizacja się nie powiedzie, a poprzedni kontener zostanie przywrócony, wynik pokaże krótki, oczyszczony opis błędu Docker. Typowe hasła, tokeny i nagłówki autoryzacji są ukrywane.

Linux amd64 / arm64 · `ghcr.io/hattimon/dcc-container-updater:1.1.6` · `latest`

# DCC Container Updater 1.1.5

Docker Desktop can briefly return 404 when the updater inspects a container immediately after Docker created it. The updater now retries that bounded lookup and, if the ID never becomes visible, removes only the replacement created by that update before restoring the previous container. This prevents a transient inspect race from leaving a name conflict or blocking rollback.

Docker Desktop może przez chwilę zwracać 404 przy odczycie kontenera bezpośrednio po jego utworzeniu. Updater ponawia ograniczoną liczbę prób; jeśli identyfikator nadal nie jest widoczny, usuwa wyłącznie kontener utworzony w tej aktualizacji, a potem przywraca poprzedni kontener. Chwilowy błąd odczytu nie powinien już blokować wycofania ani pozostawiać konfliktu nazwy.

Linux amd64 / arm64 · `ghcr.io/hattimon/dcc-container-updater:1.1.5` · `latest`

# DCC Container Updater 1.1.4

Updater pauses and resumes the active zrok tunnel during compatible DCC Web updates after local administrator opt-in. It waits for the replacement or restored panel to become healthy before requesting tunnel resumption. The blocker now shows the manual procedure for older Web versions and installations without consent.

Updater zatrzymuje i wznawia aktywny tunel zrok podczas zgodnych aktualizacji DCC Web po zgodzie administratora w lokalnym panelu. Czeka na gotowość nowego lub przywróconego panelu przed wznowieniem. Komunikat blokady opisuje teraz procedurę ręczną dla starszych wersji Web i instalacji bez zgody.

Linux amd64 / arm64 · `ghcr.io/hattimon/dcc-container-updater:1.1.4` · `latest`

# DCC Container Updater 1.1.3

Update DCC Web with both managed Caddy HTTPS and a stopped Remote Access tunnel. Replacement and rollback preserve both Docker networks and their aliases. Turn off the tunnel from DCC Web before updating.

Aktualizacja DCC Web obsługuje zarządzane HTTPS Caddy oraz zatrzymany tunel Remote Access. Podmiana i wycofanie zachowują obie sieci Docker i ich aliasy. Przed aktualizacją wyłącz tunel w DCC Web.

# DCC Container Updater 1.1.2

Safely update the official DCC Web container when its optional managed HTTPS Caddy proxy uses a dedicated Docker network. The updater recognizes only the DCC-created Web/Caddy pair, preserves the `dcc-web-upstream` alias during replacement and reconnects the previous container on rollback. Unrecognized custom networks and additional network peers remain blocked.

Bezpieczna aktualizacja oficjalnego kontenera DCC Web z opcjonalnym zarządzanym proxy HTTPS Caddy i dedykowaną siecią Docker. Aktualizator rozpoznaje wyłącznie parę Web/Caddy utworzoną przez DCC, zachowuje alias `dcc-web-upstream` podczas podmiany i ponownie podłącza poprzedni kontener przy wycofaniu. Nieznane sieci niestandardowe i dodatkowe kontenery w sieci nadal blokują aktualizację.

The image is published for Linux AMD64 and ARM64 as `ghcr.io/hattimon/dcc-container-updater:1.1.2` and `latest`. The installed panel detects the new image through its existing self-update check and requests confirmation before restarting. Settings and mounted data are retained.

# DCC Container Updater 1.1.1

Fix scheduled updates incorrectly blocked by the updater's read-only directory views and system monitors' read-only views of the host filesystem. Real shared-data consumers, writable mounts, explicit data mounts, named volumes, explicit dependencies and Compose safeguards remain protected. Scheduled and manual updates use the same saved registry credentials, independently of browser login.

Naprawiono fałszywą blokadę aktualizacji z harmonogramu wywołaną przez podgląd katalogów tylko do odczytu w panelu aktualizacji i monitorze systemu. Zachowano ochronę rzeczywistych zależności i współdzielonych danych. Harmonogram korzysta z tych samych zapisanych danych rejestrów co aktualizacja ręczna, także po wylogowaniu z panelu.

# DCC Container Updater 1.1.0

Check a single container from its table row, or use **Check selected…** to check several containers. Existing update checkboxes and **Update selected** keep their original behavior. Unselected scan results are preserved; newly discovered containers can be selected before a full scan.

Sprawdzanie jednego kontenera przyciskiem w wierszu lub kilku przez **Sprawdź wybrane…**. Dotychczasowe checkboxy aktualizacji i **Aktualizuj zaznaczone** działają jak wcześniej. Wyniki pozostałych kontenerów zostają zachowane; nowe kontenery można sprawdzić bez pełnego skanowania.

The image is published for Linux AMD64 and ARM64 as `ghcr.io/hattimon/dcc-container-updater:1.1.0` and `latest`. The installed panel detects the new image through its existing self-update check and requests confirmation before restarting. Settings and mounted data are retained.

[Setup and update instructions](https://github.com/hattimon/DCC/tree/main/apps/container-updater#readme)
