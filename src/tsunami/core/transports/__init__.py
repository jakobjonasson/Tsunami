"""Device transports. Everything goes through the Session protocol in base.py.

See design.md, Execution engine: Transports.
"""

from __future__ import annotations

import threading
from typing import Any

from tsunami.core.models.play import ConnectionMethod
from tsunami.core.models.settings import AppSettings
from tsunami.core.paths import AppPaths
from tsunami.core.transports.base import ConnectError, ConnectTarget


class DeviceTransport:
    """The production Transport: SSH or serial console, by the target's method."""

    def __init__(self, paths: AppPaths, settings: AppSettings | None = None) -> None:
        self.paths = paths
        self.settings = settings or AppSettings()
        self._lock = threading.Lock()
        self._ssh: Any = None
        self._console: Any = None

    def open(self, target: ConnectTarget) -> Any:
        if target.method == ConnectionMethod.SSH:
            with self._lock:
                if self._ssh is None:
                    from tsunami.core.transports.ssh import SshTransport

                    self._ssh = SshTransport(
                        self.paths,
                        benign=self.settings.benign_messages,
                        legacy=self.settings.ssh_legacy_algorithms,
                    )
                ssh = self._ssh
            return ssh.open(target)
        if target.method == ConnectionMethod.SERIAL:
            with self._lock:
                if self._console is None:
                    from tsunami.core.transports.console import ConsoleTransport

                    self._console = ConsoleTransport(benign=self.settings.benign_messages)
                console = self._console
            return console.open(target)
        raise ConnectError(f"no transport for method {target.method}")

    def check_reachable(self, target: ConnectTarget) -> bool:
        """TCP reachability check, routing through any configured jump host."""
        if target.method != ConnectionMethod.SSH:
            return False
        with self._lock:
            if self._ssh is None:
                from tsunami.core.transports.ssh import SshTransport

                self._ssh = SshTransport(
                    self.paths,
                    benign=self.settings.benign_messages,
                    legacy=self.settings.ssh_legacy_algorithms,
                )
            ssh = self._ssh
        return ssh.check_reachable(target)

    def close(self) -> None:
        """End of run: close jump-host connections."""
        with self._lock:
            ssh = self._ssh
        if ssh is not None:
            ssh.close()
