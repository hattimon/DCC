# DCC Web 0.4.0

## Polski

- Nowy widok **Stan Dockera** w **Ustawienia → Administracja i bezpieczeństwo** wykrywa konflikty podsieci z LAN i VPN, zajęte porty TCP/UDP, zdublowane adresy oraz problemy Compose na hoście wybranego profilu.
- Naprawa automatyczna lub ręczna pokazuje plan, różnice, ryzyko i kontenery do odtworzenia. Po zgodzie DCC zapisuje kopię, sprawdza usługi i wycofuje nieudaną zmianę.
- Aktualizacja obrazu kontenera z aktywnym konfliktem jest wstrzymywana z wyjaśnieniem. Klienci MCP mogą otrzymać narzędzie tylko do odczytu `list_conflicts`.
- Harmonogram i powiadomienia działają w **DCC Container Updater 1.2.0**. Dotychczasowe profile, uprawnienia, HTTPS/TLS, MCP i Remote Access pozostają bez zmian.
- Obraz zawiera Docker Compose zbudowany z poprawionym Go 1.27.5 oraz SQLite bez nieużywanego modułu FTS5, którego dotyczą CVE-2026-154739 i CVE-2026-154740.

## English

- The new **Docker Health** view in **Settings → Administration and security** finds subnets that overlap a LAN or VPN, taken TCP/UDP ports, duplicate addresses and Compose problems on the host of the selected profile.
- Automatic or manual repair shows the plan, differences, risk and containers to recreate. After approval DCC saves a backup, checks the services and rolls back a failed change.
- An image update of a container with an active conflict is held with an explanation. MCP clients can receive the read-only `list_conflicts` tool.
- Schedules and alerts run in **DCC Container Updater 1.2.0**. Existing profiles, permissions, HTTPS/TLS, MCP and Remote Access are unchanged.
- The image contains Docker Compose built with the patched Go 1.27.5 and SQLite without the unused FTS5 module affected by CVE-2026-154739 and CVE-2026-154740.

[Instrukcja / Guide](https://github.com/hattimon/DCC/blob/dcc-web-v0.4.0/apps/dcc-web/docs/docker-health.md)
