# DCC Web 0.4.1

## Polski

- **Stan Dockera** działa w profilach SSH i Balena. Wcześniej skan kończył się błędem `DockerException`.
- Ta sama poprawka przywraca w tych profilach sprawdzanie i wykonywanie aktualizacji kontenerów oraz zmianę ich konfiguracji. Połączenie mieści się w domyślnym limicie 10 sesji SSH.
- Domyślna sieć `bridge` nie jest już zgłaszana jako brakująca. Błędne wpisy znikną po najbliższym skanie.
- Pozycje dotyczące tylko zatrzymanych kontenerów mają osobny licznik i listę.
- Gdy host jest niedostępny, panel wyjaśnia przyczynę zamiast pokazywać nazwę wyjątku.

## English

- **Docker Health** works on SSH and Balena profiles. A scan used to end with a `DockerException`.
- The same fix restores update checks, container updates and configuration changes on these profiles. The connection stays within the default limit of 10 SSH sessions.
- The default `bridge` network is no longer reported as missing. False entries disappear after the next scan.
- Entries that concern only stopped containers have their own counter and list.
- When a host is unavailable, the panel explains why instead of showing an exception name.

[Instrukcja / Guide](https://github.com/hattimon/DCC/blob/dcc-web-v0.4.1/apps/dcc-web/docs/docker-health.md)
