"""Tenant-local immutable packages; signature creation belongs to the publisher."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import tempfile
from threading import Lock
import time
from uuid import UUID

import tool_envelopes

PACKAGE_LIMIT = 8 * 1024 * 1024
ENVELOPE_LIMIT = 64 * 1024
REVOCATIONS_LIMIT = 1024 * 1024
VERSION_SCAN_LIMIT = 2000  # bounded per-tool scan; names only, no file reads
PLUGIN_CHECK_FILE = ".plugin-check.json"
PLUGIN_CHECK_INTERVAL_S = 300
PLUGIN_CHECK_LIMIT = 1024
VALID_TARGETS = tool_envelopes.VALID_TARGETS
TARGET_FILE = "target.txt"
TARGET_LIMIT = 32
PIN_FILE = "pin.txt"  # legacy single pin; read only, as the Branch pin
PIN_LIMIT = 64  # longest pinnable version; the file holds it plus one newline
REMOVED_FILE = ".removed.json"
REMOVED_REASON_LIMIT = 200  # matches BranchRemoveRequest.reason max_length (code points)
# ASCII JSON escapes one code point to at most 12 bytes, so any accepted reason fits.
REMOVED_LIMIT = 4096
PLUGIN_CHECK_LOCK_FILE = ".plugin-check.lock"
PLUGIN_CHECK_LOCK_ATTEMPTS = 50  # bounded wait for the per-tenant check-in lock
_PLUGIN_CHECK_CACHE_MAX = 10000
_PLUGIN_CHECK_CACHE: OrderedDict[tuple[str, str], datetime] = OrderedDict()
_PLUGIN_CHECK_LOCK = Lock()
_READ_ERRORS = (OSError, ValueError, UnicodeError, RecursionError)


class TenantCatalogError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TenantEntry:
    name: str
    version: str
    package_digest: str
    path: Path


def _safe_path(path: Path) -> None:
    for part in (path, *path.parents):
        if part.is_symlink() or getattr(part, "is_junction", lambda: False)():
            raise TenantCatalogError("unsafe_path")


def _tenant(root: str | Path, tenant_id: str) -> Path:
    # Validate before joining, including before probing any caller-controlled path.
    try:
        valid = isinstance(tenant_id, str) and str(UUID(tenant_id)) == tenant_id
    except ValueError:
        valid = False
    if not valid:
        raise TenantCatalogError("invalid_tenant")
    if not root:
        raise TenantCatalogError("catalog_unavailable")
    path = Path(root).absolute() / tenant_id
    _safe_path(path)
    return path


def _version(root: str | Path, tenant_id: str, name: str, version: str) -> Path:
    if not tool_envelopes.valid_identity(name, version):
        raise TenantCatalogError("invalid_identity")
    path = _tenant(root, tenant_id) / name / version
    _safe_path(path)
    return path


def _validate_target(target: str) -> str:
    if not isinstance(target, str) or target not in VALID_TARGETS:
        raise TenantCatalogError("invalid_target")
    return target


def _tool_dir(root: str | Path, tenant_id: str, name: str) -> Path:
    if not tool_envelopes.valid_identity(name, "0.0.0"):
        raise TenantCatalogError("invalid_identity")
    path = _tenant(root, tenant_id) / name
    _safe_path(path)
    return path


def _entry_target(path: Path) -> str:
    target_path = path / TARGET_FILE
    _safe_path(target_path)
    if not target_path.exists():
        return "branch"
    try:
        target = _read(target_path, TARGET_LIMIT).decode("ascii").strip()
    except _READ_ERRORS as exc:
        raise TenantCatalogError("invalid_target") from exc
    if target not in VALID_TARGETS:
        raise TenantCatalogError("invalid_target")
    return target


def _read(path: Path, limit: int) -> bytes:
    _safe_path(path)
    return tool_envelopes._read(path, limit)


def _json(raw: bytes):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=tool_envelopes._audience_pairs,
                      parse_constant=tool_envelopes._audience_constant)


def _envelope(value: object, tenant_id: str, name: str, version: str) -> bool:
    if isinstance(value, dict) and value.get("schema") == "leaf.tool-envelope.v2":
        if value.get("audience_tenant") != tenant_id:
            return False
        value = dict(value)
        value.pop("audience_tenant")
        value["schema"] = "leaf.tool-envelope.v1"
    return tool_envelopes._envelope(value, name, version)


def _revocations(directory: Path) -> tuple[bytes | None, set[str]]:
    path = directory / "revocations.json"
    _safe_path(path)
    if not path.exists():
        return None, set()
    raw = _read(path, REVOCATIONS_LIMIT)
    value = _json(raw)
    if not tool_envelopes._revocations(value):
        raise TenantCatalogError("invalid_revocations")
    return raw, {entry["package_digest"] for entry in value["entries"]}


def _entry(root: str | Path, tenant_id: str, name: str, version: str,
           revoked: set[str]) -> tuple[dict, bytes, Path] | None:
    try:
        path = _version(root, tenant_id, name, version)
        _entry_target(path)
        raw = _read(path / "envelope.json", ENVELOPE_LIMIT)
        value = _json(raw)
        if not _envelope(value, tenant_id, name, version):
            return None
        digest = value["package"]["package_digest"]
        if digest in revoked or _read(path / "digest.txt", 65).decode("ascii").strip() != digest:
            return None
        package = path / "package.zip"
        zip_digest = _read(path / "package.sha256", 65).decode("ascii").strip()
        if hashlib.sha256(_read(package, PACKAGE_LIMIT)).hexdigest() != zip_digest:
            return None
        return value, raw, package
    except (*_READ_ERRORS, TenantCatalogError):
        return None


def published_digest(root, tenant_id: str, name: str, version: str) -> str | None:
    try:
        path = _version(root, tenant_id, name, version)
        value = _json(_read(path / "envelope.json", ENVELOPE_LIMIT))
        if _envelope(value, tenant_id, name, version):
            return value["package"]["package_digest"]
    except (*_READ_ERRORS, TenantCatalogError, KeyError, TypeError):
        pass
    return None


def is_removed(name_dir: Path) -> bool:
    marker = name_dir / REMOVED_FILE
    _safe_path(marker)
    return marker.exists()


def _pin_file(target: str) -> str:
    # One pin per (tool, target): pinning one CAD target never moves another target's pin.
    return f".pin.{_validate_target(target)}"


def _pin_paths(target: str) -> tuple[str, ...]:
    # The legacy single pin file is the Branch pin; the per-target file wins when both exist.
    return (_pin_file(target), PIN_FILE) if target == "branch" else (_pin_file(target),)


def read_pin(root: str | Path, tenant_id: str, name: str, target: str) -> str | None:
    """The version pinned for one target, or None; fails closed to None on any bad file."""
    _validate_target(target)
    try:
        name_dir = _tool_dir(root, tenant_id, name)
        for filename in _pin_paths(target):
            pin_path = name_dir / filename
            _safe_path(pin_path)
            if not pin_path.exists():
                continue
            version = _read(pin_path, PIN_LIMIT + 1).decode("ascii").strip()
            return version if tool_envelopes.valid_identity(name, version) else None
        return None
    except (*_READ_ERRORS, TenantCatalogError):
        return None


def read_pins(root: str | Path, tenant_id: str, name: str) -> dict[str, str | None]:
    return {target: read_pin(root, tenant_id, name, target) for target in sorted(VALID_TARGETS)}


def set_pin(root: str | Path, tenant_id: str, name: str, version: str) -> dict:
    """Pin one version for the version's own target only; other targets' pins are untouched."""
    if len(version) > PIN_LIMIT or not tool_envelopes.valid_identity(name, version):
        raise TenantCatalogError("invalid_identity")
    name_dir = _tool_dir(root, tenant_id, name)
    if is_removed(name_dir):
        raise TenantCatalogError("tool_removed")
    _, revoked = _revocations(_tenant(root, tenant_id))
    entry = _entry(root, tenant_id, name, version, set())
    if entry is None:
        raise TenantCatalogError("version_not_found")
    digest = entry[0]["package"]["package_digest"]
    if digest in revoked:
        raise TenantCatalogError("version_revoked")
    entry_target = _entry_target(_version(root, tenant_id, name, version))
    _atomic_replace(name_dir, _pin_file(entry_target), (version + "\n").encode("ascii"), prefix=".pin-")
    return {"name": name, "version": version, "package_digest": digest,
            "target": entry_target, "pinned": True}


def clear_pin(root: str | Path, tenant_id: str, name: str, target: str | None = None) -> bool:
    """Clear one target's pin, or every target's pin when target is None; idempotent."""
    targets = sorted(VALID_TARGETS) if target is None else (_validate_target(target),)
    name_dir = _tool_dir(root, tenant_id, name)
    filenames = dict.fromkeys(filename for each in targets for filename in _pin_paths(each))
    cleared = False
    for filename in filenames:
        pin_path = name_dir / filename
        _safe_path(pin_path)
        if pin_path.exists():
            pin_path.unlink()
            cleared = True
    if cleared:
        _sync_directory(name_dir)
    return cleared


def _valid_utc_stamp(value: object) -> str | None:
    if not isinstance(value, str) or re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value) is None:
        return None
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return value


def removal_marker(at_utc: datetime | str, reason: str | None = None) -> tuple[str, bytes]:
    """Serialize a removal marker; pure, so callers validate before any irreversible step."""
    stamp = (at_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
             if isinstance(at_utc, datetime) else at_utc)
    if _valid_utc_stamp(stamp) is None:
        raise TenantCatalogError("invalid_timestamp")
    payload = {"removed_at": stamp}
    if reason is not None:
        if not isinstance(reason, str) or len(reason) > REMOVED_REASON_LIMIT:
            raise TenantCatalogError("invalid_reason")
        if reason:
            payload["reason"] = reason
    data = json.dumps(payload).encode("ascii")
    if len(data) > REMOVED_LIMIT:
        raise TenantCatalogError("size_limit")
    return stamp, data


def _removed_at(name_dir: Path) -> str | None:
    try:
        value = _json(_read(name_dir / REMOVED_FILE, REMOVED_LIMIT))
        return _valid_utc_stamp(value.get("removed_at")) if isinstance(value, dict) else None
    except (*_READ_ERRORS, TenantCatalogError):
        return None


def mark_removed(root: str | Path, tenant_id: str, name: str, at_utc: datetime | str,
                 *, reason: str | None = None) -> dict:
    """Hide the tool first, then clear every target's pin; a repeat call keeps the first marker."""
    stamp, data = removal_marker(at_utc, reason)
    name_dir = _tool_dir(root, tenant_id, name)
    if not name_dir.is_dir():
        raise TenantCatalogError("tool_not_found")
    existing = _removed_at(name_dir) if is_removed(name_dir) else None
    if existing is None:
        _atomic_replace(name_dir, REMOVED_FILE, data, prefix=".removed-")
    else:
        stamp = existing
    clear_pin(root, tenant_id, name)
    return {"name": name, "removed": True, "removed_at": stamp}


def clear_removed(root: str | Path, tenant_id: str, name: str) -> bool:
    name_dir = _tool_dir(root, tenant_id, name)
    marker = name_dir / REMOVED_FILE
    _safe_path(marker)
    if marker.exists():
        # A removal that stopped before clearing pins must not resurrect them on restore.
        clear_pin(root, tenant_id, name)
        marker.unlink()
        _sync_directory(name_dir)
        return True
    return False


def list_versions(root: str | Path, tenant_id: str, *, include_revoked: bool = False,
                  target: str | None = None, name: str | None = None) -> list[dict]:
    if target is not None:
        _validate_target(target)
    if name is not None and not tool_envelopes.valid_identity(name, "0.0.0"):
        raise TenantCatalogError("invalid_identity")
    try:
        directory = _tenant(root, tenant_id)
        _, revoked = _revocations(directory)
        result = []
        names = ([directory / name] if name is not None and (directory / name).is_dir()
                 and not (directory / name).is_symlink() else []) if name is not None else tool_envelopes._directories(directory, 200)
        for name_dir in names:
            if not tool_envelopes.valid_identity(name_dir.name, "0.0.0"):
                continue
            _safe_path(name_dir)
            pins = read_pins(root, tenant_id, name_dir.name)
            removed = is_removed(name_dir)
            for version_dir in tool_envelopes._directories(name_dir, VERSION_SCAN_LIMIT if name is not None else 50):
                entry = _entry(root, tenant_id, name_dir.name, version_dir.name,
                               set() if include_revoked else revoked)
                if entry is not None:
                    value = entry[0]
                    entry_target = _entry_target(version_dir)
                    if target is not None and entry_target != target:
                        continue
                    is_rev = value["package"]["package_digest"] in revoked
                    result.append({"name": name_dir.name, "version": version_dir.name,
                                   "package_digest": value["package"]["package_digest"],
                                   "signed_at": value["signed_at"], "target": entry_target,
                                   "pinned": (version_dir.name == pins.get(entry_target)
                                              and not is_rev and not removed),
                                   "removed": removed})
                    if include_revoked:
                        result[-1]["revoked"] = is_rev
        return sorted(result, key=lambda item: (item["name"], item["version"]))
    except (*_READ_ERRORS, TenantCatalogError):
        return []


def version_count(root, tenant_id, name, limit) -> int:
    if not tool_envelopes.valid_identity(name, "0.0.0"):
        raise TenantCatalogError("invalid_identity")
    path = _tenant(root, tenant_id) / name
    _safe_path(path)
    return sum(1 for _ in tool_envelopes._directories(path, limit))


def _semver(version: str) -> tuple[int, int, int]:
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def list_latest_versions(root: str | Path, tenant_id: str, *, target: str | None = "branch") -> list[dict]:
    """Newest non-revoked, verifiable version per tool and target; bounded scan, fails closed to []."""
    if target is not None:
        _validate_target(target)
    try:
        directory = _tenant(root, tenant_id)
        _, revoked = _revocations(directory)
        result = []
        for name in tool_envelopes._directories(directory, 200):
            if not tool_envelopes.valid_identity(name.name, "0.0.0") or is_removed(name):
                continue
            _safe_path(name)
            versions = [version.name for version in tool_envelopes._directories(name, VERSION_SCAN_LIMIT)
                        if tool_envelopes.valid_identity(name.name, version.name)]
            for selected_target in sorted(VALID_TARGETS) if target is None else (target,):
                pinned = read_pin(root, tenant_id, name.name, selected_target)
                if pinned is not None and pinned in versions:
                    entry = _entry(root, tenant_id, name.name, pinned, revoked)
                    if entry is not None and _entry_target(name / pinned) == selected_target:
                        value = entry[0]
                        result.append({"name": name.name, "version": pinned,
                                       "package_digest": value["package"]["package_digest"],
                                       "signed_at": value["signed_at"], "target": selected_target,
                                       "pinned": True})
                        continue
                for version in sorted(versions, key=_semver, reverse=True):
                    try:
                        entry_target = _entry_target(name / version)
                    except (*_READ_ERRORS, TenantCatalogError):
                        continue
                    if entry_target != selected_target:
                        continue
                    entry = _entry(root, tenant_id, name.name, version, revoked)
                    if entry is not None:
                        value = entry[0]
                        result.append({"name": name.name, "version": version,
                                       "package_digest": value["package"]["package_digest"],
                                       "signed_at": value["signed_at"], "target": entry_target,
                                       "pinned": False})
                        break
        return sorted(result, key=lambda item: (item["name"], item["target"]))
    except (*_READ_ERRORS, TenantCatalogError):
        return []


def list_tool_versions(root: str | Path, tenant_id: str, name: str,
                       *, target: str | None = "branch") -> dict:
    if not tool_envelopes.valid_identity(name, "0.0.0"):
        raise TenantCatalogError("invalid_identity")
    if target is not None:
        _validate_target(target)
    empty = {"name": name, "pinned_version": None, "versions": []}
    try:
        name_dir = _tool_dir(root, tenant_id, name)
        if not name_dir.is_dir() or is_removed(name_dir):
            return empty
        _, revoked = _revocations(_tenant(root, tenant_id))
        items = []
        for version_dir in tool_envelopes._directories(name_dir, VERSION_SCAN_LIMIT):
            entry = _entry(root, tenant_id, name, version_dir.name, revoked)
            if entry is None:
                continue
            entry_target = _entry_target(version_dir)
            if target is not None and entry_target != target:
                continue
            value = entry[0]
            items.append({"name": name, "version": version_dir.name,
                          "package_digest": value["package"]["package_digest"],
                          "signed_at": value["signed_at"], "target": entry_target})
        pins = read_pins(root, tenant_id, name)
        for item in items:
            item["pinned"] = item["version"] == pins.get(item["target"])
        # pinned_version names only the requested target's active pin; across every target it is
        # None (each item carries its own target and pinned flag), so no pin reads as another's.
        active_pin = (next((item["version"] for item in items if item["pinned"]), None)
                      if target is not None else None)
        return {"name": name, "pinned_version": active_pin,
                "versions": sorted(items, key=lambda item: _semver(item["version"]), reverse=True)}
    except (*_READ_ERRORS, TenantCatalogError):
        return empty


def _visible_entry(root: str | Path, tenant_id: str, name: str, version: str):
    try:
        path = _version(root, tenant_id, name, version)
        if is_removed(path.parent):
            return None
        _, revoked = _revocations(_tenant(root, tenant_id))
        return _entry(root, tenant_id, name, version, revoked)
    except (*_READ_ERRORS, TenantCatalogError):
        return None


def envelope_bytes(root: str | Path, tenant_id: str, name: str, version: str) -> bytes | None:
    entry = _visible_entry(root, tenant_id, name, version)
    return entry[1] if entry else None


def package_path(root: str | Path, tenant_id: str, name: str, version: str) -> Path | None:
    entry = _visible_entry(root, tenant_id, name, version)
    return entry[2] if entry else None


def revocations_bytes(root: str | Path, tenant_id: str) -> bytes | None:
    try:
        return _revocations(_tenant(root, tenant_id))[0]
    except (*_READ_ERRORS, TenantCatalogError):
        return None


def _write(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _sync_directory(path: Path) -> None:
    # Windows does not support opening directories through os.open.
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _atomic_replace(parent: Path, filename: str, data: bytes, *, prefix: str) -> None:
    _safe_path(parent)
    temporary = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    try:
        _safe_path(temporary)
        source = temporary / filename
        _write(source, data)
        destination = parent / filename
        _safe_path(destination)
        os.replace(source, destination)
        _sync_directory(parent)
    finally:
        shutil.rmtree(temporary)


def _read_plugin_check(root: str | Path, tenant_id: str) -> tuple[str | None, dict[str, str]]:
    value = _json(_read(_tenant(root, tenant_id) / PLUGIN_CHECK_FILE, PLUGIN_CHECK_LIMIT))
    if not isinstance(value, dict):
        return None, {}
    top = _valid_utc_stamp(value.get("last_plugin_check_at"))
    by_target = value.get("by_target")
    valid = ({key: stamp for key, stamp in by_target.items()
              if key in VALID_TARGETS and _valid_utc_stamp(stamp) is not None}
             if isinstance(by_target, dict) else {})
    return top, valid


def plugin_check_at(root: str | Path, tenant_id: str, *, target: str | None = None) -> str | None:
    if target is not None:
        _validate_target(target)
    try:
        top, by_target = _read_plugin_check(root, tenant_id)
        if target is None:
            return top
        if target in by_target:
            return by_target[target]
        return top if target == "branch" and not by_target else None
    except (*_READ_ERRORS, TenantCatalogError, KeyError, TypeError):
        return None


def _cache_plugin_check(tenant_id: str, target: str, stamp: datetime) -> None:
    with _PLUGIN_CHECK_LOCK:
        key = (tenant_id, target)
        _PLUGIN_CHECK_CACHE[key] = stamp
        _PLUGIN_CHECK_CACHE.move_to_end(key)
        while len(_PLUGIN_CHECK_CACHE) > _PLUGIN_CHECK_CACHE_MAX:
            _PLUGIN_CHECK_CACHE.popitem(last=False)


@contextmanager
def _tenant_check_lock(directory: Path):
    """Exclusive per-tenant lock across threads and processes; bounded wait, released on close."""
    lock_path = directory / PLUGIN_CHECK_LOCK_FILE
    _safe_path(lock_path)
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            def acquire() -> None:
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)

            def release() -> None:
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire() -> None:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release() -> None:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        for attempt in range(PLUGIN_CHECK_LOCK_ATTEMPTS):
            try:
                acquire()
                break
            except OSError:
                if attempt == PLUGIN_CHECK_LOCK_ATTEMPTS - 1:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            release()
    finally:
        os.close(descriptor)


def record_plugin_check(root: str | Path, tenant_id: str, now: datetime,
                        *, target: str = "branch") -> bool:
    """Stamp one target's check-in; the read/merge/write runs under the tenant lock so targets never lose stamps."""
    target = _validate_target(target)
    try:
        with _PLUGIN_CHECK_LOCK:
            cached = _PLUGIN_CHECK_CACHE.get((tenant_id, target))
        if cached is not None and 0 <= (now - cached).total_seconds() < PLUGIN_CHECK_INTERVAL_S:
            return False
        directory = _tenant(root, tenant_id)
        directory.mkdir(parents=True, exist_ok=True)
        _safe_path(directory)
        with _tenant_check_lock(directory):
            try:
                top, by_target = _read_plugin_check(root, tenant_id)
            except (*_READ_ERRORS, TenantCatalogError):
                top, by_target = None, {}
            stored = by_target.get(target)
            if stored is None and target == "branch" and not by_target:
                stored = top
            if stored is not None:
                stamp = datetime.strptime(stored, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                if 0 <= (now - stamp).total_seconds() < PLUGIN_CHECK_INTERVAL_S:
                    _cache_plugin_check(tenant_id, target, stamp)
                    return False
            stamp = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if top is not None and not by_target:
                by_target = {"branch": top}
            by_target[target] = stamp
            latest = max([stamp, *by_target.values()])
            _atomic_replace(directory, PLUGIN_CHECK_FILE,
                            json.dumps({"last_plugin_check_at": latest, "by_target": by_target}).encode("utf-8"),
                            prefix=".plugin-check-")
        _cache_plugin_check(tenant_id, target, now)
        return True
    except (*_READ_ERRORS, TenantCatalogError, KeyError, TypeError):
        return False


def write_version(root: str | Path, tenant_id: str, name: str, version: str,
                  package: bytes, envelope: bytes, package_digest: str,
                  *, target: str = "branch") -> TenantEntry:
    target = _validate_target(target)
    destination = _version(root, tenant_id, name, version)
    if len(package) > PACKAGE_LIMIT or len(envelope) > ENVELOPE_LIMIT:
        raise TenantCatalogError("size_limit")
    if not isinstance(package_digest, str) or re.fullmatch(r"[0-9a-f]{64}", package_digest) is None:
        raise TenantCatalogError("invalid_digest")
    if destination.exists():
        raise TenantCatalogError("version_exists")
    directory = _tenant(root, tenant_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    _safe_path(destination)
    # Serialize publishers of this identity, including an empty existing version.
    lock = directory / f".publish-{name}-{version}.lock"
    _safe_path(lock)
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise TenantCatalogError("version_exists") from exc
    temporary = None
    try:
        os.close(descriptor)
        if destination.exists():
            raise TenantCatalogError("version_exists")
        temporary = Path(tempfile.mkdtemp(prefix=".publish-", dir=directory))
        digest = package_digest
        _write(temporary / "package.zip", package)
        _write(temporary / "envelope.json", envelope)
        _write(temporary / "digest.txt", (digest + "\n").encode("ascii"))
        _write(temporary / "package.sha256", (hashlib.sha256(package).hexdigest() + "\n").encode("ascii"))
        _write(temporary / TARGET_FILE, (target + "\n").encode("ascii"))
        _sync_directory(temporary)
        _safe_path(destination)
        if destination.exists():
            raise TenantCatalogError("version_exists")
        marker = destination.parent / REMOVED_FILE
        _safe_path(marker)
        if marker.exists():
            # Clear pins a stopped removal left behind before anything becomes visible again;
            # a failure here aborts before the version lands, so a retry starts clean.
            clear_pin(root, tenant_id, name)
        temporary.rename(destination)
        if marker.exists():
            marker.unlink()
        _sync_directory(destination.parent)
        _sync_directory(directory)
        return TenantEntry(name, version, digest, destination)
    finally:
        if temporary is not None and temporary.exists():
            shutil.rmtree(temporary)
        lock.unlink()


def write_revocations(root: str | Path, tenant_id: str, data: bytes) -> None:
    directory = _tenant(root, tenant_id)
    if len(data) > REVOCATIONS_LIMIT:
        raise TenantCatalogError("size_limit")
    destination = directory / "revocations.json"
    _safe_path(destination)
    directory.mkdir(parents=True, exist_ok=True)
    _safe_path(directory)
    temporary = Path(tempfile.mkdtemp(prefix=".revocations-", dir=directory))
    try:
        source = temporary / "revocations.json"
        _write(source, data)
        _safe_path(destination)
        os.replace(source, destination)
        _sync_directory(directory)
    finally:
        shutil.rmtree(temporary)
