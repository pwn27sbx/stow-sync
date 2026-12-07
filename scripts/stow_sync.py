#!/usr/bin/env python3
"""Stow Sync backend helper.

Every invocation prints exactly one JSON object to stdout:

    {"ok": true, ...} or {"ok": false, "error": "<short human text>"}

Unit 1 implements the read-only core: config loading, bounded process
execution, git hardening, the porcelain v2 ``-z`` parser, repo state and the
``status`` command. Mutating commands arrive in later units. ``main()`` wraps
everything so a failure never leaks a traceback to the panel.
"""

from __future__ import annotations

import concurrent.futures
import copy
import errno
import fnmatch
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from datetime import datetime, timezone
from typing import Any

try:
    import tomllib
except ImportError:
    tomllib = None

VERSION = "0.4.0"

# Per-stream output cap for a child process; the response as a whole is capped
# at 2 MB by the writer.
MAX_OUTPUT = 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024

# Diff command caps (README section 5): 400 lines or 32 KB, whichever first.
DIFF_MAX_LINES = 400
DIFF_MAX_BYTES = 32 * 1024


class CommandError(Exception):
    """A user-facing command failure; carried to ``ok: false, error``."""


def _shorten(text: str, limit: int = 300) -> str:
    """Collapse whitespace and cap a human-readable error string."""
    collapsed = " ".join(str(text).split())
    return collapsed[:limit]


# --------------------------------------------------------------------------
# Hardened file IO (README 11 hardening audit)
#
# Every on-disk read is capped and bound to the opened inode (O_NOFOLLOW, a
# regular-file check and an owner check via fstat); every write is atomic
# through a directory fd, with an exclusive 0600 temp file, fsync and rename.
# A symlinked *leaf* is refused unless a caller explicitly allows the config
# file to be Stow-managed.
# --------------------------------------------------------------------------

MAX_CONFIG_BYTES = 64 * 1024
MAX_RECIPE_BYTES = 256 * 1024
MAX_STATE_BYTES = 4 * 1024 * 1024
MAX_STDIN_BYTES = 4 * 1024 * 1024


def _read_fd_capped(fd: int, max_bytes: int) -> bytes | None:
    """Read at most ``max_bytes + 1`` from ``fd``.

    Returns ``None`` when the file still has data after the cap, so a file that
    is swapped or grown after the size check is rejected instead of slurped.
    """
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        try:
            chunk = os.read(fd, min(65536, remaining))
        except OSError:
            return None
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    if remaining <= 0:
        return None
    return b"".join(chunks)


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of ``data`` to ``fd`` (POSIX allows short writes)."""
    view = memoryview(data)
    total = 0
    while total < len(view):
        written = os.write(fd, view[total:])
        if written <= 0:
            raise OSError(errno.EIO, "short write: no progress")
        total += written


def _open_owned_regular(path: str, max_bytes: int) -> int | None:
    """Open ``path`` with O_NOFOLLOW and return its fd only when the *opened
    inode* is a regular file owned by the current user and within ``max_bytes``.

    ``None`` on any failure (missing, symlink, wrong type, wrong owner,
    oversized, unreadable), so no path is re-statted after the open.
    """
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        if info.st_uid != os.geteuid():
            raise OSError(errno.EPERM, "not owned by the current user")
        if info.st_size > max_bytes:
            raise OSError(errno.EFBIG, "exceeds the read limit")
        return fd
    except OSError:
        os.close(fd)
        return None


def read_text_bounded(path: str, max_bytes: int, allow_symlink: bool = False) -> str | None:
    """Read a user-owned regular file with a hard size cap, or return ``None``.

    Returns ``None`` only when ``path`` does not exist. A present file that is
    not a user-owned regular file, is oversized or is not valid UTF-8 raises
    :class:`CommandError` so the caller can report it. ``allow_symlink``
    follows exactly one user-owned symlink whose real target stays inside
    ``$HOME`` (the Stow-managed config file); every other symlink leaf is
    refused.
    """
    if not os.path.lexists(path):
        return None
    fd = _open_owned_regular(path, max_bytes)
    if fd is None and allow_symlink:
        try:
            real = os.path.realpath(path)
        except OSError:
            real = ""
        home = os.path.realpath(os.path.expanduser("~"))
        if real and (real == home or real.startswith(home + os.sep)):
            fd = _open_owned_regular(real, max_bytes)
    if fd is None:
        raise CommandError(
            "cannot read " + to_tilde(path) + ": not a user-owned regular file"
        )
    try:
        data = _read_fd_capped(fd, max_bytes)
    finally:
        os.close(fd)
    if data is None:
        raise CommandError(to_tilde(path) + " is larger than the read limit")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise CommandError(to_tilde(path) + " is not valid UTF-8")


# Userinfo inside a scheme:// URL (``user:pass@`` or ``token@``). The
# conventional SSH username ``git@`` is not a credential and is preserved.
_CREDENTIAL_URL = re.compile(
    r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<userinfo>[^@/]+)@(?P<rest>.+)$"
)


def sanitize_url(url: Any) -> str:
    """Strip embedded credentials from a git URL for display (README Unit 4d).

    ``https://user:token@host/x`` and ``https://token@host/x`` become
    ``https://host/x``. A bare ``git@host:path`` (scp form) and
    ``ssh://git@host/x`` keep their conventional SSH username.
    """
    text = "" if url is None else str(url)
    match = _CREDENTIAL_URL.match(text)
    if not match:
        return text
    userinfo = match.group("userinfo")
    if ":" in userinfo or userinfo != "git":
        return match.group("scheme") + match.group("rest")
    return text


_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/@\s]+@")


def scrub_credentials(text: str) -> str:
    """Strip ``user:token@`` userinfo from any URL in a diagnostic string.

    Git and gh echo the remote URL in their error output; a URL that carries
    embedded credentials must never reach the panel, a log or ``push_error``.
    """
    return _URL_USERINFO_RE.sub(r"\1", text or "")


# Defaults from the handoff README section 4. Stored verbatim (with ``~``);
# they are expanded in memory when a config is loaded.
DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "repos": [
        {"path": "~/.dotfiles", "target": "~", "packages": "auto"},
        {"path": "~/wallpapers", "target": "~", "packages": ["walls"]},
    ],
    "watch": [
        "~/.config/systemd/user",
        "~/.local/bin",
        "~/.config/*",
    ],
    "ignore": [
        "~/.config/hypr", "~/.config/omarchy",
        "~/.config/systemd/user/*.wants",
        "~/.config/BraveSoftware", "~/.config/chromium", "~/.config/google-chrome*",
        "~/.config/microsoft-edge*", "~/.config/Code", "~/.config/Electron", "~/.config/dconf",
        "~/.config/pulse", "~/.config/libreoffice",
    ],
    "fetch_minutes": 15,
    "refresh_minutes": 5,
    "notify_after_hours": 0,
}


def default_config_path() -> str:
    """Return ``~/.config/stow-sync/config.json`` honoring ``HOME``."""
    return os.path.expanduser(os.path.join("~", ".config", "stow-sync", "config.json"))


def expand_path(value: str) -> str:
    """Expand a leading ``~`` using the current ``HOME``."""
    return os.path.expanduser(value)


def to_tilde(abs_path: str) -> str:
    """Replace the ``HOME`` prefix with ``~`` for display."""
    home = os.path.expanduser("~")
    if abs_path == home:
        return "~"
    prefix = home + os.sep
    if abs_path.startswith(prefix):
        return "~" + abs_path[len(home):]
    return abs_path


def expand_config_paths(config: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``config`` with ``~`` expanded on every path field."""
    result = copy.deepcopy(config)
    for repo in result.get("repos", []):
        for key in ("path", "target"):
            if isinstance(repo.get(key), str):
                repo[key] = expand_path(repo[key])
    for key in ("watch", "ignore"):
        result[key] = [expand_path(p) if isinstance(p, str) else p for p in result.get(key, [])]
    return result


def current_hostname() -> str:
    """The hostname this machine reports; the key of its ``machines`` section."""
    try:
        return str(socket.gethostname() or "")
    except OSError:
        return ""


# The only keys a ``machines.<host>`` section understands.
MACHINE_KEYS = ("skip_packages", "skip_paths")


def _machine_overrides(config: dict[str, Any], host: str | None = None) -> dict[str, Any]:
    """This machine's validated ``machines.<host>`` section (S3).

    Returns ``{"host", "skip_packages", "skip_paths", "error"}``. A missing
    ``machines`` key, a section for another host, or a missing key is today's
    behaviour: empty lists and no error. Any wrong type is one clear error and
    the whole section is ignored, so a bad shared config never crashes a
    command (C7). ``skip_paths`` come back expanded and normalized.
    """
    resolved = current_hostname() if host is None else str(host)
    result: dict[str, Any] = {"host": resolved, "skip_packages": [], "skip_paths": [], "error": ""}
    machines = config.get("machines") if isinstance(config, dict) else None
    if machines is None:
        return result
    if not isinstance(machines, dict):
        result["error"] = "config: machines must be an object keyed by hostname; ignoring it"
        return result
    section = machines.get(resolved)
    if section is None:
        return result
    if not isinstance(section, dict):
        result["error"] = "config: machines." + resolved + " must be an object; ignoring it"
        return result
    packages = section.get("skip_packages", [])
    if not isinstance(packages, list) or not all(isinstance(name, str) and name for name in packages):
        result["error"] = (
            "config: machines." + resolved + ".skip_packages must be a list of package names; ignoring it"
        )
        return result
    paths = section.get("skip_paths", [])
    if not isinstance(paths, list) or not all(isinstance(path, str) and path for path in paths):
        result["error"] = (
            "config: machines." + resolved + ".skip_paths must be a list of paths; ignoring it"
        )
        return result
    names: list[str] = []
    for name in packages:
        try:
            names.append(validate_package_name(name))
        except CommandError:
            result["error"] = (
                "config: machines." + resolved + ".skip_packages has an invalid package name: " + str(name)
            )
            return result
    result["skip_packages"] = names
    result["skip_paths"] = [os.path.normpath(expand_path(path)) for path in paths]
    return result


def machine_overrides_for(config_path: str | None = None) -> dict[str, Any]:
    """This machine's overrides read from ``config_path`` (or the default).

    A missing config file is not created here: it means today's behaviour, and
    a read-only command must not write one (S3).
    """
    path = expand_path(config_path) if config_path else default_config_path()
    if not os.path.lexists(path):
        return _machine_overrides({})
    return _machine_overrides(load_config(path))


def load_config(config_path: str | None = None) -> dict[str, Any]:
    """Load the user config, creating it with defaults when missing.

    An existing file is never modified; it is returned unchanged on disk.
    The returned config has ``~`` expanded on every path field.
    """
    path = expand_path(config_path) if config_path else default_config_path()
    if os.path.lexists(path):
        # The config may be a Stow-managed symlink into the dotfiles repo, so
        # the leaf symlink is followed once when it stays inside $HOME.
        text = read_text_bounded(path, MAX_CONFIG_BYTES, allow_symlink=True)
        try:
            data = json.loads(text) if text else {}
        except ValueError as exc:
            raise CommandError("config is not valid JSON: " + _shorten(str(exc)))
        if not isinstance(data, dict):
            data = {}
    else:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        data = copy.deepcopy(DEFAULT_CONFIG)
        _write_json_atomic(path, data, 0o644, prefix=".config-", indent=2)
    return expand_config_paths(data)


# --------------------------------------------------------------------------
# State dir and first-run baseline (README section 5.3b items 2-6)
# --------------------------------------------------------------------------

BASELINE_VERSION = 1
BASELINE_FILENAME = "baseline.json"


def resolve_state_dir(explicit: str | None = None) -> str:
    """Resolve the plugin state dir (README section 4 / 5.3b).

    Precedence: an explicit ``--state-dir`` value, then the
    ``STOW_SYNC_STATE_DIR`` environment variable, then
    ``~/.local/state/stow-sync`` (honoring ``HOME``).
    """
    if explicit:
        return expand_path(explicit)
    env_value = os.environ.get("STOW_SYNC_STATE_DIR")
    if env_value:
        return expand_path(env_value)
    return os.path.expanduser(os.path.join("~", ".local", "state", "stow-sync"))


def baseline_path(state_dir: str) -> str:
    """Path of the baseline file inside ``state_dir``."""
    return os.path.join(state_dir, BASELINE_FILENAME)


def _baseline_error(prefix: str, exc: BaseException) -> str:
    detail = str(exc) or exc.__class__.__name__
    return (prefix + ": " + detail)[:200]


def _write_json_atomic(
    path: str,
    data: dict[str, Any],
    mode: int = 0o600,
    prefix: str = ".baseline-",
    fsync: bool = False,
    indent: int | None = None,
) -> None:
    """Write JSON to ``path`` atomically through a directory fd.

    The parent directory is opened once and the exclusive 0600 temp file and
    the final rename are both relative to that descriptor, so a symlink planted
    at ``path`` is replaced rather than followed. With ``fsync=True`` the temp
    file and its directory are flushed before returning, so an append-and-fsync
    manifest survives a crash (README 8a apply).
    """
    directory = os.path.dirname(path) or "."
    name = os.path.basename(path)
    dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    payload = (json.dumps(data, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")
    tmp_name = prefix + str(os.getpid()) + "-" + os.urandom(4).hex() + ".tmp"
    try:
        tmp_fd = os.open(
            tmp_name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=dir_fd,
        )
    except OSError:
        os.close(dir_fd)
        raise
    try:
        _write_all(tmp_fd, payload)
        os.fchmod(tmp_fd, mode)
        if fsync:
            os.fsync(tmp_fd)
    except BaseException:
        os.close(tmp_fd)
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        os.close(dir_fd)
        raise
    os.close(tmp_fd)
    try:
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        if fsync:
            os.fsync(dir_fd)
    except BaseException:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    finally:
        os.close(dir_fd)


def write_baseline(state_dir: str, paths: list[str]) -> str:
    """Write a fresh baseline of ``paths`` and return its ``created`` stamp."""
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data = {
        "version": BASELINE_VERSION,
        "created": created,
        "paths": sorted(str(path) for path in paths),
    }
    os.makedirs(state_dir, 0o700, exist_ok=True)
    _write_json_atomic(baseline_path(state_dir), data, 0o600)
    return created


def load_baseline(
    state_dir: str,
    candidate_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Load the baseline, creating it once with the current candidates.

    Returns ``{"paths": set[str], "created": str | None, "error": str | None}``.
    A missing file is created atomically (dir 0700, file 0600) containing the
    supplied candidate paths. Any read/write failure sets ``error`` and yields
    an empty path set; it never raises (status must stay ``ok: true``).
    """
    result: dict[str, Any] = {"paths": set(), "created": None, "error": None}
    path = baseline_path(state_dir)
    if os.path.lexists(path):
        try:
            text = read_text_bounded(path, MAX_STATE_BYTES)
            data = json.loads(text) if text else {}
            raw_paths = data.get("paths", []) if isinstance(data, dict) else []
            result["paths"] = {str(p) for p in raw_paths if isinstance(p, str)}
            result["created"] = data.get("created") if isinstance(data, dict) else None
        except (CommandError, ValueError, TypeError) as exc:
            result["error"] = _baseline_error("baseline read failed", exc)
            result["paths"] = set()
        return result

    try:
        created = write_baseline(state_dir, list(candidate_paths or []))
    except OSError as exc:
        result["error"] = _baseline_error("baseline write failed", exc)
        return result
    result["paths"] = {str(path) for path in (candidate_paths or [])}
    result["created"] = created
    return result


# --------------------------------------------------------------------------
# Publish stamps (README section 8, Unit 4d): the last successful push time
# per repo, kept in the plugin's own state dir.
# --------------------------------------------------------------------------

PUBLISH_FILENAME = "publish.json"


def publish_path(state_dir: str) -> str:
    """Path of the publish stamp file inside ``state_dir``."""
    return os.path.join(state_dir, PUBLISH_FILENAME)


def load_publish_times(state_dir: str) -> dict[str, str]:
    """Read ``{repo path: iso}`` from ``publish.json``; ``{}`` when unreadable."""
    try:
        text = read_text_bounded(publish_path(state_dir), MAX_STATE_BYTES)
        data = json.loads(text) if text else None
    except (CommandError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(key): str(value)
        for key, value in data.items()
        if isinstance(key, str) and isinstance(value, str)
    }


def record_publish(state_dir: str, repo_path: str, when: str | None = None) -> str:
    """Refresh the last successful publish stamp for ``repo_path`` (0600).

    ``status`` stays read-only; only a successful ``push`` calls this.
    """
    stamp = when or datetime.now().astimezone().isoformat(timespec="seconds")
    times = load_publish_times(state_dir)
    times[os.path.normpath(repo_path)] = stamp
    os.makedirs(state_dir, 0o700, exist_ok=True)
    _write_json_atomic(publish_path(state_dir), times, 0o600)
    return stamp


# --------------------------------------------------------------------------
# Desktop notifications (README section 4 / 8, Unit 5): ``notify_after_hours``
# decides when a repo that has been pending continuously long enough gets one
# ``notify-send`` per calendar day. The decision is pure; the wiring lives in
# ``cmd_status`` only (never ``status --short``).
# --------------------------------------------------------------------------

NOTIFY_VERSION = 1
NOTIFY_FILENAME = "notify.json"


def notify_state_path(state_dir: str) -> str:
    """Path of the notification state file inside ``state_dir``."""
    return os.path.join(state_dir, NOTIFY_FILENAME)


def load_notify_state(state_dir: str) -> dict[str, dict[str, Any]]:
    """Read ``{repo path: {first_pending, last_notified}}``; ``{}`` when unreadable.

    The on-disk shape is ``{"version": 1, "repos": {...}}``; a read failure
    (missing file, bad JSON, wrong shape) yields an empty mapping so a fresh
    decision can simply rebuild it.
    """
    try:
        text = read_text_bounded(notify_state_path(state_dir), MAX_STATE_BYTES)
        data = json.loads(text) if text else None
    except (CommandError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return {}
    clean: dict[str, dict[str, Any]] = {}
    for key, value in repos.items():
        if isinstance(key, str) and isinstance(value, dict):
            clean[key] = value
    return clean


def save_notify_state(state_dir: str, repos_state: dict[str, dict[str, Any]]) -> None:
    """Persist the notification state atomically (dir 0700, file 0600)."""
    os.makedirs(state_dir, 0o700, exist_ok=True)
    _write_json_atomic(
        notify_state_path(state_dir),
        {"version": NOTIFY_VERSION, "repos": repos_state},
        0o600,
        prefix=".notify-",
    )


def repo_pending(repo: dict[str, Any]) -> bool:
    """True when ``repo`` has work: changes, untracked, ahead/behind, bad health."""
    if repo.get("changes") or repo.get("untracked"):
        return True
    if repo.get("ahead", 0) > 0 or repo.get("behind", 0) > 0:
        return True
    for package in repo.get("packages", []) or []:
        if str(package.get("health", "ok")) != "ok":
            return True
    return False


def repo_pending_count(repo: dict[str, Any]) -> int:
    """Number of attention items in ``repo`` (for the notification body)."""
    count = len(repo.get("changes", []) or []) + len(repo.get("untracked", []) or [])
    if repo.get("ahead", 0) > 0:
        count += 1
    if repo.get("behind", 0) > 0:
        count += 1
    for package in repo.get("packages", []) or []:
        if str(package.get("health", "ok")) != "ok":
            count += len(package.get("pending_links", []) or [])
            count += len(package.get("conflicts", []) or [])
            count += len(package.get("dangling", []) or [])
    return count


def _parse_iso(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp; ``None`` for anything malformed."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def notify_decision(
    repos: list[dict[str, Any]],
    prior_state: dict[str, dict[str, Any]],
    now_iso: str,
    after_hours: float,
) -> dict[str, Any]:
    """Decide which repos get a desktop notification now (pure).

    A repo is **pending** when it has changes/untracked files, is ahead/behind,
    or has a package whose ``health != "ok"`` (see :func:`repo_pending`). State
    per repo tracks ``first_pending`` and ``last_notified``; a repo that is no
    longer pending is dropped. ``after_hours <= 0`` disables sending entirely.
    A send is decided when the repo has been pending continuously for at least
    ``after_hours`` and was not already notified on the same calendar day.

    Returns ``{"sends": [<repo path>...], "state": {<repo path>: {...}}}``.
    """
    now = _parse_iso(now_iso) or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.replace(tzinfo=datetime.now().astimezone().tzinfo)
    tries = float(after_hours)
    threshold = tries * 3600
    prior = prior_state if isinstance(prior_state, dict) else {}
    sends: list[str] = []
    state: dict[str, dict[str, Any]] = {}
    for repo in repos:
        path = repo.get("path")
        if not path:
            continue
        if not repo_pending(repo):
            continue
        entry = prior.get(path) if isinstance(prior.get(path), dict) else {}
        first = _parse_iso(entry.get("first_pending"))
        if first is not None and first.tzinfo is None:
            first = first.replace(tzinfo=now.tzinfo)
        if first is None:
            first = now
            first_iso = now_iso
        else:
            first_iso = entry["first_pending"]
        last = entry.get("last_notified")
        last_dt = _parse_iso(last)
        if last_dt is not None and last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=now.tzinfo)
        new_entry: dict[str, Any] = {
            "first_pending": first_iso,
            "last_notified": last if isinstance(last, str) else None,
        }
        if tries > 0 and (now - first).total_seconds() >= threshold:
            if last_dt is None or last_dt.date() != now.date():
                new_entry["last_notified"] = now_iso
                sends.append(str(path))
        state[str(path)] = new_entry
    return {"sends": sends, "state": state}


def spawn_notify(repo_path: str, count: int) -> None:
    """Fire one detached ``notify-send``; swallow every failure.

    A missing ``notify-send`` or any spawn error must never fail ``status``.
    """
    body = f"{repo_path}: {count} items need attention"
    try:
        subprocess.Popen(
            ["notify-send", "Stow Sync", body],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        pass


def update_notifications(
    repos: list[dict[str, Any]],
    state_dir: str,
    config: dict[str, Any],
) -> list[str]:
    """Read/decide/write notify state and spawn the decided notifications.

    Never raises: a state-file or ``notify-send`` failure leaves the caller's
    ``status`` at ``ok: true``. Returns the repo paths a send was decided for.
    """
    try:
        after = float(config.get("notify_after_hours", 0) or 0)
    except (TypeError, ValueError):
        after = 0.0
    try:
        prior = load_notify_state(state_dir)
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
        decision = notify_decision(repos, prior, now_iso, after)
        try:
            save_notify_state(state_dir, decision["state"])
        except OSError:
            pass
        by_path = {repo.get("path"): repo for repo in repos}
        for path in decision["sends"]:
            spawn_notify(path, repo_pending_count(by_path.get(path, {})))
        return list(decision["sends"])
    except Exception:  # noqa: BLE001 - notifications must never fail status
        return []


def _package_ignores_everything(package_path: str) -> bool:
    """True when the package's own ``.stow-local-ignore`` ignores everything.

    The ignore file holds one extended-regex pattern per line; ``.*`` matches
    every name, so such a package is not a Stow package (e.g. ``odd/``).
    """
    ignore_file = os.path.join(package_path, ".stow-local-ignore")
    if not os.path.lexists(ignore_file):
        return False
    try:
        text = read_text_bounded(ignore_file, MAX_CONFIG_BYTES)
    except CommandError:
        return False
    for line in (text or "").splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        if pattern == ".*":
            return True
    return False


def detect_packages(repo_path: str) -> list[str]:
    """List top-level directories of ``repo_path`` that are Stow packages.

    Skips dot-directories and any package whose own ``.stow-local-ignore``
    ignores everything.
    """
    try:
        names = sorted(os.listdir(repo_path))
    except OSError:
        return []
    packages: list[str] = []
    for name in names:
        if name.startswith("."):
            continue
        full = os.path.join(repo_path, name)
        if not os.path.isdir(full):
            continue
        if _package_ignores_everything(full):
            continue
        packages.append(name)
    return packages


# --------------------------------------------------------------------------
# One budget per helper invocation (B4). The Runner sends `--deadline <seconds>`
# and keeps its own, longer timeout; every bounded child is clamped to the time
# left, and a SIGTERM (the Runner giving up) kills the child process groups so
# nothing is left running behind a dead helper.
# --------------------------------------------------------------------------

_deadline_at: float | None = None
# Only the main thread touches this registry (run_bounded and the SIGTERM
# handler both run there), so it needs no lock: a lock held by an interrupted
# run_bounded frame would deadlock the handler.
_LIVE_GROUPS: set[int] = set()


def set_deadline(seconds: float | None) -> None:
    """Start this invocation's monotonic budget (``None`` disables it)."""
    global _deadline_at
    if seconds is None:
        _deadline_at = None
        return
    _deadline_at = time.monotonic() + max(0.0, float(seconds))


def _deadline_remaining() -> float | None:
    """Seconds left in this invocation's budget, or ``None`` when unbounded."""
    if _deadline_at is None:
        return None
    return _deadline_at - time.monotonic()


def _kill_live_groups() -> None:
    # No lock: only the main thread ever mutates _LIVE_GROUPS, and a signal
    # handler also runs on the main thread, so a lock here would self-deadlock
    # if SIGTERM arrived while run_bounded held it (review finding).
    for pid in list(_LIVE_GROUPS):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


def install_sigterm_handler() -> None:
    """Kill every live child group before this helper dies on SIGTERM (B4)."""

    def handler(signum: int, frame: Any) -> None:  # noqa: ARG001 - signal shape
        _kill_live_groups()
        raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, handler)
    except (ValueError, OSError):
        pass  # not the main thread: nothing to install


def _drain_capped(
    pipe: Any,
    sink: list[bytes],
    max_output: int,
    overflow: threading.Event,
    on_chunk: Any = None,
) -> None:
    """Read a child pipe to EOF, keeping at most ``max_output`` bytes.

    Draining continues past the cap (discarding) so the child never blocks on
    a full pipe; the overflow flag lets the parent kill the process group.
    ``on_chunk`` (optional) receives every raw chunk as it arrives, so a caller
    can stream progress while the child still runs.
    """
    kept = 0
    total = 0
    try:
        while True:
            # read1 returns as soon as any bytes are available; read(n) would
            # block until n bytes or EOF, which would hide live progress.
            chunk = pipe.read1(65536)
            if not chunk:
                return
            total += len(chunk)
            if kept < max_output:
                take = chunk[: max_output - kept]
                sink.append(take)
                kept += len(take)
            if total > max_output:
                overflow.set()
            if on_chunk is not None:
                try:
                    on_chunk(chunk)
                except Exception:  # noqa: BLE001 - progress feedback is best-effort
                    pass
    except (OSError, ValueError):
        pass


def run_bounded(
    argv: list[str],
    timeout: float,
    max_output: int = MAX_OUTPUT,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
    on_stderr: Any = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a child in its own process group with capped output.

    On timeout the whole group is killed and ``subprocess.TimeoutExpired`` is
    raised. On output overflow the group is killed and the returned result's
    stderr notes the truncation with a non-zero return code. ``on_stderr``
    (optional) receives every raw stderr chunk as it arrives, for live progress.

    When the invocation carries a deadline (``--deadline``, sent by the Runner),
    ``timeout`` is clamped to the time left, so a command can never outlive the
    budget its caller waits for (B4).
    """
    remaining = _deadline_remaining()
    if remaining is not None:
        if remaining <= 0:
            raise subprocess.TimeoutExpired(argv, timeout)
        timeout = min(timeout, remaining)

    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    _LIVE_GROUPS.add(proc.pid)
    try:
        return _collect_bounded(proc, argv, timeout, max_output, stdin, on_stderr)
    finally:
        _LIVE_GROUPS.discard(proc.pid)


def _collect_bounded(
    proc: subprocess.Popen[bytes],
    argv: list[str],
    timeout: float,
    max_output: int,
    stdin: str | None,
    on_stderr: Any,
) -> subprocess.CompletedProcess[bytes]:
    """Drain, wait and reap one already-started child in its own group."""

    def kill_group() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()

    overflow = threading.Event()
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    readers = [
        threading.Thread(target=_drain_capped, args=(proc.stdout, out_chunks, max_output, overflow), daemon=True),
        threading.Thread(target=_drain_capped, args=(proc.stderr, err_chunks, max_output, overflow, on_stderr), daemon=True),
    ]
    for thread in readers:
        thread.start()
    if stdin is not None and proc.stdin is not None:
        try:
            proc.stdin.write(stdin.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    def close_pipes() -> None:
        for pipe in (proc.stdout, proc.stderr, proc.stdin):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass

    deadline = time.monotonic() + timeout
    truncated = False
    while True:
        try:
            proc.wait(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            pass
        if overflow.is_set():
            truncated = True
            kill_group()
            proc.wait()
            break
        if time.monotonic() >= deadline:
            kill_group()
            proc.wait()
            for thread in readers:
                thread.join(timeout=2)
            close_pipes()
            raise subprocess.TimeoutExpired(argv, timeout)
    for thread in readers:
        thread.join(timeout=5)
    close_pipes()

    # The reader threads run until EOF, so the overflow flag is authoritative
    # even when the child exited before the poll loop saw it (README Unit 16 /
    # marketplace #11141): a fast command can exceed the cap and finish in the
    # same 50 ms window, which used to return a truncated stdout with code 0.
    if overflow.is_set():
        truncated = True

    returncode = proc.returncode
    out = b"".join(out_chunks)
    err = b"".join(err_chunks)
    if truncated:
        note = b"\n[output truncated: process exceeded its output limit and was stopped]"
        err = (err + note).strip()
        if returncode == 0:
            returncode = 1
    return subprocess.CompletedProcess(argv, returncode, out, err)


def git_env() -> dict[str, str]:
    """Environment for every git child: non-interactive and locale-stable."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "true"
    env["GIT_SSH_COMMAND"] = "ssh -oBatchMode=yes"
    env["LC_ALL"] = "C"
    return env


def build_git_argv(repo: str | None, args: list[str]) -> list[str]:
    """Build ``git [-C repo] -c core.hooksPath= -c color.ui=false <args>``."""
    argv = ["git"]
    if repo is not None:
        argv += ["-C", str(repo)]
    argv += ["-c", "core.hooksPath=", "-c", "color.ui=false"]
    argv += list(args)
    return argv


def run_git(
    repo: str | None,
    args: list[str],
    timeout: float = 20,
    cwd: str | None = None,
    stdin: str | None = None,
    max_output: int = MAX_OUTPUT,
    literal_pathspecs: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """Run git with the shared hooks/color/env hardening.

    ``stdin`` is forwarded verbatim (used for ``git commit -F -``), and
    ``max_output`` overrides the per-stream cap. ``literal_pathspecs`` sets
    ``GIT_LITERAL_PATHSPECS=1`` so a selected path is never read as a glob or
    magic pathspec (README round 2 / #11141).
    """
    env = git_env()
    if literal_pathspecs:
        env["GIT_LITERAL_PATHSPECS"] = "1"
    return run_bounded(
        build_git_argv(repo, args),
        timeout,
        max_output=max_output,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=stdin,
    )


def resolve_repo(config: dict[str, Any], repo_arg: str | None) -> dict[str, Any]:
    """Match ``--repo R`` against the configured ``repos[].path`` (expanded).

    Commands may only touch configured repos. Raises :class:`CommandError`
    when the argument is missing or does not name a configured repo.
    """
    if not repo_arg:
        raise CommandError("missing --repo")
    wanted = os.path.normpath(expand_path(repo_arg))
    for repo in config.get("repos", []):
        if not isinstance(repo, dict):
            continue
        path = repo.get("path", "")
        if not isinstance(path, str) or not path:
            continue
        if os.path.normpath(expand_path(path)) == wanted:
            found = dict(repo)
            found["path"] = os.path.normpath(expand_path(path))
            return found
    raise CommandError("unknown repo: " + str(repo_arg))


def validate_repo_relpath(path: Any) -> str:
    """Return a safe repo-relative path, or raise :class:`CommandError`.

    Rejects non-strings, empty values, NUL bytes, absolute paths, ``~``
    prefixes, and any ``..`` component (README section 5.2: absolute, ``..``,
    NUL, outside the repo).
    """
    if not isinstance(path, str) or not path:
        raise CommandError("empty path")
    if "\x00" in path:
        raise CommandError("path contains a NUL byte")
    if path.startswith("~"):
        raise CommandError("path must be repo-relative: " + path)
    if os.path.isabs(path):
        raise CommandError("absolute path not allowed: " + path)
    normalized = path.replace("\\", "/")
    if ".." in normalized.split("/"):
        raise CommandError("path escapes the repo: " + path)
    clean = os.path.normpath(normalized)
    if clean in (".", "") or clean == ".." or clean.startswith("../"):
        raise CommandError("path escapes the repo: " + path)
    return clean


def opt_value(args: list[str], flag: str) -> str | None:
    """Return the value of ``--flag VALUE`` or ``--flag=VALUE`` in ``args``."""
    for index, token in enumerate(args):
        if token == flag and index + 1 < len(args):
            return args[index + 1]
        if token.startswith(flag + "="):
            return token[len(flag) + 1:]
    return None


def opt_values(args: list[str], flag: str) -> list[str]:
    """Return every value of a repeatable ``--flag VALUE``/``--flag=VALUE``."""
    values: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == flag:
            if index + 1 >= len(args):
                raise CommandError(flag + " needs a value")
            values.append(args[index + 1])
            index += 2
            continue
        if token.startswith(flag + "="):
            values.append(token[len(flag) + 1:])
        index += 1
    return values



_STATUS_KIND = {
    "M": "modified",
    "A": "added",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "T": "typechange",
    "U": "unmerged",
    "?": "untracked",
    "!": "ignored",
}


def _kind_for_xy(x: str, y: str) -> str:
    for code in (x, y):
        kind = _STATUS_KIND.get(code)
        if kind:
            return kind
    return "unknown"


def _package_of(path: str) -> str:
    """Package is the first path segment."""
    return path.split("/", 1)[0]


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def parse_porcelain_v2(data: bytes) -> dict[str, Any]:
    """Parse ``git status --porcelain=v2 --branch -z --untracked-files=all``.

    In ``-z`` mode every record is NUL-terminated; a rename record (``2``) has
    its ORIGINAL path as a separate NUL field that is consumed with the record.
    """
    branch = ""
    detached = False
    upstream = ""
    ahead = 0
    behind = 0
    changes: list[dict[str, str]] = []
    untracked: list[dict[str, str]] = []

    fields = data.split(b"\x00")
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue

        if field.startswith(b"# "):
            header = _decode(field[2:])
            if header.startswith("branch.head "):
                branch = header[len("branch.head "):]
                detached = branch == "(detached)"
            elif header.startswith("branch.upstream "):
                upstream = header[len("branch.upstream "):]
            elif header.startswith("branch.ab "):
                tokens = header[len("branch.ab "):].split()
                if len(tokens) == 2:
                    ahead = int(tokens[0].lstrip("+"))
                    behind = abs(int(tokens[1]))
            continue

        record = field[:1]
        if record == b"?":
            path = _decode(field[2:])
            untracked.append({"path": path, "package": _package_of(path)})
            continue
        if record == b"!":
            continue
        if record == b"1":
            parts = field.split(b" ", 8)
            if len(parts) < 9:
                continue
            xy = _decode(parts[1])
            path = _decode(parts[8])
            changes.append(_change(path, xy, _kind_for_xy(xy[0:1], xy[1:2])))
            continue
        if record == b"2":
            parts = field.split(b" ", 9)
            if len(parts) < 10:
                continue
            xy = _decode(parts[1])
            path = _decode(parts[9])
            orig_path = ""
            if index < len(fields):
                # The original path is a separate NUL field of this record.
                orig_path = _decode(fields[index])
                index += 1
            changes.append(_change(path, xy, _kind_for_xy(xy[0:1], xy[1:2]), orig_path))
            continue
        if record == b"u":
            parts = field.split(b" ", 10)
            if len(parts) < 11:
                continue
            xy = _decode(parts[1])
            path = _decode(parts[10])
            changes.append(_change(path, xy, "unmerged"))
            continue

    return {
        "branch": branch,
        "detached": detached,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "changes": changes,
        "untracked": untracked,
    }


def _change(path: str, xy: str, kind: str, orig_path: str = "") -> dict[str, str]:
    change = {
        "path": path,
        "package": _package_of(path),
        "x": xy[0:1] or " ",
        "y": xy[1:2] or " ",
        "kind": kind,
    }
    if orig_path:
        change["orig_path"] = orig_path
    return change


def _git_dir(repo_path: str) -> str | None:
    """Return the repository's git dir, following a ``gitdir:`` pointer file."""
    dot_git = os.path.join(repo_path, ".git")
    if os.path.isdir(dot_git):
        return dot_git
    if os.path.isfile(dot_git):
        try:
            content = (read_text_bounded(dot_git, MAX_CONFIG_BYTES) or "").strip()
        except CommandError:
            return None
        if content.startswith("gitdir:"):
            target = content[len("gitdir:"):].strip()
            if not os.path.isabs(target):
                target = os.path.join(repo_path, target)
            return os.path.normpath(target)
    return None


def git_status(repo_path: str) -> dict[str, Any]:
    """Read branch/upstream/ahead/behind/changes/untracked for a repo."""
    result = run_git(
        repo_path,
        ["status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all"],
        timeout=20,
    )
    if result.returncode != 0:
        raise RuntimeError(_short_error(result))
    return parse_porcelain_v2(result.stdout)


def detect_operation(repo_path: str) -> str | None:
    """Return the in-progress git operation (merge/rebase/cherry-pick) or None."""
    git_dir = _git_dir(repo_path)
    if git_dir is None:
        return None
    if os.path.exists(os.path.join(git_dir, "MERGE_HEAD")):
        return "merge"
    if os.path.isdir(os.path.join(git_dir, "rebase-merge")) or os.path.isdir(
        os.path.join(git_dir, "rebase-apply")
    ):
        return "rebase"
    if os.path.exists(os.path.join(git_dir, "CHERRY_PICK_HEAD")):
        return "cherry-pick"
    return None


# state precedence, first match wins (README section 5.1)
STATE_PRECEDENCE = (
    "missing",
    "operation",
    "detached",
    "no-upstream",
    "diverged",
    "dirty",
    "ahead",
    "behind",
    "clean",
)


def compute_state(
    *,
    exists: bool,
    operation: str | None,
    detached: bool,
    upstream: str,
    ahead: int,
    behind: int,
    changes: list[Any],
    untracked: list[Any],
) -> str:
    """Apply the README section 5.1 state precedence, first match wins."""
    if not exists:
        return "missing"
    if operation:
        return "operation"
    if detached:
        return "detached"
    if not upstream:
        return "no-upstream"
    if ahead > 0 and behind > 0:
        return "diverged"
    if changes or untracked:
        return "dirty"
    if ahead > 0:
        return "ahead"
    if behind > 0:
        return "behind"
    return "clean"


# Severity for the summary's "worst" state. Repo states keep their README
# section 5.1 relative order; package-derived states (README section 5.1:
# conflicts -> "conflict", plus "dangling" and "pending") are interleaved.
_STATE_RANK = {
    "clean": 0,
    "behind": 10,
    "ahead": 20,
    "pending": 25,
    "no-upstream": 30,
    "dirty": 40,
    "detached": 50,
    "dangling": 55,
    "diverged": 60,
    "conflict": 65,
    "operation": 70,
    "missing": 80,
}

# Package ``health`` value -> summary state name.
_HEALTH_STATE = {
    "conflicts": "conflict",
    "dangling": "dangling",
    "pending": "pending",
}


def _short_error(result: subprocess.CompletedProcess[bytes]) -> str:
    text = result.stderr or result.stdout or b""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    text = scrub_credentials(" ".join(str(text).split()))
    if not text:
        return "git command failed"
    return text[:300]


def _fetch_origin(repo_path: str) -> tuple[str | None, str | None]:
    """Run ``git fetch --prune origin`` (120 s). Returns (fetch_error, last_fetch)."""
    try:
        result = run_git(repo_path, ["fetch", "--prune", "origin"], timeout=120)
    except subprocess.TimeoutExpired:
        return ("git fetch timed out after 120s", None)
    if result.returncode != 0:
        return (_short_error(result), None)
    return (None, datetime.now().astimezone().isoformat(timespec="seconds"))


# --------------------------------------------------------------------------
# Stow health (README section 5.1) and candidates (README section 5.3)
# --------------------------------------------------------------------------

# A candidate whose recursive size exceeds this is skipped.
MAX_CANDIDATE_SIZE = 50 * 1024 * 1024

# Compiled-executable magic numbers; a regular file starting with one of these
# is never a candidate (README section 5.3b item 1).
ELF_MAGIC = b"\x7fELF"
MACHO_MAGICS = frozenset(
    (
        b"\xfe\xed\xfa\xce",
        b"\xfe\xed\xfa\xcf",
        b"\xce\xfa\xed\xfe",
        b"\xcf\xfa\xed\xfe",
        b"\xca\xfe\xba\xbe",
    )
)

_CONFLICT_LINE = re.compile(
    r"cannot stow (?P<source>.+?) over existing target (?P<target>.+?) since"
)


def stow_env() -> dict[str, str]:
    """Environment for every stow child: stable locale, inherited ``HOME``."""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    return env


def stow_dry_run(
    repo_dir: str,
    target_dir: str,
    package: str,
    timeout: float = 20,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``stow -n -v -d <repo> -t <target> <package>``.

    Stow writes all diagnostics to stderr; stdout stays empty.
    """
    argv = [
        "stow",
        "-n",
        "-v",
        "-d",
        str(repo_dir),
        "-t",
        str(target_dir),
        str(package),
    ]
    return run_bounded(argv, timeout, env=stow_env())


def stow_real(
    repo_dir: str,
    target_dir: str,
    package: str,
    timeout: float = 30,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``stow -v -d <repo> -t <target> <package>`` (mutating)."""
    argv = [
        "stow",
        "-v",
        "-d",
        str(repo_dir),
        "-t",
        str(target_dir),
        str(package),
    ]
    return run_bounded(argv, timeout, env=stow_env())


def parse_pending_links(text: str, target_dir: str) -> list[dict[str, str]]:
    """Parse ``LINK: <target> => <source>`` lines from a stow dry run.

    The target path is relative to ``target_dir``; the source path is a symlink
    target relative to the directory that holds the link (that is how stow
    renders it), so it is resolved against ``dirname(target)``.
    """
    links: list[dict[str, str]] = []
    for line in text.splitlines():
        if not line.startswith("LINK: "):
            continue
        body = line[len("LINK: "):]
        if " => " not in body:
            continue
        target_rel, source_rel = body.split(" => ", 1)
        target_abs = os.path.normpath(os.path.join(target_dir, target_rel.strip()))
        source_abs = os.path.normpath(
            os.path.join(os.path.dirname(target_abs), source_rel.strip())
        )
        links.append({"target": to_tilde(target_abs), "source": to_tilde(source_abs)})
    return links


def parse_conflicts(text: str, target_dir: str) -> list[dict[str, str]]:
    """Parse the ``would cause conflicts`` block from a stow dry run.

    Both the source and the target in ``cannot stow X over existing target Y``
    are rendered relative to ``target_dir``.
    """
    conflicts: list[dict[str, str]] = []
    in_block = False
    for line in text.splitlines():
        if line.startswith("WARNING! stowing") and "would cause conflicts" in line:
            in_block = True
            continue
        if in_block and line.strip() == "All operations aborted.":
            in_block = False
            continue
        if not in_block:
            continue
        stripped = line.strip()
        if not stripped.startswith("* "):
            continue
        message = stripped[2:]
        match = _CONFLICT_LINE.search(message)
        if not match:
            continue
        source_abs = _resolve_under(target_dir, match.group("source"))
        target_abs = _resolve_under(target_dir, match.group("target"))
        conflicts.append(
            {
                "target": to_tilde(target_abs),
                "source": to_tilde(source_abs),
                "message": message,
            }
        )
    return conflicts


def _resolve_under(base: str, rel: str) -> str:
    return os.path.normpath(os.path.join(base, rel))


# Stow 2.4.1 emits two conflict forms. The first names both the source and the
# target ("neither a link nor a directory"); the second names only the target
# when it is a symlink Stow does not own ("existing target is not owned by
# stow"). Both are pinned verbatim in tests/fixtures/.
_CONFLICT_NOT_OWNED = re.compile(r"existing target is not owned by stow: (?P<target>.+)$")


def parse_conflict_entries(text: str, target_dir: str) -> list[dict[str, str]]:
    """Parse both Stow 2.4.1 conflict forms with a ``form`` tag.

    ``form`` is ``"over"`` for ``cannot stow X over existing target Y`` and
    ``"not-owned"`` for ``existing target is not owned by stow: Y``. Entries
    carry ``target``/``source`` as ``~``-relative display strings plus
    ``target_abs``/``source_abs`` for classification; ``source_abs`` is empty
    for the not-owned form.
    """
    entries: list[dict[str, str]] = []
    in_block = False
    for line in text.splitlines():
        if line.startswith("WARNING! stowing") and "would cause conflicts" in line:
            in_block = True
            continue
        if in_block and line.strip() == "All operations aborted.":
            in_block = False
            continue
        if not in_block:
            continue
        stripped = line.strip()
        if not stripped.startswith("* "):
            continue
        message = stripped[2:]
        over = _CONFLICT_LINE.search(message)
        if over:
            source_abs = _resolve_under(target_dir, over.group("source"))
            target_abs = _resolve_under(target_dir, over.group("target"))
            entries.append(
                {
                    "form": "over",
                    "target": to_tilde(target_abs),
                    "target_abs": target_abs,
                    "source": to_tilde(source_abs),
                    "source_abs": source_abs,
                    "message": message,
                }
            )
            continue
        not_owned = _CONFLICT_NOT_OWNED.search(message)
        if not_owned:
            target_abs = _resolve_under(target_dir, not_owned.group("target"))
            entries.append(
                {
                    "form": "not-owned",
                    "target": to_tilde(target_abs),
                    "target_abs": target_abs,
                    "source": "",
                    "source_abs": "",
                    "message": message,
                }
            )
    return entries


# A stow ``-v`` line is ``ACTION: body`` (LINK, UNLINK, MKDIR, RMDIR, ...).
_STOW_ACTION_LINE = re.compile(r"^(?P<action>[A-Z]+): (?P<body>.*)$")
# Stow prints ``UNLINK: <path> (reverts previous action)`` when a later plan
# undoes an earlier one; the pair cancels out and is not part of the final plan.
_STOW_REVERT_SUFFIX = " (reverts previous action)"


def parse_stow_actions(text: str, target_dir: str) -> list[dict[str, str]]:
    """Parse ``stow -v`` output into an ``actions[]`` list.

    ``LINK`` lines carry both ``target`` and ``source`` (both ``~``-relative);
    every other action carries only ``target``. A ``(reverts previous action)``
    line drops the action it undoes instead of appearing as a step of its own,
    so the plan the panel shows is what really stays.
    """
    actions: list[dict[str, str]] = []
    for line in text.splitlines():
        match = _STOW_ACTION_LINE.match(line)
        if not match:
            continue
        name = match.group("action")
        if name == "WARNING":
            continue
        body = match.group("body")
        if body.endswith(_STOW_REVERT_SUFFIX):
            reverted = to_tilde(
                os.path.normpath(
                    os.path.join(target_dir, body[: -len(_STOW_REVERT_SUFFIX)].strip())
                )
            )
            for index in range(len(actions) - 1, -1, -1):
                if actions[index]["target"] == reverted:
                    del actions[index]
                    break
            continue
        if name == "LINK" and " => " in body:
            target_rel, source_rel = body.split(" => ", 1)
            target_abs = os.path.normpath(os.path.join(target_dir, target_rel.strip()))
            source_abs = os.path.normpath(
                os.path.join(os.path.dirname(target_abs), source_rel.strip())
            )
            actions.append(
                {"action": "LINK", "target": to_tilde(target_abs), "source": to_tilde(source_abs)}
            )
        else:
            target_abs = os.path.normpath(os.path.join(target_dir, body.strip()))
            actions.append({"action": name, "target": to_tilde(target_abs)})
    return actions


def validate_package_name(name: Any) -> str:
    """Return a safe stow package name, or raise :class:`CommandError`."""
    if not isinstance(name, str) or not name:
        raise CommandError("missing package")
    if "/" in name or "\\" in name or ".." in name or name.startswith("~"):
        raise CommandError("invalid package name: " + name)
    return name


def _under(path: str, base: str) -> bool:
    """True when ``path`` is ``base`` or lies inside it (lexically)."""
    path = os.path.normpath(path)
    base = os.path.normpath(base)
    return path == base or path.startswith(base + os.sep)


def _any_under(path: str, bases: list[str]) -> bool:
    return any(_under(path, base) for base in bases)


def _package_target_dirs(repo_dir: str, target_dir: str, package: str) -> set[str]:
    """Target directories the package maps a regular file into.

    Derived from the package's source tree: the parent under ``target_dir`` of
    every regular file the package would link.
    """
    pkg_root = os.path.join(repo_dir, package)
    parents: set[str] = set()
    if not os.path.isdir(pkg_root):
        return parents
    for dirpath, _dirnames, filenames in os.walk(pkg_root):
        for name in filenames:
            src = os.path.join(dirpath, name)
            if os.path.islink(src) or not os.path.isfile(src):
                continue
            rel = os.path.relpath(src, pkg_root)
            parents.add(os.path.dirname(os.path.join(target_dir, rel)))
    return parents


def scan_dangling(repo_dir: str, target_dir: str, package: str) -> list[dict[str, str]]:
    """Depth-1 symlinks into ``repo_dir`` whose source no longer exists.

    Stow's own dry run says nothing about a broken link, so this is an explicit
    filesystem scan of every target directory the package maps into.
    """
    repo_real = os.path.realpath(repo_dir)
    dangling: list[dict[str, str]] = []
    for parent in sorted(_package_target_dirs(repo_dir, target_dir, package)):
        if not os.path.isdir(parent):
            continue
        try:
            names = sorted(os.listdir(parent))
        except OSError:
            continue
        for name in names:
            entry = os.path.join(parent, name)
            if not os.path.islink(entry) or os.path.exists(entry):
                continue
            real = os.path.realpath(entry)
            if not _under(real, repo_real):
                continue
            dangling.append({"target": to_tilde(entry), "source": to_tilde(real)})
    return dangling


def _linked_source(src: str, target: str, target_dir: str) -> bool:
    """True when ``target`` already reaches ``src``, directly or through a fold.

    Stow may link one file, or fold a whole directory into a single link; both
    mean the source is in place, so the check walks up the target to the stow
    target directory and compares each linked ancestor with its source.
    """
    src_real = os.path.realpath(src)
    if os.path.islink(target) and os.path.realpath(target) == src_real:
        return True
    stop = os.path.normpath(target_dir)
    parent = os.path.dirname(target)
    src_parent = os.path.dirname(src)
    while parent and os.path.normpath(parent) != stop:
        if os.path.islink(parent):
            return os.path.realpath(parent) == os.path.realpath(src_parent)
        parent = os.path.dirname(parent)
        src_parent = os.path.dirname(src_parent)
    return False


def linked_file_count(repo_dir: str, target_dir: str, package: str) -> int:
    """Regular source files of ``package`` already linked at their target.

    ``0`` means nothing of the package is linked on this machine, so skipping
    the whole package leaves nothing behind; a positive count means only some
    paths are missing, and the panel offers the per-path skip instead. A folded
    directory link counts every file under it.
    """
    pkg_root = os.path.join(repo_dir, package)
    if not os.path.isdir(pkg_root):
        return 0
    count = 0
    for dirpath, _dirnames, filenames in os.walk(pkg_root):
        for name in filenames:
            src = os.path.join(dirpath, name)
            if os.path.islink(src) or not os.path.isfile(src):
                continue
            target = os.path.join(target_dir, os.path.relpath(src, pkg_root))
            if _linked_source(src, target, target_dir):
                count += 1
                if count >= MAX_STOWED_FILE_SCAN:
                    return count
    return count


def package_health(
    repo_dir: str,
    target_dir: str,
    package: str,
    timeout: float = 20,
) -> dict[str, Any]:
    """Health of one package: pending links, conflicts and dangling links."""
    result = stow_dry_run(repo_dir, target_dir, package, timeout)
    text = _decode(result.stderr)
    pending = parse_pending_links(text, target_dir)
    conflicts = parse_conflicts(text, target_dir)
    dangling = scan_dangling(repo_dir, target_dir, package)
    health = "ok"
    if conflicts:
        health = "conflicts"
    elif dangling:
        health = "dangling"
    elif pending:
        health = "pending"
    return {
        "name": package,
        "health": health,
        "pending_links": pending,
        "conflicts": conflicts,
        "dangling": dangling,
        "linked_files": linked_file_count(repo_dir, target_dir, package),
    }


def _package_health_safe(repo_path: str, target_dir: str, name: str) -> dict[str, Any]:
    """``package_health`` that never lets one bad package fail the whole status."""
    try:
        return package_health(repo_path, target_dir, name)
    except Exception as exc:  # noqa: BLE001 - status must stay JSON-shaped
        return {
            "name": name,
            "health": "ok",
            "pending_links": [],
            "conflicts": [],
            "dangling": [],
            "error": (str(exc) or "stow failed")[:200],
        }


def _touches_skip_path(target: str, skip_paths: list[str]) -> bool:
    """True when a ``LINK`` target touches a path skipped on this machine.

    Both directions count: a link *under* a skipped path, and a link that folds
    a whole parent *covering* it (S3/C6).
    """
    if not target:
        return False
    absolute = os.path.normpath(expand_path(str(target)))
    for skip in skip_paths:
        if _under(absolute, skip) or _under(skip, absolute):
            return True
    return False


def _apply_skip_paths(health: dict[str, Any], skip_paths: list[str]) -> dict[str, Any]:
    """Drop the pending links a skipped path covers and recompute ``health``."""
    pending = [
        link
        for link in health.get("pending_links", [])
        if not _touches_skip_path(str(link.get("target", "")), skip_paths)
    ]
    if len(pending) == len(health.get("pending_links", [])):
        return health
    result = dict(health)
    result["pending_links"] = pending
    if health.get("conflicts"):
        result["health"] = "conflicts"
    elif health.get("dangling"):
        result["health"] = "dangling"
    else:
        result["health"] = "pending" if pending else "ok"
    return result


def _package_entries(
    repo_path: str,
    target_dir: str,
    package_names: list[str],
    machine: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Health for every package, with this machine's skips applied once (C6).

    A ``skip_packages`` entry is reported ``skipped`` with ``health: "ok"`` and
    no pending/conflict/dangling entries, so the summary, the badge, the
    notifications, attention and the panel all ignore it. ``skip_paths`` only
    removes the pending links that touch a skipped path.
    """
    overrides = machine or {}
    skip_packages = set(overrides.get("skip_packages") or [])
    skip_paths = list(overrides.get("skip_paths") or [])
    packages: list[dict[str, Any]] = []
    for name in package_names:
        if name in skip_packages:
            packages.append(
                {
                    "name": name,
                    "health": "ok",
                    "skipped": True,
                    "pending_links": [],
                    "conflicts": [],
                    "dangling": [],
                    "linked_files": 0,
                }
            )
            continue
        health = _package_health_safe(repo_path, target_dir, name)
        if skip_paths:
            health = _apply_skip_paths(health, skip_paths)
        packages.append(health)
    return packages


def _has_glob(value: str) -> bool:
    return any(char in value for char in "*?[")


def _candidate_size(path: str) -> int:
    """Size in bytes; recursive for directories, never following subdir links.

    The walk stops as soon as the running total exceeds ``MAX_CANDIDATE_SIZE``:
    an over-cap directory is discarded either way, and walking a multi-gigabyte
    tree (e.g. a browser profile) in full made ``status --short`` miss its
    prompt budget. The returned value for an over-cap directory is therefore a
    lower bound greater than the cap, which is all the caller needs.
    """
    if os.path.islink(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    if os.path.isdir(path):
        total = 0
        for dirpath, _dirnames, filenames in os.walk(path):
            for name in filenames:
                try:
                    total += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    pass
                if total > MAX_CANDIDATE_SIZE:
                    return total
        return total
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _is_ignored(path: str, patterns: list[str]) -> bool:
    tilde_path = to_tilde(path)
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        if fnmatch.fnmatch(tilde_path, to_tilde(pattern)) or fnmatch.fnmatch(path, pattern):
            return True
    return False


def _inside_stowed_dir(path: str, repo_reals: list[str]) -> bool:
    """True when the path resolves into a repo or an ancestor links into one."""
    if _any_under(os.path.realpath(path), repo_reals):
        return True
    parent = os.path.dirname(path)
    while parent and parent != os.path.dirname(parent):
        if os.path.islink(parent) and _any_under(os.path.realpath(parent), repo_reals):
            return True
        parent = os.path.dirname(parent)
    return False


# Credential stores that must never be offered for adoption (finding 94).
_CREDENTIAL_PATHS = (
    ".config/gh", ".config/bitwarden", ".config/bitwarden cli",
    ".config/proton", ".config/nordvpn", ".config/github-copilot",
    ".config/keyrings", ".local/share/keyrings",
)
_CREDENTIAL_TOKENS = ("bitwarden", "proton", "nordvpn", "github-copilot", "token", "secret", "keyring")


def _is_credential_candidate(path: str) -> bool:
    """True when ``path`` is a known credential store (README Unit 17/finding 94)."""
    rel = to_tilde(path).lower()
    for entry in _CREDENTIAL_PATHS:
        if rel == "~/" + entry or rel.startswith("~/" + entry + "/"):
            return True
    name = os.path.basename(path).lower()
    return any(token in name for token in _CREDENTIAL_TOKENS)


def _is_git_checkout(path: str) -> bool:
    """True when ``path`` is a directory holding its own ``.git`` (finding 95)."""
    if not os.path.isdir(path):
        return False
    return os.path.lexists(os.path.join(path, ".git"))


def suggest_package(path: str, repo_reals: list[str]) -> str:
    """Suggest a package for a candidate (README section 5.3 / Unit 17 finding 94).

    A directory candidate suggests its own lowercased basename (a new package).
    A regular file suggests a package only on a **real name match** with a
    sibling the package already stows; an unrelated stowed sibling (``cava`` in
    ``~/.config``, ``ai-tools`` in ``~/.local/bin``) yields ``""`` and the UI
    shows "new package".
    """
    if os.path.isdir(path):
        base = os.path.basename(path).lower()
        return "systemd" if base == "user" else base
    parent = os.path.dirname(path)
    try:
        siblings = sorted(os.listdir(parent))
    except OSError:
        siblings = []
    base_name = os.path.basename(path).lower()
    stem = base_name.split(".", 1)[0]
    for name in siblings:
        sibling = os.path.join(parent, name)
        if sibling == path or not os.path.islink(sibling):
            continue
        real = os.path.realpath(sibling)
        for repo in repo_reals:
            if _under(real, repo):
                segment = os.path.relpath(real, repo).split(os.sep, 1)[0]
                if not segment or segment == "..":
                    continue
                pkg = segment.lower()
                if base_name.startswith(pkg) or pkg.startswith(stem):
                    return segment
    return ""


def is_compiled_binary(path: str) -> bool:
    """True when ``path`` is a regular file starting with ELF/Mach-O magic.

    Reads at most 4 bytes through ``O_NOFOLLOW`` (symlinks, sockets, FIFOs and
    unreadable files return False) and never raises.
    """
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return False
    except OSError:
        return False
    fd: int | None = None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        head = os.read(fd, 4)
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return head == ELF_MAGIC or head in MACHO_MAGICS


def _build_candidate(
    path: str,
    group: str,
    repo_reals: list[str],
    ignore_patterns: list[str],
) -> dict[str, Any] | None:
    """Return a candidate dict, or None when the path must be skipped."""
    if os.path.islink(path):
        if not os.path.exists(path):
            return None  # broken link
        if _any_under(os.path.realpath(path), repo_reals):
            return None  # already stowed into a configured repo
    if _inside_stowed_dir(path, repo_reals):
        return None
    if not (os.path.islink(path) or os.path.isfile(path) or os.path.isdir(path)):
        return None  # socket / FIFO / device
    if _is_git_checkout(path):
        return None  # an app checkout with its own .git (finding 95)
    if is_compiled_binary(path):
        return None  # compiled executable, never an owner-made config
    if _is_ignored(path, ignore_patterns):
        return None
    size = _candidate_size(path)
    if size > MAX_CANDIDATE_SIZE:
        return None
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    credential = _is_credential_candidate(path)
    return {
        "path": to_tilde(path),
        "type": "dir" if os.path.isdir(path) else "file",
        "size": size,
        "mtime": datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="seconds"),
        "group": group,
        "suggested_package": "" if credential else suggest_package(path, repo_reals),
        "credential": credential,
    }


# --------------------------------------------------------------------------
# config-sync ownership (README "Config-sync ownership")
#
# config-sync (gladimdim.config-sync) already carries the Omarchy side of the
# desktop: Hyprland, the bar and menu, hooks, agents, theme, plugins and the
# helpers they call. Stow Sync must never offer to adopt what config-sync
# already owns, so it reads that ownership from config-sync's own clone rather
# than importing its code: `git ls-files` in the clone, mapped back to home
# paths with the same tables `config_sync.py` v1.6.0 uses (its inventory at
# :1897-2058, its terminal map at :1435-1441). Read-only, one git call per
# command, no hashing, and any error means "absent" so today's payload and
# behaviour survive on a machine without config-sync.
# --------------------------------------------------------------------------

CONFIG_SYNC_PLUGIN_REL = os.path.join(".config", "omarchy", "plugins", "gladimdim.config-sync")
CONFIG_SYNC_STATE_DIRNAME = "omarchy-config-sync"
CONFIG_SYNC_CLONE_DIRNAME = "repo"
CONFIG_SYNC_STATE_FILENAME = "state.json"
CONFIG_SYNC_MARKER_NAME = ".omarchy-config.json"
# The full reason stays well under MAX_REASON_CHARS (58).
CONFIG_SYNC_REASON = "Managed by config-sync"
CONFIG_SYNC_PENDING_REASON = "Config Sync will publish it"
# Same cap as config-sync's MAX_INVENTORY_FILES: past it, treat it as absent.
CONFIG_SYNC_MAX_FILES = 20000
CONFIG_SYNC_GIT_TIMEOUT = 2
CONFIG_SYNC_STATUS_TIMEOUT = 10
_CONFIG_SYNC_PUBLISHABLE_STATUSES = frozenset({"local", "added-local", "differs"})
# config-sync never carries these, so they neither own a folder nor block one.
CONFIG_SYNC_MACHINE_LOCAL = frozenset({"hypr/monitors.lua"})
# Mirrors config-sync v1.6.0's SKIP_NAME_RE (PR #38). A clone carries no
# plugin version, so when a rule cannot be detected from the clone we prefer
# v1.6.0's rule even on older installs: save/editor leftovers are never real
# config, so skipping them never misclassifies a real config file and keeps
# folder ownership verdicts accurate.
_CONFIG_SYNC_SKIP_NAME_RE = re.compile(r"(?:\.bak(?:[.-].*)?|\.backup|\.orig|\.old|\.sw[op])$|~$")
_CONFIG_SYNC_SKIP_DIR_NAMES = frozenset(
    {".git", "__pycache__", ".mypy_cache", ".pytest_cache", "node_modules"}
)
_CONFIG_SYNC_TERMINALS = {
    "terminals/alacritty.toml": ".config/alacritty/alacritty.toml",
    "terminals/ghostty.config": ".config/ghostty/config",
    "terminals/kitty.conf": ".config/kitty/kitty.conf",
    "terminals/foot.ini": ".config/foot/foot.ini",
}
_CONFIG_SYNC_THEME_ASSET_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".heic",
    ".mp4", ".webm", ".mkv", ".mov", ".m4v", ".avi",
})
_CONFIG_SYNC_OMARCHY_DIRS = frozenset({"branding", "extensions", "hooks", "agents"})
_CONFIG_SYNC_OMARCHY_FILES = frozenset({"shell.json", "shell.toml"})
_CONFIG_SYNC_THEME_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
_CONFIG_SYNC_PLUGIN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CONFIG_SYNC_HELPER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
_CONFIG_SYNC_LOCAL_OVERLAY_NAMES = frozenset({"local.conf", "local.lua", "local.toml"})
# Mirrors config-sync v1.6.0's helper scan (`config_sync.py:77,78,1444-1538`).
# Captures `.local/bin/<name>` references plus bare-name commands in quoted
# `o.bind`/`o.rebind` third arguments; Lua `local` variable inlining in
# `bindings.lua` (`config_sync.py:2643-2833`) is intentionally omitted to keep
# the mirror small and self-contained.
_CONFIG_SYNC_LOCAL_BIN_RE = re.compile(r"\.local/bin/([A-Za-z0-9][A-Za-z0-9._+-]*)")
_CONFIG_SYNC_BIND_CMD_RE = re.compile(
    r"""o\.(?:re)?bind\s*\(\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')\s*,\s*"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')\s*,\s*(["'])((?:\\.|[^"'\\])*)\1"""
)
_CONFIG_SYNC_HYPR_SCAN_FILES = ("bindings.lua", "autostart.lua", "hyprland.lua")
_CONFIG_SYNC_PLUGIN_HELPER_SCAN_SUFFIXES = frozenset({
    ".qml", ".js", ".ts", ".lua", ".sh", ".py", ".json", ".toml", ".md", ".conf",
})
_CONFIG_SYNC_MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024


def _home_dir() -> str:
    """``$HOME`` as a string; every home path here is built from it."""
    return os.path.expanduser("~")


def _config_sync_skip_name(name: str) -> bool:
    """True for a name config-sync v1.6.0 never carries.

    Its walk skips every dotfile (except the marker), `.DS_Store`, and backup
    or editor leftovers (`.bak`, `.bak.*`, `.bak-*`, `.backup`, `.orig`,
    `.old`, `.swp`, `.swo`, trailing `~`), so those are not config-sync
    material: they neither own a folder nor block one, and a backup file on
    its own keeps today's verdict.
    """
    if not name or name == CONFIG_SYNC_MARKER_NAME:
        return True
    if name.startswith("."):
        return True
    return bool(_CONFIG_SYNC_SKIP_NAME_RE.search(name))


def _config_sync_skip_subpath(parts: list[str]) -> bool:
    """True when a walked subpath hits a skipped dir, dot-dir, or skipped file.

    Mirrors `config_sync.py` v1.6.0's `iter_files` (:1383-1394): intermediate
    directories in `_CONFIG_SYNC_SKIP_DIR_NAMES` or starting with `.` are
    pruned, and the leaf filename is filtered with `_config_sync_skip_name`.
    """
    if not parts:
        return True
    for part in parts[:-1]:
        if not part or part in _CONFIG_SYNC_SKIP_DIR_NAMES or part.startswith("."):
            return True
    return _config_sync_skip_name(parts[-1])


def _config_sync_clone_path() -> str:
    """config-sync's clone: ``state.json`` `clone_path`, else its default path.

    Only that one key is read; `file_hashes` in the same file is stale (1418
    entries, most of them from one plugin) and is never used.
    """
    data_home = os.environ.get("XDG_DATA_HOME") or os.path.join(_home_dir(), ".local", "share")
    state_root = os.path.join(data_home, CONFIG_SYNC_STATE_DIRNAME)
    default = os.path.join(state_root, CONFIG_SYNC_CLONE_DIRNAME)
    try:
        text = read_text_bounded(os.path.join(state_root, CONFIG_SYNC_STATE_FILENAME), MAX_STATE_BYTES)
        data = json.loads(text) if text else {}
    except (CommandError, ValueError):
        return default
    if not isinstance(data, dict):
        return default
    clone = data.get("clone_path")
    if isinstance(clone, str) and clone.strip():
        return expand_path(clone.strip())
    return default


def _config_sync_machine_local(clone: str) -> set[str] | None:
    """Repo paths the marker keeps machine-local, plus config-sync's defaults.

    ``None`` when the marker exists but cannot be read or parsed. A marker that
    is there is the machine's own statement of what stays local, so an
    unreadable one must never let a path it was meant to keep local look owned:
    the caller treats config-sync as absent instead of guessing. A clone with
    no marker at all keeps config-sync's own defaults, which is exactly what
    config-sync itself does.
    """
    marker = os.path.join(clone, CONFIG_SYNC_MARKER_NAME)
    if not os.path.lexists(marker):
        return set(CONFIG_SYNC_MACHINE_LOCAL)
    try:
        text = read_text_bounded(marker, MAX_CONFIG_BYTES)
        data = json.loads(text) if text else {}
    except (CommandError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    paths = set(CONFIG_SYNC_MACHINE_LOCAL)
    extra = data.get("machine_local")
    if not isinstance(extra, list):
        return paths
    for item in extra:
        if isinstance(item, str) and item.strip():
            paths.add(item.strip())
    return paths


def _config_sync_home_rel(rel: str) -> str | None:
    """Home-relative path config-sync maps repo ``rel`` to, or ``None``.

    Mirrors `config_sync.py` v1.6.0's inventory: `hypr/*.lua|.conf`, the
    `omarchy/{branding,extensions,hooks,agents}` trees, `shell.json`,
    `shell.toml`, `omarchy/themes/<slug>`, `omarchy/theme.name`, the terminal
    map, `bin/<name>` and `plugins/<id>`; `plugins.json`, the marker itself,
    and anything outside those managed roots travel as data or stay unmanaged.
    """
    if rel in _CONFIG_SYNC_TERMINALS:
        return _CONFIG_SYNC_TERMINALS[rel]
    if rel.startswith("terminals/"):
        return None
    if rel == "omarchy/theme.name":
        return ".local/state/omarchy/current/theme.name"
    if rel.startswith("plugins/"):
        parts = rel.split("/")
        if (
            len(parts) < 3
            or not _CONFIG_SYNC_PLUGIN_ID_RE.fullmatch(parts[1])
            or _config_sync_skip_subpath(parts[2:])
        ):
            return None
        return ".config/omarchy/" + rel
    if rel.startswith("bin/"):
        parts = rel.split("/")
        if (
            len(parts) != 2
            or not _CONFIG_SYNC_HELPER_NAME_RE.fullmatch(parts[1])
            or _config_sync_skip_name(parts[1])
        ):
            return None
        return ".local/bin/" + parts[1]
    if rel.startswith("omarchy/themes/"):
        parts = rel.split("/")
        if (
            len(parts) < 4
            or not _CONFIG_SYNC_THEME_SLUG_RE.fullmatch(parts[2])
            or _config_sync_skip_subpath(parts[3:])
        ):
            return None
        if os.path.splitext(rel)[1].lower() in _CONFIG_SYNC_THEME_ASSET_SUFFIXES:
            return None
        return ".config/" + rel
    if rel.startswith("omarchy/"):
        rest = rel[len("omarchy/"):]
        head = rest.split("/")[0]
        if head in _CONFIG_SYNC_OMARCHY_FILES and "/" not in rest:
            return ".config/" + rel
        if head in _CONFIG_SYNC_OMARCHY_DIRS and "/" in rest:
            if _config_sync_skip_subpath(rest.split("/")[1:]):
                return None
            return ".config/" + rel
        return None
    if rel.startswith("hypr/"):
        name = rel[len("hypr/"):]
        if not name or "/" in name:
            return None
        if os.path.splitext(name)[1] not in {".lua", ".conf"}:
            return None
        if name in _CONFIG_SYNC_LOCAL_OVERLAY_NAMES or _config_sync_skip_name(name):
            return None
        return ".config/hypr/" + name
    return None


def _config_sync_iter_files(root: str, budget: list[int]) -> list[str]:
    """Walk regular non-symlinked config-sync files under ``root``.

    Mirrors `config_sync.py` v1.6.0's `iter_files` (:1371-1399): refuses a
    symlinked root, prunes skipped/dot/symlinked directories, and skips
    dotfiles, skipped names and symlinks. Bounded by ``budget[0]``.
    """
    if budget[0] <= 0 or os.path.islink(root) or not os.path.exists(root):
        return []
    if os.path.isfile(root):
        budget[0] -= 1
        return [root]
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in _CONFIG_SYNC_SKIP_DIR_NAMES
            and not d.startswith(".")
            and not os.path.islink(os.path.join(dirpath, d))
        ]
        for name in filenames:
            if budget[0] <= 0:
                return out
            if _config_sync_skip_name(name):
                continue
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            budget[0] -= 1
            out.append(full)
    return out


def _config_sync_helper_scan_paths(home: str, clone: str) -> list[str]:
    """Files config-sync v1.6.0 scans for `~/.local/bin` helper references.

    Mirrors `config_sync.py` v1.6.0's `helper_scan_paths` (:1458-1485):
    local and clone `hypr/{bindings,autostart,hyprland}.lua`, `omarchy/hooks`,
    and `plugins` (matching `_CONFIG_SYNC_PLUGIN_HELPER_SCAN_SUFFIXES` or no
    suffix).
    """
    out: list[str] = []
    budget = [CONFIG_SYNC_MAX_FILES]
    for root in (os.path.join(home, ".config", "hypr"), os.path.join(clone, "hypr")):
        if os.path.islink(root) or not os.path.isdir(root):
            continue
        for name in _CONFIG_SYNC_HYPR_SCAN_FILES:
            full = os.path.join(root, name)
            if not os.path.islink(full) and os.path.isfile(full):
                out.append(full)
    for root in (
        os.path.join(home, ".config", "omarchy", "hooks"),
        os.path.join(clone, "omarchy", "hooks"),
    ):
        out.extend(_config_sync_iter_files(root, budget))
    for root in (
        os.path.join(home, ".config", "omarchy", "plugins"),
        os.path.join(clone, "plugins"),
    ):
        if os.path.islink(root) or not os.path.isdir(root):
            continue
        for full in _config_sync_iter_files(root, budget):
            suffix = os.path.splitext(full)[1].lower()
            if suffix and suffix not in _CONFIG_SYNC_PLUGIN_HELPER_SCAN_SUFFIXES:
                continue
            out.append(full)
    return out


def _config_sync_helper_names_from_text(text: str) -> set[str]:
    """Helper basenames referenced in ``text`` (`config_sync.py` v1.6.0 :1488-1509)."""
    names = set(_CONFIG_SYNC_LOCAL_BIN_RE.findall(text))
    for _quote, cmd in _CONFIG_SYNC_BIND_CMD_RE.findall(text):
        stripped = cmd.strip()
        if not stripped:
            continue
        token = stripped.split(None, 1)[0]
        if _CONFIG_SYNC_HELPER_NAME_RE.fullmatch(token):
            names.add(token)
    return names


def _config_sync_pending_helpers(
    home: str,
    clone: str,
    excluded: set[str],
    tracked: set[str],
) -> set[str]:
    """Local `~/.local/bin` helpers config-sync v1.6.0 will publish (`config_sync.py:1512-1538`).

    Only regular non-symlinked files in `~/.local/bin` whose name is valid,
    not skipped, not `machine_local`, within 2 MiB, and not already tracked in
    the clone.
    """
    local_bin = os.path.join(home, ".local", "bin")
    if not os.path.isdir(local_bin):
        return set()
    referenced: set[str] = set()
    for path in _config_sync_helper_scan_paths(home, clone):
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > _CONFIG_SYNC_MAX_TEXT_FILE_BYTES:
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                text = handle.read(_CONFIG_SYNC_MAX_TEXT_FILE_BYTES)
        except OSError:
            continue
        referenced.update(_config_sync_helper_names_from_text(text))
    pending: set[str] = set()
    for name in referenced:
        if _config_sync_skip_name(name) or not _CONFIG_SYNC_HELPER_NAME_RE.fullmatch(name):
            continue
        if "bin/" + name in excluded:
            continue
        full = os.path.normpath(os.path.join(local_bin, name))
        if full in tracked:
            continue
        try:
            info = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > _CONFIG_SYNC_MAX_TEXT_FILE_BYTES:
            continue
        pending.add(full)
    return pending


def _config_sync_inventory() -> tuple[set[str], set[str]] | None:
    """``(tracked, pending)`` absolute home paths config-sync carries; ``None`` when absent.

    Present means the plugin directory exists and its clone has a ``.git``.
    Every failure — a missing clone, a git error or timeout, more files than
    the cap, an unreadable state or marker — means absent, so a machine
    without config-sync keeps exactly today's payload.
    """
    plugin = os.path.join(_home_dir(), CONFIG_SYNC_PLUGIN_REL)
    if not os.path.isdir(plugin):
        return None
    clone = _config_sync_clone_path()
    if not clone or not os.path.isdir(os.path.join(clone, ".git")):
        return None
    try:
        result = run_git(clone, ["ls-files", "-z"], timeout=CONFIG_SYNC_GIT_TIMEOUT)
    except Exception:  # noqa: BLE001 - any git failure means absent
        return None
    if result.returncode != 0:
        return None
    rels = [rel for rel in _decode(result.stdout).split("\0") if rel]
    if len(rels) > CONFIG_SYNC_MAX_FILES:
        return None
    excluded = _config_sync_machine_local(clone)
    if excluded is None:
        # A marker that cannot be parsed is an error like any other: degrade to
        # "absent" rather than own a path the marker may have kept local.
        return None
    home = _home_dir()
    tracked: set[str] = set()
    for rel in rels:
        if rel in excluded:
            continue
        home_rel = _config_sync_home_rel(rel)
        if home_rel:
            tracked.add(os.path.join(home, home_rel))
    pending = _config_sync_pending_helpers(home, clone, excluded, tracked)
    return tracked, pending


def config_sync_owned_paths() -> set[str] | None:
    """Absolute home paths config-sync carries here; ``None`` when absent."""
    inventory = _config_sync_inventory()
    if inventory is None:
        return None
    tracked, pending = inventory
    return tracked | pending


def config_sync_owns(path: str, owned: set[str] | None) -> bool:
    """True when config-sync owns ``path``: the file, or the whole folder.

    Comparison is lexical, never ``realpath``: a stowed candidate resolves into
    ``~/.dotfiles`` while config-sync still carries its home path, and
    config-sync follows a symlinked parent. A folder counts as owned only when
    every regular file inside it is owned; a symlinked entry, a dotfile and a
    backup/editor leftover (`.bak*`, `.backup`, `.orig`, `.old`, `.swp`,
    `.swo`, trailing `~`) are not config-sync material and decide nothing
    either way.
    """
    if not owned:
        return False
    target = os.path.normpath(expand_path(path))
    if target in owned:
        return True
    if not os.path.isdir(target):
        return False
    found = False
    blocked = False

    def _onerror(_exc: OSError) -> None:
        nonlocal blocked
        blocked = True

    for dirpath, dirnames, filenames in os.walk(target, onerror=_onerror):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in _CONFIG_SYNC_SKIP_DIR_NAMES
            and not _config_sync_skip_name(name)
            and not os.path.islink(os.path.join(dirpath, name))
        ]
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full) or _config_sync_skip_name(name):
                continue
            if full not in owned:
                return False
            found = True
    if blocked:
        return False
    return found


def compute_config_sync_crossings(
    config: dict[str, Any],
    repos: list[dict[str, Any]],
    owned: set[str] | None,
    machine: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Stow package target paths that config-sync also carries (S3).

    A crossing is ``target_dir`` plus the package-relative path of a regular
    file the package would link, when that target is in config-sync's owned
    set. Read-only: nothing is fixed, skipped or written, the walk is bounded
    like every other package scan, and a package this machine skips is left
    out of the list. ``repos`` is the status payload's own repo list, so the
    package names and targets are the ones status already resolved.
    """
    if not owned:
        return []
    skip_paths = [str(p) for p in ((machine or {}).get("skip_paths") or [])]
    crossings: list[dict[str, str]] = []
    for repo_cfg, entry in zip(config.get("repos", []), repos):
        if not isinstance(repo_cfg, dict) or not isinstance(entry, dict):
            continue
        if not entry.get("exists"):
            continue
        raw_path = repo_cfg.get("path", "")
        repo_path = expand_path(raw_path) if raw_path else ""
        if not repo_path:
            continue
        target_dir = expand_path(repo_cfg.get("target", "~") or "~")
        for package in entry.get("packages", []):
            if not isinstance(package, dict) or package.get("skipped"):
                continue
            name = str(package.get("name", ""))
            pkg_root = os.path.join(repo_path, name)
            if not name or not os.path.isdir(pkg_root):
                continue
            scanned = 0
            oversized = False
            for dirpath, _dirnames, filenames in os.walk(pkg_root):
                if oversized:
                    break
                for filename in filenames:
                    src = os.path.join(dirpath, filename)
                    if os.path.islink(src) or not os.path.isfile(src):
                        continue
                    scanned += 1
                    if scanned > MAX_STOWED_FILE_SCAN:
                        oversized = True
                        break
                    rel = os.path.relpath(src, pkg_root)
                    target = os.path.normpath(os.path.join(target_dir, rel))
                    if target not in owned:
                        continue
                    if skip_paths and _touches_skip_path(to_tilde(target), skip_paths):
                        continue
                    crossings.append(
                        {
                            "path": to_tilde(target),
                            "package": name,
                            "repo_rel": "/".join([name, *rel.split(os.sep)]),
                        }
                    )
    crossings.sort(key=lambda entry: (entry["path"], entry["package"]))
    return crossings


# Media inside a theme folder is carried by neither tool: Config Sync skips
# theme image/video assets by design (`_CONFIG_SYNC_THEME_ASSET_SUFFIXES`), and
# Omarchy stages a theme's own `backgrounds/` without following symlinks. Only a
# Stow repo (or the theme's own git checkout) backs such a file up, so the rest
# is reported — read-only, never counted — instead of being silently lost.
_THEME_MEDIA_ROOT = os.path.join(".config", "omarchy", "themes")
_THEME_BACKGROUNDS_ROOT = os.path.join(".config", "omarchy", "backgrounds")
_THEME_MEDIA_SUFFIXES = _CONFIG_SYNC_THEME_ASSET_SUFFIXES
_THEME_MEDIA_SCAN_LIMIT = 4000
THEME_MEDIA_REASON = "No Stow repo or Config Sync carries this media"


def compute_theme_media_uncovered(
    config: dict[str, Any],
    owned: set[str] | None = None,
) -> list[dict[str, str]]:
    """Theme media no tool backs up: not stowed, not Config Sync, not a repo theme.

    Walks ``~/.config/omarchy/themes`` and ``~/.config/omarchy/backgrounds`` with
    a bounded scan. A file is covered when it resolves into a watched Stow repo
    (a stowed tree, or a link into one), when Config Sync carries it, or when its
    theme holds its own ``.git`` under ``themes/`` (reinstalling the theme brings
    the file back) — that checkout is always looked up in ``themes/``, whichever
    tree the file came from. Symlinks are never reported: a link is the repo's
    own file. Any error means "covered", so the panel never blames a file the
    scan could not read. Past the scan bound the list is truncated, still sorted,
    and the caller reports what was seen.
    """
    home = os.path.normpath(_home_dir())
    repo_reals = [
        os.path.realpath(expand_path(repo.get("path", "")))
        for repo in config.get("repos", [])
        if isinstance(repo, dict) and repo.get("path")
    ]
    themes_root = os.path.join(home, _THEME_MEDIA_ROOT)
    found: list[dict[str, str]] = []
    scanned = 0
    exhausted = False
    for root_rel in (_THEME_MEDIA_ROOT, _THEME_BACKGROUNDS_ROOT):
        if exhausted:
            break
        root = os.path.join(home, root_rel)
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda _exc: None):
            if exhausted:
                break
            dirnames.sort()
            for name in sorted(filenames):
                if os.path.splitext(name)[1].lower() not in _THEME_MEDIA_SUFFIXES:
                    continue
                if scanned >= _THEME_MEDIA_SCAN_LIMIT:
                    exhausted = True
                    break
                scanned += 1
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    continue
                parts = os.path.relpath(full, root).split(os.sep)
                theme = parts[0] if len(parts) > 1 else ""
                if _inside_stowed_dir(full, repo_reals):
                    continue
                if config_sync_owns(full, owned):
                    continue
                if theme and _is_git_checkout(os.path.join(themes_root, theme)):
                    continue
                found.append(
                    {"path": to_tilde(full), "theme": theme, "note": THEME_MEDIA_REASON}
                )
    found.sort(key=lambda entry: entry["path"])
    return found


# Two theme trees can carry the same background name: the theme's own
# `backgrounds/` (staged by Omarchy into the active theme) and the owner's
# `~/.config/omarchy/backgrounds/<theme>/` copies. Omarchy builds one list from
# both, so both are cycled and neither one wins; only the active theme's current
# link says which copy is on screen. Reported read-only, like theme media.
_THEME_CURRENT_ROOT = os.path.join(".local", "state", "omarchy", "current")
THEME_COLLISION_USER_NOTE = "Your copy is showing"
THEME_COLLISION_THEME_NOTE = "The theme's copy is showing"
THEME_COLLISION_BOTH_NOTE = "Omarchy cycles through both"
THEME_COLLISION_RENAME_FIX = "Rename or remove one of the two files"


def _theme_collision_fix(theme_root: str, name: str) -> str:
    """How to hide the theme's copy without deleting it (Unit A3)."""
    if _is_git_checkout(theme_root):
        return (
            "Add /* and !/backgrounds/"
            + name
            + " to .git/info/sparse-checkout, then run git sparse-checkout reapply"
        )
    return THEME_COLLISION_RENAME_FIX


def _theme_media_names(directory: str) -> dict[str, str]:
    """Top-level regular media files in ``directory``, by name.

    Mirrors Omarchy's own ``-maxdepth 1`` list: a symlink or a file that is not
    theme media is not a background copy, and an unreadable directory gives no
    names, so it can never produce an entry.
    """
    names: dict[str, str] = {}
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if os.path.splitext(entry.name)[1].lower() not in _THEME_MEDIA_SUFFIXES:
                    continue
                names[entry.name] = entry.path
    except OSError:
        return {}
    return names


def _theme_collision_note(theme: str, name: str, theme_path: str, user_path: str) -> str:
    """Which copy the active theme shows, or that both are cycled (Unit A2)."""
    home = os.path.normpath(_home_dir())
    current = os.path.join(home, _THEME_CURRENT_ROOT)
    try:
        with open(os.path.join(current, "theme.name"), encoding="utf-8") as handle:
            active = handle.read().strip()
    except OSError:
        active = ""
    link = os.path.join(current, "background")
    if theme != active or not os.path.lexists(link):
        return THEME_COLLISION_BOTH_NOTE
    target = os.path.realpath(link)
    if target == os.path.realpath(user_path):
        return THEME_COLLISION_USER_NOTE
    if target in (
        os.path.realpath(os.path.join(current, "theme", "backgrounds", name)),
        os.path.realpath(theme_path),
    ):
        return THEME_COLLISION_THEME_NOTE
    return THEME_COLLISION_BOTH_NOTE


def compute_theme_name_collisions() -> list[dict[str, str]]:
    """Theme backgrounds the owner and the theme both carry under one name.

    Walks the two trees top-level only, like Omarchy's own ``find -maxdepth 1``
    list, and reports a name only when both copies are regular media files with
    different bytes (same-size files are compared byte for byte). The active
    theme's current link decides which copy is on screen; any other situation is
    described as both being cycled, never as one shown file. The scan is bounded
    and read-only, and an error gives no entry.
    """
    home = os.path.normpath(_home_dir())
    themes_root = os.path.join(home, _THEME_MEDIA_ROOT)
    backgrounds_root = os.path.join(home, _THEME_BACKGROUNDS_ROOT)
    try:
        themes = sorted(os.listdir(themes_root))
    except OSError:
        themes = []
    found: list[dict[str, str]] = []
    scanned = 0
    exhausted = False
    for theme in themes:
        if exhausted:
            break
        theme_root = os.path.join(themes_root, theme)
        theme_bg = os.path.join(theme_root, "backgrounds")
        user_bg = os.path.join(backgrounds_root, theme)
        if not os.path.isdir(theme_bg) or not os.path.isdir(user_bg):
            continue
        theme_files = _theme_media_names(theme_bg)
        user_files = _theme_media_names(user_bg)
        for name in sorted(set(theme_files) & set(user_files)):
            if scanned >= _THEME_MEDIA_SCAN_LIMIT:
                exhausted = True
                break
            scanned += 1
            theme_path = theme_files[name]
            user_path = user_files[name]
            try:
                same_size = os.path.getsize(theme_path) == os.path.getsize(user_path)
            except OSError:
                continue
            if same_size and _same_file_bytes(theme_path, user_path):
                continue
            found.append(
                {
                    "theme": theme,
                    "name": name,
                    "note": _theme_collision_note(theme, name, theme_path, user_path),
                    "fix": _theme_collision_fix(theme_root, name),
                }
            )
    found.sort(key=lambda entry: (entry["theme"], entry["name"]))
    return found


# --------------------------------------------------------------------------
# Candidate verdicts (README "New config candidates")
#
# Every new candidate is judged from its own bytes: no network, no model, so the
# same file always gets the same verdict and reason. Reads are bounded so a
# pathological candidate can never stall `status`; when a bound is hit the
# verdict is `review` (ask the owner), never a guess.
# --------------------------------------------------------------------------

VERDICT_NEVER = "never"
VERDICT_IGNORE = "ignore"
VERDICT_UPLOAD = "upload"
VERDICT_REVIEW = "review"
VERDICTS = (VERDICT_NEVER, VERDICT_IGNORE, VERDICT_UPLOAD, VERDICT_REVIEW)

# A text file above this is "review": too big to judge as a small text config.
VERDICT_FILE_MAX_BYTES = 128 * 1024
# A directory candidate is inspected with a bounded walk, so a big tree costs
# at most this much work: entries (directories and files) and bytes read.
VERDICT_DIR_MAX_ENTRIES = 400
VERDICT_DIR_MAX_BYTES = 512 * 1024

# States `_candidate_text` reports for one bounded read.
_TEXT_OK = "ok"
_TEXT_LARGE = "large"
_TEXT_BINARY = "binary"

# A script whose shebang points into a tool-managed environment is generated by
# that tool: reinstalling the tool recreates it, so it is never worth stowing.
_TOOL_ENV_FRAGMENTS = (
    ("/.local/share/uv/tools/", "uv"),
    ("/.local/share/mise/installs/", "mise"),
    ("/pipx/venvs/", "pipx"),
    ("/node_modules/", "npm"),
)

# A generated launcher can also carry a marker comment instead of a tool-env
# shebang: its owner tool rewrites the file on every update, so stowing it never
# sticks. The marker must be a comment line on its own — a comment sigil, then
# the bare marker, then the end of that line — so a script that merely mentions
# one in prose keeps its normal verdict. One line per tool.
_GENERATED_SHIM_MARKERS = (
    ("JUNIE_MANAGED_SHIM", "Junie CLI"),
)
_GENERATED_SHIM_PATTERNS = tuple(
    (
        re.compile(
            r"(?m)^[^\S\n]*(?:#|//|;|--)[^\S\n]*" + re.escape(marker) + r"[^\S\n]*$"
        ),
        tool,
    )
    for marker, tool in _GENERATED_SHIM_MARKERS
)
# A generated launcher writes its marker in the header. Only those first lines
# are scanned, so a marker quoted deep inside a script's body (a heredoc, a
# template) cannot make an owner's file look generated, while a long licence
# header still keeps its marker inside the window.
GENERATED_SHIM_HEADER_LINES = 50

# A tool's own installer writes a launcher into `~/.local/bin` that points at its
# private store under `~/.local/share/<name>` and jumps to a versioned release.
# The installer recreates it on every update, so stowing it never sticks — the
# live case is Peel: `# Peel launcher`, `root=.../.local/share/peel`, then
# `cd "$root/versions/$(cat "$root/current")"`. Only a `<Tool> launcher` comment
# on a line of its own inside the header decides the name, and the store must
# carry the launcher's own basename, so an owner's script that merely mentions a
# launcher — or reads its own `~/.local/state` — keeps its normal verdict.
#
# The marker shares the shim's header window: a marker quoted deeper in the body
# never decides the verdict. `#` and `//` are the sigils the shim markers accept;
# a tool name longer than the bound cannot name a launcher (it is a licence line
# or prose), and the reason itself is capped separately by MAX_REASON_CHARS.
INSTALLER_LAUNCHER_HEADER_LINES = GENERATED_SHIM_HEADER_LINES
INSTALLER_LAUNCHER_NAME_MAX = 24
_INSTALLER_LAUNCHER_MARKER = re.compile(
    r"(?m)^[^\S\n]*(?:#|//)[^\S\n]*([\w .+-]{2,"
    + str(INSTALLER_LAUNCHER_NAME_MAX)
    + r"}?)[^\S\n]+launcher[^\S\n]*$"
)
# Every spelling a launcher may use for its store: the absolute path, the `~/`
# form, and the two shell forms. A substring test on the store itself also
# matches a path inside it (`<store>/versions`), so no separator variant is
# needed.
_INSTALLER_LAUNCHER_STORE_FORMS = (
    "{home}/.local/share/{name}",
    "~/.local/share/{name}",
    "$HOME/.local/share/{name}",
    "${HOME}/.local/share/{name}",
)
# The version pointer is a `versions/` directory plus the `/current` file the
# launcher reads. The bare word "current" would match any script that mentions
# it, which is why the path segment is required.
_INSTALLER_LAUNCHER_VERSIONS = "versions/"
_INSTALLER_LAUNCHER_CURRENT = "/current"

# Machine state by name: caches, logs, history, databases and leftovers.
# Order matters: the specific ".db-wal"/".db-shm" entries must stay above the
# generic ".db", because the first matching suffix wins.
_MACHINE_STATE_SUFFIXES = (
    (".log", "Log file; changes on its own"),
    (".bak", "Backup file; not a config"),
    (".tmp", "Temporary file; not a config"),
    (".pid", "Runtime file; disappears when the app stops"),
    (".sock", "Runtime file; disappears when the app stops"),
    (".sqlite", "Database file; not a text config"),
    (".sqlite3", "Database file; not a text config"),
    (".db-wal", "Database file; not a text config"),
    (".db-shm", "Database file; not a text config"),
    (".db", "Database file; not a text config"),
    (".core", "Crash dump; not a config"),
)
_MACHINE_STATE_NAMES = {
    ".bash_history": ("Shell history; private to this machine", True),
    ".zsh_history": ("Shell history; private to this machine", True),
    ".python_history": ("Shell history; private to this machine", True),
    ".node_repl_history": ("Shell history; private to this machine", True),
    ".lesshst": ("Shell history; private to this machine", True),
    ".wget-hsts": ("Download state; private to this machine", False),
}
_MACHINE_LOCK_NAMES = frozenset({
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "Cargo.lock",
    "poetry.lock", "uv.lock", "Pipfile.lock", "composer.lock", "Gemfile.lock",
    "flake.lock",
})
# Personal app state by name: histories, recent-file lists, runtime state and
# the folders apps fill with sessions or logs. The rules stay narrow on
# purpose: only ``state*.json`` is state by name, so a ``state.toml`` that
# holds real settings is still a config the owner may want (documented in the
# README), and a plain name that merely contains a state word is not hidden by
# a broad guess.
_PERSONAL_STATE_DIR_NAMES = {
    "logs": "Log folder; not config",
    "sessions": "Session data; not config",
}
HISTORY_REASON = "App history; not config"
RECENT_REASON = "Recent-files list; not config"
APP_STATE_REASON = "App state; not config"
# Strictly telemetry-only directories confirmed from upstream tool docs:
# - nextjs-nodejs: Next.js CLI global anonymous telemetry store
#   (~/.config/nextjs-nodejs/config.json; nextjs.org/telemetry,
#   vercel/next.js packages/next/src/telemetry/storage.ts).
_TELEMETRY_DIR_NAMES = frozenset({
    "nextjs-nodejs",
})
# Small JSON/TOML content check bounds and key sets for machine-identity
# telemetry state. At least one identity key must be present and every key in
# the file must belong to the identity or companion metadata sets, so real
# settings and bare opt-out files (e.g. {"telemetry": false}) are untouched.
_TELEMETRY_CONTENT_MAX_BYTES = 16 * 1024
_TELEMETRY_MAX_DEPTH = 4
_TELEMETRY_IDENTITY_KEYS = frozenset({
    "anonymousid",
    "machineid",
    "deviceid",
    "installid",
    "distinctid",
    "telemetryid",
    "telemetrysalt",
    "salt",
})
_TELEMETRY_META_KEYS = frozenset({
    "telemetry",
    "notifiedat",
    "lastping",
    "lastpingat",
    "enabled",
    "disabled",
    "telemetryenabled",
    "telemetrydisabled",
    "telemetryalerted",
    "optout",
    "optedout",
})

NEVER_CREDENTIAL_REASON = "Known credential store; never stow it"
TELEMETRY_REASON = "Telemetry ID; private to this machine"
TOOL_PATH_REASON = "Refers to a path installed on this machine only"
DIR_STATE_REASON = "Only machine state inside; nothing to keep"
DIR_HISTORY_REASON = "App history/state; nothing to keep"
DIR_EMPTY_REASON = "Empty folder; nothing to keep"
DIR_EMPTY_FOLDERS_REASON = "Only empty folders inside; nothing to keep"
DIR_LARGE_REASON = "Too much content to inspect; check it by hand"
BINARY_REASON = "Binary or unfamiliar format; check it by hand"
LARGE_REASON = (
    "Larger than " + str(VERDICT_FILE_MAX_BYTES // 1024) + " KB; check it by hand"
)
DIR_UNREADABLE_REASON = "Could not inspect every file; check it by hand"
# A user unit that runs a script inside the owner's Projects folder belongs to
# that project, not to dotfiles: reinstalling or deleting the project makes the
# unit useless, so it is worth a look before it is stowed.
PROJECT_UNIT_REASON = "Runs a script in ~/Projects; check before stowing"
PROJECT_TRIGGER_REASON = "Triggers a ~/Projects unit; check before stowing"
_PRIVATE_NOTE = "; check before stowing"
# Marks the one review reason that outranks an edited Omarchy default.
PRIVATE_FILE_MARKER = "private file (mode"
_SECRET_NOTE = "; never stow it"
_PROJECT_EXEC = re.compile(r"(?m)^ExecStart=.*/Projects/")

# A user copy of a file a package already installs shadows that packaged file:
# it freezes the version, so package updates stop reaching the machine. Only
# direct children of these known system locations are compared, byte for byte,
# and ``pacman`` names the owner when it is available (read-only, no sudo).
_SYSTEM_COPY_ROOTS = (
    (os.path.join(".config", "systemd", "user"), "/usr/lib/systemd/user"),
    (os.path.join(".local", "share", "applications"), "/usr/share/applications"),
)
_SYSTEM_COPY_CHUNK = 64 * 1024
_PACKAGE_OWNER_TIMEOUT = 2
PACKAGED_LINK_REASON = "Link to the packaged file; nothing to copy"
IDENTICAL_LINK_REASON = "Link to an identical file; nothing to copy"


# A reason is one line in the panel row: the backend caps it here. Measured on
# the 560 px panel, a caption glyph averages ~5.4 px and the reason column is
# ~326 px (the Adopt/Ignore buttons take the row's right side), so ~60
# characters fit; 58 keeps a margin so the row never has to elide the note.
MAX_REASON_CHARS = 58
# The only check that ran on the bytes is SECRET_RULES: say exactly that, and
# never claim that the file holds nothing sensitive.
NO_SECRET_NOTE = "no secret match"

# A line that starts with one of these is the owner's own comment, which is
# extra confidence for `upload`.
_COMMENT_MARKERS = ("#", "//", ";", "/*", "--")
# A TOML/INI section header: one bracketed name alone on its line.
_TOML_SECTION = re.compile(r"^\s*\[([^\[\]\n]{1,40})\]\s*$")


def _secret_reason(rule: str, path: str) -> str:
    """Reason for a matched secret rule: names the file and the rule, never the value."""
    label = SECRET_RULE_LABELS.get(rule, rule)
    name = os.path.basename(os.path.normpath(path))
    return _named_line(name, label, _SECRET_NOTE)


def _private_file_reason(path: str, mode: int) -> str:
    """Reason for a file only its owner can read."""
    name = os.path.basename(os.path.normpath(path))
    return _named_line(
        name, PRIVATE_FILE_MARKER + " " + format(mode, "o") + ")", _PRIVATE_NOTE
    )


def _launcher_reason(tool: str) -> str:
    """Reason for a launcher a tool manages; the conclusion always survives.

    A long tool name is cut to its budget instead of the whole line, so the row
    still says that reinstalling recreates the file.
    """
    head, note = "Launcher generated by ", "; reinstalling recreates it"
    room = MAX_REASON_CHARS - len(head) - len(note)
    if len(tool) > room:
        tool = tool[: max(1, room - 1)].rstrip(" .+-") + "\u2026"
    return head + tool + note


def _shim_marker_tool(text: str) -> str:
    """Tool that generated ``text``, when a shim marker names one; else ``""``.

    A marker only counts on a comment line of its own inside the file's header,
    so an owner's script that mentions one in a sentence — or quotes one deeper
    in its body — is still the owner's script.
    """
    head = "\n".join(text.splitlines()[:GENERATED_SHIM_HEADER_LINES])
    for pattern, tool in _GENERATED_SHIM_PATTERNS:
        if pattern.search(head):
            return tool
    return ""


def _shim_reason(tool: str) -> str:
    # A long tool name is cut like every other reason; the list above keeps it
    # well inside MAX_REASON_CHARS.
    return _cap_line("Generated by " + tool + "; the tool rewrites it")


def _installer_launcher_tool(path: str, text: str) -> str:
    """Tool whose installer generated ``path``, else ``""``.

    Only an executable regular file **directly** inside ``$HOME/.local/bin``
    qualifies, and only when its bytes point into ``$HOME/.local/share/<its own
    name>`` **and** either read a version pointer (``versions/`` plus the
    ``/current`` file inside it) or carry a ``<Tool> launcher`` header comment.
    The store's name must match the launcher's own, so a script that happens to
    mention another tool's store keeps its verdict. A secret still wins before
    this runs.
    """
    home = os.path.normpath(_home_dir())
    norm = os.path.normpath(path)
    if os.path.dirname(norm) != os.path.join(home, ".local", "bin"):
        return ""
    name = os.path.basename(norm)
    try:
        mode = os.lstat(norm).st_mode
    except OSError:
        return ""
    if not stat.S_ISREG(mode) or not mode & stat.S_IXUSR:
        return ""
    stores = [
        form.replace("{home}", home).replace("{name}", name)
        for form in _INSTALLER_LAUNCHER_STORE_FORMS
    ]
    # The store must be a path segment of its own: a launcher called `peel` that
    # manages `~/.local/share/peel-backup` is not Peel's launcher.
    if not re.search(
        r"(?:" + "|".join(re.escape(store) for store in stores) + r")(?=[\s\"'/:;)]|\Z)",
        text,
    ):
        return ""
    marker = _INSTALLER_LAUNCHER_MARKER.search(
        "\n".join(text.splitlines()[:INSTALLER_LAUNCHER_HEADER_LINES])
    )
    reads_a_version_pointer = (
        _INSTALLER_LAUNCHER_VERSIONS in text and _INSTALLER_LAUNCHER_CURRENT in text
    )
    if marker is None and not reads_a_version_pointer:
        return ""
    if marker is not None:
        return marker.group(1).strip() or name
    return name


def _state_classification(path: str) -> tuple[str, bool]:
    """``(reason, personal)`` when ``path``'s name is machine state.

    ``personal`` marks the owner's own history/state, the only machine state a
    folder reason may describe as "app history/state". The name rule is the one
    source for both the reason and that flag; presentation strings are never
    used as the semantic key.
    """
    name = os.path.basename(os.path.normpath(path))
    lower = name.lower()
    if lower in _MACHINE_STATE_NAMES:
        return _MACHINE_STATE_NAMES[lower]
    if lower in _MACHINE_LOCK_NAMES:
        return "Lock file; its tool regenerates it", False
    if lower.startswith("core.") and lower[5:].isdigit():
        # A Linux core dump is "core.<pid>"; any other "core.*" name is not one.
        return "Crash dump; not a config", False
    for suffix, reason in _MACHINE_STATE_SUFFIXES:
        if lower.endswith(suffix):
            return reason, False
    if _CONFIG_SYNC_SKIP_NAME_RE.search(lower):
        return "Backup file; not a config", False
    # Any name that mentions a cache is a cache: its app regenerates it.
    if "cache" in lower:
        return "Cache; its app regenerates it", False
    personal = _personal_state_reason(path)
    return personal, bool(personal)


def _machine_state_reason(path: str) -> str:
    """Reason when ``path``'s name is machine state, else ``""``."""
    return _state_classification(path)[0]


def _personal_state_reason(path: str) -> str:
    """Reason when ``path``'s name is personal app history/state, else ``""``.

    Only the personal name rules; :func:`_state_classification` folds this into
    the full machine-state rule and reports the same flag.
    """
    name = os.path.basename(os.path.normpath(path)).lower()
    folder = _PERSONAL_STATE_DIR_NAMES.get(name, "")
    if folder:
        return folder
    if "history" in name:
        return HISTORY_REASON
    if name.startswith("recent"):
        return RECENT_REASON
    if name.startswith("state") and name.endswith(".json"):
        return APP_STATE_REASON
    return ""


def _telemetry_dir_reason(path: str) -> str:
    """Reason when ``path``'s basename is a known telemetry-only store."""
    name = os.path.basename(os.path.normpath(path)).lower()
    if name in _TELEMETRY_DIR_NAMES:
        return TELEMETRY_REASON
    return ""


def _norm_telemetry_key(key: str) -> str:
    """Normalize a JSON/TOML key for case- and separator-insensitive checks."""
    return key.lower().replace("_", "").replace("-", "").replace(":", "")


def _telemetry_mapping_state(data: dict[str, Any], depth: int = 0) -> tuple[bool, bool]:
    """Return ``(all_allowed, has_identity)`` for a parsed telemetry mapping."""
    if not data or depth > _TELEMETRY_MAX_DEPTH:
        return False, False
    has_identity = False
    for raw_key, value in data.items():
        if not isinstance(raw_key, str):
            return False, False
        key = _norm_telemetry_key(raw_key)
        if key not in _TELEMETRY_IDENTITY_KEYS and key not in _TELEMETRY_META_KEYS:
            return False, False
        if isinstance(value, dict):
            ok, sub_identity = _telemetry_mapping_state(value, depth + 1)
            if not ok:
                return False, False
            if sub_identity:
                has_identity = True
        elif isinstance(value, (str, int, float, bool)) or value is None:
            if key in _TELEMETRY_IDENTITY_KEYS:
                has_identity = True
        else:
            return False, False
    return True, has_identity


def _telemetry_content_reason(path: str, text: str) -> str:
    """Reason when a small JSON/TOML file holds only telemetry/machine-ID keys."""
    if len(text) > _TELEMETRY_CONTENT_MAX_BYTES:
        return ""
    stripped = text.lstrip()
    if not stripped:
        return ""
    parsed: Any = None
    if stripped.startswith("{"):
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            return ""
    elif tomllib is not None and path.lower().endswith(".toml"):
        try:
            parsed = tomllib.loads(text)
        except ValueError:
            return ""
    else:
        return ""
    if not isinstance(parsed, dict):
        return ""
    ok, has_identity = _telemetry_mapping_state(parsed)
    if ok and has_identity:
        return TELEMETRY_REASON
    return ""


def _candidate_text(path: str, limit: int) -> tuple[str, str]:
    """Bounded read of one candidate file: ``(text, state)``.

    ``state`` is ``_TEXT_OK`` (valid UTF-8 within the limit), ``_TEXT_LARGE``
    (more than ``limit`` bytes) or ``_TEXT_BINARY`` (unreadable, NUL bytes or
    invalid UTF-8). ``text`` is always the decoded head, so a secret in the
    readable bytes is found even when the file is binary or oversized.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return "", _TEXT_BINARY
    try:
        raw = os.read(fd, limit + 1)
    except OSError:
        return "", _TEXT_BINARY
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    if len(raw) > limit:
        return raw[:limit].decode("utf-8", "replace"), _TEXT_LARGE
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", "replace"), _TEXT_BINARY
    if b"\x00" in raw:
        return text, _TEXT_BINARY
    return text, _TEXT_OK


def _secret_rule(text: str) -> str:
    """First ``SECRET_RULES`` name matching ``text`` (never the value)."""
    for rule, pattern in SECRET_RULES:
        if _rule_matches(rule, pattern, text):
            return rule
    return ""


def _owner_only_mode(path: str) -> int:
    """Permission bits when only the owner can read ``path``, else ``0``.

    Git records just the executable bit, so stowing an owner-only file and
    publishing it would widen who can read it. ``0`` means "nothing to say":
    group or other read is allowed, or the path is not a regular file.
    """
    try:
        info = os.stat(path)
    except OSError:
        return 0
    if not stat.S_ISREG(info.st_mode):
        return 0
    if info.st_mode & (stat.S_IRGRP | stat.S_IROTH):
        return 0
    return stat.S_IMODE(info.st_mode)


def _project_unit_reason(path: str, text: str) -> str:
    """Reason when a user unit runs (or triggers) a script in ``~/Projects``.

    A ``.service`` is judged from its own ``ExecStart``; a ``.timer`` or
    ``.path`` unit has none, so it is judged from the service of the same name
    next to it — the unit it triggers when it names no ``Unit=``. Anything else
    (a normal system unit, ``%h/.local/bin``) stays untouched.
    """
    name = os.path.basename(path)
    if name.endswith(".service"):
        return PROJECT_UNIT_REASON if _PROJECT_EXEC.search(text) else ""
    if name.endswith(".timer") or name.endswith(".path"):
        service = os.path.join(os.path.dirname(path), name.rsplit(".", 1)[0] + ".service")
        service_text, _state = _candidate_text(service, VERDICT_FILE_MAX_BYTES)
        return PROJECT_TRIGGER_REASON if _PROJECT_EXEC.search(service_text) else ""
    return ""


def _system_copy_path(path: str) -> str:
    """System path whose packaged file a user copy under HOME mirrors, else ``""``.

    Only a direct child of a known root counts: a file nested deeper is not the
    packaged unit itself, so it keeps its normal verdict.
    """
    home = os.path.normpath(_home_dir())
    norm = os.path.normpath(path)
    if not _under(norm, home):
        return ""
    rel = os.path.relpath(norm, home)
    for home_rel, system_dir in _SYSTEM_COPY_ROOTS:
        prefix = home_rel + os.sep
        if not rel.startswith(prefix):
            continue
        name = rel[len(prefix):]
        if not name or os.sep in name:
            return ""
        return os.path.join(system_dir, name)
    return ""


def _same_file_bytes(first: str, second: str) -> bool:
    """True when both paths are regular files with identical bytes.

    Size is the real early exit; equal-size files are then compared in 64 KiB
    chunks and stop at the first differing chunk.
    """
    try:
        first_stat = os.stat(first)
        second_stat = os.stat(second)
    except OSError:
        return False
    if not stat.S_ISREG(first_stat.st_mode) or not stat.S_ISREG(second_stat.st_mode):
        return False
    if first_stat.st_size != second_stat.st_size:
        return False
    try:
        with open(first, "rb") as left, open(second, "rb") as right:
            while True:
                chunk = left.read(_SYSTEM_COPY_CHUNK)
                if chunk != right.read(_SYSTEM_COPY_CHUNK):
                    return False
                if not chunk:
                    return True
    except OSError:
        return False


def _parse_package_owner(text: str) -> str:
    """Package name from ``pacman -Qo`` output, else ``""``."""
    match = re.search(r" is owned by (\S+) ", text)
    return match.group(1) if match else ""


def _package_owner(path: str) -> str:
    """Package that owns ``path`` when ``pacman`` can say; never sudo."""
    if not shutil.which("pacman"):
        return ""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    try:
        result = subprocess.run(
            ["pacman", "-Qo", path],
            capture_output=True,
            text=True,
            timeout=_PACKAGE_OWNER_TIMEOUT,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if result.returncode != 0:
        return ""
    return _parse_package_owner(result.stdout)


def _packaged_file_reason(path: str) -> str:
    """Reason when ``path`` links to or copies the packaged system file.

    A symlink to the packaged file already tracks it, so it is not described as
    a copy that freezes updates. A link to another file keeps the baseline
    ignore when its bytes are identical, with a reason that does not claim
    package updates bypass it.
    """
    system_path = _system_copy_path(path)
    if not system_path:
        return ""
    if os.path.islink(path):
        try:
            if os.path.samefile(path, system_path):
                return PACKAGED_LINK_REASON
        except OSError:
            return ""
        return IDENTICAL_LINK_REASON if _same_file_bytes(path, system_path) else ""
    if not _same_file_bytes(path, system_path):
        return ""
    package = _package_owner(system_path)
    if package:
        return _cap_line("Same as " + package + " file; package updates bypass it")
    return "Same as a packaged file; package updates bypass it"


# Omarchy's own defaults live in `$OMARCHY_PATH/config/<name>` (packaged under
# `/usr/share/omarchy/config`). A user copy that matches the default byte for
# byte is not config to adopt: `omarchy refresh` restores it. A default a plugin
# rewrites belongs to that plugin, and one the owner edited is only a doubt.
# Only direct children of `~/.config` are compared, exactly like the packaged
# copy rule above.
_OMARCHY_DEFAULT_ROOT = "/usr/share/omarchy"
OMARCHY_DEFAULT_REASON = "Same as Omarchy's default; omarchy refresh restores it"
OMARCHY_EDITED_REASON = "Omarchy default with your edits; check before stowing"
_OMARCHY_PLUGIN_REASON_HEAD = "Written by "
_OMARCHY_PLUGIN_REASON_TAIL = "; let the plugin own it"
_OMARCHY_PLUGINS_ROOT = os.path.join(".config", "omarchy", "plugins")
# Whole-tree sync tools quote every config they carry; they never decide that a
# specific default belongs to them.
_OMARCHY_SYNC_PLUGINS = frozenset({"pwnsxb.stow-sync", "gladimdim.config-sync"})
_OMARCHY_PLUGIN_CODE_SUFFIXES = (".py", ".sh", ".js", ".qml")
_OMARCHY_PLUGIN_CODE_DIRS = ("bin", "lib")
_OMARCHY_PLUGIN_SKIP_DIRS = frozenset({".git", "node_modules", "tests", "test", "docs"})
_OMARCHY_PLUGIN_SCAN_LIMIT = 4000
_OMARCHY_PLUGIN_FILE_MAX_BYTES = 2 * 1024 * 1024
# The narrow target forms a plugin may use for a config file. The literal path
# is matched anywhere in the file; the piecewise and `os.path.join` forms only
# pair a name with a file, never a bare folder.
_OMARCHY_PLUGIN_PATH_RE = re.compile(
    r"(?:\.config|XDG_CONFIG_HOME)[/\\]([A-Za-z0-9._@+-]+)[/\\]([A-Za-z0-9._@+-]+)"
)
_OMARCHY_PLUGIN_PIECE_RE = re.compile(
    r"""/\s*["']([A-Za-z0-9._@+-]+)["']\s*/\s*["']([A-Za-z0-9._@+-]+)["']"""
)
_OMARCHY_PLUGIN_JOIN_RE = re.compile(r"os\.path\.join\(([^)\n]*)\)")
_OMARCHY_PLUGIN_QUOTED_RE = re.compile(r"""["']([^"']+)["']""")
# A line that only tells the owner where a config lives does not write it: a
# printed path inside these calls is a message, not a target.
_OMARCHY_PRINT_CALL = re.compile(r"\b(?:echo|printf|say|print|console\.log|notify)\b")


def _omarchy_config_root() -> str:
    """``$OMARCHY_PATH/config`` when it is a real directory, else ``""``.

    Read at call time, never at import. An empty value falls back to the
    packaged path; a relative path or a missing directory turns the whole
    feature off, so today's verdicts stay.
    """
    base = os.environ.get("OMARCHY_PATH") or _OMARCHY_DEFAULT_ROOT
    if not os.path.isabs(base):
        return ""
    root = os.path.join(base, "config")
    return root if os.path.isdir(root) else ""


def _omarchy_counterpart(path: str) -> str:
    """Omarchy default a direct ``~/.config`` child mirrors, else ``""``.

    Only a top-level candidate counts, and the kinds must match: a file maps to
    a file, a folder to a folder. A symlink candidate never has a counterpart.
    """
    root = _omarchy_config_root()
    if not root:
        return ""
    home = os.path.normpath(_home_dir())
    norm = os.path.normpath(path)
    if os.path.dirname(norm) != os.path.join(home, ".config"):
        return ""
    if os.path.islink(norm):
        return ""
    other = os.path.join(root, os.path.basename(norm))
    if os.path.isdir(norm):
        return other if os.path.isdir(other) else ""
    if os.path.isfile(norm):
        return other if os.path.isfile(other) else ""
    return ""


def _omarchy_tree_files(root: str) -> dict[str, str] | None:
    """Relative path → full path for every regular file under ``root``.

    Symlinks are skipped, and ``None`` means the walk hit a bound or could not
    read something, so the caller falls through to today's verdict.
    """
    files: dict[str, str] = {}
    entries = 0
    unreadable = False

    def _onerror(_exc: OSError) -> None:
        nonlocal unreadable
        unreadable = True

    for dirpath, dirnames, filenames in os.walk(root, onerror=_onerror):
        dirnames.sort()
        entries += len(dirnames) + len(filenames)
        if entries > VERDICT_DIR_MAX_ENTRIES:
            return None
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            files[os.path.relpath(full, root)] = full
    if unreadable:
        return None
    return files


def _omarchy_identical(path: str, counterpart: str) -> bool | None:
    """True when the candidate mirrors the default byte for byte.

    ``None`` means the comparison hit a bound and is unknown, so the caller
    keeps today's verdict instead of guessing.
    """
    if not os.path.isdir(path):
        return _same_file_bytes(path, counterpart)
    left = _omarchy_tree_files(path)
    right = _omarchy_tree_files(counterpart)
    if left is None or right is None:
        return None
    if set(left) != set(right):
        return False
    for rel, full in left.items():
        if not _same_file_bytes(full, right[rel]):
            return False
    return True


def _omarchy_dir_secret(path: str) -> str | None:
    """Secret reason inside a candidate folder, bounded; ``None`` is unknown.

    The same walk bounds and symlink rule as ``_directory_verdict``, so a secret
    deeper in the tree still wins over the default rules. ``None`` means a bound
    was hit, and the caller falls through to today's full verdict.
    """
    entries = 0
    read_bytes = 0
    for dirpath, dirnames, filenames in os.walk(path, onerror=lambda _exc: None):
        dirnames.sort()
        entries += len(dirnames) + len(filenames)
        if entries > VERDICT_DIR_MAX_ENTRIES:
            return None
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                return None
            if read_bytes + min(size, VERDICT_FILE_MAX_BYTES) > VERDICT_DIR_MAX_BYTES:
                return None
            read_bytes += min(size, VERDICT_FILE_MAX_BYTES)
            text, _state = _candidate_text(full, VERDICT_FILE_MAX_BYTES)
            rule = _secret_rule(text)
            if rule:
                return _secret_reason(rule, full)
    return ""


def _plugin_code_file(rel: str) -> bool:
    """True for a plugin file whose text may name a config target."""
    name = os.path.basename(rel)
    if name.endswith(_OMARCHY_PLUGIN_CODE_SUFFIXES):
        return True
    if os.path.splitext(name)[1]:
        return False
    parts = rel.split(os.sep)
    return len(parts) > 1 and parts[0] in _OMARCHY_PLUGIN_CODE_DIRS


def _plugin_code_files(plugin_dir: str):
    """Code files inside one plugin, skipping docs, tests and vendor trees."""
    for dirpath, dirnames, filenames in os.walk(plugin_dir, onerror=lambda _exc: None):
        dirnames[:] = sorted(d for d in dirnames if d not in _OMARCHY_PLUGIN_SKIP_DIRS)
        for name in sorted(filenames):
            if name.startswith("README") or name.endswith(".md"):
                continue
            full = os.path.join(dirpath, name)
            if _plugin_code_file(os.path.relpath(full, plugin_dir)):
                yield full


def _inside_printed_message(text: str, index: int) -> bool:
    """True when ``index`` sits inside a print-like call on its own line."""
    start = text.rfind("\n", 0, index) + 1
    return bool(_OMARCHY_PRINT_CALL.search(text[start:index]))


def _plugin_targets(text: str) -> set[str]:
    """``<name>/<file>`` pairs a plugin's code writes a config to.

    A path a plugin only prints (an ``echo``, ``printf``, ``say``, ``print``,
    ``console.log`` or ``notify`` message) is not a write: an installer that
    tells the owner where a config lives does not own that config.
    """
    keys: set[str] = set()
    for pattern in (_OMARCHY_PLUGIN_PATH_RE, _OMARCHY_PLUGIN_PIECE_RE):
        for match in pattern.finditer(text):
            if _inside_printed_message(text, match.start()):
                continue
            keys.add(match.group(1) + "/" + match.group(2))
    for match in _OMARCHY_PLUGIN_JOIN_RE.finditer(text):
        if _inside_printed_message(text, match.start()):
            continue
        args = _OMARCHY_PLUGIN_QUOTED_RE.findall(match.group(1))
        if len(args) >= 2:
            keys.add(args[-2] + "/" + args[-1])
    return keys


def _plugin_display_name(plugin_dir: str, fallback: str) -> str:
    """Plugin name from its manifest, else the directory name, no controls."""
    try:
        with open(os.path.join(plugin_dir, "manifest.json"), "rb") as handle:
            data = json.loads(handle.read(VERDICT_FILE_MAX_BYTES).decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return fallback
    name = data.get("name") if isinstance(data, dict) else None
    if not isinstance(name, str):
        return fallback
    clean = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()
    return clean or fallback


def _plugin_writer_index() -> dict[str, str]:
    """Every config target installed plugins name, mapped to the plugin.

    Built in memory, once per ``annotate_verdicts`` call, and only when a
    candidate needs it. Bounded and read-only.
    """
    home = os.path.normpath(_home_dir())
    root = os.path.join(home, _OMARCHY_PLUGINS_ROOT)
    index: dict[str, str] = {}
    try:
        plugins = sorted(os.listdir(root))
    except OSError:
        return index
    scanned = 0
    for plugin in plugins:
        if plugin in _OMARCHY_SYNC_PLUGINS:
            continue
        plugin_dir = os.path.join(root, plugin)
        if not os.path.isdir(plugin_dir):
            continue
        display = _plugin_display_name(plugin_dir, plugin)
        for code in _plugin_code_files(plugin_dir):
            if scanned >= _OMARCHY_PLUGIN_SCAN_LIMIT:
                return index
            try:
                if os.path.getsize(code) > _OMARCHY_PLUGIN_FILE_MAX_BYTES:
                    continue
                with open(code, "rb") as handle:
                    text = handle.read().decode("utf-8", "replace")
            except OSError:
                continue
            scanned += 1
            for key in _plugin_targets(text):
                index.setdefault(key, display)
    return index


def _plugin_writer_reason(name: str) -> str:
    """Reason naming the plugin; the conclusion always survives the cap."""
    room = (
        MAX_REASON_CHARS
        - len(_OMARCHY_PLUGIN_REASON_HEAD)
        - len(_OMARCHY_PLUGIN_REASON_TAIL)
    )
    if len(name) > room:
        name = name[: max(1, room - 1)].rstrip(" .-+_") + "\u2026"
    return _OMARCHY_PLUGIN_REASON_HEAD + name + _OMARCHY_PLUGIN_REASON_TAIL


def _omarchy_differing_files(path: str, counterpart: str) -> list[str] | None:
    """Candidate files that differ from the default or have no counterpart.

    Relative paths, sorted for a stable reason. ``None`` means the walk hit a
    bound, so the caller keeps today's verdict.
    """
    left = _omarchy_tree_files(path)
    right = _omarchy_tree_files(counterpart)
    if left is None or right is None:
        return None
    differing: list[str] = []
    for rel, full in left.items():
        other = right.get(rel)
        if other is None or not _same_file_bytes(full, other):
            differing.append(rel)
    return sorted(differing)


def _omarchy_plugin_writer(
    path: str,
    files: list[str],
    index: dict[str, str],
) -> str:
    """Reason when a plugin names every one of ``files``, else ``""``.

    Ownership is all-or-nothing: one changed file no plugin names keeps the
    candidate a review, so a plugin that mentions a single file can never hide
    the rest of an owner's config (the live hypr case). Only top-level files
    match the narrow ``<name>/<file>`` forms.
    """
    if not index or not files:
        return ""
    name = os.path.basename(os.path.normpath(path))
    owner = ""
    for rel in files:
        if os.sep in rel or "/" in rel:
            return ""
        plugin = index.get(name + "/" + rel)
        if not plugin:
            return ""
        if not owner:
            owner = plugin
    return _plugin_writer_reason(owner)


def _omarchy_default_verdict(
    path: str,
    writers: dict[str, str] | None = None,
) -> tuple[str, str] | None:
    """Verdict for a candidate that mirrors an Omarchy default, else ``None``.

    Order: a secret anywhere is ``never``; a byte-identical default is
    ``ignore``; a default whose every changed file is named by installed
    plugins is ``ignore``; any other default is ``review`` (edited, or
    produced by something else). ``None`` means "no counterpart" or "a bound
    was hit", so today's verdict applies.
    """
    counterpart = _omarchy_counterpart(path)
    if not counterpart:
        return None
    if os.path.isdir(path):
        secret = _omarchy_dir_secret(path)
        if secret is None:
            return None
        if secret:
            return VERDICT_NEVER, secret
    identical = _omarchy_identical(path, counterpart)
    if identical is None:
        return None
    if identical:
        return VERDICT_IGNORE, OMARCHY_DEFAULT_REASON
    index = writers if writers is not None else _plugin_writer_index()
    if os.path.isdir(path):
        differing = _omarchy_differing_files(path, counterpart)
        if differing is None:
            return None
        reason = _omarchy_plugin_writer(path, differing, index)
        if reason:
            return VERDICT_IGNORE, reason
    return VERDICT_REVIEW, OMARCHY_EDITED_REASON


def _omarchy_writers_for(candidates: list[dict[str, Any]]) -> dict[str, str] | None:
    """Writer index for one ``annotate_verdicts`` call, built at most once.

    Only a candidate that has a counterpart and differs can need it, so a run
    that touches no edited default never reads a plugin.
    """
    for candidate in candidates:
        if candidate.get("known"):
            continue
        path = os.path.normpath(expand_path(str(candidate.get("path", ""))))
        counterpart = _omarchy_counterpart(path)
        if not counterpart:
            continue
        if _omarchy_identical(path, counterpart) is False:
            return _plugin_writer_index()
    return None


def _tool_env_tool(text: str) -> str:
    """Tool name when ``text`` holds a path into a tool-managed environment."""
    for fragment, tool in _TOOL_ENV_FRAGMENTS:
        if fragment in text:
            return tool
    return ""


def _upload_reason(path: str, text: str) -> str:
    """Specific reason for one uploadable text file.

    Names the file and describes what the bytes actually show (sections,
    JSON with comments, a script), then states the only check that ran. Two
    different files therefore never share a generic line.
    """
    return _compose_reason(os.path.basename(path), _describe_text(text))


def _has_comment(text: str) -> bool:
    """True when one of the owner's comment markers starts a line."""
    for line in text.splitlines():
        if line.strip().startswith(_COMMENT_MARKERS):
            return True
    return False


def _text_sections(text: str) -> list[str]:
    """Bracketed section names at the start of a line, in file order."""
    sections: list[str] = []
    for line in text.splitlines():
        match = _TOML_SECTION.match(line)
        if not match:
            continue
        name = match.group(1).strip()
        if name and name not in sections:
            sections.append(name)
    return sections


def _describe_text(text: str) -> str:
    """What the bytes show, in a few plain words (never a guess)."""
    if text.startswith("#!"):
        return "a script you can edit"
    sections = _text_sections(text)
    if sections:
        if len(sections) <= 3:
            return ", ".join(sections)
        return str(len(sections)) + " sections"
    if text.lstrip()[:1] in ("{", "["):
        if _has_comment(text):
            return "JSON with your own comments"
        return "JSON settings you can edit"
    if _has_comment(text):
        return "settings with your own comments"
    return "text settings you can edit"


def _truncate(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` characters, at a word boundary.

    The ellipsis is part of the budget, so the result never exceeds ``limit``
    (the panel row must stay one line).
    """
    if len(text) <= limit:
        return text
    room = max(1, limit - 1)
    cut = text[:room].rsplit(" ", 1)[0].rstrip(" ,;:")
    return (cut or text[:room]) + "\u2026"


def _cap_line(text: str) -> str:
    """One bounded line for a reason built from a path name."""
    return _truncate(text, MAX_REASON_CHARS)


def _named_line(name: str, detail: str, note: str) -> str:
    """One bounded line: ``name: detail<note>``.

    The detail is cut at a word boundary when it does not fit, and the fixed
    note always survives, so a reason never loses its conclusion. A name too
    long to leave room for the detail is dropped: the row already shows the
    path.
    """
    head = name + ": " if name else ""
    budget = MAX_REASON_CHARS - len(head) - len(note)
    if budget < 12:
        head = ""  # the name alone would eat the detail
        budget = MAX_REASON_CHARS - len(note)
    return head + _truncate(detail, budget) + note


def _compose_reason(name: str, detail: str) -> str:
    """One bounded line: ``name: detail; <check note>``.

    The detail is cut at a word boundary when it does not fit, and the check
    note always survives, so a reason never lies about what was checked.
    """
    return _named_line(name, detail, "; " + NO_SECRET_NOTE)


def _group_upload_reason(names: list[str]) -> str:
    """Reason for a directory of several text files: name what is inside."""
    shown = ", ".join(names[:2])
    rest = len(names) - 2
    if rest > 0:
        shown += " and " + str(rest) + " more"
    return _compose_reason("", shown + " (" + str(len(names)) + " text files)")


def _mixed_dir_reason(text_names: list[str], ignored_names: list[str]) -> str:
    """Reason for a folder holding uploadable text plus ignored entries.

    ``ignored_names`` covers every ignore-class entry (history, caches, logs,
    databases, generated launchers), not only personal history. Adopting the
    directory copies all of them, so the reason names both sides and says the
    ignored files are not config.
    """
    shown = ", ".join(text_names[:2])
    if len(text_names) > 2:
        shown += " +" + str(len(text_names) - 2)
    if len(ignored_names) == 1:
        tail = ignored_names[0] + " is not config"
    else:
        tail = str(len(ignored_names)) + " state files are not config"
    return _cap_line(shown + "; " + tail)


def _file_verdict(
    path: str,
    writers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Verdict for one regular file: a plain file candidate or a walk entry.

    Order, first match wins: a secret in the readable bytes is ``never`` — even
    when the file is binary or oversized, only the head beyond the read bound is
    unseen; a tool-generated launcher (a tool-env shebang or a shim marker), a
    machine-state name, a byte-identical copy of a packaged system file, or a
    copy of an Omarchy default (identical, or whose every changed file a plugin
    owns) is ``ignore``;
    readable text nobody but the owner can read, a unit bound to a project, or an
    edited Omarchy default is ``review``; readable text with no machine-specific
    path is ``upload``; anything binary, oversized or referring to this
    machine's tool installs is ``review``. A private file's own reason wins over
    the edited-default review only: an identical default already returned its
    ``ignore``, so that baseline stays. A machine-state name still decides when
    the content is not readable text: a real SQLite file is binary, and its name
    already says machine state.
    """
    text, state = _candidate_text(path, VERDICT_FILE_MAX_BYTES)
    rule = _secret_rule(text)
    if rule:
        return VERDICT_NEVER, _secret_reason(rule, path)
    if state == _TEXT_OK:
        shim_tool = _shim_marker_tool(text)
        if shim_tool:
            return VERDICT_IGNORE, _shim_reason(shim_tool)
        if text.startswith("#!"):
            tool = _tool_env_tool(text.split("\n", 1)[0])
            if tool:
                return VERDICT_IGNORE, _launcher_reason(tool)
        launcher_tool = _installer_launcher_tool(path, text)
        if launcher_tool:
            return VERDICT_IGNORE, _launcher_reason(launcher_tool)
        state_reason, _personal = _state_classification(path)
        if state_reason:
            return VERDICT_IGNORE, state_reason
        telemetry_reason = _telemetry_content_reason(path, text)
        if telemetry_reason:
            return VERDICT_IGNORE, telemetry_reason
        if _tool_env_tool(text):
            return VERDICT_IGNORE, TOOL_PATH_REASON
        omarchy = _omarchy_default_verdict(path, writers)
        if omarchy is not None and omarchy[0] != VERDICT_REVIEW:
            return omarchy
        copy_reason = _packaged_file_reason(path)
        if copy_reason:
            return VERDICT_IGNORE, copy_reason
        private = _owner_only_mode(path)
        if private:
            # Only an edited default loses here: an identical default already
            # returned its ignore above, so the baseline state never changes.
            return VERDICT_REVIEW, _private_file_reason(path, private)
        if omarchy is not None:
            return omarchy
        unit_reason = _project_unit_reason(path, text)
        if unit_reason:
            return VERDICT_REVIEW, unit_reason
        return VERDICT_UPLOAD, _upload_reason(path, text)
    state_reason, _personal = _state_classification(path)
    if state_reason:
        return VERDICT_IGNORE, state_reason
    if state == _TEXT_LARGE:
        return VERDICT_REVIEW, LARGE_REASON
    return VERDICT_REVIEW, BINARY_REASON


def _directory_verdict(path: str) -> tuple[str, str]:
    """Verdict for a directory candidate, from a bounded walk of its files.

    A secret anywhere is ``never``. Every file machine state (logs, caches,
    histories, generated launchers) is ``ignore``, and a folder that held only
    personal app history/state says so instead of the generic machine-state
    line. All readable text is ``upload``. Anything else — a mix, a binary, an
    entry the walk cannot open, or a tree past a bound — is ``review`` so the
    owner decides (a borderline case is never silently hidden).
    """
    unreadable = False

    def _onerror(_exc: OSError) -> None:
        nonlocal unreadable
        unreadable = True

    root_is_telemetry = _telemetry_dir_reason(path) != ""
    entries = 0
    state_files = 0
    telemetry_files = 0
    personal_files = 0
    text_names: list[str] = []
    text_reasons: list[str] = []
    dir_names: list[str] = []
    ignored_names: list[str] = []
    state_dirs = 0
    read_bytes = 0

    def _count_state(name: str, personal: bool) -> None:
        """Count one ignored entry once, and mark it when it is personal state."""
        nonlocal state_files, personal_files
        state_files += 1
        ignored_names.append(name)
        if personal:
            personal_files += 1

    for dirpath, dirnames, filenames in os.walk(path, onerror=_onerror):
        dirnames.sort()
        # Every entry counts toward the bound, directories and symlinks too, so
        # a tree of empty directories cannot outrun the walk.
        entries += len(dirnames) + len(filenames)
        if entries > VERDICT_DIR_MAX_ENTRIES:
            return VERDICT_REVIEW, DIR_LARGE_REASON
        for name in dirnames:
            dir_names.append(name)
            if _machine_state_reason(os.path.join(dirpath, name)):
                state_dirs += 1
        # A machine-state or telemetry directory name decides for everything
        # inside it; a secret still wins over the name.
        in_telemetry = root_is_telemetry or _telemetry_dir_reason(dirpath) != ""
        dir_state_reason, in_personal = _state_classification(dirpath)
        in_state = bool(dir_state_reason)
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue  # a stowed link never decides the verdict
            try:
                size = os.path.getsize(full)
            except OSError:
                return VERDICT_REVIEW, BINARY_REASON
            if read_bytes + min(size, VERDICT_FILE_MAX_BYTES) > VERDICT_DIR_MAX_BYTES:
                return VERDICT_REVIEW, DIR_LARGE_REASON
            read_bytes += min(size, VERDICT_FILE_MAX_BYTES)
            verdict, reason = _file_verdict(full)
            if verdict == VERDICT_NEVER:
                return VERDICT_NEVER, reason
            personal = in_personal or (
                verdict == VERDICT_IGNORE and _state_classification(full)[1]
            )
            if in_telemetry:
                _count_state(name, False)
                telemetry_files += 1
            elif in_state:
                _count_state(name, personal)
            elif verdict == VERDICT_IGNORE:
                _count_state(name, personal)
                if reason == TELEMETRY_REASON:
                    telemetry_files += 1
            elif verdict == VERDICT_REVIEW:
                return VERDICT_REVIEW, reason
            else:
                text_names.append(name)
                text_reasons.append(reason)
    if unreadable:
        return VERDICT_REVIEW, DIR_UNREADABLE_REASON
    if not text_reasons and state_files == 0:
        # Nothing to adopt: the walk found no file at all. An empty folder, or
        # one holding only empty folders, asks the owner nothing, so it is
        # ignored with a reason that names what was found.
        if entries == 0:
            return VERDICT_IGNORE, DIR_EMPTY_REASON
        if dir_names and state_dirs == len(dir_names):
            if len(dir_names) == 1:
                return VERDICT_IGNORE, _cap_line(
                    dir_names[0] + ": empty folder; nothing to keep"
                )
            return VERDICT_IGNORE, _cap_line(
                str(len(dir_names)) + " empty machine-state folders; nothing to keep"
            )
        return VERDICT_IGNORE, DIR_EMPTY_FOLDERS_REASON
    if not text_reasons:
        if telemetry_files == state_files:
            return VERDICT_IGNORE, TELEMETRY_REASON
        if personal_files == state_files:
            return VERDICT_IGNORE, DIR_HISTORY_REASON
        return VERDICT_IGNORE, DIR_STATE_REASON
    if state_files > 0:
        return VERDICT_REVIEW, _mixed_dir_reason(text_names, ignored_names)
    # The reason comes from what is inside: one file keeps its own specific
    # reason, several are named so the owner sees what would be adopted.
    if len(text_reasons) == 1:
        return VERDICT_UPLOAD, text_reasons[0]
    return VERDICT_UPLOAD, _group_upload_reason(text_names)


def candidate_verdict(
    path: str,
    writers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Deterministic ``(verdict, reason)`` for one candidate path.

    ``path`` must already be expanded (``~`` resolved), which is what
    :func:`annotate_verdicts` does for the candidate list. A credential store or
    a secret inside the content is ``never``; tool-generated files, machine
    state, app history, byte-identical copies of packaged system files and
    Omarchy defaults nobody edited are ``ignore``; a file only its owner can
    read, a unit bound to a project, or an edited Omarchy default is ``review``;
    a small text config with no machine-specific path is ``upload``; everything
    else is ``review`` (the owner decides). ``writers`` is the plugin index a
    caller already built; ``None`` builds it on demand.
    """
    if _is_credential_candidate(path):
        return VERDICT_NEVER, NEVER_CREDENTIAL_REASON
    if os.path.isdir(path):
        omarchy = _omarchy_default_verdict(path, writers)
        if omarchy is not None:
            if omarchy[0] != VERDICT_REVIEW:
                return omarchy
            # An edited default is a review, never an upload; a private file's
            # own reason outranks the edited-default line.
            verdict, reason = _directory_verdict(path)
            if verdict == VERDICT_REVIEW and PRIVATE_FILE_MARKER in reason:
                return verdict, reason
            return omarchy
        return _directory_verdict(path)
    return _file_verdict(path, writers)


def annotate_verdicts(
    candidates: list[dict[str, Any]],
    config_sync_owned: set[str] | None = None,
    config_sync_pending: set[str] | None = None,
) -> None:
    """Attach ``verdict``/``reason`` to every new candidate, in place.

    Candidates already in the baseline are not judged — the panel never lists
    them — but one config-sync owns still reports :data:`CONFIG_SYNC_REASON`
    (or :data:`CONFIG_SYNC_PENDING_REASON` when owned only via the local helper
    scan before config-sync has committed it): dropping a now-redundant ignore
    entry must not turn its verdict back into an empty string (the machine's
    baseline keeps a path it saw on a first run). Every other known candidate
    carries empty strings, so every candidate keeps the same keys. A path
    config-sync already owns is ``ignore`` with :data:`CONFIG_SYNC_REASON` (or
    :data:`CONFIG_SYNC_PENDING_REASON` for a pending local helper), unless the
    file itself matched a secret: a secret is ``never`` and ownership never
    lowers that. ``None`` means config-sync is absent and every verdict stays
    exactly as before.
    """
    pending = config_sync_pending or set()
    writers = _omarchy_writers_for(candidates)
    for candidate in candidates:
        path = expand_path(str(candidate.get("path", "")))
        norm = os.path.normpath(path)
        cs_reason = CONFIG_SYNC_PENDING_REASON if norm in pending else CONFIG_SYNC_REASON
        if candidate.get("known"):
            owned = config_sync_owned is not None and config_sync_owns(path, config_sync_owned)
            candidate["verdict"] = VERDICT_IGNORE if owned else ""
            candidate["reason"] = cs_reason if owned else ""
            continue
        verdict, reason = candidate_verdict(path, writers)
        if verdict != VERDICT_NEVER and config_sync_owns(path, config_sync_owned):
            verdict, reason = VERDICT_IGNORE, cs_reason
        candidate["verdict"] = verdict
        candidate["reason"] = reason


def compute_candidates(
    config: dict[str, Any],
    baseline_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Top-level candidate list from the config's ``watch`` entries.

    A plain directory contributes its direct children as ``watched``; a glob
    entry contributes each match as ``other``. Depth is always 1. Every
    candidate carries ``known`` (its path is in ``baseline_paths``).
    """
    baseline = baseline_paths or set()
    repo_reals = [
        os.path.realpath(expand_path(repo.get("path", "")))
        for repo in config.get("repos", [])
        if isinstance(repo, dict) and repo.get("path")
    ]
    ignore_patterns = [p for p in config.get("ignore", []) if isinstance(p, str)]
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in config.get("watch", []):
        if not isinstance(entry, str):
            continue
        watch_path = expand_path(entry)
        paths: list[tuple[str, str]] = []
        if _has_glob(watch_path):
            paths = [(match, "other") for match in sorted(glob.glob(watch_path))]
        else:
            if not os.path.isdir(watch_path):
                continue
            try:
                names = sorted(os.listdir(watch_path))
            except OSError:
                continue
            paths = [(os.path.join(watch_path, name), "watched") for name in names]
        for raw_path, group in paths:
            norm = os.path.normpath(raw_path)
            if norm in seen:
                continue
            seen.add(norm)
            candidate = _build_candidate(norm, group, repo_reals, ignore_patterns)
            if candidate is not None:
                candidate["known"] = candidate["path"] in baseline
                candidates.append(candidate)
    return candidates


def compute_badge(candidates: list[dict[str, Any]]) -> int:
    """Badge count: new candidates worth a look (``upload`` + ``review``).

    README section 5.3b item 4: the badge counts only ``known: false``
    candidates; credential stores are informational and never badged
    (README Unit 17/finding 94). A verdict of ``ignore``/``never`` is not
    counted either, and a candidate without a verdict (an older payload) still
    counts, so a caller that never annotated verdicts keeps the old behaviour.
    """
    count = 0
    for candidate in candidates:
        if candidate.get("known") or candidate.get("credential"):
            continue
        verdict = candidate.get("verdict")
        if verdict and verdict not in (VERDICT_UPLOAD, VERDICT_REVIEW):
            continue
        count += 1
    return count



# Bounded walk of a package's source tree so a pathological package can never
# stall ``status`` (README Unit 4d ``stowed_files``).
MAX_STOWED_FILE_SCAN = 20000


def package_file_count(repo_path: str, package: str) -> int:
    """Number of regular source files a package would link (bounded)."""
    if not package:
        return 0
    pkg_root = os.path.join(repo_path, package)
    if not os.path.isdir(pkg_root):
        return 0
    count = 0
    for dirpath, _dirnames, filenames in os.walk(pkg_root):
        for name in filenames:
            if os.path.islink(os.path.join(dirpath, name)):
                continue
            count += 1
            if count >= MAX_STOWED_FILE_SCAN:
                return count
    return count


def _git_output(repo_path: str, args: list[str], timeout: float = 20) -> str | None:
    """Run git and return decoded stdout, or ``None`` on any failure."""
    try:
        result = run_git(repo_path, args, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    if result.returncode != 0:
        return None
    return _decode(result.stdout)


# Cap on the incoming commit list (README Unit 4d overview "Incoming" group).
INCOMING_COMMITS_LIMIT = 20


def repo_info(repo_path: str, upstream: str) -> dict[str, Any]:
    """Remote URL, HEAD metadata and the bounded incoming commit list.

    All reads are read-only and best-effort: a fresh repo with no commits, or
    no origin, yields empty values rather than an error.
    """
    info: dict[str, Any] = {
        "remote_url": "",
        "head": "",
        "head_subject": "",
        "head_time": None,
        "incoming_commits": [],
    }
    remote = _git_output(repo_path, ["remote", "get-url", "origin"])
    if remote is not None:
        info["remote_url"] = sanitize_url(remote.strip())
    log = _git_output(repo_path, ["log", "-1", "--pretty=%h%x1f%s%x1f%cI"])
    if log:
        parts = log.rstrip("\n").split("\x1f")
        if len(parts) >= 3:
            info["head"] = parts[0]
            info["head_subject"] = parts[1]
            info["head_time"] = parts[2] if parts[2] else None
    if upstream:
        incoming = _git_output(
            repo_path,
            ["log", f"--max-count={INCOMING_COMMITS_LIMIT}", "--pretty=%h%x1f%s", "HEAD.." + upstream],
        )
        for line in (incoming or "").splitlines():
            if not line:
                continue
            tokens = line.split("\x1f", 1)
            if len(tokens) == 2:
                info["incoming_commits"].append({"hash": tokens[0], "subject": tokens[1]})
    return info


def _repo_status(
    repo_cfg: dict[str, Any],
    do_fetch: bool = False,
    publish_times: dict[str, str] | None = None,
    machine: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw_path = repo_cfg.get("path", "")
    path = expand_path(raw_path) if raw_path else ""
    entry: dict[str, Any] = {
        "path": to_tilde(path) if path else "",
        "exists": False,
        "branch": "",
        "upstream": "",
        "ahead": 0,
        "behind": 0,
        "state": "missing",
        "changes": [],
        "untracked": [],
        "packages": [],
        "operation": None,
        "last_fetch": None,
        "fetch_error": None,
        "remote_url": "",
        "head": "",
        "head_subject": "",
        "head_time": None,
        "incoming_commits": [],
        "stowed_packages": 0,
        "stowed_files": 0,
        "last_publish": None,
    }
    if not path or _git_dir(path) is None:
        return entry
    entry["exists"] = True
    if do_fetch:
        entry["fetch_error"], entry["last_fetch"] = _fetch_origin(path)
    try:
        status = git_status(path)
    except Exception as exc:  # noqa: BLE001 - one bad repo must not fail the command
        entry["fetch_error"] = entry["fetch_error"] or (str(exc) or "git status failed")
        entry["state"] = "missing"
        return entry
    operation = detect_operation(path)
    packages_cfg = repo_cfg.get("packages", "auto")
    if packages_cfg == "auto":
        package_names = detect_packages(path)
    elif isinstance(packages_cfg, list):
        package_names = [str(name) for name in packages_cfg]
    else:
        package_names = []
    target_dir = expand_path(repo_cfg.get("target", "~") or "~")
    entry.update(
        {
            "branch": status["branch"],
            "upstream": status["upstream"],
            "ahead": status["ahead"],
            "behind": status["behind"],
            "changes": status["changes"],
            "untracked": status["untracked"],
            "operation": operation,
            "packages": _package_entries(path, target_dir, package_names, machine),
            "state": compute_state(
                exists=True,
                operation=operation,
                detached=status["detached"],
                upstream=status["upstream"],
                ahead=status["ahead"],
                behind=status["behind"],
                changes=status["changes"],
                untracked=status["untracked"],
            ),
        }
    )
    info = repo_info(path, status["upstream"])
    healthy = [
        p
        for p in entry["packages"]
        if str(p.get("health", "ok")) == "ok" and not p.get("skipped")
    ]
    entry.update(
        {
            "remote_url": info["remote_url"],
            "head": info["head"],
            "head_subject": info["head_subject"],
            "head_time": info["head_time"],
            "incoming_commits": info["incoming_commits"],
            "stowed_packages": len(healthy),
            "stowed_files": sum(
                package_file_count(path, str(p.get("name", ""))) for p in healthy
            ),
            "last_publish": (publish_times or {}).get(os.path.normpath(path)),
        }
    )
    return entry


def compute_summary(repos: list[dict[str, Any]], badge_count: int = 0) -> dict[str, Any]:
    """Worst repo/package state plus the count of actionable items.

    ``count`` = changes + untracked + (ahead>0) + (behind>0) + pending_links +
    conflicts + dangling + badge_count (README section 5.1).
    """
    states: list[str] = []
    count = 0
    for repo in repos:
        states.append(repo.get("state", "clean"))
        count += len(repo.get("changes", []))
        count += len(repo.get("untracked", []))
        if repo.get("ahead", 0) > 0:
            count += 1
        if repo.get("behind", 0) > 0:
            count += 1
        for package in repo.get("packages", []):
            count += len(package.get("pending_links", []))
            count += len(package.get("conflicts", []))
            count += len(package.get("dangling", []))
            mapped = _HEALTH_STATE.get(package.get("health", "ok"))
            if mapped:
                states.append(mapped)
    count += badge_count
    if not states:
        return {"state": "clean", "count": count}
    worst = max(states, key=lambda state: _STATE_RANK.get(state, 0))
    return {"state": worst, "count": count}


def cmd_status(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only status for every configured repo (``--fetch`` optional).

    The only write ``status`` may do is the first-run baseline, and only to the
    plugin's own state dir (README section 5.3b item 2).
    """
    do_fetch = "--fetch" in args
    config = load_config(config_path)
    machine = _machine_overrides(config)
    state = resolve_state_dir(state_dir)
    publish_times = load_publish_times(state)
    repos = [
        _repo_status(repo_cfg, do_fetch, publish_times, machine)
        for repo_cfg in config.get("repos", [])
    ]
    candidates = compute_candidates(config)
    baseline = load_baseline(
        state,
        [candidate["path"] for candidate in candidates],
    )
    known = baseline["paths"]
    for candidate in candidates:
        candidate["known"] = candidate["path"] in known
    # Ownership is read once per command (S1/A8): one `git ls-files`, and both
    # the badge and the panel see the same verdicts.
    cs_inventory = _config_sync_inventory()
    config_sync_owned = (cs_inventory[0] | cs_inventory[1]) if cs_inventory is not None else None
    config_sync_pending = cs_inventory[1] if cs_inventory is not None else None
    annotate_verdicts(candidates, config_sync_owned, config_sync_pending)
    badge_count = compute_badge(candidates)
    notifications_sent = update_notifications(repos, state, config)
    result: dict[str, Any] = {
        "ok": True,
        "repos": repos,
        "summary": compute_summary(repos, badge_count),
        "candidates": candidates,
        "baseline_error": baseline["error"],
        "notifications_sent": notifications_sent,
    }
    # Only a broken shared section adds a key, so a config without `machines`
    # keeps today's byte-identical payload (S3).
    if machine["error"]:
        result["machine_error"] = machine["error"]
    # Read-only crossings, and only when there are any: they never reach the
    # summary, the badge or notifications (S3).
    crossings = compute_config_sync_crossings(config, repos, config_sync_owned, machine)
    if crossings:
        result["config_sync_crossings"] = crossings
    # Read-only too: media no tool backs up. Never counted, only when present.
    theme_media = compute_theme_media_uncovered(config, config_sync_owned)
    if theme_media:
        result["theme_media"] = theme_media
    # Read-only too: the same background name in both theme trees. Omarchy
    # cycles both, so neither copy is silently lost.
    collisions = compute_theme_name_collisions()
    if collisions:
        result["theme_name_collisions"] = collisions
    return result


def cmd_baseline(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Re-snapshot every current candidate as known (``--dry-run`` support)."""
    dry_run = "--dry-run" in args
    config = load_config(config_path)
    candidates = compute_candidates(config)
    paths = sorted(candidate["path"] for candidate in candidates)
    if dry_run:
        return {"ok": True, "dry_run": True, "paths": len(paths), "created": None}
    try:
        created = write_baseline(resolve_state_dir(state_dir), paths)
    except OSError as exc:
        return {"ok": False, "error": _baseline_error("baseline write failed", exc)}
    return {"ok": True, "dry_run": False, "paths": len(paths), "created": created}


def cmd_version(
    _args: list[str],
    _config_path: str | None = None,
    _state_dir: str | None = None,
) -> dict[str, Any]:
    """Report the backend version."""
    return {"ok": True, "version": VERSION}


# --------------------------------------------------------------------------
# diff (README section 5, read-only)
# --------------------------------------------------------------------------


def _cap_diff(text: str) -> tuple[str, bool]:
    """Cap a diff at ``DIFF_MAX_LINES`` or ``DIFF_MAX_BYTES``, whichever first."""
    truncated = False
    lines = text.splitlines(keepends=True)
    if len(lines) > DIFF_MAX_LINES:
        text = "".join(lines[:DIFF_MAX_LINES])
        truncated = True
    data = text.encode("utf-8")
    if len(data) > DIFF_MAX_BYTES:
        text = data[:DIFF_MAX_BYTES].decode("utf-8", "ignore")
        truncated = True
    return text, truncated


def _diff_text(repo_path: str, rel_path: str) -> tuple[str, bool]:
    """Return ``(text, truncated)`` for the unstaged diff, else the cached one."""
    result = run_git(repo_path, ["diff", "--no-color", "--", rel_path], timeout=20)
    if result.returncode != 0:
        raise CommandError(_short_error(result))
    text = _decode(result.stdout)
    if not text:
        cached = run_git(
            repo_path, ["diff", "--no-color", "--cached", "--", rel_path], timeout=20
        )
        if cached.returncode != 0:
            raise CommandError(_short_error(cached))
        text = _decode(cached.stdout)
    return _cap_diff(text)


def cmd_diff(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only diff for one repo-relative path (README section 5)."""
    config = load_config(config_path)
    repo = resolve_repo(config, opt_value(args, "--repo"))
    rel_path = validate_repo_relpath(opt_value(args, "--path"))
    text, truncated = _diff_text(repo["path"], rel_path)
    return {"ok": True, "text": text, "truncated": truncated}


# --------------------------------------------------------------------------
# Secret scan and commit (README section 6)
# --------------------------------------------------------------------------

# Named rules; the matched VALUE is never returned, only the rule/path/line.
# The order is the order `_secret_rule` tries for a verdict reason: the specific
# shapes come before the generic ones, so a Sentry DSN is not reported as an
# anonymous token URL. `scan_secrets` reports every rule a line matches.
SECRET_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}")),
    ("github-pat", re.compile(r"github_pat_[A-Za-z0-9_]{60,}")),
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("slack-token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}")),
    ("openai-key", re.compile(r"sk-[A-Za-z0-9]{32,}")),
    ("google-api-key", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    # Chat webhooks carry a credential in the path itself.
    ("discord-webhook", re.compile(r"discord(?:app)?\.com/api/webhooks/[A-Za-z0-9/_-]+")),
    ("slack-webhook", re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/_-]+")),
    (
        "teams-webhook",
        re.compile(r"(?:webhook\.office\.com|outlook\.office\.com)/webhook[A-Za-z0-9/_.-]*"),
    ),
    # A Sentry DSN carries its key in the userinfo of the URL; a cron check-in
    # carries the public key in the last path segment.
    ("sentry-dsn", re.compile(r"https?://[^@\s/]+@[^\s/]*ingest[^\s/]*sentry\.io/")),
    (
        "sentry-checkin",
        re.compile(r"https?://[^\s/]*sentry\.io/api/[^/\s]+/cron/[^/\s]+/[^\s/]+"),
    ),
    # Any URL that carries credentials in its userinfo: `user:password@` or a
    # long opaque token before the host (`https://<token>@host`).
    ("url-credentials", re.compile(r"https?://[^\s/:@'\"]+:[^\s/@'\"]+@[^\s/'\"]+")),
    (
        "url-token",
        re.compile(r"https?://[A-Za-z0-9._~%+-]{16,}@[A-Za-z0-9-]+\.[A-Za-z]{2,}"),
    ),
    # An env-style name that says secret, whatever the value looks like. Only a
    # live assignment counts: `KEYMAP=`, `KEYBOARD=` and a commented-out line do
    # not match, and neither does an empty value.
    (
        "secret-setting",
        re.compile(
            r"(?im)^[ \t]*(?:export[ \t]+)?[A-Za-z0-9_]+_"
            r"(?:WEBHOOK|DSN|TOKEN|SECRET|KEY|PASSWORD)"
            r"[ \t]*=[ \t]*['\"]?[^\s'\"#]"
        ),
    ),
    (
        "assignment",
        re.compile(
            # A value on the same line, or — for a YAML-style `key:` — on the
            # line below it, where a hand-edited value lives (base64 padding
            # and `user:pass` included). Only the colon form continues onto
            # the next line: an env-style `SOMETHING_TOKEN=` is empty, and
            # must not borrow the next setting's name as its value.
            r"(?i)(password|passwd|secret|token|api[_-]?key)(?:"
            r"[ \t]*[:=][ \t]*['\"]?[^'\"\s]{8,}"
            r"|[ \t]*:[ \t]*(?:\r?\n[ \t]*)+['\"]?[^'\"\s]{8,})"
        ),
    ),
]


# The freedesktop D-Bus namespace. Its interface names are reverse-DNS
# CamelCase names such as `org.freedesktop.impl.portal.Secret`, which read like
# a setting but name an interface.
_DBUS_FREEDESKTOP = "org.freedesktop."


def _assignment_is_real(text: str, match: re.Match[str]) -> bool:
    """False when the matched keyword ends a freedesktop D-Bus interface name.

    Only that shape is exempt: a namespaced setting such as
    `com.example.service.secret=` or `spring.datasource.password=` is still a
    secret, and so is a single dotted key (`app.secret=`).
    """
    start = match.start()
    if start == 0 or text[start - 1] != "." or not text[start].isupper():
        return True
    index = start - 1
    while index >= 0 and (text[index].isalnum() or text[index] in "._-"):
        index -= 1
    return not text[index + 1 : start - 1].startswith(_DBUS_FREEDESKTOP)


def _rule_matches(rule: str, pattern: re.Pattern[str], text: str) -> bool:
    """True when ``rule`` really matches ``text``."""
    if rule != "assignment":
        return pattern.search(text) is not None
    for match in pattern.finditer(text):
        if _assignment_is_real(text, match):
            return True
    return False


# The plain name of each rule, for a candidate's reason. Never the value.
SECRET_RULE_LABELS: dict[str, str] = {
    "private-key": "Private key",
    "github-token": "GitHub token",
    "github-pat": "GitHub token",
    "aws-access-key": "AWS access key",
    "slack-token": "Slack token",
    "openai-key": "OpenAI key",
    "google-api-key": "Google API key",
    "discord-webhook": "Discord webhook URL",
    "slack-webhook": "Slack webhook URL",
    "teams-webhook": "Teams webhook URL",
    "sentry-dsn": "Sentry DSN",
    "sentry-checkin": "Sentry check-in URL",
    "url-credentials": "URL with a password",
    "url-token": "URL with an embedded token",
    "secret-setting": "secret-named setting",
    "assignment": "password or token setting",
}

_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_SECRET_DIFF_CAP = 2 * 1024 * 1024

# Git prefixes the paths in a diff with a one-character component: the classic
# ``a/``/``b/`` or the mnemonic ``i/`` (index), ``w/`` (worktree), ``c/``
# (commit), ``o/`` (object), ``1/``/``2/`` (merge sides). Always strip one.
_DIFF_PREFIX_CHARS = frozenset("abciow12")


def iter_added_lines(diff_text: str):
    """Yield ``(path, line_number, text)`` for every added line of a diff."""
    path = ""
    new_line = 0
    in_hunk = False
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            continue
        if line.startswith("@@"):
            match = _HUNK_HEADER.match(line)
            if match:
                new_line = int(match.group(1))
            in_hunk = True
            continue
        if not in_hunk:
            if line.startswith("+++ "):
                target = line[4:].strip()
                if len(target) >= 2 and target[1] == "/" and target[0] in _DIFF_PREFIX_CHARS:
                    target = target[2:]
                path = target
            continue
        if line.startswith("\\ "):
            continue
        if line.startswith("+"):
            yield path, new_line, line[1:]
            new_line += 1
        elif line.startswith("-"):
            continue
        elif line.startswith(" "):
            new_line += 1


def scan_secrets(diff_text: str) -> list[dict[str, Any]]:
    """Find secret-looking added lines; never includes the matched value."""
    found: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for path, line_no, text in iter_added_lines(diff_text):
        for rule, pattern in SECRET_RULES:
            if not _rule_matches(rule, pattern, text):
                continue
            key = (path, line_no, rule)
            if key in seen:
                continue
            seen.add(key)
            found.append({"path": path, "line": line_no, "rule": rule})
    return found


def read_stdin_json() -> Any:
    """Read and parse a JSON payload from stdin; ``None`` when empty."""
    try:
        raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
    except (OSError, ValueError):
        return None
    if raw is None or not raw.strip():
        return None
    if len(raw) > MAX_STDIN_BYTES:
        raise CommandError("stdin payload exceeds the " + str(MAX_STDIN_BYTES) + " byte limit")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise CommandError("invalid JSON on stdin: " + _shorten(str(exc)))


def _git_knows_path(repo_path: str, rel: str) -> bool:
    """True when git tracks ``rel``: it is in the index or in ``HEAD``.

    A deleted file never exists on disk, so publishing a deletion must accept
    it when git still knows it (README Unit 18 / owner report).
    """
    in_index = run_git(
        repo_path,
        ["ls-files", "--error-unmatch", "--", rel],
        timeout=20,
        literal_pathspecs=True,
    )
    if in_index.returncode == 0:
        return True
    in_head = run_git(repo_path, ["cat-file", "-e", "HEAD:" + rel], timeout=20)
    return in_head.returncode == 0


def _invalid_selection_error(paths: list[str]) -> str:
    """The fail-closed message naming every selected path git cannot resolve."""
    if len(paths) == 1:
        headline = "Can't publish 1 selected file: it no longer exists and git doesn't track it"
    else:
        headline = (
            "Can't publish "
            + str(len(paths))
            + " selected files: they no longer exist and git doesn't track them"
        )
    return headline + " \u2014 " + ", ".join(paths) + ". Refresh the list and try again."


def _addable_paths(repo_path: str, rel_paths: list[str]) -> list[str]:
    """The subset of ``rel_paths`` that ``git add`` accepts.

    A staged deletion (``D ``) or a rename's original path exists only in
    ``HEAD``, and ``git add`` rejects such a pathspec; those paths are still
    scanned and committed directly below.
    """
    addable: list[str] = []
    missing: list[str] = []
    for rel in rel_paths:
        if os.path.lexists(os.path.join(repo_path, rel)):
            addable.append(rel)
        else:
            missing.append(rel)
    if missing:
        listed = run_git(
            repo_path,
            ["ls-files", "-z", "--", *missing],
            timeout=20,
            literal_pathspecs=True,
        )
        if listed.returncode != 0:
            raise CommandError(_short_error(listed))
        known = set(_decode(listed.stdout).split("\x00"))
        for rel in missing:
            if rel in known:
                addable.append(rel)
    return addable


def _rename_paths(repo_path: str, rel_paths: list[str]) -> list[str]:
    """Selected rename records expanded to their original path.

    ``git commit --only <new>`` records a plain add and leaves the original
    path's deletion staged, so both paths must reach the scan and the commit
    for git to record a real rename (README Unit 18 / S2).
    """
    try:
        changes = git_status(repo_path)["changes"]
    except RuntimeError as exc:
        raise CommandError(_shorten(str(exc)) or "git status failed")
    selected = set(rel_paths)
    seen = set(rel_paths)
    extras: list[str] = []
    for change in changes:
        orig = change.get("orig_path", "")
        if not orig:
            continue
        new_path = change["path"]
        if new_path not in selected and orig not in selected:
            continue
        for path in (new_path, orig):
            if path not in seen:
                seen.add(path)
                extras.append(path)
    return extras


def cmd_commit(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Stage selected paths, scan for secrets, and commit (README section 6)."""
    config = load_config(config_path)
    repo = resolve_repo(config, opt_value(args, "--repo"))
    payload = read_stdin_json()
    if not isinstance(payload, dict):
        raise CommandError("commit expects a JSON object on stdin")
    message = payload.get("message")
    if not isinstance(message, str) or not message.strip():
        raise CommandError("commit message must not be empty")
    raw_paths = payload.get("paths")
    if not isinstance(raw_paths, list) or not raw_paths:
        raise CommandError("no paths selected")
    repo_path = repo["path"]
    rel_paths: list[str] = []
    invalid: list[str] = []
    for raw in raw_paths:
        rel = validate_repo_relpath(raw)
        if not os.path.lexists(os.path.join(repo_path, rel)) and not _git_knows_path(
            repo_path, rel
        ):
            invalid.append(rel)
            continue
        rel_paths.append(rel)
    if invalid:
        # Fail closed with every invalid path named; nothing is staged or
        # committed (README Unit 18 / S3).
        return {
            "ok": False,
            "error": _invalid_selection_error(invalid),
            "invalid_paths": invalid,
        }
    commit_paths = rel_paths + _rename_paths(repo_path, rel_paths)
    staged_inputs = _addable_paths(repo_path, commit_paths)
    if staged_inputs:
        added = run_git(
            repo_path,
            ["add", "--", *staged_inputs],
            timeout=20,
            literal_pathspecs=True,
        )
        if added.returncode != 0:
            raise CommandError(_short_error(added))
    staged = run_git(
        repo_path,
        ["diff", "--cached", "-U0", "--", *commit_paths],
        timeout=20,
        max_output=_SECRET_DIFF_CAP,
        literal_pathspecs=True,
    )
    if staged.returncode != 0:
        # Fail closed: a failed or truncated diff (the 2 MiB cap) never commits
        # unscanned changes. allow_secrets only overrides real detections on a
        # complete scan (README Unit 16 / marketplace #11141).
        return {
            "ok": False,
            "error": (
                "Staged changes are too large or could not be read for the secret "
                "check; commit was blocked. Commit them from a terminal after "
                "checking them."
            ),
        }
    secrets = scan_secrets(_decode(staged.stdout))
    if secrets and not payload.get("allow_secrets"):
        return {
            "ok": False,
            "error": "Secret detected in staged changes; commit blocked.",
            "secrets": secrets,
        }
    # Commit exactly the scanned paths, so nothing staged outside the selection
    # is committed unscanned (#11141).
    committed = run_git(
        repo_path,
        ["commit", "--only", "-F", "-", "--", *commit_paths],
        timeout=30,
        stdin=message.rstrip("\n") + "\n",
        literal_pathspecs=True,
    )
    if committed.returncode != 0:
        raise CommandError(_short_error(committed))
    rev = run_git(repo_path, ["rev-parse", "--short", "HEAD"], timeout=20)
    short_hash = _decode(rev.stdout).strip()
    return {"ok": True, "commit": short_hash, "secrets": []}


# --------------------------------------------------------------------------
# push and pull (README section 5)
# --------------------------------------------------------------------------


def _push_error_text(text: str) -> str:
    """Map a failed push to short human text (README section 5.2)."""
    lowered = text.lower()
    if (
        "non-fast-forward" in lowered
        or "fetch first" in lowered
        or "rejected" in lowered
        or "behind" in lowered
    ):
        return "Push rejected: the remote has new commits. Pull first."
    short = _shorten(scrub_credentials(text))
    return short or "Push failed."


def _config_sync_pending_publish_paths() -> set[str]:
    """Absolute home paths Config Sync still has to publish; empty on any failure.

    Runs `config_sync.py status` (read-only, no `--fetch`, bounded by
    `CONFIG_SYNC_STATUS_TIMEOUT`) only when Config Sync is installed and
    connected. Collects publishable paths from both `diff.files` and
    `diff.bundles[].files` (since `compact_snapshot_payload()` strips bundled
    paths from `diff.files`). Any error, timeout, or unexpected payload
    degrades silently so uploads are never blocked.
    """
    plugin = os.path.join(_home_dir(), CONFIG_SYNC_PLUGIN_REL)
    script = os.path.join(plugin, "scripts", "config_sync.py")
    if not os.path.isfile(script):
        return set()
    clone = _config_sync_clone_path()
    if not clone or not os.path.isdir(os.path.join(clone, ".git")):
        return set()
    try:
        result = run_bounded(
            [sys.executable, script, "status"],
            timeout=CONFIG_SYNC_STATUS_TIMEOUT,
            max_output=MAX_OUTPUT,
        )
    except Exception:  # noqa: BLE001 - never block an upload on config-sync failure
        return set()
    if result.returncode != 0:
        return set()
    try:
        data = json.loads(_decode(result.stdout))
    except (ValueError, TypeError):
        return set()
    if not isinstance(data, dict) or data.get("ok") is not True or data.get("configured") is not True:
        return set()
    diff = data.get("diff")
    if not isinstance(diff, dict):
        return set()

    def _is_publishable(item: Any) -> bool:
        return (
            isinstance(item, dict)
            and item.get("default_publish") is True
            and not item.get("hidden")
            and not item.get("removal")
            and item.get("status") in _CONFIG_SYNC_PUBLISHABLE_STATUSES
        )

    rels: set[str] = set()
    files = diff.get("files")
    if isinstance(files, list):
        for entry in files:
            if _is_publishable(entry) and isinstance(entry.get("path"), str):
                rels.add(entry["path"])
    bundles = diff.get("bundles")
    if isinstance(bundles, list):
        for bundle in bundles:
            if not _is_publishable(bundle):
                continue
            bfiles = bundle.get("files")
            if isinstance(bfiles, list):
                for rel in bfiles:
                    if isinstance(rel, str):
                        rels.add(rel)

    home = _home_dir()
    pending: set[str] = set()
    for rel in rels:
        home_rel = _config_sync_home_rel(rel)
        if home_rel:
            pending.add(os.path.normpath(os.path.join(home, home_rel)))
    return pending


def _repo_push_home_paths(repo: dict[str, Any]) -> set[str]:
    """Absolute home paths touched by unpushed commits in ``repo``."""
    repo_path = repo["path"]
    try:
        diff = run_git(repo_path, ["diff", "--name-only", "-z", "@{upstream}..HEAD"], timeout=10)
    except Exception:  # noqa: BLE001 - no upstream or git error means no clash list
        return set()
    if diff.returncode != 0:
        return set()
    rels = [rel for rel in _decode(diff.stdout).split("\0") if rel]
    if not rels:
        return set()
    raw_packages = repo.get("packages", "auto")
    if raw_packages == "auto":
        packages = set(detect_packages(repo_path))
    elif isinstance(raw_packages, list):
        packages = {str(p) for p in raw_packages if isinstance(p, str)}
    else:
        packages = set()
    if not packages:
        return set()
    target_dir = expand_path(repo.get("target", "~") or "~")
    home_paths: set[str] = set()
    for rel in rels:
        if "/" not in rel:
            continue
        pkg, inner = rel.split("/", 1)
        if pkg not in packages or not inner:
            continue
        home_paths.add(os.path.normpath(os.path.join(target_dir, inner)))
    return home_paths


def cmd_push(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Push the current branch; a remote rejection is non-fatal (README section 5)."""
    config = load_config(config_path)
    repo_arg = opt_value(args, "--repo")
    repo = resolve_repo(config, repo_arg)
    if "--allow-clash" not in args:
        push_paths = _repo_push_home_paths(repo)
        if push_paths:
            clashes = sorted(to_tilde(p) for p in (push_paths & _config_sync_pending_publish_paths()))
            if clashes:
                return {
                    "ok": True,
                    "pushed": False,
                    "clash": True,
                    "clashes": clashes,
                    "repo": repo_arg or to_tilde(repo["path"]),
                }
    try:
        result = run_git(repo["path"], ["push"], timeout=300)
    except subprocess.TimeoutExpired:
        return {"ok": True, "push_error": "Push timed out after 300s."}
    if result.returncode == 0:
        try:
            record_publish(resolve_state_dir(state_dir), repo["path"])
        except OSError:
            pass  # a stamp failure must never fail a successful push
        return {"ok": True, "pushed": True}
    text = _decode(result.stderr) + "\n" + _decode(result.stdout)
    return {"ok": True, "push_error": _push_error_text(text)}


def cmd_pull(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Fast-forward-only pull that refuses dirty/diverged/no-upstream repos."""
    config = load_config(config_path)
    repo = resolve_repo(config, opt_value(args, "--repo"))
    repo_path = repo["path"]
    try:
        status = git_status(repo_path)
    except Exception as exc:  # noqa: BLE001 - report as a refusal, not a crash
        return {"ok": False, "error": _shorten(str(exc)) or "git status failed"}
    if not status["upstream"]:
        return {"ok": False, "error": "No upstream branch is configured."}
    if status["ahead"] > 0 and status["behind"] > 0:
        return {
            "ok": False,
            "error": "Local and remote have diverged; resolve manually before pulling.",
        }
    if status["changes"] or status["untracked"]:
        return {
            "ok": False,
            "error": "Worktree has uncommitted changes; commit or stash them first.",
        }
    try:
        result = run_git(repo_path, ["pull", "--ff-only"], timeout=300)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Pull timed out after 300s."}
    if result.returncode != 0:
        return {"ok": False, "error": _short_error(result)}
    return {"ok": True, "pulled": True}


# --------------------------------------------------------------------------
# restow (README section 5)
# --------------------------------------------------------------------------


def cmd_restow(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Dry-run stow first; on conflicts refuse, else restow (README section 5).

    ``--dry-run`` returns the whole plan — every action from ``stow -n -v`` plus
    every conflict — so the panel can show it path by path before asking
    (S2/C3). A package skipped on this machine, or a plan that touches a skipped
    path, is refused (C6); conflicts are never applied.
    """
    config = load_config(config_path)
    machine = _machine_overrides(config)
    repo = resolve_repo(config, opt_value(args, "--repo"))
    package = validate_package_name(opt_value(args, "--package"))
    dry_run = "--dry-run" in args
    repo_path = repo["path"]
    target_dir = expand_path(repo.get("target", "~") or "~")
    refused = ""
    if package in (machine.get("skip_packages") or []):
        refused = (
            "Refusing: " + package + " is skipped on this machine (machines." +
            machine["host"] + ".skip_packages)."
        )
    dry = stow_dry_run(repo_path, target_dir, package)
    dry_text = _decode(dry.stderr)
    conflicts = parse_conflicts(dry_text, target_dir)
    actions = parse_stow_actions(dry_text, target_dir)
    if not refused:
        touched = [
            str(action.get("target", ""))
            for action in actions
            if _touches_skip_path(str(action.get("target", "")), machine.get("skip_paths") or [])
        ]
        if touched:
            refused = (
                "Refusing: this plan would link " + touched[0] +
                ", which is skipped on this machine (machines." + machine["host"] + ".skip_paths)."
            )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "actions": actions,
            "conflicts": conflicts,
            "refused": refused,
        }
    if refused:
        raise CommandError(refused)
    if conflicts:
        return {
            "ok": False,
            "error": "Stow conflict: " + _shorten(conflicts[0]["message"]),
            "conflicts": conflicts,
        }
    real = stow_real(repo_path, target_dir, package)
    if real.returncode != 0:
        raise CommandError(_short_error(real))
    return {
        "ok": True,
        "dry_run": False,
        "actions": parse_stow_actions(_decode(real.stderr), target_dir),
    }


# --------------------------------------------------------------------------
# adopt (README section 5.3)
# --------------------------------------------------------------------------


def sha256_file(path: str) -> str:
    """SHA-256 hex digest of a regular file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _move_path(src: str, dst: str, rename: Any = os.rename) -> None:
    """Move ``src`` to ``dst``; fall back to copy + verify + unlink on EXDEV.

    ``rename`` is injectable so tests can force the cross-device path.
    """
    try:
        rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    if os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True)
        shutil.rmtree(src)
        return
    shutil.copy2(src, dst)
    if sha256_file(dst) != sha256_file(src):
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise CommandError("copy verification failed for " + src)
    os.unlink(src)


def _rollback_adopt(abs_path: str, dest: str, rename: Any) -> None:
    """Undo a partial adopt: drop a link stow made, then move ``dest`` back."""
    try:
        if os.path.islink(abs_path):
            os.unlink(abs_path)
    except OSError:
        pass
    try:
        if os.path.lexists(dest) and not os.path.lexists(abs_path):
            _move_path(dest, abs_path, rename)
    except OSError:
        pass


def _adopt_verified(abs_path: str, dest: str, original_sha: str | None) -> bool:
    """True when ``abs_path`` is a symlink to ``dest`` with the original bytes."""
    if not os.path.islink(abs_path):
        return False
    if os.path.realpath(abs_path) != os.path.realpath(dest):
        return False
    if original_sha is not None:
        try:
            if sha256_file(abs_path) != original_sha:
                return False
        except OSError:
            return False
    return True


def is_in_watch_area(path: str, config: dict[str, Any]) -> bool:
    """True when ``path`` is a direct child of a watch dir or matches a glob."""
    norm = os.path.normpath(path)
    for entry in config.get("watch", []):
        if not isinstance(entry, str):
            continue
        watch = expand_path(entry)
        if _has_glob(watch):
            if fnmatch.fnmatch(norm, watch) or fnmatch.fnmatch(to_tilde(norm), to_tilde(watch)):
                return True
        elif os.path.dirname(norm) == os.path.normpath(watch):
            return True
    return False


def cmd_adopt(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
    rename: Any = os.rename,
) -> dict[str, Any]:
    """Adopt a watched path into a package without ``stow --adopt`` (section 5.3)."""
    config = load_config(config_path)
    repo = resolve_repo(config, opt_value(args, "--repo"))
    package = validate_package_name(opt_value(args, "--package"))
    raw_path = opt_value(args, "--path")
    if not raw_path:
        raise CommandError("missing --path")
    abs_path = os.path.normpath(expand_path(raw_path))
    dry_run = "--dry-run" in args
    home = os.path.expanduser("~")
    if abs_path == home or not _under(abs_path, home):
        raise CommandError("adopt path must be under HOME: " + raw_path)
    if not is_in_watch_area(abs_path, config):
        raise CommandError("adopt path is not inside a configured watch area: " + raw_path)
    if not os.path.lexists(abs_path):
        raise CommandError("path does not exist: " + to_tilde(abs_path))
    if os.path.islink(abs_path):
        raise CommandError("path is already a symlink: " + to_tilde(abs_path))
    target_dir = expand_path(repo.get("target", "~") or "~")
    repo_path = repo["path"]
    rel = os.path.relpath(abs_path, target_dir)
    if rel.startswith(".."):
        raise CommandError("adopt path is outside the repo target: " + raw_path)
    dest = os.path.join(repo_path, package, rel)
    moved_to = to_tilde(dest)
    if os.path.lexists(dest):
        raise CommandError("destination already exists: " + moved_to)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "moved_to": moved_to,
            "actions": [{"action": "LINK", "target": to_tilde(abs_path), "source": moved_to}],
        }
    original_sha = sha256_file(abs_path) if os.path.isfile(abs_path) else None
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    _move_path(abs_path, dest, rename)
    dry = stow_dry_run(repo_path, target_dir, package)
    conflicts = parse_conflicts(_decode(dry.stderr), target_dir)
    if conflicts:
        _rollback_adopt(abs_path, dest, rename)
        return {
            "ok": False,
            "error": "Stow conflict: " + _shorten(conflicts[0]["message"]),
            "conflicts": conflicts,
        }
    real = stow_real(repo_path, target_dir, package)
    if real.returncode != 0:
        _rollback_adopt(abs_path, dest, rename)
        return {"ok": False, "error": _short_error(real)}
    if not _adopt_verified(abs_path, dest, original_sha):
        _rollback_adopt(abs_path, dest, rename)
        return {"ok": False, "error": "Adopt verification failed; rolled back."}
    return {
        "ok": True,
        "moved_to": moved_to,
        "actions": parse_stow_actions(_decode(real.stderr), target_dir),
    }


# --------------------------------------------------------------------------
# ignore / unignore (README section 5)
# --------------------------------------------------------------------------


def normalize_path_list(payload: Any) -> list[str]:
    """Normalize stdin into a deduped list of ``~``-relative paths."""
    if isinstance(payload, str):
        items: list[Any] = [payload]
    elif isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        raw = payload.get("paths", [])
        items = raw if isinstance(raw, list) else [raw]
    else:
        items = []
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item:
            continue
        norm = to_tilde(expand_path(item))
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


def _read_raw_config(path: str) -> dict[str, Any]:
    """Read the on-disk config verbatim (defaults created first if missing)."""
    if not os.path.lexists(path):
        load_config(path)
    text = read_text_bounded(path, MAX_CONFIG_BYTES, allow_symlink=True)
    try:
        data = json.loads(text) if text else {}
    except ValueError as exc:
        raise CommandError("config is not valid JSON: " + _shorten(str(exc)))
    return data if isinstance(data, dict) else {}


def _write_config_atomic(path: str, data: dict[str, Any]) -> None:
    """Atomically write the config, through a Stow-managed symlink when it is one.

    The owner's ``config.json`` is a Stow link into the dotfiles repo, and
    :func:`_write_json_atomic` replaces a symlink at the destination instead of
    following it. So a symlinked config is resolved with ``realpath`` and its
    real file is written — but only while that real file stays inside ``$HOME``,
    the same rule ``read_text_bounded(allow_symlink=True)`` uses (C2). Every
    other link is refused, and the link itself is never replaced.
    """
    target = path
    if os.path.islink(path):
        try:
            real = os.path.realpath(path)
        except OSError:
            real = ""
        home = os.path.realpath(os.path.expanduser("~"))
        if not real or not (real == home or real.startswith(home + os.sep)):
            raise CommandError(
                "cannot write " + to_tilde(path) + ": its link points outside your home folder"
            )
        target = real
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    try:
        mode = os.stat(target).st_mode & 0o777
    except OSError:
        mode = 0o644
    _write_json_atomic(target, data, mode, prefix=".config-", indent=2)


def _stdin_has_payload() -> bool:
    """True when stdin can carry a payload; a terminal never can.

    The panel always pipes JSON, so its call is read. A human typing
    ``ignore ~/x`` has a terminal on stdin: reading it would wait for an EOF
    that never comes, so the terminal is skipped and the arguments decide.
    """
    stdin = sys.stdin
    if stdin is None:
        return False
    try:
        return not stdin.isatty()
    except (AttributeError, ValueError):
        return True


def _ignore_paths(args: list[str], command: str) -> list[str]:
    """Paths for ``ignore``/``unignore``: positional arguments plus stdin JSON.

    The panel always sends a JSON list on stdin and no argument; a human types
    paths, which the shell has already expanded. Both are accepted, merged in
    that order (stdin first) and deduped, so neither surface is a surprise, and
    a terminal on stdin is never read. An unknown option is an error instead of
    a silent no-op — the old behaviour answered ``ok`` and wrote nothing.
    """
    paths: list[str] = normalize_path_list(read_stdin_json()) if _stdin_has_payload() else []
    for token in args:
        if token.startswith("-"):
            raise CommandError(
                command + ": unknown option " + _shorten(token)
                + "; pass paths as arguments or as a JSON list on stdin"
            )
        paths.append(token)
    return normalize_path_list(paths)


def _update_ignore(args: list[str], config_path: str | None, add: bool) -> dict[str, Any]:
    command = "ignore" if add else "unignore"
    paths = _ignore_paths(args, command)
    config_file = expand_path(config_path) if config_path else default_config_path()
    raw = _read_raw_config(config_file)
    ignore = [p for p in raw.get("ignore", []) if isinstance(p, str)]
    for path in paths:
        if add:
            if path not in ignore:
                ignore.append(path)
        else:
            ignore = [p for p in ignore if p != path]
    raw["ignore"] = ignore
    _write_config_atomic(config_file, raw)
    return {"ok": True, "ignore": ignore}


def cmd_ignore(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Add paths to the config ``ignore`` list (README section 5)."""
    return _update_ignore(args, config_path, True)


def cmd_unignore(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Remove exact matches from the config ``ignore`` list (README section 5)."""
    return _update_ignore(args, config_path, False)


def _machine_section(raw: dict[str, Any], host: str) -> dict[str, Any]:
    """The writable ``machines.<host>`` object of an on-disk config.

    Missing containers are created; a wrong type is refused with a clear error
    instead of being overwritten, so a hand-broken config never loses data.
    """
    machines = raw.get("machines")
    if machines is None:
        machines = {}
        raw["machines"] = machines
    if not isinstance(machines, dict):
        raise CommandError("config: machines must be an object keyed by hostname; fix it first")
    section = machines.get(host)
    if section is None:
        section = {}
        machines[host] = section
    if not isinstance(section, dict):
        raise CommandError("config: machines." + host + " must be an object; fix it first")
    return section


def _skip_change_lines(host: str, key: str, value: str, added: bool) -> list[str]:
    """The confirm-card lines for one skip, in the config's own words."""
    if added:
        return ["machines." + host + "." + key + " += " + value]
    return ["machines." + host + "." + key + " already lists " + value]


def cmd_skip(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Skip a package or one or more paths on this machine (S3, ``skip``).

    ``skip --package NAME`` / ``skip --path PATH [--path PATH ...]`` writes the
    entries under ``machines.<host>`` for the current host and keeps every other
    key of the file as it is. ``--dry-run`` returns the same plan without
    writing, so the panel can show the change before saving. The config may be a
    Stow link: it is written through, never replaced (C2).
    """
    dry_run = "--dry-run" in args
    package = opt_value(args, "--package")
    raw_paths = opt_values(args, "--path")
    if (package is None) == (len(raw_paths) == 0):
        raise CommandError("skip needs exactly one of --package or --path")
    host = current_hostname()
    if not host:
        raise CommandError("cannot read this machine's hostname")
    config_file = expand_path(config_path) if config_path else default_config_path()
    raw = _read_raw_config(config_file)
    section = _machine_section(raw, host)
    if package is not None:
        key = "skip_packages"
        values_to_add = [validate_package_name(package)]
    else:
        key = "skip_paths"
        values_to_add = []
        for item in raw_paths:
            value = to_tilde(os.path.normpath(expand_path(str(item))))
            if value not in values_to_add:
                values_to_add.append(value)
    values = section.get(key, [])
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise CommandError("config: machines." + host + "." + key + " must be a list; fix it first")
    lines: list[str] = []
    changed = False
    for value in values_to_add:
        added = value not in values
        if added:
            values = values + [value]
            changed = True
        lines.extend(_skip_change_lines(host, key, value, added))
    if changed:
        section[key] = values
    if changed and not dry_run:
        _write_config_atomic(config_file, raw)
    # Stow-managed either way: the leaf is a link, or its folder is one (the
    # owner's own layout: ~/.config/stow-sync -> ~/.dotfiles/stow-sync).
    parent = os.path.dirname(config_file)
    is_link = os.path.islink(config_file) or os.path.realpath(parent) != os.path.abspath(parent)
    if is_link:
        message = (
            "This saves your choice in " + to_tilde(config_file) +
            ", a Stow link into your dotfiles: dotfiles will show 1 change to publish."
        )
    else:
        message = "This saves your choice in " + to_tilde(config_file) + "."
    return {
        "ok": True,
        "dry_run": dry_run,
        "host": host,
        "changed": changed,
        "scope": "package" if package is not None else "paths",
        "package": values_to_add[0] if package is not None else "",
        # `path` stays for a single-path caller from 0.3.1; `paths` is the list.
        "path": values_to_add[0] if package is None and values_to_add else "",
        "paths": values_to_add if package is None else [],
        "skip_packages": list(section.get("skip_packages", []) or []),
        "skip_paths": list(section.get("skip_paths", []) or []),
        "config": to_tilde(config_file),
        "config_is_link": is_link,
        "message": message,
        "lines": lines,
    }


# --------------------------------------------------------------------------
# suggest-message (README section 5.4)
# --------------------------------------------------------------------------


def _file_names_summary(paths: list[str]) -> str:
    """Up to three basenames, then ``+N more``."""
    names = [os.path.basename(path) for path in paths]
    shown = names[:3]
    text = ", ".join(shown)
    extra = len(names) - len(shown)
    if extra > 0:
        text += f", +{extra} more"
    return text


def suggest_message(paths: list[str], statuses: dict[str, str]) -> str:
    """Pure commit-message suggestion (README section 5.4)."""
    clean_paths = [str(p) for p in paths if isinstance(p, str) and p]
    if not clean_paths:
        return "chore: update files"
    packages: list[str] = []
    for path in clean_paths:
        package = _package_of(path)
        if package not in packages:
            packages.append(package)
    only_additions = all(
        statuses.get(path, "modified") in ("added", "untracked") for path in clean_paths
    )
    if len(packages) == 1:
        package = packages[0]
        if only_additions:
            return f"feat({package}): add {_file_names_summary(clean_paths)}"
        return f"chore({package}): update {_file_names_summary(clean_paths)}"
    shown = packages[:2]
    extra = len(packages) - len(shown)
    suffix = f", +{extra} more" if extra > 0 else ""
    return "chore: update " + ", ".join(shown) + suffix


def _suggest_path_items(payload: Any) -> list[Any]:
    if isinstance(payload, str):
        return [payload]
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        raw = payload.get("paths", [])
        return raw if isinstance(raw, list) else [raw]
    return []


def _to_repo_relpath(raw: Any, repo_path: str) -> str:
    """Map a ``~``-relative/absolute path to a repo-relative one, or validate."""
    if not isinstance(raw, str) or not raw:
        raise CommandError("empty path")
    if raw.startswith("~") or os.path.isabs(raw):
        expanded = os.path.normpath(expand_path(raw))
        rel = os.path.relpath(expanded, repo_path)
        if rel == ".." or rel.startswith(".." + os.sep):
            raise CommandError("path is outside the repo: " + raw)
        return rel.replace(os.sep, "/")
    return validate_repo_relpath(raw)


def _repo_status_map(repo_path: str) -> dict[str, str]:
    """Map repo-relative path -> status kind (untracked included)."""
    try:
        status = git_status(repo_path)
    except Exception:  # noqa: BLE001 - a missing status just yields no hints
        return {}
    result: dict[str, str] = {}
    for change in status["changes"]:
        result[change["path"]] = change["kind"]
    for entry in status["untracked"]:
        result[entry["path"]] = "untracked"
    return result


def cmd_suggest_message(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Suggest a commit message for the given paths (README section 5.4)."""
    config = load_config(config_path)
    repo = resolve_repo(config, opt_value(args, "--repo"))
    repo_path = repo["path"]
    payload = read_stdin_json()
    rel_paths = [
        _to_repo_relpath(item, repo_path) for item in _suggest_path_items(payload)
    ]
    statuses = _repo_status_map(repo_path)
    return {"ok": True, "message": suggest_message(rel_paths, statuses)}


# --------------------------------------------------------------------------
# status --short (README section 7)
# --------------------------------------------------------------------------


def cmd_status_short(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> str:
    """One plain Starship line; empty when clean (README section 7).

    Shares the JSON ``status`` baseline logic (§5.3b): the first run in a fresh
    state dir creates baseline.json from the current candidates, so pre-existing
    files are known. Skips stow health for speed; the baseline is the only write.
    """
    config = load_config(config_path)
    segments: list[str] = []
    for repo_cfg in config.get("repos", []):
        raw_path = repo_cfg.get("path", "") if isinstance(repo_cfg, dict) else ""
        path = expand_path(raw_path) if raw_path else ""
        if not path or _git_dir(path) is None:
            continue
        try:
            status = git_status(path)
        except Exception:  # noqa: BLE001 - one bad repo must not blank the line
            continue
        parts: list[str] = []
        if status["changes"]:
            parts.append(f"{len(status['changes'])} changed")
        if status["untracked"]:
            parts.append(f"{len(status['untracked'])} untracked")
        if status["ahead"] > 0:
            parts.append(f"{status['ahead']} unpushed")
        if status["behind"] > 0:
            parts.append(f"{status['behind']} behind")
        if not parts:
            continue
        basename = os.path.basename(os.path.normpath(path))
        name = basename.lstrip(".") or basename
        segments.append(f"{name}: " + ", ".join(parts))
    candidates = compute_candidates(config)
    baseline = load_baseline(resolve_state_dir(state_dir), [c["path"] for c in candidates])
    known = baseline["paths"]
    for candidate in candidates:
        candidate["known"] = candidate["path"] in known
    cs_inventory = _config_sync_inventory()
    cs_owned = (cs_inventory[0] | cs_inventory[1]) if cs_inventory is not None else None
    cs_pending = cs_inventory[1] if cs_inventory is not None else None
    annotate_verdicts(candidates, cs_owned, cs_pending)
    unknown = compute_badge(candidates)
    if unknown > 0:
        segments.append(f"{unknown} new config")
    return " · ".join(segments)


# --------------------------------------------------------------------------
# Unit 8a: "Set up this machine" backend (README section 8a)
#
# The opt-in one-click restore is split across seven commands: setup-prereqs,
# setup-connect, setup-clone, setup-plan, setup-apply, setup-undo and
# setup-backups. Everything runs against a temporary HOME in tests; the plan
# token is the only guard between a reviewed plan and a mutating apply
# (README section 8.1). Connect clones the dotfiles repo only; setup-clone
# clones one further recipe repo per request (README 10a.2).
# --------------------------------------------------------------------------

SETUP_RECIPE_VERSION = 1
SETUP_PLAN_FILENAME = "setup-plan.json"
SETUP_PLAN_TTL_SECONDS = 600
SETUP_BACKUPS_DIRNAME = "setup-backups"
SETUP_PROGRESS_FILENAME = "setup-progress.json"
SETUP_RECIPE_RELPATH = os.path.join(".stow-sync", "setup.json")
DEFAULT_SETUP_PATH = "~/.dotfiles"
SETUP_PLAN_ERROR = "The setup plan changed. Review it again."
# Prerequisite checks (README 10a.1). The pacman sync database path is a module
# constant so tests can point it at a missing file without touching the host.
PACMAN_SYNC_DB = "/var/lib/pacman/sync/core.db"
SETUP_GH_FIX = "gh auth login, then gh auth setup-git"

# Candidate detection (README 11c.1): a read-only probe of the user's GitHub
# repos. The definitive check (does `.stow-sync/setup.json` exist?) runs at
# concurrency 4 under a wall-clock deadline so a large account still answers
# fast, with partial results and no blocking.
CANDIDATES_DEADLINE_SECONDS = 10.0
CANDIDATES_CONCURRENCY = 4
CANDIDATES_API_TIMEOUT = 5.0
CANDIDATES_REPO_LIMIT = 100
# A Stow-package shape signal (README 12a/finding 50): shell/user dotfiles that
# mark a real dotfiles repo. Generic project dotfiles (.gitignore, .eslintrc,
# .prettierrc, .github/, .vscode/, .env*) never count.
_SHELL_DOTFILES = frozenset({".zshrc", ".bashrc", ".gitconfig", ".tmux.conf", ".vimrc"})
_SETUP_HINT_WORDS = ("dotfiles", "dotfile", "dots", "config", "stow")

_SETUP_TOP_KEYS = frozenset(
    {"version", "repos", "skip_packages", "services", "requires", "post", "notes"}
)
_SETUP_REPO_KEYS = frozenset({"path", "url", "packages", "order", "private"})
_SETUP_POST_KEYS = frozenset(
    {"id", "label", "argv", "default", "timeout_s", "needs", "requires_path", "requires_hint"}
)


def setup_recipe_file(repo_path: str) -> str:
    """Absolute path of the setup recipe inside a repo checkout."""
    return os.path.join(repo_path, SETUP_RECIPE_RELPATH)


def normalize_remote_url(url: Any) -> str:
    """Normalize a git URL for comparison: drop a trailing ``/`` and ``.git``."""
    text = str(url or "").strip()
    while text.endswith("/"):
        text = text[:-1]
    if text.endswith(".git"):
        text = text[:-4]
    return text.rstrip("/")


def _setup_str(value: Any) -> bool:
    return isinstance(value, str) and value != ""


_ALLOWED_CLONE_SCHEMES = ("https://", "http://", "ssh://", "git://", "file://")


def validate_clone_url(url: Any) -> str:
    """Return a clone URL that is safe to place in a fixed argv element.

    The URL is passed to ``git clone`` as an argument, so a leading dash would
    be read as an option and an embedded credential (``token@`` or
    ``user:pass@``) would be visible in the process list. Rejects both, plus
    whitespace/control characters and unsupported forms. An absolute local
    path is allowed (local clones and tests); everything else must be a
    supported scheme or the scp ``user@host:path`` form.
    """
    text = str(url or "").strip()
    if not text:
        raise CommandError("missing --url")
    if text.startswith("-"):
        raise CommandError("the repository URL must not start with '-'")
    if "\x00" in text or any(ch.isspace() for ch in text):
        raise CommandError("the repository URL must not contain whitespace")
    userinfo = re.match(r"^[A-Za-z][A-Za-z0-9+.\-]*://([^@/]+)@", text)
    if userinfo and (":" in userinfo.group(1) or userinfo.group(1) != "git"):
        raise CommandError(
            "remove the credentials from the repository URL; use gh auth login instead"
        )
    if os.path.isabs(text):
        return text
    scp = re.match(r"^[A-Za-z0-9_.\-]+@[A-Za-z0-9_.\-]+:[^@\s]+$", text)
    if text.startswith(_ALLOWED_CLONE_SCHEMES) or scp:
        return text
    raise CommandError("unsupported repository URL: " + _shorten(text))


def validate_setup_recipe(data: Any) -> dict[str, Any]:
    """Strictly validate a setup recipe and return its normalized copy.

    Every failure raises :class:`CommandError` with a precise, distinct
    message (README section 8.2) so callers and tests can tell them apart.
    """
    if not isinstance(data, dict):
        raise CommandError("recipe: root must be an object")
    unknown = sorted(set(data) - _SETUP_TOP_KEYS)
    if unknown:
        raise CommandError("recipe: unknown key: " + unknown[0])
    if data.get("version") != SETUP_RECIPE_VERSION:
        raise CommandError("recipe: version must be 1")

    repos_raw = data.get("repos")
    if not isinstance(repos_raw, list):
        raise CommandError("recipe: repos must be a list")
    repos: list[dict[str, Any]] = []
    seen_orders: set[int] = set()
    for index, repo in enumerate(repos_raw):
        where = "repos[" + str(index) + "]"
        if not isinstance(repo, dict):
            raise CommandError("recipe: " + where + " must be an object")
        unknown = sorted(set(repo) - _SETUP_REPO_KEYS)
        if unknown:
            raise CommandError("recipe: " + where + " has unknown key: " + unknown[0])
        if not _setup_str(repo.get("path")):
            raise CommandError("recipe: " + where + ".path must be a non-empty string")
        expanded_path = os.path.normpath(expand_path(repo["path"]))
        if not _under(expanded_path, os.path.normpath(os.path.expanduser("~"))):
            raise CommandError(
                "recipe: " + where + ".path must resolve inside $HOME: " + repo["path"]
            )
        if not _setup_str(repo.get("url")):
            raise CommandError("recipe: " + where + ".url must be a non-empty string")
        try:
            validate_clone_url(repo["url"])
        except CommandError as exc:
            raise CommandError(
                "recipe: " + where + ".url is not a safe clone URL: " + _shorten(str(exc))
            )
        order = repo.get("order")
        if not isinstance(order, int) or isinstance(order, bool):
            raise CommandError("recipe: " + where + ".order must be an integer")
        if order in seen_orders:
            raise CommandError("recipe: duplicate order: " + str(order))
        seen_orders.add(order)
        packages = repo.get("packages")
        if packages == "auto":
            normalized_packages: Any = "auto"
        elif isinstance(packages, list):
            for name in packages:
                try:
                    validate_package_name(name)
                except CommandError:
                    raise CommandError(
                        "recipe: " + where + ".packages has an invalid package name: " + str(name)
                    )
            normalized_packages = list(packages)
        else:
            raise CommandError(
                "recipe: " + where + '.packages must be "auto" or a list of package names'
            )
        private = repo.get("private", False)
        if not isinstance(private, bool):
            raise CommandError("recipe: " + where + ".private must be a boolean")
        repos.append(
            {
                "path": repo["path"],
                "url": repo["url"],
                "packages": normalized_packages,
                "order": order,
                "private": private,
            }
        )

    skip_raw = data.get("skip_packages", [])
    if not isinstance(skip_raw, list):
        raise CommandError("recipe: skip_packages must be a list of package names")
    for name in skip_raw:
        try:
            validate_package_name(name)
        except CommandError:
            raise CommandError("recipe: skip_packages has an invalid package name: " + str(name))

    services_raw = data.get("services", [])
    if not isinstance(services_raw, list) or not all(isinstance(x, str) for x in services_raw):
        raise CommandError("recipe: services must be a list of strings")
    requires_raw = data.get("requires", [])
    if not isinstance(requires_raw, list) or not all(isinstance(x, str) for x in requires_raw):
        raise CommandError("recipe: requires must be a list of strings")
    notes_raw = data.get("notes", [])
    if not isinstance(notes_raw, list) or not all(isinstance(x, str) for x in notes_raw):
        raise CommandError("recipe: notes must be a list of strings")

    post_raw = data.get("post", [])
    if not isinstance(post_raw, list):
        raise CommandError("recipe: post must be a list")
    home = os.path.expanduser("~")
    posts: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(post_raw):
        where = "post[" + str(index) + "]"
        if not isinstance(item, dict):
            raise CommandError("recipe: " + where + " must be an object")
        unknown = sorted(set(item) - _SETUP_POST_KEYS)
        if unknown:
            raise CommandError("recipe: " + where + " has unknown key: " + unknown[0])
        if not _setup_str(item.get("id")):
            raise CommandError("recipe: " + where + ".id must be a non-empty string")
        if item["id"] in seen_ids:
            raise CommandError("recipe: duplicate post id: " + item["id"])
        seen_ids.add(item["id"])
        if not isinstance(item.get("label"), str):
            raise CommandError("recipe: " + where + ".label must be a string")
        argv = item.get("argv")
        if not isinstance(argv, list) or not argv or not all(_setup_str(a) for a in argv):
            raise CommandError("recipe: " + where + ".argv must be a non-empty list of strings")
        expanded0 = os.path.expanduser(argv[0])
        if not os.path.isabs(expanded0) or not _under(os.path.normpath(expanded0), os.path.normpath(home)):
            raise CommandError(
                "recipe: " + where + ".argv[0] must resolve inside $HOME: " + argv[0]
            )
        default = item.get("default", False)
        if not isinstance(default, bool):
            raise CommandError("recipe: " + where + ".default must be a boolean")
        timeout_s = item.get("timeout_s", 300)
        if not isinstance(timeout_s, int) or isinstance(timeout_s, bool) or timeout_s <= 0:
            raise CommandError("recipe: " + where + ".timeout_s must be a positive integer")
        needs_raw = item.get("needs", [])
        if not isinstance(needs_raw, list) or not all(_setup_str(x) for x in needs_raw):
            raise CommandError(
                "recipe: " + where + ".needs must be a list of non-empty strings"
            )
        requires_path = item.get("requires_path", "")
        if requires_path != "" and not _setup_str(requires_path):
            raise CommandError(
                "recipe: " + where + ".requires_path must be a non-empty string"
            )
        requires_hint = item.get("requires_hint", "")
        if not isinstance(requires_hint, str):
            raise CommandError("recipe: " + where + ".requires_hint must be a string")
        posts.append(
            {
                "id": item["id"],
                "label": item["label"],
                "argv": list(argv),
                "default": default,
                "timeout_s": timeout_s,
                "needs": list(needs_raw),
                "requires_path": requires_path,
                "requires_hint": requires_hint,
            }
        )

    return {
        "version": SETUP_RECIPE_VERSION,
        "repos": repos,
        "skip_packages": list(skip_raw),
        "services": list(services_raw),
        "requires": list(requires_raw),
        "post": posts,
        "notes": list(notes_raw),
    }


def load_setup_recipe_file(path: str) -> dict[str, Any]:
    """Read and strictly validate a recipe file, or raise :class:`CommandError`."""
    if not os.path.lexists(path):
        raise CommandError("recipe not found: " + to_tilde(path))
    text = read_text_bounded(path, MAX_RECIPE_BYTES)
    try:
        data = json.loads(text) if text else None
    except ValueError as exc:
        raise CommandError("recipe is not valid JSON: " + _shorten(str(exc)))
    return validate_setup_recipe(data)


def _git_origin_url(repo_path: str) -> str | None:
    """Return ``origin``'s URL, or ``None`` when the remote is absent."""
    result = run_git(repo_path, ["remote", "get-url", "origin"])
    if result.returncode != 0:
        return None
    return _decode(result.stdout).strip() or None


def _is_git_repo(path: str) -> bool:
    try:
        result = run_git(path, ["rev-parse", "--is-inside-work-tree"])
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0 and _decode(result.stdout).strip() == "true"


_AUTH_FAILURE_MARKERS = (
    "authentication failed",
    "could not read username",
    "could not read password",
    "permission denied",
    "terminal prompts disabled",
    "repository not found",
    " 401",
    " 403",
)


def _is_auth_failure(text: str) -> bool:
    """True when git's failure text points at a missing GitHub login."""
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _AUTH_FAILURE_MARKERS)


def _clone_failure_text(path: str, url: str, private: bool, result: Any) -> str:
    """Map a clone failure to a short, human message (README section 8a.2)."""
    text = _short_error(result)
    basename = os.path.basename(os.path.normpath(path))
    name = basename.lstrip(".") or basename
    if _is_auth_failure(text):
        if private:
            return (
                f"The {name} repo is private. Run gh auth login and gh auth setup-git, "
                "then try again."
            )
        return (
            f"GitHub login is needed to clone {name}. Run gh auth login and "
            "gh auth setup-git, then try again."
        )
    return "Clone failed: " + text


def _setup_state_result(
    path: str,
    url: str,
    private: bool,
    state: str,
    error: str | None = None,
    auth_error: bool = False,
) -> dict[str, Any]:
    """One clone/verify result: ``state`` is ``cloned``, ``ready`` or ``error``.

    ``auth_error`` is true when the failure was a missing GitHub login, so the
    Connect step can show the fix and "Check again" (README 11c.3).
    """
    return {
        "path": to_tilde(path),
        "url": url,
        "private": private,
        "state": state,
        "error": error,
        "auth_error": auth_error,
    }


def _setup_repo_state(
    repo_path: str,
    url: str,
    private: bool,
    timeout: float = 300,
    state_dir: str | None = None,
    item: str | None = None,
) -> dict[str, Any]:
    """Clone one repo if missing and report a single ``state`` (README 10a.2).

    ``cloned`` (this call cloned it), ``ready`` (it already existed with the
    same remote) or ``error`` (with the private-repo auth message when the
    failure is an auth failure). Never raises for a clone failure. When
    ``state_dir``/``item`` are given, real ``git clone --progress`` output is
    parsed into ``setup-progress.json`` (README 11b.2).
    """
    if os.path.isdir(repo_path) and _is_git_repo(repo_path):
        origin = _git_origin_url(repo_path)
        if origin is None:
            return _setup_state_result(
                repo_path,
                url,
                private,
                "error",
                "existing repository has no origin remote: " + to_tilde(repo_path),
            )
        if normalize_remote_url(origin) != normalize_remote_url(url):
            return _setup_state_result(
                repo_path,
                url,
                private,
                "error",
                "existing repository has a different remote: " + to_tilde(repo_path),
            )
        return _setup_state_result(repo_path, url, private, "ready")
    if os.path.exists(repo_path):
        return _setup_state_result(
            repo_path,
            url,
            private,
            "error",
            "path exists but is not a git repository: " + to_tilde(repo_path),
        )
    parent = os.path.dirname(repo_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if state_dir and item:
        write_clone_progress(state_dir, item, None, "running")
    # Stream git's stderr so the panel sees a real percent while it clones
    # (README 12a/finding 52); previously the percent was only parsed after the
    # blocking clone finished.
    on_stderr: Any = None
    if state_dir and item:
        tail = {"text": "", "percent": None}

        def on_stderr(chunk: bytes) -> None:
            tail["text"] = (tail["text"] + _decode(chunk))[-4096:]
            found = parse_git_clone_progress(tail["text"])
            if found is not None and found["percent"] != tail["percent"]:
                tail["percent"] = found["percent"]
                write_clone_progress(state_dir, item, found, "running")

    result = run_bounded(
        build_git_argv(None, ["clone", "--progress", url, repo_path]),
        timeout,
        env=git_env(),
        on_stderr=on_stderr,
    )
    progress = parse_git_clone_progress(_decode(result.stderr))
    if result.returncode != 0:
        if state_dir and item:
            write_clone_progress(state_dir, item, progress, "failed")
        return _setup_state_result(
            repo_path,
            url,
            private,
            "error",
            _clone_failure_text(repo_path, url, private, result),
            auth_error=_is_auth_failure(_short_error(result)),
        )
    if state_dir and item:
        write_clone_progress(state_dir, item, progress, "done")
    return _setup_state_result(repo_path, url, private, "cloned")


def _setup_connect_recipe(path: str) -> tuple[Any, str | None]:
    """Read the recipe from a cloned dotfiles repo (``None`` + hint when absent)."""
    recipe_path = setup_recipe_file(path)
    if not os.path.isfile(recipe_path):
        hint = "No setup recipe found. Add " + to_tilde(recipe_path) + " to the repository."
        return None, hint
    try:
        text = read_text_bounded(recipe_path, MAX_RECIPE_BYTES)
        data = json.loads(text) if text else None
    except (CommandError, ValueError) as exc:
        raise CommandError("recipe is not valid JSON: " + _shorten(str(exc)))
    return validate_setup_recipe(data), None


def cmd_setup_connect(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Clone the dotfiles repo only, then report the other repos to clone.

    Cloning is non-destructive and idempotent. The other recipe repos are
    returned (with url and privacy) so the caller clones them one request at a
    time with ``setup-clone`` and its longer timeout (README 10a.2).
    """
    url = validate_clone_url(opt_value(args, "--url"))
    raw_path = opt_value(args, "--path") or DEFAULT_SETUP_PATH
    path = os.path.normpath(expand_path(raw_path))
    if not _under(path, os.path.normpath(os.path.expanduser("~"))):
        raise CommandError("setup path must be inside $HOME: " + raw_path)
    dotfiles_state = _setup_repo_state(
        path, url, False, timeout=300, state_dir=resolve_state_dir(state_dir), item=to_tilde(path)
    )
    if dotfiles_state["state"] == "error":
        return {
            "ok": False,
            "error": dotfiles_state["error"],
            "auth_error": dotfiles_state.get("auth_error", False),
        }

    recipe, hint = _setup_connect_recipe(path)

    repos: list[dict[str, Any]] = []
    if recipe is not None:
        target_norm = os.path.normpath(path)
        for repo in sorted(recipe["repos"], key=lambda item: item["order"]):
            repo_path = expand_path(repo["path"])
            if os.path.normpath(repo_path) == target_norm:
                continue
            repos.append(
                {"path": to_tilde(repo_path), "url": repo["url"], "private": repo["private"]}
            )

    # Real download estimates from GitHub, best-effort (README 12c answer 2).
    dotfiles_size: int | None = None
    if _which("gh") is not None:
        env = _gh_env()
        dotfiles_size = _gh_repo_size_bytes(url, env)
        for entry in repos:
            entry["size_bytes"] = _gh_repo_size_bytes(entry["url"], env)

    result: dict[str, Any] = {
        "ok": True,
        "state": dotfiles_state["state"],
        "path": to_tilde(path),
        "recipe": recipe,
        "repos": repos,
        "size_bytes": dotfiles_size,
    }
    if hint:
        result["hint"] = hint
    return result


def cmd_setup_clone(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Clone ONE recipe repo with the long clone timeout (README 10a.2)."""
    raw_path = opt_value(args, "--path")
    if not _setup_str(raw_path):
        raise CommandError("missing --path")
    repo_path = expand_path(raw_path)
    recipe = load_setup_recipe_file(_default_recipe_path())
    wanted = os.path.normpath(repo_path)
    entry: dict[str, Any] | None = None
    for repo in recipe["repos"]:
        if os.path.normpath(expand_path(repo["path"])) == wanted:
            entry = repo
            break
    if entry is None:
        raise CommandError("no recipe repo at " + to_tilde(repo_path))
    result: dict[str, Any] = {
        "ok": True,
        **_setup_repo_state(
            repo_path,
            entry["url"],
            entry["private"],
            timeout=900,
            state_dir=resolve_state_dir(state_dir),
            item=to_tilde(repo_path),
        ),
    }
    if _which("gh") is not None:
        result["size_bytes"] = _gh_repo_size_bytes(entry["url"], _gh_env())
    return result


def _is_github_url(url: str) -> bool:
    text = (url or "").strip().lower()
    return (
        text.startswith("https://github.com/")
        or text.startswith("http://github.com/")
        or text.startswith("git@github.com:")
    )


def _which(command: str) -> str | None:
    """``shutil.which`` behind a seam so tests can hide one command."""
    return shutil.which(command)


def _gh_env() -> dict[str, str]:
    """A gh/git environment with every interactive prompt disabled."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_PROMPT_DISABLED"] = "1"
    env["NO_COLOR"] = "1"
    return env


_GH_ACCOUNT = re.compile(r"account\s+(?P<name>[A-Za-z0-9_.-]+)", re.IGNORECASE)


def _parse_gh_account(text: str) -> str | None:
    """The GitHub login from ``gh auth status`` output, or ``None``."""
    match = _GH_ACCOUNT.search(text or "")
    return match.group("name") if match else None


def _gh_auth_status() -> tuple[bool, str | None, str]:
    """Return ``(signed_in, account, detail)`` from ``gh auth status``.

    Never raises: a missing ``gh``, a timeout or a logged-out session is a
    plain "not signed in" result (README 11c.3).
    """
    try:
        result = run_bounded(["gh", "auth", "status"], 15, env=_gh_env())
    except subprocess.TimeoutExpired:
        return False, None, "not signed in"
    except OSError:
        return False, None, "not signed in"
    if result.returncode != 0:
        return False, None, "not signed in"
    account = _parse_gh_account(_decode(result.stdout) + "\n" + _decode(result.stderr))
    if account:
        return True, account, "signed in as " + account
    return True, None, "signed in"


def _setup_prereq_recipe(args: list[str]) -> dict[str, Any] | None:
    """The recipe to inspect for private repos, or ``None`` when unknown."""
    recipe_arg = opt_value(args, "--recipe")
    if recipe_arg:
        return load_setup_recipe_file(expand_path(recipe_arg))
    default = _default_recipe_path()
    if os.path.isfile(default):
        return load_setup_recipe_file(default)
    return None


def _prereq_which(cid: str, command: str, fix: str) -> dict[str, Any]:
    found = _which(command)
    detail = ("found at " + found) if found else (command + " is not installed")
    return {"id": cid, "ok": found is not None, "detail": detail, "fix": fix}


def _prereq_pacman_db() -> dict[str, Any]:
    present = os.path.isfile(PACMAN_SYNC_DB)
    if present:
        detail = "pacman sync database present"
    else:
        detail = (
            "No pacman sync database at "
            + PACMAN_SYNC_DB
            + "; Omarchy blocks a direct pacman -Syu"
        )
    return {"id": "pacman-db", "ok": present, "detail": detail, "fix": "omarchy update"}


def _prereq_gh_auth() -> dict[str, Any]:
    ok, _account, detail = _gh_auth_status()
    return {"id": "gh-auth", "ok": ok, "detail": detail, "fix": SETUP_GH_FIX}


def cmd_setup_prereqs(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only prerequisite check for the wizard (README 10a.1).

    Reports ``stow``, ``git``, the pacman sync database, and — only when a known
    recipe repo is private or the ``--url`` is a GitHub URL — ``gh`` and
    ``gh-auth``. ``ok_to_connect`` is true only when the blocking checks pass.
    """
    url = opt_value(args, "--url")
    recipe = _setup_prereq_recipe(args)
    needs_gh = False
    if recipe is not None:
        needs_gh = any(repo.get("private") for repo in recipe["repos"])
    if not needs_gh and _setup_str(url) and _is_github_url(url):
        needs_gh = True

    checks: list[dict[str, Any]] = [
        _prereq_which("stow", "stow", "omarchy pkg add stow"),
        _prereq_which("git", "git", "omarchy pkg add git"),
        _prereq_pacman_db(),
    ]
    # Finding 29: when gh is installed, always show a non-blocking GitHub login
    # row so a private repo is never discovered only after a failed clone.
    if needs_gh or _which("gh") is not None:
        checks.append(_prereq_which("gh", "gh", "omarchy pkg add github-cli"))
        checks.append(_prereq_gh_auth())

    by_id = {check["id"]: check for check in checks}
    blocking: list[str] = []
    if not by_id["stow"]["ok"]:
        blocking.append("stow")
    if not by_id["git"]["ok"]:
        blocking.append("git")
    # The pacman database only blocks when a tool still has to be installed.
    if blocking and not by_id["pacman-db"]["ok"]:
        blocking.append("pacman-db")
    # The login row blocks only when a private repo actually needs it.
    if needs_gh and not by_id["gh-auth"]["ok"]:
        blocking.append("gh-auth")

    return {
        "ok": True,
        "checks": checks,
        "needs_gh": needs_gh,
        "blocking": blocking,
        "ok_to_connect": not blocking,
    }


def cmd_setup_repos(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only list of the user's GitHub repos for the Connect picker.

    Runs ``gh repo list --limit 100 --json name,url,isPrivate`` with no prompt
    (README 10b.4/finding 11). Missing ``gh``, a failed call or unparseable
    output returns ``ok: false`` with a short message.
    """
    if _which("gh") is None:
        return {"ok": False, "error": "GitHub CLI (gh) is not installed."}
    env = _gh_env()
    try:
        result = run_bounded(
            ["gh", "repo", "list", "--limit", "100", "--json", "name,url,isPrivate"],
            60,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "gh repo list timed out"}
    except OSError as exc:
        return {"ok": False, "error": _shorten(str(exc))}
    if result.returncode != 0:
        return {"ok": False, "error": _short_error(result)}
    try:
        data = json.loads(_decode(result.stdout) or "[]")
    except ValueError:
        return {"ok": False, "error": "could not parse the gh repo list output"}
    repos: list[dict[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            url = str(item.get("url") or "")
            if name == "" or url == "":
                continue
            repos.append({"name": name, "url": url, "private": item.get("isPrivate") is True})
    return {"ok": True, "repos": repos}


def _gh_json(argv: list[str], timeout: float, env: dict[str, str] | None = None) -> tuple[Any, str | None]:
    """Run gh and parse its JSON stdout; returns ``(data, error)``."""
    try:
        result = run_bounded(argv, timeout, env=env or _gh_env())
    except subprocess.TimeoutExpired:
        return None, "timed out"
    except OSError as exc:
        return None, _shorten(str(exc))
    if result.returncode != 0:
        return None, _short_error(result)
    try:
        return json.loads(_decode(result.stdout) or "null"), None
    except ValueError:
        return None, "could not parse gh output"


def _setup_gh_repos(env: dict[str, str]) -> tuple[list[dict[str, Any]] | None, str | None]:
    """The user's repos with the fields candidate detection needs (README 11c.1)."""
    data, error = _gh_json(
        [
            "gh",
            "repo",
            "list",
            "--limit",
            str(CANDIDATES_REPO_LIMIT),
            "--json",
            "name,url,isPrivate,description,repositoryTopics",
        ],
        60,
        env,
    )
    if error is not None:
        return None, error
    repos: list[dict[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "")
            url = str(item.get("url") or "")
            if name == "" or url == "":
                continue
            topics = item.get("repositoryTopics")
            names: list[str] = []
            if isinstance(topics, list):
                for topic in topics:
                    if isinstance(topic, dict) and topic.get("name"):
                        names.append(str(topic["name"]))
                    elif isinstance(topic, str):
                        names.append(topic)
            repos.append(
                {
                    "name": name,
                    "url": url,
                    "private": item.get("isPrivate") is True,
                    "description": str(item.get("description") or ""),
                    "topics": names,
                }
            )
    return repos, None


def _repo_owner(url: str) -> str:
    """The owner segment of a GitHub repo URL, or an empty string."""
    match = re.search(r"github\.com[/:](?P<owner>[^/\s]+)/", url or "")
    return match.group("owner") if match else ""


def _github_owner_repo(url: str) -> tuple[str, str] | None:
    """``(owner, repo)`` for a GitHub URL, or ``None`` when it is not one."""
    match = re.search(r"github\.com[/:](?P<owner>[^/\s]+)/(?P<repo>[^/\s]+?)(?:\.git)?$", url or "")
    if not match:
        return None
    owner = match.group("owner")
    repo = match.group("repo")
    return (owner, repo) if owner and repo else None


def _gh_repo_size_bytes(url: str, env: dict[str, str], timeout: float = 5.0) -> int | None:
    """The repo's GitHub ``size`` in bytes, or ``None`` when unknown.

    README 12c answer 2: the download estimate comes from the GitHub API, and a
    number is only shown when it is real (never invented).
    """
    pair = _github_owner_repo(url)
    if pair is None:
        return None
    data, error = _gh_json(["gh", "api", f"repos/{pair[0]}/{pair[1]}"], timeout, env)
    if error is not None or not isinstance(data, dict):
        return None
    size_kb = data.get("size")
    if not isinstance(size_kb, int) or isinstance(size_kb, bool) or size_kb <= 0:
        return None
    return size_kb * 1024


def _repo_hint(repo: dict[str, Any]) -> bool:
    """Hint-only signal: the name, description or topics mention dotfiles."""
    haystack = " ".join(
        [str(repo.get("name") or ""), str(repo.get("description") or "")]
        + [str(topic) for topic in (repo.get("topics") or [])]
    ).lower()
    return any(word in haystack for word in _SETUP_HINT_WORDS)


def _repo_looks_like_stow(paths: Any) -> bool:
    """Likely signal from a repo tree: Stow-package shape (README 12a/finding 50).

    True when a top-level folder holds ``.config/`` or ``.local/``, or a
    shell/user dotfile sits at the root or inside a top-level folder. Generic
    project dotfiles never count, so a web project like TRJS is not flagged.
    """
    if not isinstance(paths, list):
        return False
    for path in paths:
        text = str(path or "")
        if text == "":
            continue
        parts = text.split("/")
        if len(parts) >= 2 and not parts[0].startswith(".") and parts[1] in (".config", ".local"):
            return True
        if len(parts) == 1 and text in _SHELL_DOTFILES:
            return True
        if len(parts) == 2 and not parts[0].startswith(".") and parts[1] in _SHELL_DOTFILES:
            return True
    return False


def _gh_search_recipe_repos(owner: str, env: dict[str, str], timeout: float) -> set[str] | None:
    """Best-effort ``gh search code`` for repos with a recipe; ``None`` on failure."""
    if owner == "":
        return None
    data, error = _gh_json(
        [
            "gh",
            "search",
            "code",
            ".stow-sync/setup.json",
            "--owner",
            owner,
            "--filename",
            "setup.json",
            "--json",
            "repository",
            "--limit",
            "100",
        ],
        timeout,
        env,
    )
    if error is not None or not isinstance(data, list):
        return None
    names: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        repo = item.get("repository")
        if isinstance(repo, dict):
            nwo = str(repo.get("nameWithOwner") or "")
            if "/" in nwo:
                names.add(nwo.split("/", 1)[1])
            elif repo.get("name"):
                names.add(str(repo["name"]))
    return names


def _gh_repo_has_recipe(owner: str, name: str, env: dict[str, str], timeout: float) -> bool | None:
    """True/False for ``.stow-sync/setup.json`` presence, ``None`` when unknown."""
    if owner == "":
        return None
    try:
        result = run_bounded(
            ["gh", "api", f"repos/{owner}/{name}/contents/.stow-sync/setup.json"],
            timeout,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return result.returncode == 0


def _gh_repo_tree_paths(owner: str, name: str, env: dict[str, str], timeout: float) -> Any:
    """Every path in the repo's HEAD tree, or ``None`` when unknown.

    One bounded read-only call gives the whole shape, so a top-level folder that
    holds ``.config/``/``.local/`` is visible without a call per folder
    (README 12a/finding 50).
    """
    if owner == "":
        return None
    data, error = _gh_json(
        ["gh", "api", f"repos/{owner}/{name}/git/trees/HEAD?recursive=1"], timeout, env
    )
    if error is not None or not isinstance(data, dict):
        return None
    tree = data.get("tree")
    if not isinstance(tree, list):
        return None
    return [str(item.get("path")) for item in tree if isinstance(item, dict) and item.get("path")]


def _run_with_deadline(
    items: list[Any],
    worker: Any,
    deadline: float,
    concurrency: int = CANDIDATES_CONCURRENCY,
) -> tuple[dict[Any, Any], list[Any]]:
    """Map ``worker`` over ``items`` with bounded concurrency and a deadline.

    Returns ``(results, pending)``: ``results`` maps an item to the worker's
    return value for every item that finished before ``deadline``; ``pending``
    lists everything that did not (partial results, README 11c.1). A worker
    exception becomes ``None`` for that item; the deadline is never exceeded.
    """
    results: dict[Any, Any] = {}
    pending: list[Any] = []
    if not items:
        return results, pending
    workers = max(1, int(concurrency))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    try:
        iterator = iter(items)
        inflight: dict[concurrent.futures.Future[Any], Any] = {}

        def top_up() -> None:
            while len(inflight) < workers and time.monotonic() < deadline:
                try:
                    item = next(iterator)
                except StopIteration:
                    return
                inflight[pool.submit(worker, item)] = item

        top_up()
        while inflight:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done, _ = concurrent.futures.wait(
                inflight, timeout=remaining, return_when=concurrent.futures.FIRST_COMPLETED
            )
            if not done:
                break
            for future in done:
                item = inflight.pop(future)
                try:
                    results[item] = future.result()
                except Exception:  # noqa: BLE001 - a failed probe is simply unknown
                    results[item] = None
            top_up()
        for future in inflight:
            future.cancel()
        pending = list(inflight.values()) + list(iterator)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results, pending


def cmd_setup_candidates(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Read-only detection of the user's dotfiles-candidate repos (README 11c.1).

    Groups the account's repos into ``definitive`` (contains
    ``.stow-sync/setup.json``), ``likely`` (root has Stow-package shape) and
    ``others``. Returns within ``CANDIDATES_DEADLINE_SECONDS`` with partial
    results; ``hint`` flags name/description/topic matches.
    """
    if _which("gh") is None:
        return {"ok": False, "error": "GitHub CLI (gh) is not installed."}
    env = _gh_env()
    started = time.monotonic()
    repos, error = _setup_gh_repos(env)
    if repos is None:
        return {"ok": False, "error": error or "could not list your GitHub repos"}
    owner = _repo_owner(repos[0]["url"]) if repos else ""
    deadline = started + CANDIDATES_DEADLINE_SECONDS

    definitive: set[str] = set()
    search_timeout = max(0.5, min(CANDIDATES_API_TIMEOUT, deadline - time.monotonic()))
    found = _gh_search_recipe_repos(owner, env, search_timeout)
    if found:
        definitive.update(repo["name"] for repo in repos if repo["name"] in found)

    remaining = [repo for repo in repos if repo["name"] not in definitive]
    recipe_results, recipe_pending = _run_with_deadline(
        [(owner, repo["name"]) for repo in remaining],
        lambda pair: _gh_repo_has_recipe(pair[0], pair[1], env, CANDIDATES_API_TIMEOUT),
        deadline,
    )
    definitive.update(
        name for (owner_name, name), value in recipe_results.items() if value is True
    )

    shape_targets = [repo for repo in remaining if repo["name"] not in definitive]
    shape_results, shape_pending = _run_with_deadline(
        [(owner, repo["name"]) for repo in shape_targets],
        lambda pair: _gh_repo_tree_paths(pair[0], pair[1], env, CANDIDATES_API_TIMEOUT),
        deadline,
    )
    likely: set[str] = set()
    for (_owner_name, name), entries in shape_results.items():
        if _repo_looks_like_stow(entries):
            likely.add(name)

    def make_entry(repo: dict[str, Any], tier: str) -> dict[str, Any]:
        return {
            "name": repo["name"],
            "url": repo["url"],
            "private": bool(repo["private"]),
            "hint": _repo_hint(repo),
            "tier": tier,
            "detail": {"definitive": "setup recipe", "likely": "stow-like"}.get(tier, ""),
        }

    return {
        "ok": True,
        "owner": owner,
        "definitive": [make_entry(r, "definitive") for r in repos if r["name"] in definitive],
        "likely": [
            make_entry(r, "likely")
            for r in repos
            if r["name"] in likely and r["name"] not in definitive
        ],
        "others": [
            make_entry(r, "other")
            for r in repos
            if r["name"] not in definitive and r["name"] not in likely
        ],
        "took_ms": int((time.monotonic() - started) * 1000),
        "partial": bool(recipe_pending) or bool(shape_pending),
    }


def _classify_conflict(entry: dict[str, str]) -> dict[str, Any]:
    """Classify one parsed stow conflict as identical / different / blocked."""
    base = {"target": entry["target"], "source": entry["source"], "message": entry["message"]}
    target = entry["target_abs"]
    if entry["form"] == "not-owned":
        return {**base, "kind": "blocked", "reason": "target is a symlink not owned by stow"}
    if os.path.islink(target):
        return {**base, "kind": "blocked", "reason": "target is a symlink"}
    if os.path.isdir(target):
        return {**base, "kind": "different"}
    source = entry.get("source_abs") or ""
    if source and os.path.isfile(source) and os.path.isfile(target):
        try:
            if sha256_file(target) == sha256_file(source):
                return {**base, "kind": "identical"}
        except OSError:
            pass
    return {**base, "kind": "different"}


def classify_setup_package(repo_path: str, target_dir: str, package: str) -> dict[str, Any]:
    """Dry-run one package and classify it: already / new / conflicts / blocked."""
    dry = stow_dry_run(repo_path, target_dir, package)
    text = _decode(dry.stderr)
    raw = parse_conflict_entries(text, target_dir)
    if not raw and dry.returncode == 0:
        pending = parse_pending_links(text, target_dir)
        if pending:
            return {"status": "new", "links": pending, "conflicts": []}
        return {"status": "already", "links": [], "conflicts": []}
    classified = [_classify_conflict(entry) for entry in raw]
    if not classified:
        return {
            "status": "blocked",
            "links": [],
            "conflicts": [
                {
                    "target": "",
                    "source": "",
                    "message": _short_error(dry),
                    "kind": "blocked",
                    "reason": "stow reported a failure it did not classify",
                }
            ],
        }
    blocked = [c for c in classified if c["kind"] == "blocked"]
    return {"status": "blocked" if blocked else "conflicts", "links": [], "conflicts": classified}


def _systemctl_state(unit: str) -> str | None:
    """``systemctl --user is-enabled`` state, or ``None`` when undetectable."""
    try:
        result = run_bounded(["systemctl", "--user", "is-enabled", unit], 10)
    except (subprocess.TimeoutExpired, OSError):
        return None
    state = _decode(result.stdout).strip()
    return state or "not-found"


def _service_stopped_and_disabled(unit: str) -> bool:
    """True when ``unit`` is confirmed stopped and disabled (or gone).

    ``systemctl --user disable --now`` can exit non-zero for a unit that no
    longer exists. Undo needs a real state check, not just the exit code, before
    it unstows: a still-enabled unit leaves a dangling ``*.wants`` link (B3).
    """
    try:
        active = run_bounded(["systemctl", "--user", "is-active", unit], 10)
    except (subprocess.TimeoutExpired, OSError):
        return False
    if _decode(active.stdout).strip() == "active":
        return False
    # The same reading as everywhere else: an empty answer is a unit systemd no
    # longer knows (older systemd prints nothing for it).
    return _systemctl_state(unit) in ("disabled", "not-found")


def _build_setup_services(recipe: dict[str, Any]) -> list[dict[str, Any]]:
    services: list[dict[str, Any]] = []
    for unit in recipe["services"]:
        state = _systemctl_state(unit)
        if state is None or state == "enabled":
            continue
        services.append({"unit": unit, "enabled": False, "state": state})
    return services


def _build_setup_requires(recipe: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for name in recipe["requires"]:
        found = shutil.which(name)
        entries.append({"name": name, "found": found is not None, "path": found})
    return entries


def build_setup_plan(recipe: dict[str, Any], machine_skip: list[str] | None = None) -> dict[str, Any]:
    """Build the deterministic setup plan (README section 8a step 1).

    ``machine_skip`` adds this machine's ``machines.<host>.skip_packages`` to the
    recipe's own list, so a package skipped on this host is never linked here
    while another machine still links it (C7).
    """
    target_dir = os.path.expanduser("~")
    skip = set(recipe["skip_packages"])
    skip.update(machine_skip or [])
    clone: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    for repo in sorted(recipe["repos"], key=lambda item: item["order"]):
        repo_path = expand_path(repo["path"])
        if not os.path.isdir(repo_path):
            clone.append(
                {
                    "path": to_tilde(repo_path),
                    "url": repo["url"],
                    "order": repo["order"],
                    "private": repo["private"],
                }
            )
            continue
        if repo["packages"] == "auto":
            packages = detect_packages(repo_path)
        else:
            packages = list(repo["packages"])
        for package in packages:
            if package in skip:
                continue
            result = classify_setup_package(repo_path, target_dir, package)
            links.append(
                {
                    "repo": to_tilde(repo_path),
                    "package": package,
                    "status": result["status"],
                    "links": result["links"],
                    "conflicts": result["conflicts"],
                    "files_to_backup": sum(
                        1 for c in result["conflicts"] if c["kind"] in ("identical", "different")
                    ),
                }
            )
    services = _build_setup_services(recipe)
    requires = _build_setup_requires(recipe)
    post: list[dict[str, Any]] = []
    for entry in recipe["post"]:
        needs = list(entry.get("needs", []))
        missing = [name for name in needs if shutil.which(name) is None]
        # A declarative precondition (README 12c answer 3): a glob that must
        # match at least one path under $HOME.
        requires_path = entry.get("requires_path", "")
        if requires_path and not glob.glob(os.path.expanduser(requires_path)):
            missing.append(requires_path)
        available = not missing
        reason = ""
        if not available:
            reason = entry.get("requires_hint") or ("needs " + missing[0])
        # An unavailable step is never enabled by default (README 10a.3), but it
        # stays in the plan so the Review can show it disabled with its reason.
        post.append(
            {
                "id": entry["id"],
                "label": entry["label"],
                "argv": list(entry["argv"]),
                "timeout_s": entry["timeout_s"],
                "needs": needs,
                "available": available,
                "missing": missing,
                "reason": reason,
                "default": bool(entry.get("default")) and available,
            }
        )
    summary = {
        "repos_to_clone": len(clone),
        "packages_to_link": sum(1 for l in links if l["status"] in ("new", "conflicts")),
        "files_to_backup": sum(l["files_to_backup"] for l in links),
        "blocked_packages": sum(1 for l in links if l["status"] == "blocked"),
        "services_to_enable": len(services),
        "missing_tools": sum(1 for r in requires if not r["found"]),
    }
    summary["nothing_to_do"] = (
        summary["repos_to_clone"] == 0
        and summary["packages_to_link"] == 0
        and summary["files_to_backup"] == 0
        and summary["blocked_packages"] == 0
    )
    return {
        "version": SETUP_RECIPE_VERSION,
        "clone": clone,
        "link": links,
        "services": services,
        "requires": requires,
        "post": post,
        "notes": list(recipe["notes"]),
        "summary": summary,
    }


def setup_plan_path(state_dir: str) -> str:
    return os.path.join(state_dir, SETUP_PLAN_FILENAME)


def _setup_plan_canonical(plan: dict[str, Any]) -> str:
    return json.dumps(plan, sort_keys=True, separators=(",", ":"))


def _setup_plan_token(canonical: str, created: str) -> str:
    return hashlib.sha256((canonical + "|" + created).encode("utf-8")).hexdigest()


def save_setup_plan(state_dir: str, recipe_path: str, plan: dict[str, Any]) -> tuple[str, str]:
    """Persist the plan token (dir 0700, file 0600, atomic) and return it."""
    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    canonical = _setup_plan_canonical(plan)
    token = _setup_plan_token(canonical, created)
    os.makedirs(state_dir, 0o700, exist_ok=True)
    _write_json_atomic(
        setup_plan_path(state_dir),
        {
            "version": SETUP_RECIPE_VERSION,
            "token": token,
            "created": created,
            "canonical": canonical,
            "plan": plan,
            "recipe_path": recipe_path,
        },
        0o600,
        prefix=".setup-plan-",
    )
    return token, created


def _load_setup_plan(state_dir: str) -> dict[str, Any] | None:
    path = setup_plan_path(state_dir)
    if not os.path.lexists(path):
        return None
    try:
        text = read_text_bounded(path, MAX_STATE_BYTES)
        data = json.loads(text) if text else None
    except (CommandError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _default_recipe_path() -> str:
    return setup_recipe_file(os.path.expanduser(os.path.join("~", ".dotfiles")))


def cmd_setup_plan(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Build the setup plan and store its 10-minute token (README 8.1/8a)."""
    recipe_arg = opt_value(args, "--recipe")
    recipe_path = expand_path(recipe_arg) if recipe_arg else _default_recipe_path()
    recipe = load_setup_recipe_file(recipe_path)
    machine = machine_overrides_for(config_path)
    plan = build_setup_plan(recipe, machine["skip_packages"])
    state = resolve_state_dir(state_dir)
    token, created = save_setup_plan(state, recipe_path, plan)
    result: dict[str, Any] = {
        "ok": True,
        "token": token,
        "created": created,
        "recipe": to_tilde(recipe_path),
        "plan": plan,
        "summary": plan["summary"],
    }
    if machine["error"]:
        result["machine_error"] = machine["error"]
    return result


def _new_backup_id(state_dir: str) -> str:
    base = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    root = os.path.join(state_dir, SETUP_BACKUPS_DIRNAME)
    candidate = base
    suffix = 1
    while os.path.exists(os.path.join(root, candidate)):
        suffix += 1
        candidate = f"{base}-{suffix}"
    return candidate


def _path_type_info(path: str) -> dict[str, Any]:
    st = os.lstat(path)
    mode = st.st_mode
    if stat.S_ISLNK(mode):
        return {
            "type": "symlink",
            "mode": format(stat.S_IMODE(mode), "04o"),
            "sha256": None,
            "link_target": os.readlink(path),
        }
    if stat.S_ISDIR(mode):
        return {
            "type": "dir",
            "mode": format(stat.S_IMODE(mode), "04o"),
            "sha256": None,
            "link_target": None,
        }
    sha = sha256_file(path) if stat.S_ISREG(mode) else None
    return {
        "type": "file",
        "mode": format(stat.S_IMODE(mode), "04o"),
        "sha256": sha,
        "link_target": None,
    }


def _setup_perform_move(src: str, dst: str) -> None:
    """Move ``src`` onto ``dst`` on the same filesystem, preserving type/mode.

    Refuses when ``dst`` already exists: a ``shutil.move`` fallback would place
    the source *inside* an existing destination directory, so a backup would
    land at a nested wrong path and undo could not find it. A cross-filesystem
    move is refused too — the backup folder must live on the same filesystem as
    ``$HOME`` (README section 8a apply).
    """
    if os.path.lexists(dst):
        raise CommandError(
            "refusing to overwrite an existing path: " + dst + " (moving " + src + ")"
        )
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            raise CommandError(
                "cannot move across filesystems (backups must live on the same "
                "filesystem as $HOME): " + src + " -> " + dst
            )
        raise


def _setup_backup_one(
    manifest: dict[str, Any],
    manifest_path: str,
    backup_root: str,
    target_abs: str,
    home: str,
) -> dict[str, Any]:
    """Record one conflict move in the manifest, fsync, then perform the move.

    The manifest is written *before* the move so a crash mid-apply is undoable
    (README section 8a step 3).
    """
    rel = os.path.relpath(target_abs, home)
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        raise CommandError("refusing to back up a path outside $HOME: " + target_abs)
    info = _path_type_info(target_abs)
    move = {
        "path": to_tilde(target_abs),
        "backup": rel,
        "type": info["type"],
        "mode": info["mode"],
        "sha256": info["sha256"],
        "link_target": info["link_target"],
    }
    if move not in manifest["moves"]:
        manifest["moves"].append(move)
    _write_json_atomic(manifest_path, manifest, 0o600, prefix=".manifest-", fsync=True)
    backup_path = os.path.join(backup_root, "files", rel)
    _setup_perform_move(target_abs, backup_path)
    return move


def _setup_move_back(
    manifest: dict[str, Any],
    manifest_path: str,
    backup_root: str,
    move: dict[str, Any],
    target_abs: str,
) -> None:
    """Restore one backup, removing an apply-created symlink first."""
    backup_path = os.path.join(backup_root, "files", move["backup"])
    if os.path.islink(target_abs):
        os.unlink(target_abs)
    if os.path.lexists(backup_path):
        os.makedirs(os.path.dirname(target_abs) or ".", exist_ok=True)
        _setup_perform_move(backup_path, target_abs)
    if move in manifest["moves"]:
        manifest["moves"].remove(move)


def _setup_rollback_moves(
    manifest: dict[str, Any],
    manifest_path: str,
    backup_root: str,
    moves: list[dict[str, Any]],
) -> None:
    for move in reversed(moves):
        try:
            _setup_move_back(manifest, manifest_path, backup_root, move, expand_path(move["path"]))
        except OSError:
            continue
    _write_json_atomic(manifest_path, manifest, 0o600, prefix=".manifest-", fsync=True)


def _is_apply_link(target: Any, repo_path: str) -> bool:
    path = expand_path(target) if isinstance(target, str) else ""
    if not path or not os.path.islink(path):
        return False
    real = os.path.realpath(path)
    return _under(real, os.path.realpath(repo_path))


def _path_matches_move(move: dict[str, Any], path: str) -> bool:
    if not os.path.lexists(path):
        return False
    kind = move.get("type")
    if kind == "symlink":
        return os.path.islink(path) and os.readlink(path) == move.get("link_target")
    if kind == "dir":
        return os.path.isdir(path) and not os.path.islink(path)
    if os.path.islink(path) or not os.path.isfile(path):
        return False
    recorded = move.get("sha256")
    return recorded is None or sha256_file(path) == recorded


def setup_progress_path(state_dir: str) -> str:
    return os.path.join(state_dir, SETUP_PROGRESS_FILENAME)


_CLONE_PROGRESS_RE = re.compile(
    r"(Receiving objects|Resolving deltas|Compressing objects|Counting objects|Enumerating objects):\s*(\d+)%"
    r"(?:\s*\((\d+)/(\d+)\))?(?:\s*,\s*([0-9.]+\s*[KMGT]?i?B))?"
)


def parse_git_clone_progress(text: str) -> dict[str, Any] | None:
    """Last progress tuple in ``git clone --progress`` stderr (README 11b.2).

    Git writes one ``\\r``-updated line per phase, e.g.
    ``Receiving objects:  45% (1234/2742), 410.20 MiB | 5.2 MiB/s``. Returns the
    last seen ``{phase, percent, size}``, or ``None`` when there is none.
    """
    last: dict[str, Any] | None = None
    for chunk in re.split(r"[\r\n]", text or ""):
        match = _CLONE_PROGRESS_RE.search(chunk)
        if match:
            last = {
                "phase": match.group(1),
                "percent": int(match.group(2)),
                "size": (match.group(5) or "").strip(),
            }
    return last


def write_clone_progress(
    state_dir: str, item: str, progress: dict[str, Any] | None, state: str
) -> None:
    """Write one repo's clone progress to ``setup-progress.json`` (README 11b.2)."""
    finished = state in ("done", "failed")
    payload = {
        "version": 1,
        "phase": "clone",
        "item": str(item),
        "done": 1 if state == "done" else 0,
        "total": 1,
        "percent": (progress or {}).get("percent"),
        "size": (progress or {}).get("size", ""),
        "state": str(state),
        "items": [{"kind": "clone", "id": str(item), "state": str(state)}],
    }
    try:
        os.makedirs(state_dir, 0o700, exist_ok=True)
        _write_json_atomic(setup_progress_path(state_dir), payload, 0o600, prefix=".progress-")
    except OSError:
        pass
    _ = finished


def _refuse_real_setup(state_dir: str | None, command: str) -> dict[str, Any] | None:
    """Refuse a mutating setup command on the real HOME unless opted in.

    Defence in depth for incident 2026-10-10 (README 10.0): the panel passes an
    explicit ``--state-dir`` (test or configured) or sets
    ``STOW_SYNC_ALLOW_REAL_SETUP=1`` on its real request path. A stray call with
    neither must never touch the real HOME.
    """
    if state_dir is None and os.environ.get("STOW_SYNC_ALLOW_REAL_SETUP") != "1":
        return {
            "ok": False,
            "error": command
            + " needs an explicit --state-dir (or STOW_SYNC_ALLOW_REAL_SETUP=1)",
        }
    return None


def write_setup_progress(
    state_dir: str, phase: str, current: str, items: list[dict[str, Any]]
) -> None:
    """Atomically write per-item setup progress (README 11a.4).

    The panel watches this file to tick the Apply checklist as items finish. A
    write failure is never fatal — progress is best-effort UI feedback.
    """
    finished = ("done", "failed", "skipped")
    done = sum(1 for item in items if item.get("state") in finished)
    payload = {
        "version": 1,
        "phase": str(phase),
        "item": str(current),
        "done": done,
        "total": len(items),
        "items": [
            {
                "kind": str(item.get("kind", "")),
                "id": str(item.get("id", "")),
                "state": str(item.get("state", "waiting")),
            }
            for item in items
        ],
    }
    try:
        os.makedirs(state_dir, 0o700, exist_ok=True)
        _write_json_atomic(setup_progress_path(state_dir), payload, 0o600, prefix=".progress-")
    except OSError:
        pass


def _selected_post_commands(plan: dict[str, Any], args: list[str]) -> list[dict[str, Any]]:
    override = opt_value(args, "--post")
    if override is not None:
        wanted = [part.strip() for part in override.split(",") if part.strip()]
        by_id = {entry["id"]: entry for entry in plan["post"]}
        return [by_id[i] for i in wanted if i in by_id]
    return [entry for entry in plan["post"] if entry.get("default")]


_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# Progress-bar block glyphs a tool like mise prints inline (README 11d.2).
_PROGRESS_GLYPHS = frozenset("\u2588\u2589\u258a\u258b\u258c\u258d\u258e\u258f\u2591\u2592\u2593")


def clean_output_text(text: str, limit: int = 200) -> str:
    """Strip ANSI codes, CR segments and progress-bar glyphs from one line.

    A tool that redraws progress with ``\\r`` leaves several segments; only the
    last one is meaningful, so everything before the final ``\\r`` is dropped
    (README 11d.2 / finding 42). Runs of whitespace collapse to one space.
    """
    cleaned = _ANSI_RE.sub("", text or "")
    if "\r" in cleaned:
        cleaned = cleaned.rsplit("\r", 1)[-1]
    cleaned = "".join(ch for ch in cleaned if ch not in _PROGRESS_GLYPHS)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def _last_nonempty_line(text: str, limit: int = 200) -> str | None:
    """The last non-empty cleaned line of a process' output, capped at ``limit``."""
    for raw in reversed((text or "").splitlines()):
        cleaned = clean_output_text(raw, limit)
        if cleaned:
            return cleaned
    return None


def _run_setup_post(
    plan: dict[str, Any], args: list[str], home: str, on_step: Any = None
) -> list[dict[str, Any]]:
    """Run the selected post steps, skipping any whose ``needs`` are missing.

    Every result carries ``state`` (``ran``/``failed``/``skipped``), ``exit``
    and ``last_line`` so the UI can show what each step actually did (README
    10a.3/10a.4). ``on_step(id, state)`` is called as each step starts and
    finishes so the caller can stream progress (README 11a.4).
    """
    results: list[dict[str, Any]] = []
    for entry in _selected_post_commands(plan, args):
        if entry.get("available") is False:
            missing = entry.get("missing") or []
            reason = ("needs " + ", ".join(missing)) if missing else "unavailable"
            results.append(
                {
                    "id": entry["id"],
                    "ok": False,
                    "state": "skipped",
                    "exit": None,
                    "last_line": None,
                    "reason": reason,
                    "error": None,
                }
            )
            if on_step:
                on_step(entry["id"], "skipped")
            continue
        if on_step:
            on_step(entry["id"], "running")
        argv = [expand_path(part) for part in entry["argv"]]
        timeout = entry.get("timeout_s", 300)
        try:
            result = run_bounded(argv, timeout, cwd=home, env=os.environ.copy())
        except subprocess.TimeoutExpired:
            results.append(
                {
                    "id": entry["id"],
                    "ok": False,
                    "state": "failed",
                    "exit": None,
                    "last_line": None,
                    "reason": None,
                    "error": f"post command timed out after {timeout}s",
                }
            )
            if on_step:
                on_step(entry["id"], "failed")
            continue
        except OSError as exc:
            results.append(
                {
                    "id": entry["id"],
                    "ok": False,
                    "state": "failed",
                    "exit": None,
                    "last_line": None,
                    "reason": None,
                    "error": _shorten(str(exc)),
                }
            )
            if on_step:
                on_step(entry["id"], "failed")
            continue
        combined = _decode(result.stdout) + "\n" + _decode(result.stderr)
        ok = result.returncode == 0
        results.append(
            {
                "id": entry["id"],
                "ok": ok,
                "state": "ran" if ok else "failed",
                "exit": result.returncode,
                "last_line": _last_nonempty_line(combined),
                "reason": None,
                "error": None if ok else _short_error(result),
            }
        )
        if on_step:
            on_step(entry["id"], "done" if ok else "failed")
    return results


def cmd_setup_apply(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Apply a reviewed plan, backing up every conflict first (README 8a)."""
    refusal = _refuse_real_setup(state_dir, "setup-apply")
    if refusal is not None:
        return refusal
    token_arg = opt_value(args, "--token")
    state = resolve_state_dir(state_dir)
    stored = _load_setup_plan(state)
    if not token_arg or not stored:
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    required = ("token", "created", "canonical", "plan")
    if any(not stored.get(key) for key in required) or not isinstance(stored.get("plan"), dict):
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    try:
        created_dt = datetime.fromisoformat(str(stored["created"]))
    except (TypeError, ValueError):
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    if created_dt.tzinfo is None:
        created_dt = created_dt.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - created_dt).total_seconds()
    if age < 0 or age > SETUP_PLAN_TTL_SECONDS:
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    if token_arg != stored["token"]:
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    if _setup_plan_token(str(stored["canonical"]), str(stored["created"])) != stored["token"]:
        return {"ok": False, "error": SETUP_PLAN_ERROR}

    recipe_path = stored.get("recipe_path") or opt_value(args, "--recipe")
    if not _setup_str(recipe_path):
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    try:
        recipe = load_setup_recipe_file(expand_path(recipe_path))
        # Rebuild with the same machine overrides the plan was built with, or a
        # plan that skips a package on this host never matches (B2).
        machine = machine_overrides_for(config_path)
        fresh_plan = build_setup_plan(recipe, machine["skip_packages"])
    except CommandError:
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    if _setup_plan_canonical(fresh_plan) != stored["canonical"]:
        return {"ok": False, "error": SETUP_PLAN_ERROR}
    plan = stored["plan"]

    # Per-item progress for the panel's live Apply checklist (README 11a.4).
    progress_items: list[dict[str, Any]] = []
    for link in plan.get("link", []):
        progress_items.append(
            {"kind": "package", "id": link["repo"] + " \u00b7 " + link["package"], "state": "waiting"}
        )
    for service in plan.get("services", []):
        progress_items.append({"kind": "service", "id": service["unit"], "state": "waiting"})
    for post_step in _selected_post_commands(plan, args):
        progress_items.append({"kind": "post", "id": post_step["id"], "state": "waiting"})

    def mark_progress(kind: str, item_id: str, item_state: str) -> None:
        for item in progress_items:
            if item["kind"] == kind and item["id"] == item_id:
                item["state"] = item_state
        write_setup_progress(state, "apply", item_id, progress_items)

    write_setup_progress(state, "apply", "", progress_items)

    home = os.path.expanduser("~")
    # A steps-only run (nothing to clone or link) changes no files, so it needs
    # no undoable backup (README Unit 15c/finding 89): no backup dir, no
    # manifest, no Undo entry. Post steps and services still run.
    steps_only = not plan.get("clone") and all(
        str(link.get("status") or "") == "already" for link in plan.get("link", [])
    )
    backup_id = ""
    backup_root = ""
    manifest_path = ""
    manifest: dict[str, Any] = {
        "version": 1,
        "id": "",
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "home": home,
        "target": "~",
        "moves": [],
        "packages": [],
        "services": [],
        "post": [],
    }

    def write_manifest() -> None:
        if not steps_only:
            _write_json_atomic(manifest_path, manifest, 0o600, prefix=".manifest-", fsync=True)

    if not steps_only:
        backup_id = _new_backup_id(state)
        backup_root = os.path.join(state, SETUP_BACKUPS_DIRNAME, backup_id)
        os.makedirs(backup_root, 0o700, exist_ok=True)
        manifest["id"] = backup_id
        manifest_path = os.path.join(backup_root, "manifest.json")
        write_manifest()

    # Apply never clones: a repo must already be on disk from Connect, so the
    # reviewed plan is the only thing that runs. A repo still missing at apply
    # time is reported and left untouched (README section 8a apply).
    skipped: list[dict[str, Any]] = []
    for entry in plan.get("clone", []):
        skipped.append(
            {
                "path": entry["path"],
                "url": entry.get("url"),
                "status": "repo-missing",
                "reason": "Run Connect again",
            }
        )

    applied: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    packages: list[dict[str, Any]] = []
    for link in plan.get("link", []):
        repo_path = expand_path(link["repo"])
        target_dir = home
        pid = link["repo"] + " \u00b7 " + link["package"]
        if link["status"] == "already":
            skipped.append({"repo": link["repo"], "package": link["package"], "status": "already"})
            packages.append(
                {"repo": link["repo"], "package": link["package"], "state": "already"}
            )
            mark_progress("package", pid, "done")
            continue
        if link["status"] == "blocked":
            skipped.append(
                {
                    "repo": link["repo"],
                    "package": link["package"],
                    "status": link["status"],
                    "conflicts": link["conflicts"],
                }
            )
            packages.append(
                {"repo": link["repo"], "package": link["package"], "state": "blocked"}
            )
            mark_progress("package", pid, "failed")
            continue
        mark_progress("package", pid, "running")
        pkg_moves: list[dict[str, Any]] = []
        for conflict in link.get("conflicts", []):
            if conflict["kind"] == "blocked":
                continue
            target_abs = expand_path(conflict["target"])
            pkg_moves.append(_setup_backup_one(manifest, manifest_path, backup_root, target_abs, home))
        try:
            real = stow_real(repo_path, target_dir, link["package"])
            stow_error: str | None = None if real.returncode == 0 else _short_error(real)
        except subprocess.TimeoutExpired:
            stow_error = "stow timed out"
        if stow_error is not None:
            _setup_rollback_moves(manifest, manifest_path, backup_root, pkg_moves)
            failed.append({"repo": link["repo"], "package": link["package"], "error": stow_error})
            packages.append(
                {"repo": link["repo"], "package": link["package"], "state": "failed"}
            )
            manifest["packages"].append(
                {"repo": link["repo"], "package": link["package"], "status": "failed"}
            )
            write_manifest()
            mark_progress("package", pid, "failed")
            continue
        actions = parse_stow_actions(_decode(real.stderr), target_dir)
        applied.append(
            {
                "repo": link["repo"],
                "package": link["package"],
                "status": "applied",
                "actions": actions,
                "files_backed_up": len(pkg_moves),
            }
        )
        packages.append({"repo": link["repo"], "package": link["package"], "state": "applied"})
        manifest["packages"].append(
            {
                "repo": link["repo"],
                "package": link["package"],
                "status": "applied",
                "targets": [move["path"] for move in pkg_moves],
            }
        )
        write_manifest()
        mark_progress("package", pid, "done")

    services_results: list[dict[str, Any]] = []
    if plan.get("services"):
        try:
            run_bounded(["systemctl", "--user", "daemon-reload"], 30)
        except (subprocess.TimeoutExpired, OSError):
            pass
        for service in plan["services"]:
            unit = service["unit"]
            error: str | None = None
            mark_progress("service", unit, "running")
            try:
                result = run_bounded(["systemctl", "--user", "enable", "--now", unit], 60)
                ok = result.returncode == 0
                if not ok:
                    error = _short_error(result)
            except subprocess.TimeoutExpired:
                ok = False
                error = "systemctl timed out"
            except OSError as exc:
                ok = False
                error = _shorten(str(exc))
            services_results.append(
                {"unit": unit, "ok": ok, "state": "enabled" if ok else "failed", "error": error}
            )
            manifest["services"].append({"unit": unit, "ok": ok})
            mark_progress("service", unit, "done" if ok else "failed")
    write_manifest()

    config_targets = {os.path.normpath(default_config_path())}
    if config_path:
        config_targets.add(os.path.normpath(expand_path(config_path)))
    replaced = {os.path.normpath(expand_path(move["path"])) for move in manifest["moves"]}
    config_reloaded = False
    if replaced & config_targets:
        try:
            load_config(config_path)
            config_reloaded = True
        except (OSError, ValueError):
            config_reloaded = False

    post_results = _run_setup_post(
        plan, args, home, on_step=lambda pid, state: mark_progress("post", pid, state)
    )
    manifest["post"] = [{"id": entry["id"], "ok": entry["ok"]} for entry in post_results]
    write_manifest()

    moved = [
        {"path": move["path"], "backup": os.path.join(backup_root, "files", move["backup"])}
        for move in manifest["moves"]
    ]
    return {
        "ok": True,
        "backup": backup_id,
        "backup_dir": backup_root,
        "steps_only": steps_only,
        "applied": applied,
        "failed": failed,
        "skipped": skipped,
        "packages": packages,
        "moved": moved,
        "services": services_results,
        "post": post_results,
        "notes": list(plan.get("notes", [])),
        "config_reloaded": config_reloaded,
        "summary": {
            "applied": len(applied),
            "failed": len(failed),
            "skipped": len(skipped),
            "backups": len(manifest["moves"]),
        },
    }


def cmd_setup_undo(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Un-stow this apply's packages and restore every backup (README 8a)."""
    refusal = _refuse_real_setup(state_dir, "setup-undo")
    if refusal is not None:
        return refusal
    backup_id = opt_value(args, "--backup")
    if not _setup_str(backup_id):
        raise CommandError("missing --backup")
    state = resolve_state_dir(state_dir)
    backup_root = os.path.join(state, SETUP_BACKUPS_DIRNAME, backup_id)
    manifest_path = os.path.join(backup_root, "manifest.json")
    if not os.path.isfile(manifest_path):
        return {"ok": False, "error": "unknown backup: " + str(backup_id)}
    try:
        text = read_text_bounded(manifest_path, MAX_STATE_BYTES)
        manifest = json.loads(text) if text else {}
    except (CommandError, ValueError) as exc:
        return {"ok": False, "error": "cannot read backup: " + _shorten(str(exc))}
    home = manifest.get("home") or os.path.expanduser("~")
    target_dir = expand_path(manifest.get("target", "~")) or home
    if manifest.get("undone"):
        return {"ok": False, "error": "already undone: " + str(backup_id)}

    # Undo must disable every service the apply enabled BEFORE unstowing, or the
    # `*.wants` symlink is left dangling once the unit is unstowed (finding 28).
    services_disabled: list[dict[str, Any]] = []
    for service in manifest.get("services", []):
        unit = service.get("unit")
        if not unit:
            continue
        error: str | None = None
        try:
            result = run_bounded(["systemctl", "--user", "disable", "--now", unit], 60)
            ok = result.returncode == 0
            if not ok:
                error = _short_error(result)
        except subprocess.TimeoutExpired:
            ok = False
            error = "systemctl timed out"
        except OSError as exc:
            ok = False
            error = _shorten(str(exc))
        if not ok and _service_stopped_and_disabled(unit):
            # A non-zero disable still counts when the unit is really gone.
            ok = True
            error = None
        services_disabled.append({"unit": unit, "ok": ok, "error": error})

    if any(entry["ok"] is not True for entry in services_disabled):
        # Never unstow behind a service that is still enabled: the `*.wants`
        # link would dangle (finding 28) and Undo would be recorded as done
        # while the shutdown failed. Stay pending; a retry re-runs the
        # idempotent `disable --now` (B3).
        return {
            "ok": True,
            "undone": False,
            "backup": backup_id,
            "unstowed": [],
            "refused": [],
            "restored": [],
            "errors": [],
            "services_disabled": services_disabled,
        }

    unstowed: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    refused_paths: set[str] = set()
    for pkg in manifest.get("packages", []):
        if pkg.get("status") != "applied":
            continue
        repo_path = expand_path(pkg["repo"])
        bad = [t for t in pkg.get("targets", []) if not _is_apply_link(t, repo_path)]
        if bad:
            refused.append(
                {"repo": pkg["repo"], "package": pkg["package"], "paths": bad}
            )
            for path in bad:
                refused_paths.add(os.path.normpath(expand_path(path)))
            continue
        try:
            result = run_bounded(
                ["stow", "-D", "-v", "-d", repo_path, "-t", target_dir, pkg["package"]],
                30,
                env=stow_env(),
            )
        except subprocess.TimeoutExpired:
            refused.append({"repo": pkg["repo"], "package": pkg["package"], "error": "stow timed out"})
            continue
        if result.returncode != 0:
            refused.append(
                {"repo": pkg["repo"], "package": pkg["package"], "error": _short_error(result)}
            )
            continue
        unstowed.append({"repo": pkg["repo"], "package": pkg["package"]})

    restored: list[str] = []
    errors: list[dict[str, Any]] = []
    for move in manifest.get("moves", []):
        target_abs = expand_path(move["path"])
        if os.path.normpath(target_abs) in refused_paths:
            errors.append({"path": move["path"], "error": "destination is not this apply's symlink"})
            continue
        backup_path = os.path.join(backup_root, "files", move["backup"])
        try:
            if not os.path.lexists(backup_path):
                if os.path.islink(target_abs):
                    raise CommandError("backup is missing")
                continue
            if os.path.islink(target_abs):
                os.unlink(target_abs)
            if os.path.lexists(target_abs):
                if _path_matches_move(move, target_abs):
                    restored.append(move["path"])
                    continue
                raise CommandError("destination changed")
            os.makedirs(os.path.dirname(target_abs) or ".", exist_ok=True)
            _setup_perform_move(backup_path, target_abs)
            if not _path_matches_move(move, target_abs):
                raise CommandError("restored bytes differ")
            restored.append(move["path"])
        except (OSError, CommandError) as exc:
            errors.append({"path": move["path"], "error": _shorten(str(exc))})

    if services_disabled:
        try:
            run_bounded(["systemctl", "--user", "daemon-reload"], 30)
        except (subprocess.TimeoutExpired, OSError):
            pass
    if not refused and not errors:
        manifest["undone"] = True
        _write_json_atomic(manifest_path, manifest, 0o600, prefix=".manifest-", fsync=True)
    undone = manifest.get("undone") is True

    return {
        "ok": True,
        "undone": undone,
        "backup": backup_id,
        "unstowed": unstowed,
        "refused": refused,
        "restored": restored,
        "errors": errors,
        "services_disabled": services_disabled,
    }


def cmd_setup_backups(
    args: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """List the backups under ``<state_dir>/setup-backups`` (read-only)."""
    state = resolve_state_dir(state_dir)
    root = os.path.join(state, SETUP_BACKUPS_DIRNAME)
    backups: list[dict[str, Any]] = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            manifest_path = os.path.join(root, name, "manifest.json")
            if not os.path.isfile(manifest_path):
                continue
            try:
                text = read_text_bounded(manifest_path, MAX_STATE_BYTES)
                data = json.loads(text) if text else {}
            except (CommandError, ValueError):
                continue
            backups.append(
                {
                    "id": name,
                    "created": data.get("created"),
                    "undone": bool(data.get("undone", False)),
                    "counts": {
                        "packages": len(data.get("packages", [])),
                        "moved": len(data.get("moves", [])),
                        "services": len(data.get("services", [])),
                    },
                }
            )
    return {"ok": True, "backups": backups}


COMMANDS = {
    "version": cmd_version,
    "setup-prereqs": cmd_setup_prereqs,
    "setup-repos": cmd_setup_repos,
    "setup-candidates": cmd_setup_candidates,
    "setup-connect": cmd_setup_connect,
    "setup-clone": cmd_setup_clone,
    "setup-plan": cmd_setup_plan,
    "setup-apply": cmd_setup_apply,
    "setup-undo": cmd_setup_undo,
    "setup-backups": cmd_setup_backups,
    "status": cmd_status,
    "baseline": cmd_baseline,
    "diff": cmd_diff,
    "commit": cmd_commit,
    "push": cmd_push,
    "pull": cmd_pull,
    "restow": cmd_restow,
    "adopt": cmd_adopt,
    "ignore": cmd_ignore,
    "unignore": cmd_unignore,
    "skip": cmd_skip,
    "suggest-message": cmd_suggest_message,
}


def extract_global_args(
    argv: list[str],
) -> tuple[str | None, str | None, float | None, list[str]]:
    """Pull the global ``--config``, ``--state-dir`` and ``--deadline`` flags.

    Returns ``(config_path_or_None, state_dir_or_None, deadline_or_None,
    remaining_args)``. Both ``--flag PATH`` and ``--flag=PATH`` are accepted;
    a malformed ``--deadline`` is ignored rather than failing the command.
    """
    config_path: str | None = None
    state_dir: str | None = None
    deadline: float | None = None
    rest: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--config":
            if index + 1 < len(argv):
                config_path = argv[index + 1]
                index += 2
                continue
            index += 1
            continue
        if token.startswith("--config="):
            config_path = token[len("--config="):]
            index += 1
            continue
        if token == "--state-dir":
            if index + 1 < len(argv):
                state_dir = argv[index + 1]
                index += 2
                continue
            index += 1
            continue
        if token.startswith("--state-dir="):
            state_dir = token[len("--state-dir="):]
            index += 1
            continue
        if token == "--deadline":
            if index + 1 < len(argv):
                deadline = _deadline_value(argv[index + 1])
                index += 2
                continue
            index += 1
            continue
        if token.startswith("--deadline="):
            deadline = _deadline_value(token[len("--deadline="):])
            index += 1
            continue
        rest.append(token)
        index += 1
    return config_path, state_dir, deadline, rest


def _deadline_value(raw: str) -> float | None:
    """Parse a ``--deadline`` value; a present but unusable value is an error.

    Silently dropping the bound would let a command run past the deadline its
    caller asked for while still answering normally (review finding).
    """
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        raise CommandError("--deadline needs a number of seconds") from None
    if not seconds > 0 or seconds == float("inf"):
        raise CommandError("--deadline needs a positive number of seconds")
    return seconds


def dispatch(
    argv: list[str],
    config_path: str | None = None,
    state_dir: str | None = None,
) -> dict[str, Any]:
    """Route one already-parsed argument vector to its command handler."""
    name = argv[0] if argv else ""
    handler = COMMANDS.get(name)
    if handler is None:
        return {"ok": False, "error": "unknown command: " + (name or "<none>")}
    try:
        return handler(argv[1:], config_path, state_dir)
    except CommandError as exc:
        return {"ok": False, "error": _shorten(str(exc))}
    except subprocess.TimeoutExpired as exc:
        return {"ok": False, "error": _shorten("command timed out: " + str(exc))}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        config_path, state_dir, deadline, rest = extract_global_args(args)
        if argv is None:
            # Only a real CLI process owns signal handling; in-process callers
            # (tests) must not install one.
            install_sigterm_handler()
        set_deadline(deadline)
        if rest and rest[0] == "status" and "--short" in rest[1:]:
            # Starship integration: one plain line, not JSON (README section 7).
            text = cmd_status_short(rest[1:], config_path, state_dir)
            if text:
                sys.stdout.write(text + "\n")
            return 0
        result = dispatch(rest, config_path, state_dir)
    except Exception as exc:  # noqa: BLE001 - CLI must never print a traceback to QML
        result = {"ok": False, "error": _shorten(scrub_credentials(str(exc) or exc.__class__.__name__))}
    finally:
        # A budget never outlives the invocation that set it.
        set_deadline(None)
    text = json.dumps(result, ensure_ascii=False)
    if len(text.encode("utf-8")) > MAX_RESPONSE_BYTES:
        result = {"ok": False, "error": "response exceeds the 2 MB limit"}
        text = json.dumps(result, ensure_ascii=False)
    sys.stdout.write(text + "\n")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
