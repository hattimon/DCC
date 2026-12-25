# Docker Health: conflicts and automatic repair

Open **Settings → Administration and security → Docker Health**. The view belongs to the profile selected at the top of DCC Web and is available to administrators.

It finds Docker subnets that overlap a LAN, VPN or another Docker network, taken TCP and UDP ports, duplicate static addresses, and Compose problems. It uses the same engine as DCC Container Updater. [Conflicts, risk levels, rollback and limits](https://github.com/hattimon/DCC/blob/main/apps/container-updater/DOCKER_HEALTH.md)

## Use

1. Select **Scan now**. DCC Web also scans after installing an app, changing a container configuration, starting a Compose project and updating an image.
2. Select **Repair automatically** or **Set manually**, then check the plan, the differences and the containers to recreate.
3. Approve. DCC saves a backup, applies the change, checks the services and scans again. A failed repair is rolled back.

An image update of a container with an active conflict is refused with an explanation.

## Permissions

| Operation | Profile permission |
| --- | --- |
| View, scan and plan | `read` |
| Check host interfaces, routes and ports | `containers.write`, because Docker starts a short read-only container |
| Repair, roll back, ignore | `containers.write`, `networks.write` and `compose.write` |

Repairs need a one-use confirmation and appear in the audit log. MCP clients can receive the read-only `list_conflicts` tool, which returns the last scan and cannot start a repair. Existing grants do not change.

## Limits

- Local, TLS, SSH, Balena and localhost tunnel profiles are supported. WSL profiles are not.
- Compose files are repaired only on the local profile and only for projects saved in DCC Web or available at the same path and writable by UID 10001, the DCC Web user. For other projects use DCC Container Updater on that host. DCC Web still reports their conflicts.
- Host networks are checked only when the host has a container with a DCC Container Updater or DCC Web image. DCC never downloads an image for diagnosis.
- Schedules and alerts run in DCC Container Updater on each host.
- Each profile has its own settings and history in the DCC Web data volume.
