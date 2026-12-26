# Docker Health: conflicts and automatic repair

[Polski](DOCKER_HEALTH.pl.md)

**Docker Health** finds network, port and Compose conflicts, explains them and repairs them after your approval. Diagnosis only reads. DCC Container Updater owns the engine; DCC Web 0.4.0 or newer uses the same code in **Settings → Administration and security → Docker Health**.

## What it finds

| Conflict | Repair by DCC |
| --- | --- |
| Docker subnet overlaps a LAN, VPN, host network or a reserved subnet (IPv4 and IPv6) | Moves the network to a free subnet |
| Two Docker networks overlap | Moves the newer one |
| TCP or UDP host port is used by another container or a host service, including ranges and listening addresses | Selects a free host port. The container port stays the same |
| Two services request the same static address | Selects a free address |
| Wrong gateway or IP range | Manual form |
| Duplicate container name, missing external network or volume, missing bind folder, missing variable, invalid Compose file | Explanation only |

A container using its own port, services sharing one project network, and macvlan or ipvlan networks on the LAN are not conflicts. A stopped container that would collide only after starting is listed separately under **Stopped containers**, without an alert. Old copies and backups can stay as they are.

DCC reads host interfaces, routes and listening ports with a short read-only container that uses the local DCC image and host networking. It has no privileges and no mounts.

## Repair

1. **Repair automatically** prepares a plan. **Set manually** lets you enter subnets, gateways, addresses, ports, variables and volumes with live validation.
2. The plan shows old and new values, the file difference, the risk and every container that will be recreated.
3. After approval DCC checks again that nothing changed, saves a backup with checksums, applies the change, recreates only the affected services, checks their health and scans again.
4. If any step fails, DCC restores the previous configuration. A restart during a repair is also rolled back.

| Risk | Meaning |
| --- | --- |
| Low | The service is already down because of the conflict |
| Medium | Running containers are recreated |
| High | Proxy, VPN, DNS or database, static address, shared network, a port used in other settings, variables or volumes. You type the application name to approve |

For Compose projects DCC writes `compose.override.yaml` next to your file, or `compose.dcc-conflicts.yaml` when you already have an override. Your own files are not edited. Later updates and plain `docker compose up` keep the repaired values.

DCC never removes volumes, unrelated networks or containers, never prunes, and never changes the Docker daemon or host network configuration.

**Repair history → Restore the previous configuration** undoes a finished repair. DCC refuses when you edited the override later, so your changes are not lost.

## Schedule

In **Schedule → Conflict detection and automatic repair** choose what DCC may do. Automatic repair is **off** by default.

| Mode | Effect |
| --- | --- |
| Diagnose only | Refreshes the list |
| Diagnose and notify | Also sends alerts |
| Diagnose and prepare a plan | Leaves plans for your approval |
| Repair low-risk conflicts | Repairs services that a conflict already stopped |
| Repair low and medium risk by policy | Also recreates running containers |

Repairs can run after container updates, with a delay, and at a set hour on selected days in your time zone. You can set a maintenance window, attempts per conflict, repairs per run, and included or excluded applications. Repairs and updates never run together. An update of a container that has an active conflict is skipped and reported. High risk always waits for approval.

## Alerts

Alerts use the existing notification settings. Turn them off completely, per event, conflict type, application or host. Detection keeps working. One conflict is announced once.

## Requirements and limits

- **Project folders.** Repairing a Compose project needs write access to that one folder at the same path. The usual read-only mounts allow diagnosis only, and the panel says so. Example: keep `/srv:/srv:ro` and add `/srv/shop:/srv/shop`.
- **Docker Desktop** runs in a virtual machine, so DCC cannot see the Windows or macOS LAN. Add your LAN and VPN to **Reserved subnets**.
- The default `bridge` network and daemon address pools need a manual change in `daemon.json`.
- Standalone containers on custom networks cannot be recreated by the updater. Move the network, or change the container manually.
- Swarm services are diagnosed only.
- After changing a port or address, update bookmarks, reverse proxies and clients that use the old value.

## API

All routes need the panel session; changes also need the CSRF header.

| Request | Purpose |
| --- | --- |
| `GET /api/conflicts/overview`, `history`, `form/<conflict>`, `operation/<id>` | Read |
| `POST /api/conflicts/scan`, `plan`, `manual`, `validate` | Diagnose and plan |
| `POST /api/conflicts/execute`, `safe`, `rollback` | Repair. Requires `confirm`; high risk also requires `typed` |
| `POST /api/conflicts/status`, `schedule`, `cancel`, `close`, `settings` | Manage |

Long actions return a job for `GET /api/job?id=…`. Data is stored in `/data/conflicts`; upgrades from 1.1.x create it automatically.
