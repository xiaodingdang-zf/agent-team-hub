"""User settings and custom AIs. Lives outside the repository: ~/.config/agent-team-hub/ (override with AGENT_HUB_CONFIG).

API keys are written to <config>/<name>.env (mode 600) and never returned by the HTTP API;
settings.json only keeps a 4-character hint so the UI can show which key is saved.
"""
from __future__ import annotations

import csv
import functools
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import extras
import providers

BUILTIN = ("claude", "codex", "gemini", "minimax")
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,23}$")
MODEL_RE = re.compile(r"^[\w.:/@+-]{1,120}$")
LOCAL_URL = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(/.*)?$")
DEFAULTS = {
    "owner_name": os.environ.get("AGENT_HUB_OWNER") or "用户",
    "dev_root": os.environ.get("AGENT_HUB_DEV_ROOT") or str(Path.home() / "Desktop" / "Vscode" if (Path.home() / "Desktop" / "Vscode").is_dir()
                                                               else Path.home() / "AgentProjects"),
    "forbidden_paths": [],
    "custom_agents": [],
    "personas": {},
    "default_models": {},
    "saved_models": {},
    "max_discuss_agents": 6,
    "max_task_agents": 8,
    "max_rework": 4,
    "remote_enabled": False,
    "remote_port": 8788,
    "remote_bind_mode": "tailscale",
    "remote_bind_host": "",
}


def valid_model_id(val: str) -> bool:
    s = str(val or "").strip()
    return bool(s) and not s.startswith("-") and bool(MODEL_RE.fullmatch(s))


def default_data_dir(
    platform_name: str | None = None,
    env: dict[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the platform-standard writable user data directory for packaged/desktop runs."""
    e = os.environ if env is None else env
    override = str(e.get("AGENT_HUB_DATA_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    plat = (platform_name or sys.platform).lower()
    h = Path.home() if home is None else Path(home)
    if plat == "darwin":
        return h / "Library" / "Application Support" / "agent-team-hub"
    if plat.startswith(("win", "cygwin")):
        local_app = str(e.get("LOCALAPPDATA") or "").strip()
        base = Path(local_app) if local_app else (h / "AppData" / "Local")
        return base / "agent-team-hub"
    xdg = str(e.get("XDG_DATA_HOME") or "").strip()
    base = Path(xdg).expanduser() if xdg else (h / ".local" / "share")
    return base / "agent-team-hub"


def _is_windows() -> bool:
    return os.name == "nt"


_WINDOWS_SYSTEM_SID = "S-1-5-18"
_WINDOWS_ADMINS_SID = "S-1-5-32-544"


@functools.lru_cache(maxsize=1)
def _windows_current_user_sid() -> str:
    """Return the current Windows user's SID via `whoami /user /fo csv /nh`."""
    res = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"whoami /user failed (rc={res.returncode})")
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        row = next(csv.reader([line]), [])
        if len(row) >= 2 and row[1].strip().startswith("S-1-"):
            return row[1].strip()
    raise RuntimeError("Could not parse current user SID from whoami output")


def _windows_allow_ace_sids(path: Path) -> list[str] | None:
    """Return the SID strings of every allow-type ACE in `path`'s DACL, read via the Win32 API.

    Returns None when the DACL cannot be read or contains an ACE type we do not
    understand (callers must fail closed). A NULL DACL grants Everyone full access,
    so it is reported as ["S-1-1-0"].
    """
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    except (OSError, AttributeError, ImportError):
        return None
    get_named = advapi32.GetNamedSecurityInfoW
    get_named.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    get_named.restype = wintypes.DWORD
    get_ace = advapi32.GetAce
    get_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    get_ace.restype = wintypes.BOOL
    sid_to_str = advapi32.ConvertSidToStringSidW
    sid_to_str.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    sid_to_str.restype = wintypes.BOOL
    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    se_file_object = 1
    dacl_security_information = 0x4
    p_dacl = ctypes.c_void_p()
    p_sd = ctypes.c_void_p()
    rc = get_named(
        str(path), se_file_object, dacl_security_information,
        None, None, ctypes.byref(p_dacl), None, ctypes.byref(p_sd),
    )
    if rc != 0:
        return None
    try:
        if not p_dacl.value:
            return ["S-1-1-0"]
        # ACL header: AclRevision(u8) Sbz1(u8) AclSize(u16) AceCount(u16) Sbz2(u16)
        ace_count = ctypes.c_uint16.from_address(p_dacl.value + 4).value
        sids: list[str] = []
        for i in range(ace_count):
            p_ace = ctypes.c_void_p()
            if not get_ace(p_dacl, i, ctypes.byref(p_ace)) or not p_ace.value:
                return None
            ace_type = ctypes.c_ubyte.from_address(p_ace.value).value
            if ace_type in (0x1, 0x6, 0xA, 0xD):  # deny ACE variants never grant access
                continue
            if ace_type not in (0x0, 0x9):  # ACCESS_ALLOWED_ACE / ACCESS_ALLOWED_CALLBACK_ACE
                return None
            # ACE_HEADER(4 bytes) + ACCESS_MASK(4 bytes), then the SID
            str_sid = wintypes.LPWSTR()
            if not sid_to_str(ctypes.c_void_p(p_ace.value + 8), ctypes.byref(str_sid)):
                return None
            try:
                sids.append(str_sid.value or "")
            finally:
                local_free(ctypes.cast(str_sid, ctypes.c_void_p))
        return sids
    finally:
        if p_sd.value:
            local_free(p_sd)


def _windows_acl_is_private(path: Path) -> bool | None:
    """Return True if all Allow ACEs on `path` belong to current user, SYSTEM, or Administrators.
    Returns False if any other SID has an Allow ACE (or no Allow ACEs exist),
    or None if the current user SID or the DACL could not be determined.
    Not cached: an ACL-only change does not alter mtime/size, and the Win32 read is cheap.
    """
    try:
        current_sid = _windows_current_user_sid()
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return None
    sids = _windows_allow_ace_sids(path)
    if sids is None:
        return None
    if not sids:
        return False
    allowed = {current_sid, _WINDOWS_SYSTEM_SID, _WINDOWS_ADMINS_SID}
    return all(sid in allowed for sid in sids)


def _windows_harden_acl(path: Path) -> bool:
    """Restrict `path` to the current user (plus SYSTEM/Administrators if already present).

    `icacls /inheritance:r /grant:r` drops inherited ACEs and replaces the current user's
    grant, but leaves other explicit ACEs in place, so any remaining foreign Allow SIDs are
    removed explicitly. Returns True iff every step succeeded.
    """
    current_sid = _windows_current_user_sid()
    res = subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"*{current_sid}:F"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if res.returncode != 0:
        return False
    sids = _windows_allow_ace_sids(path)
    if sids is None:
        return False
    allowed = {current_sid, _WINDOWS_SYSTEM_SID, _WINDOWS_ADMINS_SID}
    extra = sorted({sid for sid in sids if sid not in allowed})
    if not extra:
        return True
    res = subprocess.run(
        ["icacls", str(path), "/remove:g", *(f"*{sid}" for sid in extra)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return res.returncode == 0


def check_local_secret_file(path: Path) -> tuple[bool, str]:
    """Validate a local API key / webhook file.
    On POSIX, strictly enforces regular file + mode 0o600.
    On Windows, verifies Allow ACEs are restricted to current user / SYSTEM / Administrators,
    attempting one icacls hardening pass if open and failing closed otherwise.
    """
    try:
        st = path.stat()
    except OSError:
        return False, "missing"
    if not path.is_file():
        return False, "not_file"
    if _is_windows():
        priv = _windows_acl_is_private(path)
        if priv is None:
            return False, "windows_acl_unverified"
        if priv:
            return True, "ok"
        try:
            hardened = _windows_harden_acl(path)
        except (OSError, subprocess.SubprocessError, RuntimeError):
            return False, "windows_acl_unverified"
        if not hardened:
            return False, "windows_acl_open"
        priv_after = _windows_acl_is_private(path)
        if priv_after is None:
            return False, "windows_acl_unverified"
        if priv_after:
            return True, "ok"
        return False, "windows_acl_open"
    if (st.st_mode & 0o777) != 0o600:
        return False, "bad_mode"
    return True, "ok"


def _has_private_file_mode(st_mode: int, os_name: str | None = None) -> bool:
    if (os_name == "nt") if os_name is not None else _is_windows():
        return False
    return (st_mode & 0o777) == 0o600


def resource_dir() -> Path:
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


_WORKER_SCRIPTS = {
    "claude-read-guard": "claude_read_guard.py",
    "minimax": "minimax_worker.py",
    "openai": "openai_worker.py",
    "fake-agent": str(Path("tests") / "fake_agent.py"),
}


def worker_command(kind: str, *args: str) -> list[str]:
    """Build argv for internal Python workers.
    Preserves [sys.executable, <script>.py, ...] in source mode; uses [sys.executable, '--run-worker', kind, ...] when frozen.
    """
    if kind not in _WORKER_SCRIPTS:
        raise ValueError(f"Unknown worker kind: {kind}")
    if getattr(sys, "frozen", False):
        return [sys.executable, "--run-worker", kind, *args]
    return [sys.executable, str(resource_dir() / _WORKER_SCRIPTS[kind]), *args]


def config_dir() -> Path:
    return Path(os.environ.get("AGENT_HUB_CONFIG") or Path.home() / ".config" / "agent-team-hub")


def key_file(name: str) -> Path:
    return config_dir() / f"{name}.env"


def webhook_file() -> Path:
    return config_dir() / "webhook.env"


def remote_token_file() -> Path:
    return config_dir() / "remote.token"


def remote_sessions_file(custom_dir: Path | None = None) -> Path:
    return (custom_dir or config_dir()) / "remote_sessions.json"


def load_remote_sessions(custom_dir: Path | None = None, now_ts: float | None = None) -> dict[str, dict]:
    p = remote_sessions_file(custom_dir)
    cur_ts = time.time() if now_ts is None else float(now_ts)
    try:
        st = p.stat()
        if not p.is_file() or not _has_private_file_mode(st.st_mode):
            return {}
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    items = raw.get("sessions") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return {}
    out: dict[str, dict] = {}
    for it in items[:32]:
        if not isinstance(it, dict):
            continue
        digest = str(it.get("sha256") or "").strip().lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            continue
        try:
            created = float(it.get("created_at") or 0)
            expires = float(it.get("expires_at") or 0)
            last_seen = float(it.get("last_seen_at") or created)
        except (TypeError, ValueError):
            continue
        if expires <= cur_ts or created <= 0:
            continue
        label = str(it.get("label") or "Remote Device").strip()[:60] or "Remote Device"
        out[digest] = {
            "id": digest[:12],
            "sha256": digest,
            "created_at": created,
            "expires_at": expires,
            "last_seen_at": last_seen,
            "label": label,
        }
    return out


MAX_REVOKED_BEARER_HASHES = 64


def load_revoked_bearer_state(custom_dir: Path | None = None) -> tuple[list[str], bool, str]:
    """Return (revoked_hashes, fail_closed, reason).
    Distinguishes first-install missing file (fail_closed=False) from an existing file with
    wrong permissions, unreadable error, corrupt JSON, malformed entries, or overflow (fail_closed=True).
    On Windows, remote credential persistence stays fail-closed until Windows ACL verification is implemented.
    """
    if _is_windows():
        return (
            [],
            True,
            "Windows ACL verification for remote_sessions.json is not yet implemented; remote credential auth fail-closed",
        )
    p = remote_sessions_file(custom_dir)
    try:
        st = p.lstat()
    except FileNotFoundError:
        return [], False, ""
    except OSError as exc:
        return [], True, f"remote_sessions.json cannot be stat'd ({exc}); CLI Bearer auth fail-closed"
    if not p.is_file():
        return [], True, "remote_sessions.json is not a regular file; CLI Bearer auth fail-closed"
    mode = st.st_mode & 0o777
    if not _has_private_file_mode(st.st_mode):
        return [], True, f"remote_sessions.json has insecure permissions {oct(mode)} (expected 0o600); CLI Bearer auth fail-closed"
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], True, f"remote_sessions.json is unreadable or corrupted ({exc}); CLI Bearer auth fail-closed"
    if not isinstance(raw, dict):
        return [], True, "remote_sessions.json root is not a JSON object; CLI Bearer auth fail-closed"
    overflow = bool(raw.get("revoked_bearer_overflow"))
    out: list[str] = []
    if "revoked_bearer_hashes" in raw:
        items = raw.get("revoked_bearer_hashes")
        if not isinstance(items, list):
            return [], True, "remote_sessions.json has malformed revoked_bearer_hashes; CLI Bearer auth fail-closed"
        seen: set[str] = set()
        for it in items:
            if not isinstance(it, str):
                return [], True, "remote_sessions.json has non-string revoked_bearer_hashes entry; CLI Bearer auth fail-closed"
            d = it.strip().lower()
            if len(d) != 64 or any(c not in "0123456789abcdef" for c in d):
                return [], True, "remote_sessions.json has invalid SHA-256 entry in revoked_bearer_hashes; CLI Bearer auth fail-closed"
            if d in seen:
                continue
            seen.add(d)
            out.append(d)
    if overflow or len(out) > MAX_REVOKED_BEARER_HASHES:
        return (
            out[:MAX_REVOKED_BEARER_HASHES],
            True,
            f"revoked CLI Bearer ledger reached/exceeded max capacity ({MAX_REVOKED_BEARER_HASHES}); "
            "CLI Bearer auth fail-closed to prevent evicting historical revocations",
        )
    return out, False, ""


def load_revoked_bearer_hashes(custom_dir: Path | None = None) -> list[str]:
    hashes, _, _ = load_revoked_bearer_state(custom_dir)
    return hashes


def save_remote_sessions(
    sessions: dict[str, dict],
    custom_dir: Path | None = None,
    revoked_bearer_hashes: list[str] | None = None,
    revoked_bearer_overflow: bool | None = None,
) -> None:
    clean_list = []
    for digest, it in list(sessions.items())[:32]:
        if len(digest) != 64:
            continue
        clean_list.append({
            "id": digest[:12],
            "sha256": digest,
            "created_at": float(it["created_at"]),
            "expires_at": float(it["expires_at"]),
            "last_seen_at": float(it["last_seen_at"]),
            "label": str(it.get("label") or "Remote Device")[:60],
        })
    if revoked_bearer_hashes is None or revoked_bearer_overflow is None:
        disk_hashes, disk_fc, _ = load_revoked_bearer_state(custom_dir)
        raw_revoked = disk_hashes if revoked_bearer_hashes is None else revoked_bearer_hashes
        overflow_flag = disk_fc if revoked_bearer_overflow is None else bool(revoked_bearer_overflow)
    else:
        raw_revoked = revoked_bearer_hashes
        overflow_flag = bool(revoked_bearer_overflow)
    clean_revoked: list[str] = []
    seen_rev: set[str] = set()
    for d in raw_revoked:
        ds = str(d or "").strip().lower()
        if len(ds) != 64 or any(c not in "0123456789abcdef" for c in ds) or ds in seen_rev:
            continue
        seen_rev.add(ds)
        clean_revoked.append(ds)
    if len(clean_revoked) > MAX_REVOKED_BEARER_HASHES:
        clean_revoked = clean_revoked[:MAX_REVOKED_BEARER_HASHES]
        overflow_flag = True
    payload: dict = {"sessions": clean_list}
    if clean_revoked:
        payload["revoked_bearer_hashes"] = clean_revoked
    if overflow_flag:
        payload["revoked_bearer_overflow"] = True
    _write_private(
        remote_sessions_file(custom_dir),
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )



def load() -> dict:
    data = dict(DEFAULTS)
    try:
        raw = json.loads((config_dir() / "settings.json").read_text(encoding="utf-8"))
        if isinstance(raw, dict): data.update({k: raw[k] for k in DEFAULTS if k in raw})
    except (OSError, ValueError):
        pass
    data["custom_agents"] = [a for a in data.get("custom_agents") or [] if isinstance(a, dict) and NAME_RE.fullmatch(str(a.get("name", ""))) and a["name"] not in BUILTIN]
    raw_p = data.get("personas")
    data["personas"] = {str(k): str(v).strip()[:1000] for k, v in (raw_p.items() if isinstance(raw_p, dict) else []) if NAME_RE.fullmatch(str(k)) and str(v).strip()}
    raw_dm = data.get("default_models")
    data["default_models"] = {
        str(k): str(v).strip()
        for k, v in (raw_dm.items() if isinstance(raw_dm, dict) else [])
        if NAME_RE.fullmatch(str(k)) and valid_model_id(str(v))
    }
    raw_sm = data.get("saved_models")
    clean_sm: dict[str, list[str]] = {}
    if isinstance(raw_sm, dict):
        for k, vals in raw_sm.items():
            if NAME_RE.fullmatch(str(k)) and isinstance(vals, list):
                picked: list[str] = []
                for item in vals[:80]:
                    s = str(item or "").strip()
                    if valid_model_id(s) and s not in picked:
                        picked.append(s)
                if picked:
                    clean_sm[str(k)] = picked
    data["saved_models"] = clean_sm
    try:
        data["max_discuss_agents"] = max(2, min(16, int(data.get("max_discuss_agents") or 6)))
    except (TypeError, ValueError):
        data["max_discuss_agents"] = 6
    try:
        data["max_task_agents"] = max(2, min(20, int(data.get("max_task_agents") or 8)))
    except (TypeError, ValueError):
        data["max_task_agents"] = 8
    try:
        data["max_rework"] = max(1, min(10, int(data.get("max_rework") or 4)))
    except (TypeError, ValueError):
        data["max_rework"] = 4
    data["remote_enabled"] = bool(data.get("remote_enabled"))
    try:
        rp = int(data.get("remote_port") or 8788)
        data["remote_port"] = rp if 1024 <= rp <= 65535 else 8788
    except (TypeError, ValueError):
        data["remote_port"] = 8788
    bm = str(data.get("remote_bind_mode") or "tailscale").strip().lower()
    data["remote_bind_mode"] = bm if bm in ("tailscale", "lan", "loopback") else "tailscale"
    bh = str(data.get("remote_bind_host") or "").strip()
    data["remote_bind_host"] = (
        bh
        if (bh and bh not in ("0.0.0.0", "::", "*") and len(bh) <= 64 and all(c in "0123456789." for c in bh))
        else ""
    )
    return data


def _write_private(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not _is_windows():
        os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if _is_windows():
        os.close(fd)
        try:
            if not _windows_harden_acl(tmp):
                raise OSError(f"Failed to harden Windows ACL for {tmp}")
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
        return
    with os.fdopen(fd, "w", encoding="utf-8") as f: f.write(text)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def save(data: dict):
    clean = {k: data.get(k, DEFAULTS[k]) for k in DEFAULTS}
    _write_private(config_dir() / "settings.json", json.dumps(clean, ensure_ascii=False, indent=2))


def save_key(name: str, key: str):
    key = str(key).strip()
    if not key or len(key) > 400 or any(c.isspace() for c in key): raise ValueError("API Key 格式不对")
    _write_private(key_file(name), f"API_KEY={key}\n")


def validate_general(owner_name, dev_root, forbidden) -> tuple[str, str, list]:
    owner_name = str(owner_name or "").strip()
    if not 1 <= len(owner_name) <= 20 or any(c in owner_name for c in "<>\"'\\"): raise ValueError("名字要 1–20 个字，不能带引号和尖括号")
    root = Path(str(dev_root or "").strip()).expanduser()
    if not root.is_absolute() or not root.is_dir(): raise ValueError("开发目录必须是已存在的绝对路径")
    if root == Path(root.anchor) or root == Path.home(): raise ValueError("开发目录不能是根目录或整个用户目录，请选一个专门放项目的文件夹")
    paths = [str(p).strip() for p in (forbidden or []) if str(p).strip()]
    if len(paths) > 20 or any(len(p) > 300 or "\n" in p for p in paths): raise ValueError("禁止访问的路径最多 20 条")
    return owner_name, str(root), paths


def validate_agent(spec: dict) -> dict:
    name = str(spec.get("name", "")).strip().lower()
    if not NAME_RE.fullmatch(name): raise ValueError("编号要用英文小写字母开头，2–24 位，只能有字母、数字、- 和 _")
    if name in BUILTIN: raise ValueError(f"{name} 是内置 AI 的编号，换一个")
    label = str(spec.get("label", "")).strip() or name
    if len(label) > 30: raise ValueError("显示名最多 30 个字")
    kind = spec.get("type")
    caps = str(spec.get("caps", "")).strip()[:300]
    out = {"name": name, "label": label, "type": kind, "caps": caps}
    if kind == "openai":
        url = str(spec.get("base_url", "")).strip().rstrip("/")
        if not (url.startswith("https://") or LOCAL_URL.fullmatch(url)) or len(url) > 300 or any(c.isspace() for c in url):
            raise ValueError("接口地址要以 https:// 开头（本机服务可以用 http://localhost）")
        model = str(spec.get("model", "")).strip()
        if not MODEL_RE.fullmatch(model): raise ValueError("模型名不对（不能为空，也不能有空格）")
        protocol = spec.get("protocol") or "openai"
        auth = spec.get("auth") or ("x-api-key" if "api.anthropic.com" in url else "bearer")
        if protocol not in ("openai", "anthropic"): raise ValueError("协议只能是 OpenAI 兼容或 Anthropic 兼容")
        if auth not in ("bearer", "x-api-key"): raise ValueError("鉴权方式不对")
        out.update(base_url=url, model=model, protocol=protocol, auth=auth)
    elif kind == "cli":
        command = str(spec.get("command", "")).strip()
        try: parts = shlex.split(command)
        except ValueError: raise ValueError("命令模板解析失败，检查引号")
        if not parts or len(command) > 500: raise ValueError("请填命令模板，例如：qwen -p {prompt}")
        out.update(command=command)
    else:
        raise ValueError("类型只能是 API 或命令行")
    out["vision"] = bool(spec.get("vision"))
    provider = str(spec.get("provider") or "").strip()
    if re.fullmatch(r"[a-z0-9-]{1,40}", provider): out["provider"] = provider
    return out


def save_webhook(url: str):
    url = str(url or "").strip()
    if not url:
        try:
            webhook_file().unlink()
        except OSError:
            pass
        return
    if not (url.startswith("https://") or LOCAL_URL.fullmatch(url)) or len(url) > 500 or any(c.isspace() for c in url):
        raise ValueError("Webhook 地址需要以 https:// 开头（本机测试可用 http://127.0.0.1）")
    _write_private(webhook_file(), f"WEBHOOK_URL={url}\n")


def load_webhook() -> str:
    path = webhook_file()
    ok, _ = check_local_secret_file(path)
    if not ok:
        return ""
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.startswith("WEBHOOK_URL="):
                return line[len("WEBHOOK_URL="):].strip()
    except OSError:
        pass
    return ""


def _mask_webhook(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    tail = url[-4:] if len(url) > 24 else ""
    return f"{parsed.scheme}://{parsed.netloc}/…{tail}"


def send_webhook(url: str, title: str, message: str, extra: dict | None = None) -> tuple[bool, str]:
    """Deliver a notification to Feishu / WeCom / DingTalk / Slack / Discord / Bark / generic JSON webhook."""
    url = str(url or "").strip()
    if not url:
        return False, "未配置 Webhook"
    full_text = f"【Agent Team Hub】{title}\n{message}".strip()
    host = (urlparse(url).netloc or "").lower()
    if "feishu.cn" in host or "larksuite.com" in host:
        payload = {"msg_type": "text", "content": {"text": full_text}}
    elif "qyapi.weixin.qq.com" in host or "oapi.dingtalk.com" in host:
        payload = {"msgtype": "text", "text": {"content": full_text}}
    elif "discord.com" in host or "discordapp.com" in host:
        payload = {"content": full_text[:1900]}
    elif "hooks.slack.com" in host:
        payload = {"text": full_text}
    else:
        payload = {"text": full_text, "title": title, "message": message, **(extra or {})}
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "agent-team-hub/1.1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read(4096)
        return True, "通知已发送"
    except urllib.error.HTTPError as exc:
        return False, f"Webhook 返回 HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, "Webhook 连接失败"


def validate_limits(max_discuss, max_task, max_rework=4) -> tuple[int, int, int]:
    try:
        md = int(max_discuss)
        mt = int(max_task)
        mr = int(max_rework)
    except (TypeError, ValueError):
        raise ValueError("数量上限必须是整数") from None
    if not 2 <= md <= 16:
        raise ValueError("群聊与竞技场的单场 AI 数量上限需在 2 到 16 之间")
    if not 2 <= mt <= 20:
        raise ValueError("任务模式的单次 AI 数量上限需在 2 到 20 之间")
    if not 1 <= mr <= 10:
        raise ValueError("Leader 自动打回返工上限需在 1 到 10 次之间")
    return md, mt, mr


def validate_personas(raw) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise ValueError("角色卡数据格式错误")
    out: dict[str, str] = {}
    for k, v in raw.items():
        name = str(k or "").strip().lower()
        text = str(v or "").strip()
        if not NAME_RE.fullmatch(name):
            raise ValueError(f"无效的 AI 编号：{name}")
        if len(text) > 1000:
            raise ValueError(f"{name} 的角色说明最多 1000 字")
        if text:
            out[name] = text
    return out


def validate_model_map(raw, allow_empty: bool = True) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("模型选择数据格式错误")
    out: dict[str, str] = {}
    for k, v in raw.items():
        name = str(k or "").strip().lower()
        val = str(v or "").strip()
        if not NAME_RE.fullmatch(name):
            raise ValueError(f"无效的 AI 编号：{name}")
        if not val:
            if allow_empty:
                continue
            raise ValueError(f"{name} 的模型名不能为空")
        if not valid_model_id(val):
            raise ValueError(f"{name} 的模型名格式无效（不能有空格或以 - 开头）：{val[:40]}")
        out[name] = val
    return out


def public_view(data: dict) -> dict:
    """What the UI may see: never the key or full webhook token itself."""
    agents = []
    for a in data["custom_agents"]:
        a = dict(a)
        a["has_key"] = key_file(a["name"]).is_file()
        agents.append(a)
    wh = load_webhook()
    return {"owner_name": data["owner_name"], "dev_root": data["dev_root"], "forbidden_paths": data["forbidden_paths"],
            "custom_agents": agents, "builtin": list(BUILTIN), "config_dir": str(config_dir()),
            "has_webhook": bool(wh), "webhook_hint": _mask_webhook(wh),
            "personas": dict(data.get("personas") or {}),
            "default_models": dict(data.get("default_models") or {}),
            "saved_models": dict(data.get("saved_models") or {}),
            "persona_presets": extras.PERSONA_PRESETS,
            "max_discuss_agents": int(data.get("max_discuss_agents") or 6),
            "max_task_agents": int(data.get("max_task_agents") or 8),
            "max_rework": int(data.get("max_rework") or 4),
            "remote_enabled": bool(data.get("remote_enabled")),
            "remote_port": int(data.get("remote_port") or 8788),
            "catalog": providers.catalog()}
