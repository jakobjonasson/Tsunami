"""Regression tests for v0.7.4 Antigravity registration and operational fixes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tsunami import bootstrap
from tsunami.core import registration
from tsunami.core.configtree import secret_key
from tsunami.core.diff import diff_config
from tsunami.core.history import History
from tsunami.core.models.common import PlatformFamily
from tsunami.core.models.jobs import Actor, DeviceStatus, JobStatus
from tsunami.core.models.play import Play, RunMode, play_findings
from tsunami.core.platforms.interfaces import validate_interface_name
from tsunami.core.redact import Redactor
from tsunami.core.runner import Runner, RunRequest
from tsunami.core.secret_store import KeyringSecretStore, LoginCredential
from tsunami.core.transports.mock import MockTransport
from tsunami.core.workspace import load_workspace


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _mini_workspace(root: Path, *, jump: bool = False) -> Path:
    _write(root, "tsunami.yml", "schema_version: 1\nname: test\n")
    _write(root, "inventory/global.yml", "{}\n")
    cust_yml = "name: Acme\ncredential: acme-admin\n"
    if jump:
        cust_yml += "jump_host:\n  host: 192.0.2.1\n  credential: jump-admin\n"
    _write(root, "inventory/customers/acme/customer.yml", cust_yml)
    _write(root, "inventory/customers/acme/sites/hq.yml", "{}\n")
    _write(
        root,
        "inventory/customers/acme/devices.yml",
        "- name: sw1\n  host: 192.0.2.10\n  site: hq\n  role: access\n  platform: ios-xe\n",
    )
    return root


def test_register_antigravity_cli_flag(tmp_path, monkeypatch):
    cfg = tmp_path / ".gemini" / "config" / "mcp_config.json"
    fake_gui = tmp_path / "tsunami.exe"
    fake_mcp = tmp_path / "tsunami-mcp.exe"
    fake_gui.write_bytes(b"")
    fake_mcp.write_bytes(b"")
    monkeypatch.setattr(registration, "antigravity_config_path", lambda env=None: cfg)
    monkeypatch.setattr(sys, "executable", str(fake_gui))
    assert bootstrap.handle_common_flags(["--register-antigravity"], "tsunami") == 0
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["mcpServers"]["tsunami"]["command"] == str(fake_mcp.resolve())
    assert data["mcpServers"]["tsunami"]["args"] == []


def test_secret_key_preserves_trailing_parameters_for_diff():
    fam = PlatformFamily.IOS
    assert secret_key("snmp-server community ******** RO 99", fam) == (
        "snmp-server community ******** RO 99"
    )
    assert secret_key("snmp-server community <redacted> RO 99", fam) == (
        "snmp-server community ******** RO 99"
    )
    assert secret_key("snmp-server community <redacted> RW 99", fam) == (
        "snmp-server community ******** RW 99"
    )
    # Trailing-empty lines still compare by prefix (AOS-S hidden credentials compatibility).
    assert secret_key("radius-server host 192.0.2.21 key ********", fam) == (
        "radius-server host 192.0.2.21 key"
    )

    redactor = Redactor(["SecretComm1", "RogueComm2"])
    running = "snmp-server community SecretComm1 RW 99\n"
    desired = ["snmp-server community ******** RO 99"]
    diff = diff_config(desired, running, fam, owns=["snmp-server community"], redactor=redactor)
    assert diff.missing == ("snmp-server community <redacted> RO 99",)
    assert diff.extra == ("snmp-server community <redacted> RW 99",)


def test_initial_play_rejects_backup_true():
    play = Play.model_validate(
        {
            "name": "day0",
            "type": "initial",
            "customer": "acme",
            "execution": {"backup": True},
            "steps": [{"config": ["hostname sw1"]}],
        }
    )
    codes = {f.code for f in play_findings(play)}
    assert "play.initial_backup" in codes


@pytest.mark.parametrize(
    ("family", "name"),
    [
        (PlatformFamily.IOS, "TwentyFiveGigabitEthernet1/0/1"),
        (PlatformFamily.IOS, "FortyGigE1/1/1"),
        (PlatformFamily.IOS, "Serial0/0/0"),
        (PlatformFamily.IOS, "Cellular0/1/0"),
        (PlatformFamily.IOS, "Management0"),
        (PlatformFamily.IOS, "Mgmt0/0"),
        (PlatformFamily.IOS, "BDI100"),
        (PlatformFamily.IOS, "Dialer1"),
        (PlatformFamily.IOS, "Null0"),
        (PlatformFamily.IOS, "Nve1"),
        (PlatformFamily.IOS, "Virtual-Template1"),
        (PlatformFamily.AOS_CX, "1/1/1:1"),
        (PlatformFamily.AOS_CX, "1/1/1.100"),
        (PlatformFamily.AOS_CX, "tunnel 1"),
        (PlatformFamily.AOS_CX, "vxlan 1"),
    ],
)
def test_expanded_interface_names_accepted(family, name):
    assert validate_interface_name(family, name) == name


def test_jump_host_reachable_check_uses_transport(tmp_path, app_paths, monkeypatch):
    ws_root = _mini_workspace(tmp_path / "ws", jump=True)
    _write(
        ws_root,
        "plays/push/reach.yml",
        "name: reach\ntype: push\ncustomer: acme\n"
        "targets:\n  devices: [sw1]\n"
        "execution:\n  rollback: none\n  backup: false\n  save: false\n"
        "checks:\n"
        "  pre:\n    - name: reach-pre\n      reachable: true\n"
        "  post:\n    - name: reach-post\n      reachable: true\n"
        "steps:\n  - config:\n      - 'hostname sw1'\n",
    )
    ws = load_workspace(ws_root, render=False)
    history = History(tmp_path / "history.db")
    store = KeyringSecretStore(index_path=tmp_path / "idx.json")
    store.set_login("acme-admin", LoginCredential("netops", "Pass-1234"))
    store.set_login("jump-admin", LoginCredential("jumpops", "Jump-5678"))

    class JumpMockTransport(MockTransport):
        def __init__(self) -> None:
            super().__init__()
            self.reachable_targets: list[tuple[str | None, str | None]] = []

        def check_reachable(self, target) -> bool:
            self.reachable_targets.append((target.host, target.jump.host if target.jump else None))
            return True

    mock = JumpMockTransport()
    mock.add_device("sw1", running=["hostname sw1"])

    # Direct socket connect must not be called when a jump host is configured.
    monkeypatch.setattr(
        "tsunami.core.pipeline._default_tcp_connect",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("direct TCP used despite jump")),
    )

    runner = Runner(ws, transport=mock, history=history, secrets=store, paths=app_paths)
    job_id = runner.run(RunRequest("plays/push/reach.yml", RunMode.APPLY))
    assert history.get_job(job_id).status == JobStatus.COMPLETED
    assert mock.reachable_targets == [("192.0.2.10", "192.0.2.1"), ("192.0.2.10", "192.0.2.1")]
    history.close()


def test_facts_gated_secret_resolved_and_redacted_on_apply(tmp_path, app_paths):
    ws_root = _mini_workspace(tmp_path / "ws")
    _write(
        ws_root,
        "snippets/common/ios/gated.j2",
        "{% if facts and facts.model == 'WS-C2960X-48FPS-L' %}\n"
        "snmp-server community {{ secret('snmp') }} RO\n"
        "{% endif %}\n",
    )
    _write(
        ws_root,
        "plays/push/gated.yml",
        "name: gated\ntype: push\ncustomer: acme\n"
        "targets:\n  devices: [sw1]\n"
        "execution:\n  rollback: none\n  backup: false\n  save: false\n  gather_facts: true\n"
        "steps:\n  - snippet: gated\n",
    )
    ws = load_workspace(ws_root, render=False)
    history = History(tmp_path / "history.db")
    store = KeyringSecretStore(index_path=tmp_path / "idx.json")
    store.set_login("acme-admin", LoginCredential("netops", "Pass-1234"))
    store.set_secret("acme", "snmp", "FactsGatedSecret-99")

    mock = MockTransport()
    state = mock.add_device("sw1", running=["hostname sw1"])
    state.exec_responses["show version"] = (
        "Cisco IOS XE Software, Version 17.09.04a\nModel Number : WS-C2960X-48FPS-L\n"
    )

    runner = Runner(ws, transport=mock, history=history, secrets=store, paths=app_paths)
    job_id = runner.run(RunRequest("plays/push/gated.yml", RunMode.APPLY))
    assert history.get_job(job_id).status == JobStatus.COMPLETED
    assert "snmp-server community FactsGatedSecret-99 RO" in state.running
    dev = history.devices(job_id)[0]
    assert "FactsGatedSecret-99" not in (dev.output_redacted or "")
    assert "FactsGatedSecret-99" not in (dev.render_masked or "")
    history.close()


def test_history_alarm_job_ids_single_query_and_chunking(tmp_path):
    history = History(tmp_path / "history.db")
    ok_ids = []
    alarm_ids = []
    for i in range(5):
        jid = history.create_job(
            actor=Actor.GUI,
            play_path="plays/push/p.yml",
            play_hash="h",
            customer="acme",
            mode="apply",
        )
        history.add_devices(jid, ["sw1"])
        if i in (1, 3):
            status = DeviceStatus.ROLLBACK_FAILED if i == 1 else DeviceStatus.INTERRUPTED
            history.update_device(jid, "sw1", status=status)
            alarm_ids.append(jid)
        else:
            history.update_device(jid, "sw1", status=DeviceStatus.SUCCESS)
            ok_ids.append(jid)

    assert history.alarm_job_ids([]) == set()
    # Include >500 bogus ids to exercise SQLite bind-parameter chunking.
    many = [*ok_ids, *(f"missing-{i}" for i in range(520)), *alarm_ids]
    assert history.alarm_job_ids(many) == set(alarm_ids)
    history.close()
