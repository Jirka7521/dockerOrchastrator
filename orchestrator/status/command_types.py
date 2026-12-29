"""The command types the dashboard API can hand out."""

from __future__ import annotations

LOGS = "logs"

#: ``docker start|stop|restart <container>``.
CONTAINER_ACTIONS = ("start", "stop", "restart")

#: ``systemctl reboot|poweroff`` -- the whole host.
POWER_ACTIONS = ("reboot", "poweroff")

#: ``systemctl start`` of the backup unit named in the config.
BACKUP = "backup"

ALL = (LOGS, *CONTAINER_ACTIONS, *POWER_ACTIONS, BACKUP)

#: What runs unless the config says otherwise: reading logs, changing nothing.
DEFAULT_ALLOWED = (LOGS,)
