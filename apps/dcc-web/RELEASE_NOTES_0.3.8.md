# DCC Web 0.3.8

## Polski

- Zalecana kolejność: najpierw Container Updater 1.1.10, następnie Web 0.3.8. Obraz zawiera zgodny punkt uruchamiania Pythona dla starszego domyślnego PATH Debiana.

- Obraz Linux AMD64/ARM64 wykorzystuje Wolfi, Python 3.12, Docker CLI 29.10.2, Compose 5.8.1 oraz Buildx z Wolfi.
- Zachowane są dotychczasowe mechanizmy przechowywania danych, uprawnienia, SSH, HTTPS i aktualizacje.
- Osobny obraz zrok pozostaje objęty nierozwiązanym audytem bezpieczeństwa. To wydanie nie usuwa tego blokera ani nie zmienia przypiętej wersji sidecara.

## English

- Recommended sequence: Container Updater 1.1.10 first, then Web 0.3.8. The image includes a Python launcher compatible with the legacy Debian default PATH.

- The Linux AMD64/ARM64 image uses Wolfi, Python 3.12, Docker CLI 29.10.2, Compose 5.8.1 and Wolfi Buildx.
- Existing data persistence, permissions, SSH, HTTPS and update mechanisms are retained.
- The separate zrok image remains subject to an unresolved security audit. This release does not resolve that blocker or change the pinned sidecar version.
