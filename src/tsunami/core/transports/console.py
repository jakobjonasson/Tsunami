"""Serial console transport with day-0 dialog handling.

See design.md, Execution engine: Transports (serial) and Platform drivers: Day-0 console,
and research/aruba-cli.md section 8. Netmiko's own serial login cannot answer the day-0
prompts (the AOS-CX forced admin password, the AOS-S first-login manager password, the
IOS initial-configuration dialog), so a raw pyserial phase clears them first. The port is
then closed and handed to Netmiko, which logs in (or finds the CLI already open).

Netmiko 4.8 registers no Aruba serial device types, but BaseConnection picks the serial
protocol from a `_serial` substring of device_type, so the classes are used directly.

Console output carries terminal escape codes (ProCurve wraps its prompt in them, and
moves the cursor with ESC[24;1H where other devices send a newline). The buffer is
cleaned after each read is joined onto it, so a sequence split across two reads is
cleaned once its end arrives; cursor positioning becomes a line break so a prompt is not
glued onto the previous line.

What the console showed and what Tsunami answered go to the device's job log (target.log,
redacted there; passwords are never written, only "<password>"): the screen each time a
rule fires, the prompt it hands over at, and the last screen on any failure. Netmiko's
own login runs with an in-memory session log (Netmiko masks the password and secret in
it); its tail is logged when the login fails.
"""

from __future__ import annotations

import io
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tsunami.core.models.common import (
    NETMIKO_SERIAL_DEVICE_TYPE,
    PLATFORM_FAMILY,
    PlatformFamily,
)
from tsunami.core.models.play import ConnectionMethod
from tsunami.core.transports.base import (
    AuthenticationError,
    ConnectCancelled,
    ConnectError,
    ConnectTarget,
    UnreachableError,
)
from tsunami.core.transports.netmiko_session import (
    NetmikoSession,
    aoscx_class,
    procurve_serial_class,
)

DEFAULT_BAUD = 9600
_WAKE_AFTER = 5.0  # seconds of silence before sending a bare Enter
_POLL = 0.1
_MAX_FIRINGS = 3  # per rule, so a rejected factory login falls through to Netmiko
_BUFFER_KEEP = 4000
_SCREEN_LINES = 12  # lines of console text logged on a failure

# Answer markers; never sent literally.
CREDENTIAL_PASSWORD = "\x00credential-password"
CREDENTIAL_USERNAME = "\x00credential-username"
REQUIRE_CREDENTIAL = "\x00require-credential"  # send nothing, but fail early without one


@dataclass(frozen=True)
class DialogRule:
    pattern: str  # regex searched in console output
    answer: str  # text to send ("" means just Enter)
    note: str = ""


DEFAULT_DIALOGS: dict[PlatformFamily, tuple[DialogRule, ...]] = {
    PlatformFamily.IOS: (
        DialogRule(
            r"Would you like to enter the initial configuration dialog\? \[yes/no\]:",
            "no",
            "initial configuration dialog",
        ),
        DialogRule(r"Would you like to terminate autoinstall\? \[yes\]:", "yes", "autoinstall"),
        DialogRule(r"Press RETURN to get started", "", "press RETURN"),
    ),
    PlatformFamily.AOS_CX: (
        DialogRule(r"login:\s*$", "admin", "factory user"),
        DialogRule(r"(?<!new )Password:\s*$", "", "empty factory password"),
        DialogRule(
            r"Please configure the 'admin' user account password",
            REQUIRE_CREDENTIAL,
            "forced password change",
        ),
        DialogRule(r"(?i)enter new password:\s*$", CREDENTIAL_PASSWORD, "new admin password"),
        DialogRule(r"(?i)confirm new password:\s*$", CREDENTIAL_PASSWORD, "confirm admin password"),
    ),
    PlatformFamily.AOS_S: (
        # Seen on a 2530-48G (YA.16.11) after boot; the answer "\r" plus the usual Enter
        # sends the two it asks for.
        DialogRule(r"Press <Enter> twice to continue", "\r", "speed sense"),
        DialogRule(r"Press any key to continue", "", "press any key"),
        # First boot on YA.16.11 creates the login: "Configure the manager credentials :",
        # then "Username:", "Password:" and "Re-enter the new password:" (from a run on a
        # 2530-48G). On a switch that has a login, the same answers just log in. The rules
        # wait for the colon, so they answer the prompt rather than any line that happens to
        # end in the word (it arrives in pieces). The confirm rule precedes the password
        # rule because "Re-enter ... password:" also matches the latter (ties: rule order).
        DialogRule(r"(?i)username:\s*$", CREDENTIAL_USERNAME, "username"),
        DialogRule(
            r"(?i)(?:re-?type|re-?enter|confirm)\s+(?:the\s+)?(?:new\s+)?(?:manager\s+)?"
            r"password\s*:\s*$",
            CREDENTIAL_PASSWORD,
            "confirm password",
        ),
        DialogRule(
            r"(?i)(?:new\s+)?(?:manager\s+)?password\s*:\s*$", CREDENTIAL_PASSWORD, "password"
        ),
    ),
}

_PROMPT_RE = re.compile(r"^(?=[^\n]*\w)[\w.\-/()]+[>#]$")
# Cursor positioning (ESC[row;colH or f) stands for a line break; other escape codes
# (CSI sequences such as ESC[2K, ESC[?25h, and two-byte codes such as ESC 7) are dropped.
_CURSOR_POS = re.compile(r"\x1b\[\d*(?:;\d*)?[Hf]")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[0-Z\\-~])")


def clean_console(text: str) -> str:
    """Console text without escape codes. An incomplete sequence at the end is kept, so
    it is cleaned once the rest arrives with the next read."""
    return _ANSI.sub("", _CURSOR_POS.sub("\n", text))


_LOGIN_RE = re.compile(r"(?i)(?:login|username):$")


def available_ports() -> list[str]:
    """COM port names, sorted (the GUI's port picker)."""
    from serial.tools import list_ports

    return sorted(p.device for p in list_ports.comports())


def _default_serial_factory(**kwargs: Any) -> Any:
    import serial

    return serial.Serial(**kwargs)


def _default_netmiko_factory(**kwargs: Any) -> Any:
    from netmiko import ConnectHandler

    device_type = kwargs["device_type"]
    if device_type == "aruba_aoscx_serial":
        return aoscx_class(serial=True)(**kwargs)
    if device_type == "hp_procurve_serial":
        return procurve_serial_class()(**kwargs)
    return ConnectHandler(**kwargs)


class ConsoleTransport:
    """Satisfies Transport for method serial."""

    def __init__(
        self,
        *,
        dialogs: Mapping[PlatformFamily, Sequence[DialogRule]] | None = None,
        serial_factory: Callable[..., Any] | None = None,
        netmiko_factory: Callable[..., Any] | None = None,
        list_ports: Callable[[], list[str]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        wait_timeout: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        benign: Mapping[PlatformFamily, Sequence[str]] | None = None,
    ) -> None:
        self._extra = {PlatformFamily(k): tuple(v) for k, v in (dialogs or {}).items()}
        self._benign = {PlatformFamily(k): tuple(v) for k, v in (benign or {}).items()}
        self._serial_factory = serial_factory or _default_serial_factory
        self._netmiko_factory = netmiko_factory or _default_netmiko_factory
        self._list_ports = list_ports or available_ports
        self._sleep = sleep
        self._clock = clock
        self.wait_timeout = wait_timeout
        # Masked record of what was sent; never contains received text or any secret.
        self.dialog_log: list[str] = []

    def open(self, target: ConnectTarget) -> NetmikoSession:
        if target.method != ConnectionMethod.SERIAL:
            raise ConnectError(f"console transport cannot open method {target.method.value}")
        port = target.serial_port
        if not port:
            raise ConnectError("serial connection needs a serial port")
        if port not in self._list_ports():
            raise UnreachableError(f"{port}: serial port not found")
        family = PLATFORM_FAMILY[target.platform]
        baud = target.baud or DEFAULT_BAUD
        xonxoff = family == PlatformFamily.AOS_S

        self.dialog_log = []
        _log(target, f"console: {port} at {baud} baud; waiting up to {self.wait_timeout:.0f}s")
        self._clear_dialogs(target, family, port, baud, xonxoff)

        cred = target.credential
        kwargs: dict[str, Any] = {
            "device_type": self._device_type(target),
            "serial_settings": {"port": port, "baudrate": baud, "xonxoff": xonxoff},
            "username": cred.username if cred else "",
            "password": cred.password if cred else "",
            "secret": (cred.enable if cred else None) or "",
            "fast_cli": False,
            "conn_timeout": target.connect_timeout,
            # Netmiko masks the password and secret in its session log, including what it
            # types (record_writes), so the log shows the commands it sent.
            "session_log": io.BytesIO(),
            "session_log_record_writes": True,
        }
        _log(target, f"console: handing over to Netmiko ({kwargs['device_type']}) to log in")
        try:
            conn = self._netmiko_factory(**kwargs)
        except Exception as exc:  # noqa: BLE001 - mapped below; messages carry the type only
            tail = _screen(_session_text(kwargs["session_log"]), _SCREEN_LINES)
            detail = _mask(f"{_netmiko_where(exc)}: {exc}".strip(), cred)
            _log(target, f"console: Netmiko failed ({type(exc).__name__}) in {detail[:400]}")
            _log(target, f"console: Netmiko's session ended with:\n{_mask(tail, cred)}")
            raise self._map_netmiko_error(exc, port) from None
        _log(target, "console: logged in")
        if family == PlatformFamily.IOS and hasattr(conn, "check_enable_mode"):
            try:
                if not conn.check_enable_mode():
                    conn.enable()
            except ValueError:
                conn.disconnect()
                raise AuthenticationError(f"{port}: console enable failed") from None
            except Exception as exc:  # noqa: BLE001
                conn.disconnect()
                raise self._map_netmiko_error(exc, port) from None
        return NetmikoSession(
            conn,
            family,
            command_timeout=target.command_timeout,
            benign=self._benign.get(family, ()),
        )

    @staticmethod
    def _device_type(target: ConnectTarget) -> str:
        family = PLATFORM_FAMILY[target.platform]
        if family == PlatformFamily.AOS_CX:
            return "aruba_aoscx_serial"
        if family == PlatformFamily.AOS_S:
            return "hp_procurve_serial"
        return NETMIKO_SERIAL_DEVICE_TYPE[target.platform]

    @staticmethod
    def _map_netmiko_error(exc: Exception, port: str) -> ConnectError:
        from netmiko.exceptions import NetmikoAuthenticationException, NetmikoTimeoutException

        name = type(exc).__name__
        if isinstance(exc, NetmikoAuthenticationException):
            return AuthenticationError(f"{port}: console login failed ({name})")
        if isinstance(exc, NetmikoTimeoutException):
            return UnreachableError(f"{port}: console did not respond ({name})")
        if isinstance(exc, (OSError, ValueError)):
            return UnreachableError(f"{port}: serial port error ({name})")
        return ConnectError(f"{port}: console connection failed ({name})")

    def _rules(self, family: PlatformFamily) -> list[DialogRule]:
        return [*self._extra.get(family, ()), *DEFAULT_DIALOGS.get(family, ())]

    def _clear_dialogs(
        self, target: ConnectTarget, family: PlatformFamily, port: str, baud: int, xonxoff: bool
    ) -> None:
        cred = target.credential
        rules = self._rules(family)
        fired = [0] * len(rules)
        try:
            ser = self._serial_factory(port=port, baudrate=baud, timeout=1, xonxoff=xonxoff)
        except Exception as exc:  # noqa: BLE001
            raise UnreachableError(
                f"{port}: cannot open serial port ({type(exc).__name__})"
            ) from None
        try:
            buf = ""
            now = self._clock()
            deadline = now + self.wait_timeout
            last_activity = now
            while self._clock() < deadline:
                if target.cancel is not None and target.cancel.is_set():
                    raise ConnectCancelled(f"{port}: cancelled while waiting for the console")
                try:
                    data = self._read(ser)
                except Exception as exc:  # noqa: BLE001 - USB serial disconnect
                    raise UnreachableError(
                        f"{port}: serial read error ({type(exc).__name__})"
                    ) from None
                if data:
                    buf = clean_console(buf + data)[-_BUFFER_KEEP:]
                    last_activity = self._clock()
                best: tuple[int, int] | None = None  # (match end, rule index)
                for i, rule in enumerate(rules):
                    if fired[i] >= _MAX_FIRINGS:
                        continue
                    m = re.search(rule.pattern, buf)
                    # Latest match wins; ties go to the earlier rule (extra rules first).
                    if m and (best is None or m.end() > best[0]):
                        best = (m.end(), i)
                if best is not None:
                    end, i = best
                    fired[i] += 1
                    _log(target, f"console showed: {_screen(buf[:end], 3)}")
                    try:
                        self._answer(ser, rules[i], cred, port)
                    except ConnectError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - USB serial disconnect
                        raise UnreachableError(
                            f"{port}: serial write error ({type(exc).__name__})"
                        ) from None
                    finally:
                        if self.dialog_log:
                            _log(target, f"console: {self.dialog_log[-1]}")
                    buf = buf[end:]
                    last_activity = self._clock()
                    continue
                if self._ready(buf, cred is not None):
                    _log(target, f"console: ready at {_screen(buf, 1)!r}")
                    return
                if cred is None and self._ready(buf, True):  # a login prompt, nothing to give
                    _log(target, f"console showed: {_screen(buf, 3)}")
                    raise AuthenticationError(
                        f"{port}: the console asks for a username, but no login credential "
                        "was provided"
                    )
                if not data:
                    if self._clock() - last_activity >= _WAKE_AFTER:
                        try:
                            ser.write(b"\r")
                        except Exception as exc:  # noqa: BLE001 - USB serial disconnect
                            raise UnreachableError(
                                f"{port}: serial write error ({type(exc).__name__})"
                            ) from None
                        last_activity = self._clock()
                    self._sleep(_POLL)
            _log(target, f"console: no prompt; the last screen was:\n{_screen(buf, _SCREEN_LINES)}")
            raise UnreachableError(f"{port}: no console prompt after {self.wait_timeout:.0f}s")
        finally:
            try:
                ser.close()
            except Exception:  # noqa: BLE001 - best effort; Netmiko reopens the port
                pass

    @staticmethod
    def _read(ser: Any) -> str:
        waiting = getattr(ser, "in_waiting", 0) or 0
        raw = ser.read(max(1, waiting))
        return raw.decode("utf-8", errors="replace") if raw else ""

    def _answer(self, ser: Any, rule: DialogRule, cred: Any, port: str) -> None:
        label = rule.note or rule.pattern
        password = cred.password if cred and cred.password else None  # never set an empty one
        if rule.answer == CREDENTIAL_USERNAME:
            if cred is None:
                raise AuthenticationError(
                    f"{port}: the console asks for a username, but no login credential was provided"
                )
            ser.write(cred.username.encode("utf-8") + b"\r")
            self.dialog_log.append(f"{label}: sent <username>")
            return
        if rule.answer in (CREDENTIAL_PASSWORD, REQUIRE_CREDENTIAL):
            if password is None:
                raise AuthenticationError(
                    f"{port}: the switch asks to set a password ({label}) "
                    "but no login credential with a password was provided"
                )
            if rule.answer == REQUIRE_CREDENTIAL:
                self.dialog_log.append(f"{label}: credential present")
                return
            ser.write(password.encode("utf-8") + b"\r")
            self.dialog_log.append(f"{label}: sent <password>")
            return
        ser.write(rule.answer.encode("utf-8") + b"\r")
        self.dialog_log.append(f"{label}: sent {rule.answer!r}")

    @staticmethod
    def _ready(buf: str, has_credential: bool) -> bool:
        lines = [ln.strip() for ln in buf.splitlines() if ln.strip()]
        if not lines:
            return False
        last = lines[-1]
        if _PROMPT_RE.match(last):
            return True
        return has_credential and bool(_LOGIN_RE.search(last))


def _log(target: ConnectTarget, text: str) -> None:
    if target.log is not None:
        target.log(text)


def _screen(text: str, lines: int) -> str:
    """The last lines of console text with something on them, for the job log."""
    shown = [line.rstrip() for line in clean_console(text).splitlines() if line.strip()]
    return "\n".join(line[:200] for line in shown[-lines:]) or "(nothing)"


def _session_text(buffer: io.BytesIO) -> str:
    return buffer.getvalue().decode("utf-8", errors="replace")


def _netmiko_where(exc: BaseException) -> str:
    """The chain of Netmiko functions an exception came through, outermost first,
    e.g. "session_preparation > set_terminal_width > read_until_pattern"."""
    names: list[str] = []
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        if "netmiko" in code.co_filename.replace("\\", "/").split("/site-packages/")[-1]:
            if code.co_name not in ("__init__", "_open", "establish_connection"):
                names.append(code.co_name)
        tb = tb.tb_next
    return " > ".join(names[-5:]) or "Netmiko"


def _mask(text: str, cred: Any) -> str:
    """Belt and braces: never log the login's password or enable secret."""
    for value in (getattr(cred, "password", None), getattr(cred, "enable", None)):
        if value:
            text = text.replace(value, "<password>")
    return text
