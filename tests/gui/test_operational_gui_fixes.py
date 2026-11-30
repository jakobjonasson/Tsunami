"""GUI regression tests for v0.7.4 Antigravity registration and operational fixes."""

from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox

from tsunami.core import registration
from tsunami.core.backups import write_backup
from tsunami.core.models.play import PromptType
from tsunami.gui.screens import backups, credentials, run_wizard, settings


class _FakeLock(QObject):
    lock_changed = Signal(bool)

    def __init__(self, unlocked: bool = True) -> None:
        super().__init__()
        self.unlocked = unlocked

    def set_locked(self) -> None:
        self.unlocked = False
        self.lock_changed.emit(False)


def test_settings_register_antigravity_button(main_window, gui_ctx, tmp_path, monkeypatch):
    cfg = tmp_path / ".gemini" / "config" / "mcp_config.json"
    fake_exe = tmp_path / "tsunami-mcp.exe"
    fake_exe.write_bytes(b"")
    monkeypatch.setattr(registration, "antigravity_config_path", lambda env=None: cfg)
    monkeypatch.setattr(settings, "find_mcp_exe", lambda: fake_exe)
    notes: list[tuple[str, str]] = []
    monkeypatch.setattr(main_window, "notify", lambda msg, level="info": notes.append((msg, level)))

    tab = settings.open_settings(gui_ctx, main_window)
    assert isinstance(tab, settings.SettingsTab)
    assert tab.register_antigravity_button.isEnabled()
    tab.register_antigravity_button.click()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["mcpServers"]["tsunami"]["command"] == str(fake_exe.resolve())
    assert notes and notes[-1][1] == "info"


def test_settings_workspace_changed_refreshes_blocked_customers_preserving_dirty(
    main_window, gui_ctx
):
    tab = settings.open_settings(gui_ctx, main_window)
    assert isinstance(tab, settings.SettingsTab)
    assert "acme" in tab.blocked_boxes
    tab.blocked_boxes["acme"].setChecked(True)
    assert tab.is_dirty("policy")

    # Add a second customer on disk and reload the workspace.
    new_cust = gui_ctx.workspace_path / "inventory" / "customers" / "beta"
    (new_cust / "sites").mkdir(parents=True, exist_ok=True)
    (new_cust / "customer.yml").write_text(
        "name: Beta\ncredential: acme-netadmin\n", encoding="utf-8"
    )
    (new_cust / "devices.yml").write_text("[]\n", encoding="utf-8")
    gui_ctx.reload_workspace(block=True)

    assert set(tab.blocked_boxes) >= {"acme", "beta"}
    assert tab.blocked_boxes["acme"].isChecked()
    assert not tab.blocked_boxes["beta"].isChecked()
    assert tab.is_dirty("policy")


def test_settings_close_tab_confirms_unsaved_edits(main_window, gui_ctx, monkeypatch):
    tab = settings.open_settings(gui_ctx, main_window)
    assert isinstance(tab, settings.SettingsTab)
    tab.auto_lock_spin.setValue(tab.auto_lock_spin.value() + 1)
    assert tab.is_dirty()

    # Cancel keeps the tab open.
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Cancel
    )
    main_window.close_tab("settings")
    assert "settings" in main_window._tabs

    # Discard closes the tab.
    monkeypatch.setattr(
        QMessageBox, "question", lambda *_a, **_kw: QMessageBox.StandardButton.Discard
    )
    main_window.close_tab("settings")
    assert "settings" not in main_window._tabs


def test_run_wizard_clears_password_prompt_on_lock(main_window, gui_ctx, monkeypatch):
    notes: list[tuple[str, str]] = []
    monkeypatch.setattr(main_window, "notify", lambda msg, level="info": notes.append((msg, level)))
    play_rel = Path("plays/push/pw-lock-test.yml")
    play_file = gui_ctx.workspace_path / play_rel
    play_file.write_text(
        "name: pw-lock\ntype: push\ncustomer: acme\n"
        "targets:\n  devices: [sa-as01]\n"
        "prompts:\n"
        "  temp_pw:\n    type: password\n    label: Temp password\n"
        "steps:\n  - config:\n      - 'username ops secret {{ temp_pw }}'\n",
        encoding="utf-8",
    )
    gui_ctx.reload_workspace(block=True)
    fake_lock = _FakeLock(unlocked=True)
    gui_ctx.lock = fake_lock

    tab = run_wizard.open_run_wizard(gui_ctx, main_window, play_rel)
    assert isinstance(tab, run_wizard.RunWizard), notes
    pw_field = tab.fields["temp_pw"]
    assert pw_field.prompt.type == PromptType.PASSWORD
    pw_field.editor.setText("SecretTyped-999")
    assert pw_field.raw_value() == "SecretTyped-999"

    fake_lock.set_locked()
    assert pw_field.raw_value() == ""


def test_backups_tab_caches_redactor_and_invalidates(main_window, gui_ctx, monkeypatch):
    write_backup(gui_ctx.paths, "acme", "sa-as01", "hostname sa-as01\n! v1\n", "job11111", keep=5)
    write_backup(gui_ctx.paths, "acme", "sa-as01", "hostname sa-as01\n! v2\n", "job22222", keep=5)

    calls = 0
    real_all = gui_ctx.secrets.all_secret_values

    def counting_all():
        nonlocal calls
        calls += 1
        return real_all()

    monkeypatch.setattr(gui_ctx.secrets, "all_secret_values", counting_all)

    backups.open_backups(gui_ctx, main_window, "acme", "sa-as01")
    tab = main_window._tabs["backups:acme/sa-as01"]
    assert isinstance(tab, backups.BackupsTab)
    tab.table.selectRow(0)
    assert calls == 1
    tab.table.selectRow(1)
    assert calls == 1  # cached across row clicks

    # Credential change invalidates cache.
    credentials._CHANGES.changed.emit()
    assert calls == 2

    # Settings change invalidates cache.
    gui_ctx.settings_changed.emit()
    assert calls == 3
