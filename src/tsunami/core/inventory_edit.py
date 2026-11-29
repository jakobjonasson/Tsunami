"""Edit inventory files from the GUI: customers, sites, devices and custom hardware models.

Each change loads the file for round-trip editing (comments and layout are kept),
applies the change, validates the result with the models the loader uses, and writes it
atomically. Rules that span files (a device's site exists, its type is known, device
names are unique) are checked before anything is written. Deleting a customer, or a
site's file, sends it to the Windows Recycle Bin so it can be restored.

See design.md, Inventory and variables; GUI: Inventory.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from tsunami.core.catalog import (
    CUSTOM_MODELS,
    CatalogEntry,
    CustomModel,
    builtin_catalog,
    load_catalog,
    model_error,
    parse_custom_models,
)
from tsunami.core.issues import TsunamiError
from tsunami.core.models.common import require_slug
from tsunami.core.models.inventory import (
    DEFAULT_CANARY_PRIORITY,
    DEVICE_TYPES,
    CustomerFile,
    Device,
    DevicesFile,
    JumpSetting,
    VarsFile,
)
from tsunami.core.yamlio import (
    RoundTripDoc,
    YamlLoadError,
    dump_roundtrip,
    load_roundtrip,
    load_yaml_text,
)

CUSTOMERS = Path("inventory", "customers")
ROLES = Path("inventory", "roles")
DEVICE_KEYS = (
    "name",
    "host",
    "port",
    "site",
    "role",
    "platform",
    "model",
    "credential",
    "jump_host",
    "canary_priority",
    "vars",
)
# Written for "connect directly" in a site or device (a jump host setting of None means
# inherit: the key is removed). Reads back as an explicit null.
DIRECT = "none"
KEEP: Any = object()  # update_site: leave the site's jump host as it is
CUSTOMER_KEYS = (
    "name",
    "credential",
    "jump_host",
    "lab",
    "vars",
    "role_vars",
    "site_credentials",
    "push_logins",
)
OPTIONAL_DEVICE_KEYS = frozenset(
    {"port", "model", "credential", "jump_host", "canary_priority", "vars"}
)
MODEL_KEYS = (
    "id",
    "label",
    "platform",
    "model_pattern",
    "examples",
    "console_baud",
    "lifecycle",
    "eos_year",
)
# Defaults left out of devices.yml, as in hand-written files.
IMPLICIT_DEFAULTS = {"port": 22, "canary_priority": DEFAULT_CANARY_PRIORITY}


class InventoryEditError(TsunamiError):
    """An inventory change was refused. Nothing was written."""


def send_to_recycle_bin(path: Path) -> None:
    """Move a file or folder to the Recycle Bin, so the deletion can be undone."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint16),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    fo_delete, allow_undo, no_confirm, silent, no_error_ui = 3, 0x40, 0x10, 0x4, 0x400
    op = SHFILEOPSTRUCTW(
        None,
        fo_delete,
        str(Path(path).resolve()) + "\0",  # the list is double-NUL terminated
        None,
        allow_undo | no_confirm | silent | no_error_ui,
        False,
        None,
        None,
    )
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code != 0 or op.fAnyOperationsAborted:
        raise InventoryEditError(f"could not move {Path(path).name} to the Recycle Bin ({code})")


class InventoryEditor:
    def __init__(self, root: Path, *, recycle: Callable[[Path], None] = send_to_recycle_bin):
        self.root = Path(root)
        self.recycle = recycle

    # -- customers --------------------------------------------------------------------

    def create_customer(self, slug: str, *, name: str, credential: str, lab: bool = False):
        if slug == "global":
            raise InventoryEditError("customer 'global' is reserved for plays across customers")
        folder = self._customer_dir(slug, must_exist=False)
        if folder.exists():
            raise InventoryEditError(f"customer {slug!r} already exists")
        data = CommentedMap(name=name, credential=credential, lab=lab)
        self._validate(CustomerFile, data, "customer.yml")
        (folder / "sites").mkdir(parents=True)
        dump_roundtrip(_new_doc(folder / "customer.yml", data))

    def update_customer(self, slug: str, **fields: Any) -> None:
        """Set customer.yml fields; a None value removes an optional one (jump_host)."""
        unknown = set(fields) - {"name", "credential", "lab", "jump_host", "push_logins"}
        if unknown:
            raise InventoryEditError(f"cannot edit customer field(s): {', '.join(sorted(unknown))}")
        doc = self._customer_doc(slug)
        for key, value in fields.items():
            _set_key(doc.data, key, _plain(value), CUSTOMER_KEYS)
        self._validate(CustomerFile, doc.data, "customer.yml")
        dump_roundtrip(doc)

    def set_login_customers(self, login: str, allow: Mapping[str, bool]) -> list[str]:
        """Add login to (True) or remove it from (False) each named customer's push_logins.
        Customers not named are left alone. Every file is checked before any is written.
        Returns the customers whose file changed, sorted."""
        login = _slug(login, "login")
        changed: list[RoundTripDoc] = []
        names: list[str] = []
        for slug, wanted in sorted(allow.items()):
            doc = self._customer_doc(slug)
            current = doc.data.get("push_logins")
            logins = [str(n) for n in current] if isinstance(current, list) else []
            if (login in logins) == wanted:
                continue
            logins = sorted({*logins, login}) if wanted else [n for n in logins if n != login]
            _set_key(doc.data, "push_logins", logins or None, CUSTOMER_KEYS)
            self._validate(CustomerFile, doc.data, f"{slug}/customer.yml")
            changed.append(doc)
            names.append(slug)
        for doc in changed:
            dump_roundtrip(doc)
        return names

    def delete_customer(self, slug: str) -> None:
        self.recycle(self._customer_dir(slug))

    # -- sites --------------------------------------------------------------------------

    def create_site(
        self,
        customer: str,
        site: str,
        *,
        credential: str | None = None,
        vars_text: str = "",
        jump_host: Any = None,
    ) -> None:
        path = self._site_path(customer, site, must_exist=False)
        if path.exists():
            raise InventoryEditError(f"site {site!r} already exists for {customer!r}")
        text = self._checked_vars_text(vars_text, path)
        if jump_host not in (None, KEEP):
            self._validate(JumpSetting, {"jump_host": _plain(jump_host)}, path.name)
        if credential:
            self._set_site_credential(customer, site, credential)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        if jump_host not in (None, KEEP):
            self._set_site_jump(path, jump_host)

    def update_site(
        self,
        customer: str,
        site: str,
        *,
        new_name: str | None = None,
        credential: str | None = None,
        vars_text: str | None = None,
        set_credential: bool = False,
        jump_host: Any = KEEP,
    ) -> None:
        """Rename a site, set or clear its default login (set_credential), or replace its
        variables (vars_text, YAML). Renaming moves every device at the site with it.

        jump_host: a dict (host, port, credential) to set it, DIRECT to connect directly,
        None to inherit the customer's, KEEP (the default) to leave it. Replacing the
        variables keeps the jump host unless the new text has its own."""
        path = self._site_path(customer, site)
        target: Path | None = None
        if new_name and new_name != site:
            target = self._site_path(customer, new_name, must_exist=False)
            if target.exists():
                raise InventoryEditError(f"site {new_name!r} already exists for {customer!r}")
        if vars_text is not None:
            old_data = _load(path, CommentedMap).data
            has_old_jump = "jump_host" in old_data
            old_jump = old_data.get("jump_host")
            text = self._checked_vars_text(vars_text, path)
            path.write_text(text, encoding="utf-8", newline="\n")
            if jump_host is KEEP and has_old_jump:
                if "jump_host" not in (load_yaml_text(text, path).data or {}):
                    jump_host = DIRECT if old_jump is None else _plain(old_jump)
        if jump_host is not KEEP:
            self._set_site_jump(path, jump_host)
        if set_credential:
            self._set_site_credential(customer, site, credential or None)
        if target is not None and new_name is not None:
            doc = self._customer_doc(customer)
            defaults = doc.data.get("site_credentials")
            if isinstance(defaults, Mapping) and site in defaults:
                defaults[new_name] = defaults.pop(site)
                self._validate(CustomerFile, doc.data, "customer.yml")
            devices = self._devices_doc(customer)
            for item in devices.data:
                if item.get("site") == site:
                    item["site"] = new_name
            path.rename(target)
            dump_roundtrip(doc)
            if devices.data:
                dump_roundtrip(devices)

    def delete_site(self, customer: str, site: str, *, delete_devices: bool = False) -> None:
        path = self._site_path(customer, site)
        devices = self._devices_doc(customer)
        at_site = [item for item in devices.data if item.get("site") == site]
        if at_site and not delete_devices:
            names = ", ".join(str(item.get("name")) for item in at_site)
            raise InventoryEditError(f"site {site!r} still has devices: {names}")
        self.recycle(path)
        if at_site:
            devices.data[:] = [item for item in devices.data if item.get("site") != site]
            dump_roundtrip(devices)
        self._set_site_credential(customer, site, None)

    # -- roles --------------------------------------------------------------------------

    def create_role(self, role: str, *, vars_text: str = "") -> None:
        """Add inventory/roles/<role>.yml. Built-in device types cannot be redefined."""
        if role in DEVICE_TYPES:
            raise InventoryEditError(f"role {role!r} is a built-in device type")
        path = self.root / ROLES / f"{_slug(role, 'role')}.yml"
        if path.exists():
            raise InventoryEditError(f"role {role!r} already exists")
        text = self._checked_vars_text(vars_text, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    # -- custom hardware models (inventory/models.yml) --------------------------------------

    def read_models(self) -> list[dict[str, Any]]:
        """The custom models as written in models.yml, as plain dicts."""
        path = self.root / CUSTOM_MODELS
        if not path.is_file():
            return []
        return [_to_plain(item) for item in _load(path, CommentedSeq).data]

    def add_model(self, fields: Mapping[str, Any]) -> CatalogEntry:
        """Add a custom model. Its id must be new, and never a built-in one."""
        model = self._checked_model(fields)
        doc = self._models_doc()
        if any(isinstance(i, Mapping) and i.get("id") == model.id for i in doc.data):
            raise InventoryEditError(f"model {model.id!r} already exists")
        if model.id in builtin_catalog().ids():
            raise InventoryEditError(f"model {model.id!r} is a built-in model")
        doc.data.append(_model_item(model))
        self._write_models(doc)
        return model.entry()

    def update_model(self, model_id: str, fields: Mapping[str, Any]) -> CatalogEntry:
        """Replace a custom model's fields (not its id). A new platform must still fit every
        device that names the model."""
        doc = self._models_doc()
        index = _model_index(doc.data, model_id)
        model = self._checked_model({**fields, "id": model_id})
        clash = [
            f"{c}/{d}"
            for c, d, platform in self.model_users(model_id)
            if platform != str(model.platform)
        ]
        if clash:
            raise InventoryEditError(
                f"{', '.join(clash)} use model {model_id!r} on another platform; change "
                "those devices first"
            )
        doc.data[index] = _model_item(model)
        self._write_models(doc)
        return model.entry()

    def delete_model(self, model_id: str) -> None:
        """Remove a custom model that no device names."""
        doc = self._models_doc()
        index = _model_index(doc.data, model_id)
        users = [f"{c}/{d}" for c, d, _ in self.model_users(model_id)]
        if users:
            raise InventoryEditError(
                f"model {model_id!r} is used by {', '.join(users[:5])}"
                + (f" and {len(users) - 5} more" if len(users) > 5 else "")
                + "; clear it on those devices first"
            )
        del doc.data[index]
        self._write_models(doc)

    def model_users(self, model_id: str) -> list[tuple[str, str, str]]:
        """(customer, device, platform) of every device whose model is model_id."""
        found = []
        for path in sorted((self.root / CUSTOMERS).glob("*/devices.yml")):
            try:
                items = _load(path, CommentedSeq).data
            except InventoryEditError:
                continue  # the loader reports a broken file
            for item in items:
                if isinstance(item, Mapping) and item.get("model") == model_id:
                    found.append(
                        (path.parent.name, str(item.get("name")), str(item.get("platform")))
                    )
        return found

    def _checked_model(self, fields: Mapping[str, Any]) -> CustomModel:
        unknown = set(fields) - set(MODEL_KEYS)
        if unknown:
            raise InventoryEditError(f"unknown model field(s): {', '.join(sorted(unknown))}")
        plain = {k: v for k, v in _to_plain(dict(fields)).items() if v not in (None, "", [])}
        try:
            return CustomModel.model_validate(plain)
        except ValidationError as exc:
            raise InventoryEditError(f"model: {model_error(exc)}") from None

    def _models_doc(self) -> RoundTripDoc:
        path = self.root / CUSTOM_MODELS
        if not path.is_file():
            return _new_doc(path, _block_seq())
        doc = _load(path, CommentedSeq)
        if not doc.data:
            doc.data = _block_seq()
        return doc

    def _write_models(self, doc: RoundTripDoc) -> None:
        found = parse_custom_models(_to_plain(doc.data))
        if found.problems:
            problem = found.problems[0]
            where = "" if problem.index is None else f"entry {problem.index + 1}: "
            raise InventoryEditError(f"models.yml {where}{problem.message}")
        doc.path.parent.mkdir(parents=True, exist_ok=True)
        dump_roundtrip(doc)

    # -- devices ------------------------------------------------------------------------

    def add_device(self, customer: str, fields: Mapping[str, Any]) -> None:
        devices = self._devices_doc(customer)
        item = CommentedMap()
        for key in DEVICE_KEYS:
            value = fields.get(key)
            if value is not None and IMPLICIT_DEFAULTS.get(key) != value:
                item[key] = _plain(value)
        devices.data.append(item)
        self._check_devices(customer, devices.data)
        dump_roundtrip(devices)

    def add_devices(
        self,
        customer: str,
        batch: Sequence[Mapping[str, Any]],
        *,
        create_sites: Sequence[str] = (),
    ) -> None:
        """Add many devices, and the sites they need, with one validation and one write.

        All or nothing: if the result is invalid nothing is added and the sites created
        for this call are removed again. Calling add_device per row would revalidate the
        whole file each time.
        """
        if not batch:
            return
        devices = self._devices_doc(customer)
        for fields in batch:
            item = CommentedMap()
            for key in DEVICE_KEYS:
                value = fields.get(key)
                if value is not None and IMPLICIT_DEFAULTS.get(key) != value:
                    item[key] = _plain(value)
            devices.data.append(item)
        created: list[Path] = []
        try:
            for site in create_sites:
                path = self._site_path(customer, site, must_exist=False)
                if path.exists():
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}\n", encoding="utf-8", newline="\n")
                created.append(path)
            self._check_devices(customer, devices.data)
            dump_roundtrip(devices)
        except BaseException:
            for path in created:
                path.unlink(missing_ok=True)
            raise

    def update_device(self, customer: str, name: str, fields: Mapping[str, Any]) -> None:
        """Set device fields; a None value removes an optional one (model, credential...)."""
        unknown = set(fields) - set(DEVICE_KEYS)
        if unknown:
            raise InventoryEditError(f"unknown device field(s): {', '.join(sorted(unknown))}")
        devices = self._devices_doc(customer)
        _set_device_fields(self._find_device(devices.data, name), fields)
        self._check_devices(customer, devices.data)
        dump_roundtrip(devices)

    def delete_device(self, customer: str, name: str) -> None:
        devices = self._devices_doc(customer)
        devices.data.remove(self._find_device(devices.data, name))
        dump_roundtrip(devices)

    def read_devices(self, customer: str) -> dict[str, dict[str, Any]]:
        """The devices as written in devices.yml, by name, as plain dicts."""
        return {
            str(item["name"]): _to_plain(item)
            for item in self._devices_doc(customer).data
            if isinstance(item, Mapping) and "name" in item
        }

    def apply_device_changes(
        self,
        customer: str,
        updates: Mapping[str, Mapping[str, Any]],
        removals: Sequence[str] = (),
    ) -> None:
        """Edit and remove several devices with one validation and one write.

        All or nothing: every change is checked against the whole result before the file
        is written, so a proposal either lands entirely or not at all.
        """
        unknown = {k for fields in updates.values() for k in fields} - set(DEVICE_KEYS)
        if unknown:
            raise InventoryEditError(f"unknown device field(s): {', '.join(sorted(unknown))}")
        devices = self._devices_doc(customer)
        # Find every device before changing any: a rename must not be found again under
        # its new name by a later change (a renamed to b while b is renamed to c).
        edited = [(self._find_device(devices.data, n), f) for n, f in updates.items()]
        removed = [self._find_device(devices.data, name) for name in removals]
        for item, fields in edited:
            _set_device_fields(item, fields)
        if removed:
            removed_ids = {id(item) for item in removed}
            devices.data[:] = [item for item in devices.data if id(item) not in removed_ids]
        self._check_devices(customer, devices.data)
        dump_roundtrip(devices)

    # -- helpers ------------------------------------------------------------------------

    def _customer_dir(self, slug: str, *, must_exist: bool = True) -> Path:
        folder = self.root / CUSTOMERS / _slug(slug, "customer")
        if must_exist and not (folder / "customer.yml").is_file():
            raise InventoryEditError(f"unknown customer {slug!r}")
        return folder

    def _site_path(self, customer: str, site: str, *, must_exist: bool = True) -> Path:
        path = self._customer_dir(customer) / "sites" / f"{_slug(site, 'site')}.yml"
        if must_exist and not path.is_file():
            raise InventoryEditError(f"unknown site {site!r} for {customer!r}")
        return path

    def _customer_doc(self, slug: str) -> RoundTripDoc:
        return _load(self._customer_dir(slug) / "customer.yml", CommentedMap)

    def _devices_doc(self, customer: str) -> RoundTripDoc:
        path = self._customer_dir(customer) / "devices.yml"
        if not path.is_file():
            return _new_doc(path, _block_seq())
        doc = _load(path, CommentedSeq)
        if not doc.data:  # "[]" loads as a flow list; new items read better in block style
            doc.data = _block_seq()
        return doc

    def _set_site_credential(self, customer: str, site: str, credential: str | None) -> None:
        doc = self._customer_doc(customer)
        defaults = doc.data.get("site_credentials")
        if credential is None:
            if isinstance(defaults, Mapping) and site in defaults:
                del defaults[site]
                if not defaults:
                    del doc.data["site_credentials"]
                dump_roundtrip(doc)
            return
        if not isinstance(defaults, Mapping):
            defaults = CommentedMap()
            _set_key(doc.data, "site_credentials", defaults, CUSTOMER_KEYS)
        defaults[site] = credential
        self._validate(CustomerFile, doc.data, "customer.yml")
        dump_roundtrip(doc)

    def _set_site_jump(self, path: Path, value: Any) -> None:
        doc = _load(path, CommentedMap)
        if value is not None:
            self._validate(JumpSetting, {"jump_host": _plain(value)}, path.name)
        if not doc.data and value is not None:
            doc.data.fa.set_block_style()  # "{}" loads as a flow mapping
        _set_key(doc.data, "jump_host", _plain(value), ("jump_host",))
        if not doc.data:
            path.write_text("{}\n", encoding="utf-8", newline="\n")
        else:
            dump_roundtrip(doc)

    def _checked_vars_text(self, text: str, path: Path) -> str:
        text = text if text.strip() else "{}\n"
        try:
            data = load_yaml_text(text, path).data
        except YamlLoadError as exc:
            raise InventoryEditError(str(exc)) from None
        data = {} if data is None else data
        if isinstance(data, dict) and "jump_host" in data:
            self._validate(JumpSetting, {"jump_host": data["jump_host"]}, path.name)
        self._validate(VarsFile, data, path.name)
        return text if text.endswith("\n") else text + "\n"

    def _check_devices(self, customer: str, items: list) -> None:
        self._validate(DevicesFile, items, "devices.yml")
        folder = self._customer_dir(customer)
        catalog = load_catalog(self.root)
        seen: set[str] = set()
        for item in items:
            device = Device.model_validate(_to_plain(item))
            if device.name in seen:
                raise InventoryEditError(f"device name {device.name!r} is already used")
            seen.add(device.name)
            if not (folder / "sites" / f"{device.site}.yml").is_file():
                raise InventoryEditError(f"site {device.site!r} does not exist")
            if (
                device.role not in DEVICE_TYPES
                and not (self.root / ROLES / f"{device.role}.yml").is_file()
            ):
                raise InventoryEditError(f"type {device.role!r} is not a device type or role")
            if device.model is not None:
                if device.model not in catalog.ids():
                    raise InventoryEditError(f"model {device.model!r} is not in the catalog")
                if catalog.get(device.model).platform != device.platform:
                    raise InventoryEditError(
                        f"model {device.model!r} runs {catalog.get(device.model).platform}, "
                        f"not {device.platform}"
                    )

    @staticmethod
    def _find_device(items: list, name: str) -> CommentedMap:
        for item in items:
            if isinstance(item, Mapping) and item.get("name") == name:
                return item
        raise InventoryEditError(f"unknown device {name!r}")

    @staticmethod
    def _validate(model: Any, data: Any, label: str) -> None:
        try:
            model.model_validate(_to_plain(data))
        except ValidationError as exc:
            problems = []
            for err in exc.errors(include_url=False, include_context=False, include_input=False):
                where = ".".join(str(p) for p in err["loc"])
                problems.append(f"{where}: {err['msg'].removeprefix('Value error, ')}")
            raise InventoryEditError(f"{label}: " + "; ".join(problems)) from None


def _slug(value: str, what: str) -> str:
    try:
        return require_slug(value)
    except TsunamiError:
        raise InventoryEditError(
            f"{what} name {value!r} must be lowercase letters, digits and dashes"
        ) from None


def _load(path: Path, kind: type) -> RoundTripDoc:
    try:
        doc = load_roundtrip(path)
    except YamlLoadError as exc:
        raise InventoryEditError(str(exc)) from None
    if doc.data is None:
        doc.data = kind() if kind is CommentedMap else _block_seq()
    if not isinstance(doc.data, kind):
        raise InventoryEditError(f"{path.name} has an unexpected layout; edit it by hand")
    return doc


def _new_doc(path: Path, data: Any) -> RoundTripDoc:
    return RoundTripDoc(
        path=path, data=data, mapping_indent=2, sequence_indent=2, sequence_offset=0
    )


def _block_seq() -> CommentedSeq:
    seq = CommentedSeq()
    seq.fa.set_block_style()
    return seq


def _model_index(items: list, model_id: str) -> int:
    for index, item in enumerate(items):
        if isinstance(item, Mapping) and item.get("id") == model_id:
            return index
    if model_id in builtin_catalog().ids():
        raise InventoryEditError(f"model {model_id!r} is built in and cannot be changed")
    raise InventoryEditError(f"unknown custom model {model_id!r}")


def _model_item(model: CustomModel) -> CommentedMap:
    """A model as written in models.yml: fields in MODEL_KEYS order, defaults left out."""
    data = model.model_dump(mode="json", exclude_defaults=True)
    data.update(id=model.id, label=model.label, platform=str(model.platform))
    item = CommentedMap()
    for key in MODEL_KEYS:
        if key in data:
            value = data[key]
            if key == "examples":
                value = CommentedSeq(value)
                value.fa.set_flow_style()
            item[key] = value
    return item


def _set_device_fields(item: CommentedMap, fields: Mapping[str, Any]) -> None:
    for key, value in fields.items():
        if value is None and key not in OPTIONAL_DEVICE_KEYS:
            raise InventoryEditError(f"device field {key!r} is required")
        if key in IMPLICIT_DEFAULTS and value == IMPLICIT_DEFAULTS[key]:
            value = None  # the default stays implicit, as in hand-written files
        _set_key(item, key, _plain(value), DEVICE_KEYS)


def _set_key(mapping: CommentedMap, key: str, value: Any, order: tuple[str, ...]) -> None:
    """Set or remove (None) key, inserting a new key at its usual place in the file."""
    if value is None:
        mapping.pop(key, None)
        return
    if key in mapping:
        mapping[key] = value
        return
    rank = order.index(key) if key in order else len(order)
    position = len(mapping)
    for index, existing in enumerate(mapping):
        if existing in order and order.index(existing) > rank:
            position = index
            break
    mapping.insert(position, key, value)


def _plain(value: Any) -> Any:
    """GUI values to YAML values: enums to strings; nested dicts become block mappings."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        out = CommentedMap()
        for key, item in value.items():
            out[key] = _plain(item)
        return out
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


def _to_plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _to_plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_to_plain(v) for v in value]
    return value


__all__ = ["InventoryEditError", "InventoryEditor", "send_to_recycle_bin"]
