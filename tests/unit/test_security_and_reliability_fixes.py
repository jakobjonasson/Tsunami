"""Regression tests for security, reliability, and architectural audit fixes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tsunami.core import errordetect, reveal, ssh_launch
from tsunami.core.history import History
from tsunami.core.inventory_edit import DIRECT, InventoryEditError, InventoryEditor
from tsunami.core.models.common import Platform, PlatformFamily
from tsunami.core.models.jobs import Actor, JobStatus
from tsunami.core.models.play import RunMode
from tsunami.core.models.policy import McpPolicy
from tsunami.core.policy import check_show_command
from tsunami.core.redact import Redactor
from tsunami.core.render.renderer import Renderer, RenderError
from tsunami.core.resolver import Layer, Level, resolve
from tsunami.core.restore import plan_restore
from tsunami.core.secret_store import KeyringSecretStore, LoginCredential
from tsunami.core.showfilter import FilterError, ShowCommand, apply_filter, compile_pattern
from tsunami.core.transports.netmiko_session import NetmikoSession
from tsunami.core.vault import Cipher, Vault, VaultError
from tsunami.core.workspace import load_workspace


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _mini_workspace(root: Path) -> Path:
    _write(root, "tsunami.yml", "schema_version: 1\nname: test\n")
    _write(root, "inventory/global.yml", "{}\n")
    _write(
        root,
        "inventory/customers/acme/customer.yml",
        "name: Acme\ncredential: acme-admin\n",
    )
    _write(root, "inventory/customers/acme/sites/hq.yml", "{}\n")
    _write(
        root,
        "inventory/customers/acme/devices.yml",
        "- name: sw1\n  host: 192.0.2.10\n  site: hq\n  role: access\n  platform: ios-xe\n",
    )
    return root


def test_jinja_sandbox_blocks_secret_and_login_store_access(tmp_path):
    ws_root = _mini_workspace(tmp_path / "ws")
    store = KeyringSecretStore(index_path=tmp_path / "idx.json")
    store.set_login("acme-admin", LoginCredential("netops", "SuperSecret123"))
    store.set_secret("acme", "snmp", "CommunitySecret99")

    for expr in (
        "{{ secret.secrets.all_secret_values() }}",
        "{{ secret._secrets.all_secret_values() }}",
        "{{ login.secrets.list_logins() }}",
        "{{ login._secrets.list_logins() }}",
    ):
        _write(ws_root, "snippets/common/ios/leak.j2", f"hostname {expr}\n")
        _write(
            ws_root,
            "plays/push/leak.yml",
            "name: leak\ntype: push\ncustomer: acme\n"
            "targets:\n  devices: [sw1]\nsteps:\n  - snippet: leak\n",
        )
        ws = load_workspace(ws_root, render=False)
        entry = ws.plays[Path("plays/push/leak.yml")]
        renderer = Renderer(ws, secrets=store)
        with pytest.raises(RenderError):
            renderer.render(entry, device="sw1")


def test_embedded_cr_rejected_in_rendered_config_and_inline(tmp_path):
    ws_root = _mini_workspace(tmp_path / "ws")
    _write(ws_root, "snippets/common/ios/cr.j2", "hostname sw1{{ '\\r' }}reload\n")
    _write(
        ws_root,
        "plays/push/cr.yml",
        "name: cr\ntype: push\ncustomer: acme\n"
        "targets:\n  devices: [sw1]\nsteps:\n  - snippet: cr\n",
    )
    ws = load_workspace(ws_root, render=False)
    with pytest.raises(RenderError, match="carriage return"):
        Renderer(ws).render(ws.plays[Path("plays/push/cr.yml")], device="sw1")

    _write(
        ws_root,
        "plays/push/cr-exec.yml",
        "name: cr-exec\ntype: push\ncustomer: acme\n"
        "targets:\n  devices: [sw1]\nsteps:\n  - exec: 'show version{{ \"\\r\" }}reload'\n",
    )
    ws = load_workspace(ws_root, render=False)
    with pytest.raises(RenderError, match="more than one line"):
        Renderer(ws).render(ws.plays[Path("plays/push/cr-exec.yml")], device="sw1")


def test_render_hash_changes_when_secret_ref_or_exec_answer_changes(tmp_path):
    ws_root = _mini_workspace(tmp_path / "ws")
    store = KeyringSecretStore(index_path=tmp_path / "idx.json")
    store.set_secret("acme", "ro", "ReadOnly123")
    store.set_secret("acme", "rw", "ReadWrite456")

    _write(ws_root, "snippets/common/ios/s.j2", "snmp-server community {{ secret('ro') }} RO\n")
    _write(
        ws_root,
        "plays/push/s.yml",
        "name: s\ntype: push\ncustomer: acme\ntargets:\n  devices: [sw1]\nsteps:\n  - snippet: s\n",
    )
    ws = load_workspace(ws_root, render=False)
    h1 = Renderer(ws, secrets=store).render(ws.plays[Path("plays/push/s.yml")], device="sw1")

    _write(ws_root, "snippets/common/ios/s.j2", "snmp-server community {{ secret('rw') }} RO\n")
    ws2 = load_workspace(ws_root, render=False)
    h2 = Renderer(ws2, secrets=store).render(ws2.plays[Path("plays/push/s.yml")], device="sw1")

    assert h1.masked_text() == h2.masked_text()
    assert h1.render_hash() != h2.render_hash()


def test_literal_secret_colon_in_banner_does_not_false_positive(tmp_path):
    ws_root = _mini_workspace(tmp_path / "ws")
    _write(ws_root, "snippets/common/ios/banner.j2", "banner motd # SECRET: NOC ONLY #\n")
    _write(
        ws_root,
        "plays/push/banner.yml",
        "name: banner\ntype: push\ncustomer: acme\n"
        "targets:\n  devices: [sw1]\nsteps:\n  - snippet: banner\n",
    )
    ws = load_workspace(ws_root, render=False)
    rendered = Renderer(ws).render(ws.plays[Path("plays/push/banner.yml")], device="sw1")
    assert "banner motd # SECRET: NOC ONLY #" in rendered.masked_lines()


def test_ios_ntp_type7_and_pem_blocks_are_redacted():
    redactor = Redactor()
    ntp = redactor.text("ntp authentication-key 1 md5 7 0822455D0A16\n")
    assert "0822455D0A16" not in ntp
    pem = redactor.text(
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEF\n-----END PRIVATE KEY-----\n"
    )
    assert "MIIEvQIBADANBgkqhkiG9w0BAQEF" not in pem


def test_showfilter_crlf_anchors_and_redos_guard():
    out = apply_filter(
        "interface Gi0/1\r\ninterface Gi0/10\r\n",
        ShowCommand("show run", "include", r"^interface Gi0/1$"),
    )
    assert out == "interface Gi0/1\n"
    with pytest.raises(FilterError):
        compile_pattern(".*.*.*.*Z")


def test_policy_preserves_spaces_in_pipe_pattern():
    policy = McpPolicy(show_allowlist={PlatformFamily.IOS: ["show running-config"]})
    normalized = check_show_command(
        policy, PlatformFamily.IOS, "show running-config | include ip  address"
    )
    assert normalized == "show running-config | include ip  address"


def test_approved_job_stale_heartbeat_not_interrupted_or_stolen(tmp_path):
    now = [datetime(2026, 6, 1, 12, 0, tzinfo=UTC)]
    history = History(tmp_path / "history.db", clock=lambda: now[0])
    try:
        job_id = history.create_job(
            actor=Actor.MCP,
            play_path="plays/push/x.yml",
            play_hash="abc",
            customer="acme",
            mode=str(RunMode.APPLY),
            status=JobStatus.AWAITING_APPROVAL,
        )
        history.add_devices(job_id, ["sw1"])
        history.heartbeat(job_id)  # check-phase heartbeat at t0
        now[0] += timedelta(minutes=10)
        history.approve(job_id, approved_by="tech")
        history.set_job_status(job_id, JobStatus.RUNNING, started_at=now[0], heartbeat_at=now[0])
        assert history.acquire_lease("acme", "sw1", job_id) is True
        assert history.mark_interrupted(stale_after=60.0) == []
        assert history.acquire_lease("acme", "sw1", "other-job", stale_after=60.0) is False
    finally:
        history.close()


def test_atomic_deny_and_cancel_cannot_override_approved_job(tmp_path):
    history = History(tmp_path / "history.db")
    try:
        job_id = history.create_job(
            actor=Actor.MCP,
            play_path="plays/push/x.yml",
            play_hash="abc",
            customer="acme",
            mode=str(RunMode.APPLY),
            status=JobStatus.AWAITING_APPROVAL,
        )
        history.approve(job_id, approved_by="tech")
        assert history.cancel_pending_job(job_id) is False
        with pytest.raises(Exception, match="not awaiting_approval"):
            history.deny(job_id, denied_by="tech")
        assert history.get_job(job_id).status == JobStatus.APPROVED
    finally:
        history.close()


def test_update_site_preserves_direct_jump_host_and_rejects_global_customer(tmp_path):
    ws_root = _mini_workspace(tmp_path / "ws")
    editor = InventoryEditor(ws_root)
    with pytest.raises(InventoryEditError, match="reserved"):
        editor.create_customer("global", name="Global", credential="acme-admin")

    site_file = ws_root / "inventory/customers/acme/sites/hq.yml"
    site_file.write_text("jump_host: null\n", encoding="utf-8")
    editor.update_site("acme", "hq", vars_text="vlan: 10\n")
    text = site_file.read_text()
    assert "jump_host: none" in text
    assert "vlan: 10" in text

    editor.update_site("acme", "hq", jump_host=DIRECT)
    assert "jump_host: none" in site_file.read_text()


def test_resolver_handles_int_dict_keys():
    res = resolve(
        [
            Layer(Level.GLOBAL, {"vlans": {10: {"name": "mgmt"}}}, Path("global.yml")),
            Layer(Level.SITE, {"vlans": {10: {"name": "branch"}}}, Path("hq.yml")),
        ]
    )
    assert res.source_of("vlans", "10", "name").file == Path("hq.yml")
    assert all(all(isinstance(part, str) for part in path) for path in res.provenance)


def test_plan_restore_drops_ios_version_and_handles_banner_prompt_timeout():
    cfg = (
        "version 17.9\nhostname sw1\nbanner prompt-timeout 60\n"
        "interface Gi0/1\n description ok\nend\n"
    )
    plan = plan_restore(cfg, Platform.IOS_XE)
    flat = [line for chunk in plan.chunks for line in chunk.lines]
    assert "version 17.9" not in flat
    assert "banner prompt-timeout 60" in flat
    assert "interface Gi0/1" in flat
    assert all(not chunk.block for chunk in plan.chunks)


def test_ssh_launch_blocks_option_injection_and_newlines():
    with pytest.raises(ssh_launch.SshLaunchError):
        ssh_launch.ssh_target("192.0.2.1", "-Fconfig")
    with pytest.raises(ssh_launch.SshLaunchError):
        ssh_launch.ssh_target("192.0.2.1", "admin\n")
    with pytest.raises(ssh_launch.SshLaunchError):
        ssh_launch.build_command("192.0.2.1", True, "admin", openssh=Path("ssh.exe"))


def test_errordetect_supports_inline_flags_in_benign_patterns():
    pat = errordetect.error_pattern(PlatformFamily.IOS, benign=[r"(?i)% harmless warning"])
    assert (
        errordetect.find_error(
            "% HARMLESS WARNING\n", PlatformFamily.IOS, [r"(?i)% harmless warning"]
        )
        is None
    )
    assert "% Real error" in (
        errordetect.find_error("% Real error\n", PlatformFamily.IOS, [r"(?i)% harmless warning"])
        or ""
    )
    assert pat


def test_netmiko_session_refreshes_base_prompt_after_send_config():
    class FakeConn:
        base_prompt = "Switch"
        refreshed = False

        def send_config_set(self, commands, **kwargs):
            return "Switch(config)#hostname core-sw1\ncore-sw1(config)#end\ncore-sw1#"

        def set_base_prompt(self):
            self.refreshed = True
            self.base_prompt = "core-sw1"

    conn = FakeConn()
    session = NetmikoSession(conn, PlatformFamily.IOS, command_timeout=30)
    res = session.send_config(["hostname core-sw1"])
    assert res.ok and conn.refreshed and conn.base_prompt == "core-sw1"


def test_reveal_rejects_negative_indices_and_bad_login_field(tmp_path):
    store = KeyringSecretStore(index_path=tmp_path / "idx.json")
    store.set_login("acme-admin", LoginCredential("netops", "Secret123"))
    with pytest.raises(Exception, match="unsupported login field"):
        reveal.preview_value(store, "login:acme-admin/username", {})

    bdir = tmp_path / "backups" / "acme" / "sw1"
    bdir.mkdir(parents=True)
    bf = bdir / "20260101T000000Z_job.cfg"
    bf.write_text("enable secret SuperSecret\n", encoding="utf-8")
    with pytest.raises(Exception, match="invalid backup reveal reference"):
        reveal.backup_value(bf, tmp_path / "backups", "enable secret <redacted>", "0:-1")


def test_vault_unlock_handles_damaged_scrypt_params(tmp_path):
    vp = tmp_path / "vault.json"
    vp.write_text('{"version":1,"kdf":"scrypt","n":3,"r":8,"p":1,"salt":"AAAA","check":"tv1:AA"}')
    with pytest.raises(VaultError, match="damaged"):
        Vault(vp).unlock("password123")


def test_secret_store_all_secret_values_fails_closed_on_wrong_cipher(tmp_path):
    store = KeyringSecretStore(index_path=tmp_path / "idx.json", cipher=Cipher(b"a" * 32))
    store.set_secret("acme", "snmp", "MySecret99")
    store.cipher = Cipher(b"b" * 32)
    with pytest.raises(VaultError):
        store.all_secret_values()
