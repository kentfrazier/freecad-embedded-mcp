"""Persistence of embedded MCP server settings.

Schema (v2): includes ``local_token`` for loopback mode and ``token`` for
network mode. Settings are stored as JSON under FreeCAD's user app
data dir using the same filename as the legacy RPC server. FreeCAD is
imported lazily inside :func:`default_settings_path` so this module stays
GUI-independent until the default path is actually resolved; tests pass an
explicit path instead.

Failures are strict: an unreadable or invalid settings file raises
:class:`SettingsError` so startup fails closed instead of silently weakening
access restrictions. The legacy ``auto_start_rpc`` key is removed and is
never interpreted as v2 auto-start consent. Secrets are written atomically
(temp file + ``os.replace``) with user-only permissions.
"""

import hmac
import json
import os
import re
import secrets
import tempfile
from contextlib import contextmanager

from .ip_parse import validate_allowed_ips

SETTINGS_FILENAME = "freecad_mcp_settings.json"

DEFAULT_PORT = 9876
DEFAULT_ALLOWED_IPS = ""

LEGACY_KEYS = frozenset({"auto_start_rpc"})
_LOCAL_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_HTTP_TOKEN_RE = re.compile(r"[\t\x20-\x7e\x80-\xff]*")
_SETTINGS_KEYS = frozenset(
    {
        "port",
        "local_token",
        "token",
        "session_request_seed",
        "auto_start",
        "remote_enabled",
        "allowed_ips",
        "allowed_roots",
        "allowed_roots_resolved",
        "recovery_enabled",
        "recovery_directory",
        "allow_scripts",
        "show_project_trust_warning",
        "require_agent_sessions",
    }
)


class SettingsError(Exception):
    """Raised when settings are unreadable or invalid; callers must fail."""


class SettingsWriteAfterPrune(SettingsError):
    """Saved grants changed before the settings update failed."""


def connection_credential(settings) -> str:
    """Return the shared bearer or a separate enrollment-only credential."""
    network = bool(settings.get("remote_enabled"))
    token = settings.get("token" if network else "local_token", "")
    if not token or not settings.get("require_agent_sessions"):
        return token
    secret = settings.get("session_request_seed", "")
    if not secret:
        return ""
    purpose = b"freecad-mcp/session-request/v1/"
    scope = b"network" if network else b"loopback"
    return "request_" + hmac.digest(secret.encode("ascii"), purpose + scope, "sha256").hex()


def default_settings_path():
    """Return the settings path under FreeCAD's user app data dir.

    Imports FreeCAD lazily so importing this module never requires FreeCAD.
    """
    from FreeCAD import getUserAppDataDir

    return os.path.join(getUserAppDataDir(), SETTINGS_FILENAME)


def _default_allowed_roots():
    """Use the physical home directory when no root list has been recorded."""
    return [os.path.realpath(os.path.expanduser("~"))]


def _normalize_settings(raw, *, generate_token, resolve_roots=False, retained_roots=()):
    """Validate a raw settings mapping and return the normalized dict.

    The loopback token is always provisioned. The network token is required
    when network access is enabled. Loading provisions missing credentials.
    Saving requires the caller to provide them.
    """
    if not isinstance(raw, dict):
        raise SettingsError("Settings must be a JSON object.")

    unknown = sorted(set(raw) - _SETTINGS_KEYS - LEGACY_KEYS)
    if unknown:
        raise SettingsError(f"Unknown settings keys: {', '.join(unknown)}")

    port = raw.get("port", DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise SettingsError(f"Invalid port: {port!r}")

    remote_enabled = raw.get("remote_enabled", False)
    if not isinstance(remote_enabled, bool):
        raise SettingsError(f"Invalid remote_enabled: {remote_enabled!r}")

    local_token = _read_token(raw, "local_token")
    if not local_token and generate_token:
        local_token = secrets.token_urlsafe(32)
    if not _LOCAL_TOKEN_RE.fullmatch(local_token):
        raise SettingsError("local_token must be a 43-character URL-safe token.")

    token = _read_token(raw, "token")
    if remote_enabled and not token:
        if generate_token:
            token = secrets.token_urlsafe(32)
        else:
            raise SettingsError("remote_enabled requires a token; none is set.")

    auto_start = raw.get("auto_start", False)
    if not isinstance(auto_start, bool):
        raise SettingsError(f"Invalid auto_start: {auto_start!r}")

    allowed_ips = raw.get("allowed_ips", DEFAULT_ALLOWED_IPS)
    if not isinstance(allowed_ips, str):
        raise SettingsError(f"Invalid allowed_ips: {allowed_ips!r}")
    _, ip_errors = validate_allowed_ips(allowed_ips)
    if ip_errors:
        raise SettingsError("Invalid allowed_ips: " + "; ".join(ip_errors))

    roots = raw["allowed_roots"] if "allowed_roots" in raw else _default_allowed_roots()
    if not isinstance(roots, list):
        raise SettingsError("Invalid allowed_roots: must be a list of directory paths.")
    recorded_roots = raw.get("allowed_roots_resolved", False)
    if not isinstance(recorded_roots, bool):
        raise SettingsError("Invalid allowed_roots_resolved: must be a boolean.")
    normalized_roots = []
    for root in roots:
        if not isinstance(root, str) or not root.strip():
            raise SettingsError(f"Invalid allowed_roots entry: {root!r}")
        expanded = os.path.expanduser(root)
        if (resolve_roots or not recorded_roots) and expanded not in retained_roots:
            expanded = os.path.realpath(expanded)
        else:
            expanded = os.path.abspath(expanded)
        if expanded not in normalized_roots:
            normalized_roots.append(expanded)

    require_agent_sessions = raw.get("require_agent_sessions", False)
    if not isinstance(require_agent_sessions, bool):
        raise SettingsError("Invalid require_agent_sessions: must be a boolean.")
    request_seed = _read_token(raw, "session_request_seed")
    if request_seed and (
        not _LOCAL_TOKEN_RE.fullmatch(request_seed) or request_seed in (local_token, token)
    ):
        raise SettingsError("session_request_seed must be a distinct 43-character secret.")
    if not request_seed and require_agent_sessions:
        request_seed = secrets.token_urlsafe(32)

    recovery_enabled = raw.get("recovery_enabled", False)
    if not isinstance(recovery_enabled, bool):
        raise SettingsError(f"Invalid recovery_enabled: {recovery_enabled!r}")

    recovery_directory = raw.get("recovery_directory", "")
    if not isinstance(recovery_directory, str):
        raise SettingsError(f"Invalid recovery_directory: {recovery_directory!r}")
    if recovery_enabled and not require_agent_sessions:
        if not recovery_directory.strip():
            raise SettingsError("recovery_enabled requires a non-empty recovery_directory.")
        expanded_directory = os.path.expanduser(recovery_directory)
        if not os.path.isabs(expanded_directory):
            # Tested before expansion: ``abspath`` would silently resolve a
            # relative setting against the current directory, which differs
            # between the settings dialog and the FreeCAD process.
            raise SettingsError("recovery_directory must be an absolute path.")

    allow_scripts = raw.get("allow_scripts", False)
    if not isinstance(allow_scripts, bool):
        raise SettingsError(f"Invalid allow_scripts: {allow_scripts!r}")

    show_project_trust_warning = raw.get("show_project_trust_warning", True)
    if not isinstance(show_project_trust_warning, bool):
        raise SettingsError("Invalid show_project_trust_warning: must be a boolean.")

    settings = {
        "port": port,
        "local_token": local_token,
        "token": token,
        "auto_start": auto_start,
        "remote_enabled": remote_enabled,
        "allowed_ips": allowed_ips.strip(),
        "allowed_roots": normalized_roots,
        "allowed_roots_resolved": True,
        "recovery_enabled": recovery_enabled,
        "recovery_directory": recovery_directory,
        "allow_scripts": allow_scripts,
        "show_project_trust_warning": show_project_trust_warning,
        "require_agent_sessions": require_agent_sessions,
    }
    if request_seed:
        settings["session_request_seed"] = request_seed
    return settings


def _read_token(raw, key):
    """Match the HTTP credential's normalized form without echoing invalid values."""
    token = raw.get(key)
    if token is None:
        return ""
    if not isinstance(token, str):
        raise SettingsError(f"Invalid {key}: expected a string.")
    token = token.strip()
    if not _HTTP_TOKEN_RE.fullmatch(token):
        raise SettingsError(f"Invalid {key}: expected a single HTTP header value.")
    return token


@contextmanager
def lock_profile_file(path, *, label="settings file"):
    """Serialize profile file access across FreeCAD instances."""
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
        fd = os.open(f"{os.fspath(path)}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                from msvcrt import LK_LOCK, locking

                locking(fd, LK_LOCK, 1)
            else:
                from fcntl import LOCK_EX, flock

                flock(fd, LOCK_EX)
            yield directory
        finally:
            os.close(fd)
    except OSError as exc:
        raise SettingsError(f"Cannot access {label} {os.fspath(path)!r}: {exc}") from exc


def load_settings(path=None):
    """Load, migrate and privately persist settings before returning them.

    A fresh loopback token is generated for a missing or pre-authentication
    file. Existing network settings and credentials are retained.
    """
    if path is None:
        path = default_settings_path()
    with lock_profile_file(path) as directory:
        raw, settings, shared = _read_settings(path)
        if raw != settings or shared:
            write_profile_json(settings, path, directory)
        return settings


def _read_settings(path):
    """Read and normalize a settings file while holding its lock."""
    shared = False
    try:
        with open(path, encoding="utf-8") as handle:
            if os.name == "posix":
                info = os.fstat(handle.fileno())
                if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                    raise SettingsError(
                        "Settings file must be owned by the current user and "
                        "writable only by its owner."
                    )
                shared = bool(info.st_mode & 0o077)
            raw = json.load(handle)
    except FileNotFoundError:
        raw = {}
    except (ValueError, RecursionError):
        raise SettingsError(f"Invalid JSON in settings file {path!r}.") from None

    settings = _normalize_settings(raw, generate_token=True)
    if shared:
        # Restricting access to the file cannot undo prior disclosure.
        for key in ("local_token", "session_request_seed"):
            if raw.get(key):
                settings[key] = secrets.token_urlsafe(32)
    return raw, settings, shared


def save_settings(settings, path=None, *, before_write=None):
    """Save settings while preserving the current profile's private enrollment seed.

    Retire grants outside the previous root policy before widening it.
    """
    if path is None:
        path = default_settings_path()
    if not isinstance(settings, dict):
        raise SettingsError("Settings must be a JSON object.")
    pruned = committed = False
    try:
        with lock_profile_file(path) as directory:
            _, previous, _ = _read_settings(path)
            requested = dict(settings)
            requested.pop("session_request_seed", None)
            # A Settings dialog can outlive a rotation by another process.
            # Only the current profile may supply the seed for a settings save.
            if "session_request_seed" in previous:
                requested["session_request_seed"] = previous["session_request_seed"]
            normalized = _normalize_settings(
                requested,
                generate_token=False,
                resolve_roots=True,
                retained_roots=previous["allowed_roots"],
            )
            if before_write is not None:
                before_write(normalized)
            if previous["allowed_roots"] != normalized["allowed_roots"]:
                pruned = _reconcile_roots_before_widening(
                    path, previous["allowed_roots"], normalized["allowed_roots"]
                )
            write_profile_json(normalized, path, directory)
            committed = True
    except SettingsError as exc:
        if not committed:
            if pruned:
                raise SettingsWriteAfterPrune(str(exc)) from exc
            raise
    return normalized


def _reconcile_roots_before_widening(path, before, after) -> bool:
    """Retire excluded saved grants before the settings file drops the narrower policy."""
    from .agent_sessions import prune_saved_folders
    from .project_scope import path_in_root

    # Use the earlier saved boundary even if one of its paths has since moved.
    if any(not any(path_in_root(root, allowed) for allowed in before) for root in after):
        return prune_saved_folders(path, tuple(before))
    return False


def suppress_project_trust_warning(path=None) -> None:
    """Update just the warning preference in one locked read-modify-write."""
    if path is None:
        path = default_settings_path()
    with lock_profile_file(path) as directory:
        _raw, settings, _shared = _read_settings(path)
        settings["show_project_trust_warning"] = False
        write_profile_json(settings, path, directory)


def write_profile_json(data, path, directory, *, label="settings file", before_replace=None):
    """Replace a profile JSON file atomically while holding its lock."""
    payload = json.dumps(data, indent=2)
    stem = os.path.splitext(os.path.basename(path))[0]
    fd, tmp_path = tempfile.mkstemp(prefix=f".{stem}-", dir=directory)
    fd_open = True
    try:
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd_open = False
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if before_replace is not None:
                before_replace()
            os.replace(tmp_path, path)
        except OSError as exc:
            raise SettingsError(f"Cannot write {label} {os.fspath(path)!r}: {exc}") from exc
    finally:
        if fd_open:
            # fdopen never took ownership; avoid leaking the descriptor.
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
