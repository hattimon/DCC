"""Docker conflict diagnostics and guarded repair, shared by both DCC panels.

DCC Container Updater owns this package. DCC Web imports the same modules, the
same way it already reuses ``updater.UpdateService``.

discovery   read-only host probe (interfaces, routes, sockets)
inventory   Docker and Compose state normalised into one snapshot
detection   pure functions: snapshot -> conflicts
allocation  free subnets, ports and addresses
settings    user settings, protection and automatic-repair policy
store       durable registry, plans, operations and schedule marks
compose     Compose CLI access and the DCC-managed override file
planning    conflict -> reviewed plan with diff, risk and impact
execution   backup, apply, verify and rollback
manager     facade used by both web applications and the scheduler
texts       English and Polish messages used by API, reports and alerts
"""

from .manager import ConflictManager
from .store import ConflictError

__all__ = ["ConflictError", "ConflictManager"]
