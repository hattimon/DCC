# Aktualizacja DCC Container Updater do 1.1.11

Instrukcja dotyczy wersji 1.1.9 i 1.1.10 na Docker Desktop z kontenerami Linux AMD64 oraz na Docker Engine ARM64. Instalacja zachowuje konfigurację kontenera i istniejące montowania, w tym montowanie /opt do odczytu. Hasło, harmonogramy, powiadomienia i raporty pozostają w katalogu danych panelu.

## Przed aktualizacją

1. Wybierz właściwy kontekst Dockera i sprawdź nazwę kontenera. Potwierdź trwałe montowanie katalogu danych panelu z prawem zapisu. Domyślna konfiguracja korzysta z wolumenu dcc_updater_data montowanego w /data.
2. W oknie serwisowym zapisz kopię katalogu danych zgodnie z procedurą backupu używaną na tym hoście. Zapisz identyfikator obecnego obrazu i zachowaj go lokalnie do czasu odbioru. Poczekaj na zakończenie zadań w panelu i wybierz termin poza aktywnym harmonogramem.
3. Z informacji o wydaniu odczytaj zatwierdzony digest manifestu 1.1.11 dla linux/amd64 lub linux/arm64. Docker powinien pobrać przypięty obraz z oficjalnego repozytorium ghcr.io/hattimon/dcc-container-updater.

## Aktualizacja w panelu

Jeśli sprawdzenie wersji działa, po publikacji 1.1.11 wybierz **Sprawdź aktualizację panelu**, a następnie **Aktualizuj**. Po ponownym otwarciu strony sprawdź wersję w stopce. Jeżeli panel poprosi o logowanie, użyj dotychczasowego hasła. Potwierdź ustawienia i datę następnego zaplanowanego zadania.

## Odzyskiwanie bez działającej funkcji SELF-UPDATE

Użyj tej procedury dla instalacji samodzielnej, jeśli panel nie może zweryfikować obrazu, wraca do poprzedniego kontenera lub wersja 1.1.10 nie startuje przy montowaniu /opt. Pobierz 1.1.11 jako przypięty obraz przed uruchomieniem pomocnika. Pomocnik odczyta konfigurację starego kontenera, przeprowadzi podmianę i sprawdzi kondycję nowego panelu. Jeśli próba się nie powiedzie, odtworzy poprzedni kontener i jego stan uruchomienia. Parametr --start-stopped uruchamia nowy panel również w przypadku, w którym stara wersja była zatrzymana lub nie wystartowała.

Sprawdź przed rozpoczęciem nazwę dcc-updater-self-update-helper. Jeżeli pod tą nazwą działa pomocnik, zaczekaj na jego zakończenie. Jeśli pozostał zakończony pomocnik z etykietą com.hattimon.dcc-updater-self-update-helper=true, zachowaj jego logi i usuń sam kontener pomocnika poleceniem docker container rm dcc-updater-self-update-helper. Uruchom następcę dopiero po uzyskaniu zgody na zmianę instalacji.

### Windows PowerShell

~~~powershell
$panel = 'dcc-container-updater'
$digest = Read-Host 'Digest manifestu 1.1.11 dla AMD64 z informacji o wydaniu'
if ($digest -cnotmatch '^sha256:[0-9a-f]{64}$') { throw 'Nieprawidłowy digest.' }
$image = "ghcr.io/hattimon/dcc-container-updater@$digest"
$panelId = docker container inspect --format '{{.Id}}' $panel
if ($LASTEXITCODE -ne 0) { throw 'Nie znaleziono panelu.' }
docker pull --platform linux/amd64 $image
if ($LASTEXITCODE -ne 0) { throw 'Nie udało się pobrać obrazu.' }
$imageId = docker image inspect --format '{{.Id}}' $image
if ($LASTEXITCODE -ne 0) { throw 'Brak identyfikatora pobranego obrazu.' }
$dccRun = @(
    'run', '-d', '--name', 'dcc-updater-self-update-helper', '--network', 'none',
    '--label', 'com.hattimon.dcc-updater-self-update-helper=true', '--cap-drop', 'ALL',
    '--security-opt', 'no-new-privileges:true', '-v', '/var/run/docker.sock:/var/run/docker.sock',
    $image, 'python', '/app/self_update.py', $panelId, $imageId, $image, '--start-stopped'
)
docker @dccRun
~~~

### Raspberry Pi ARM64

~~~bash
read -r -p 'Digest manifestu 1.1.11 dla ARM64 z informacji o wydaniu: ' digest
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 1
image="ghcr.io/hattimon/dcc-container-updater@$digest"
panel_id=$(docker container inspect --format '{{.Id}}' dcc-container-updater) || exit 1
docker pull --platform linux/arm64 "$image" || exit 1
image_id=$(docker image inspect --format '{{.Id}}' "$image") || exit 1
docker run -d --name dcc-updater-self-update-helper --network none \
  --label com.hattimon.dcc-updater-self-update-helper=true --cap-drop ALL \
  --security-opt no-new-privileges:true -v /var/run/docker.sock:/var/run/docker.sock \
  "$image" python /app/self_update.py "$panel_id" "$image_id" "$image" --start-stopped
~~~

Sprawdź rezultat przez docker logs dcc-updater-self-update-helper. Po pomyślnym zakończeniu potwierdź kondycję panelu przez docker container inspect --format '{{.State.Health.Status}}' dcc-container-updater. Otwórz panel, sprawdź wersję 1.1.11, zaloguj się dotychczasowym hasłem i potwierdź zawartość zakładek **Harmonogram** oraz **Powiadomienia**. Jeśli pomocnik zgłosił błąd, sprawdź stan starego kontenera i przyczynę w logach przed kolejną próbą.

## Instalacja zarządzana przez Docker Compose

Zapisz dotychczasowe odwołanie do obrazu. W istniejącym pliku Compose wskaż zatwierdzony digest 1.1.11 dla usługi panelu, korzystając z dotychczasowych wolumenów i ustawień. W tym samym katalogu wykonaj docker compose pull dla usługi panelu, a następnie docker compose up -d --no-deps dla tej samej usługi. Jeśli nowy panel jest niesprawny, przywróć poprzednie odwołanie do obrazu i ponów uruchomienie tej usługi.
