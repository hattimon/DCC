# DCC Web 0.3.9

## Polski

- Włączono bezpieczną, jedno-kliknięciową aktualizację zewnętrznych instalacji **DCC Container Updater** (w tym starszych instalacji 1.1.9 na Raspberry Pi ARM64 bez lokalnych `RepoDigests`) bezpośrednio przez istniejące akcje kontenera w DCC Web (**Sprawdź aktualizację obrazu** → **Aktualizuj bezpiecznie obraz**), w ramach dotychczasowych uprawnień użytkownika (`read` / `update` + potwierdzenie).
- Przed podmianą kontenera panelu wykonywana jest automatyczna kopia zapasowa katalogu `/data` z weryfikacją integralności archiwum oraz spójności baz SQLite (w tym aktywnego trybu WAL przez `sqlite3.backup` i `PRAGMA integrity_check`), zachowaniem wszystkich montowań (w tym `/opt:ro`) i automatycznym wycofaniem w razie błędu.
- Przeniesiono środowisko Python (`/usr/local/lib/dcc-web/venv`) oraz pliki aplikacji (`/usr/local/share/dcc-web`) poza katalog `/opt`, eliminując konflikt przy montowaniu `/opt` do odczytu; do obrazu dołączono brakujący moduł `image_identity.py`.
- Zachowano dotychczasowe funkcje SSH, HTTPS/TLS, MCP, Remote Access oraz zarządzanie kontenerami i wolumenami. Osobny obraz zrok pozostaje bez zmian.

## English

- Enabled safe one-click updates of external **DCC Container Updater** installations (including legacy 1.1.9 Raspberry Pi ARM64 hosts with empty `RepoDigests`) directly through DCC Web's existing container update actions (**Check image update** → **Update image safely**), strictly within existing user permissions (`read` / `update` + confirmation).
- Before replacing the panel container, DCC Web creates an automatic `/data` backup with archive validation and SQLite integrity verification (including active WAL replay via `sqlite3.backup` and `PRAGMA integrity_check`), preserves all mounts (including `/opt:ro`), and rolls back automatically on failure.
- Relocated the Python runtime (`/usr/local/lib/dcc-web/venv`) and application files (`/usr/local/share/dcc-web`) outside `/opt` so read-only `/opt` mounts do not shadow the runtime; bundled `image_identity.py` alongside `updater.py`.
- Preserved existing SSH, HTTPS/TLS, MCP, Remote Access, container and volume behavior. The separate zrok sidecar remains unchanged.
