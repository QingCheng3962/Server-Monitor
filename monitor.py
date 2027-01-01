#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Server Monitor - 内网服务器状态监测面板（零第三方依赖，仅 Python 标准库，支持 Windows / macOS / Linux）

功能：
  - 系统状态：CPU / 内存 / 磁盘 / 运行时长
  - 端口占用监测（TCP LISTENING + UDP 绑定，含进程名）
  - Cloudflare Tunnel 一键启动 / 停止 / 重启 / 日志
  - 自定义启动脚本：填脚本绝对路径 -> 保存并自动启动，转发日志，支持停止/启动/重启/删除
"""

import csv
import io
import json
import locale
import logging
import os
import platform
import re
import shutil
import signal
import sqlite3
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

import auth
import desktop_api
import remote_desktop

VERSION = "0.5.0"
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
if IS_WIN:
    OS_NAME = "windows"
elif IS_MAC:
    OS_NAME = "macos"
else:
    OS_NAME = "linux"

if IS_WIN:
    import ctypes
    from ctypes import wintypes
else:  # POSIX 下不导入 ctypes.wintypes（部分平台会直接报错）
    ctypes = None
    wintypes = None

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE, "logs")
APPS_FILE = os.path.join(BASE, "apps.json")
STATE_FILE = os.path.join(BASE, "state.json")
PINS_FILE = os.path.join(BASE, "pins.json")
DB_FILE = os.path.join(BASE, "monitor.db")
# 旧版 JSON 持久化文件：仅用于首次启动时迁移进 monitor.db，迁移后改名为 *.migrated
HTML_FILE = os.path.join(BASE, "monitor.html")
LOGIN_FILE = os.path.join(BASE, "login.html")
os.makedirs(LOG_DIR, exist_ok=True)
auth.init(BASE)

HOST = os.environ.get("MONITOR_HOST", "0.0.0.0")
PORT = int(os.environ.get("MONITOR_PORT", "8899"))

CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0
CREATE_NEW_PROCESS_GROUP = 0x00000200 if IS_WIN else 0
if IS_WIN:
    ALLOWED_EXT = {".bat", ".cmd", ".ps1", ".py", ".exe"}
else:
    ALLOWED_EXT = {".sh", ".bash", ".zsh", ".command", ".ps1", ".py"}

if IS_WIN:
    TUNNEL_EXE = os.environ.get("MONITOR_TUNNEL_BIN") or (
        r"C:\\ProgramData\\CloudflareTunnelAutoStart\\Cloudflare Tunnel Auto Start For Working.exe")
    TUNNEL_TOKEN = os.environ.get("MONITOR_TUNNEL_TOKEN") or r"C:\\ProgramData\\cloudflared\\token"
else:
    TUNNEL_EXE = os.environ.get("MONITOR_TUNNEL_BIN") or shutil.which("cloudflared") or "/usr/local/bin/cloudflared"
    TUNNEL_TOKEN = os.environ.get("MONITOR_TUNNEL_TOKEN") or "/etc/cloudflared/token"
TUNNEL_PROC_PATTERNS = ("cloudflare tunnel auto start", "cloudflared")

logging.basicConfig(
    filename=os.path.join(LOG_DIR, "monitor.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)

LOCK = threading.RLock()
APPS = []
PINS = []
TASKS = []             # 定时任务：[{id,name,schedule,path,args,enabled,last_run,last_exit,last_dur,last_msg}]
TASKS_RUNNING = set()  # 正在执行的定时任务 id
TASK_FIRE = {}         # task_id -> 上次触发的分钟键（防同一分钟重复触发）
TASK_TIMEOUT = 300     # 单次任务最长运行秒数
RUNTIME = {}   # app_id -> {"proc": Popen|None, "pid": int|None, "started_at": str, "exit": int|None, "ended_at": str}
TUN = {"proc": None, "pid": None, "started_at": "", "exit": None, "ended_at": ""}

desktop_api.init(sys.modules[__name__])

_k32 = None
if IS_WIN:
    try:
        _k32 = ctypes.windll.kernel32
        _k32.GetTickCount64.restype = ctypes.c_uint64
        _k32.GetDriveTypeW.restype = wintypes.UINT
        _k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    except Exception:
        _k32 = None


def _decode_cmd(raw):
    if not raw:
        return ""
    encs = ("mbcs",) if IS_WIN else ("utf-8", locale.getpreferredencoding(False) or "utf-8")
    for enc in encs:
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", "replace")


# ----------------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------------
def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def run_cmd(args, timeout=10):
    """执行外部命令并返回 (returncode, 文本输出)。"""
    kwargs = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
    if IS_WIN:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        p = subprocess.run(args, **kwargs)
        raw = p.stdout or b""
        code = p.returncode
    except Exception:
        return 1, ""
    return code, _decode_cmd(raw)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


# ----------------------------------------------------------------------------
# 持久化：SQLite（monitor.db）
#   pins          置顶的端口
#   apps          快捷启动项
#   runtime_state 上次运行中的 pid（重启后接管）
#   tasks         定时任务
# ----------------------------------------------------------------------------
DB_SCHEMA = """
CREATE TABLE IF NOT EXISTS pins (
    port       INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS apps (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    path       TEXT NOT NULL,
    args       TEXT NOT NULL DEFAULT '',
    autostart  INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE TABLE IF NOT EXISTS runtime_state (
    app_id     TEXT PRIMARY KEY,
    pid        INTEGER NOT NULL,
    started_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tasks (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    schedule   TEXT NOT NULL DEFAULT '',
    path       TEXT NOT NULL DEFAULT '',
    args       TEXT NOT NULL DEFAULT '',
    enabled    INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    last_run   TEXT NOT NULL DEFAULT '',
    last_exit  INTEGER,
    last_dur   REAL,
    last_msg   TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""


def _db():
    conn = sqlite3.connect(DB_FILE, timeout=15)
    conn.execute("PRAGMA busy_timeout=8000")
    conn.row_factory = sqlite3.Row
    return conn


def _archive_legacy(path):
    """旧 JSON 迁移完成后改名归档，避免下次重复导入。"""
    try:
        os.replace(path, path + ".migrated")
    except OSError:
        logging.exception("archive legacy file failed: %s", path)


def _migrate_legacy_json():
    """首次启用 DB 时，把旧版 pins.json / apps.json / state.json 导入。"""
    conn = _db()
    try:
        counts = {
            "pins": conn.execute("SELECT COUNT(*) FROM pins").fetchone()[0],
            "apps": conn.execute("SELECT COUNT(*) FROM apps").fetchone()[0],
            "state": conn.execute("SELECT COUNT(*) FROM runtime_state").fetchone()[0],
        }
    finally:
        conn.close()
    migrated = []

    if counts["pins"] == 0 and os.path.isfile(PINS_FILE):
        raw = load_json(PINS_FILE, [])
        ports = []
        if isinstance(raw, list):
            for p in raw:
                try:
                    p = int(p)
                except (TypeError, ValueError):
                    continue
                if 1 <= p <= 65535 and p not in ports:
                    ports.append(p)
        if ports:
            conn = _db()
            try:
                with conn:
                    conn.executemany("INSERT OR IGNORE INTO pins(port) VALUES (?)", [(p,) for p in ports])
            finally:
                conn.close()
            migrated.append("pins.json(%d)" % len(ports))
        _archive_legacy(PINS_FILE)

    if counts["apps"] == 0 and os.path.isfile(APPS_FILE):
        raw = load_json(APPS_FILE, [])
        apps = []
        if isinstance(raw, list):
            for a in raw:
                if not isinstance(a, dict):
                    continue
                aid = str(a.get("id") or "").strip()
                path = str(a.get("path") or "").strip()
                if not aid or not path:
                    continue
                apps.append((
                    aid,
                    str(a.get("name") or ""),
                    path,
                    str(a.get("args") or ""),
                    1 if a.get("autostart") else 0,
                ))
        if apps:
            conn = _db()
            try:
                with conn:
                    conn.executemany(
                        "INSERT OR IGNORE INTO apps(id,name,path,args,autostart) VALUES (?,?,?,?,?)",
                        apps,
                    )
            finally:
                conn.close()
            migrated.append("apps.json(%d)" % len(apps))
        _archive_legacy(APPS_FILE)

    if counts["state"] == 0 and os.path.isfile(STATE_FILE):
        raw = load_json(STATE_FILE, {})
        rows = []
        if isinstance(raw, dict):
            for aid, info in raw.items():
                if not isinstance(info, dict):
                    continue
                try:
                    pid = int(info.get("pid"))
                except (TypeError, ValueError):
                    continue
                if pid > 0:
                    rows.append((str(aid), pid, str(info.get("started_at") or "")))
        if rows:
            conn = _db()
            try:
                with conn:
                    conn.executemany(
                        "INSERT OR IGNORE INTO runtime_state(app_id,pid,started_at) VALUES (?,?,?)",
                        rows,
                    )
            finally:
                conn.close()
            migrated.append("state.json(%d)" % len(rows))
        _archive_legacy(STATE_FILE)

    if migrated:
        conn = _db()
        try:
            with conn:
                conn.execute(
                    "INSERT INTO meta(key,value) VALUES ('legacy_migrated_at', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (now_str(),),
                )
        finally:
            conn.close()
        logging.info("migrated legacy json -> monitor.db: %s", ", ".join(migrated))


def db_init():
    conn = _db()
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(DB_SCHEMA)
        conn.commit()
    finally:
        conn.close()
    _migrate_legacy_json()


def db_load():
    """读取 pins / apps / runtime_state。"""
    pins, apps, st = [], [], {}
    conn = _db()
    try:
        for row in conn.execute("SELECT port FROM pins ORDER BY rowid"):
            p = int(row["port"])
            if 1 <= p <= 65535 and p not in pins:
                pins.append(p)
        for row in conn.execute("SELECT id,name,path,args,autostart FROM apps ORDER BY rowid"):
            aid = row["id"]
            path = row["path"]
            if aid and path:
                apps.append({
                    "id": aid,
                    "name": row["name"] or "",
                    "path": path,
                    "args": row["args"] or "",
                    "autostart": bool(row["autostart"]),
                })
        for row in conn.execute("SELECT app_id,pid,started_at FROM runtime_state"):
            if row["app_id"] and row["pid"]:
                st[row["app_id"]] = {"pid": int(row["pid"]), "started_at": row["started_at"] or ""}
    finally:
        conn.close()
    return apps, pins, st


def save_apps():
    with LOCK:
        apps = [dict(a) for a in APPS]
    conn = _db()
    try:
        with conn:
            ids = []
            for a in apps:
                aid = str(a.get("id") or "").strip()
                if not aid:
                    continue
                ids.append(aid)
                conn.execute(
                    "INSERT INTO apps(id,name,path,args,autostart) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET name=excluded.name, path=excluded.path, "
                    "args=excluded.args, autostart=excluded.autostart",
                    (
                        aid,
                        str(a.get("name") or ""),
                        str(a.get("path") or ""),
                        str(a.get("args") or ""),
                        1 if a.get("autostart") else 0,
                    ),
                )
            if ids:
                marks = ",".join("?" * len(ids))
                conn.execute("DELETE FROM apps WHERE id NOT IN (%s)" % marks, ids)
                conn.execute("DELETE FROM runtime_state WHERE app_id NOT IN (%s)" % marks, ids)
            else:
                conn.execute("DELETE FROM apps")
                conn.execute("DELETE FROM runtime_state")
    finally:
        conn.close()


def save_pins():
    with LOCK:
        ports = [int(p) for p in PINS]
    conn = _db()
    try:
        with conn:
            conn.executemany("INSERT OR IGNORE INTO pins(port) VALUES (?)", [(p,) for p in ports])
            if ports:
                marks = ",".join("?" * len(ports))
                conn.execute("DELETE FROM pins WHERE port NOT IN (%s)" % marks, ports)
            else:
                conn.execute("DELETE FROM pins")
    finally:
        conn.close()


# ----------------------------------------------------------------------------
# SSH 信息（只读展示）
# ----------------------------------------------------------------------------
if IS_WIN:
    SSHD_CONFIG_CANDIDATES = [
        r"C:\\ProgramData\\ssh\\sshd_config",
        r"C:\\Windows\\System32\\OpenSSH\\sshd_config",
    ]
else:
    SSHD_CONFIG_CANDIDATES = [
        "/etc/ssh/sshd_config",
        "/usr/local/etc/ssh/sshd_config",
        "/opt/homebrew/etc/ssh/sshd_config",
    ]
SSHD_KEYS = [
    "Port", "AddressFamily", "PasswordAuthentication", "PubkeyAuthentication",
    "PermitRootLogin", "AllowUsers", "AllowGroups", "MaxAuthTries", "MaxSessions",
    "AuthorizedKeysFile",
]


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return ""


def _read_sshd_config():
    cfg_path = ""
    for p in SSHD_CONFIG_CANDIDATES:
        if os.path.isfile(p):
            cfg_path = p
            break
    conf = {}
    if cfg_path:
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    s = line.strip()
                    if not s or s.startswith("#"):
                        continue
                    parts = s.split(None, 1)
                    if len(parts) == 2 and parts[0] in SSHD_KEYS and parts[0] not in conf:
                        conf[parts[0]] = parts[1].strip()
        except OSError:
            cfg_path = ""
    return cfg_path, conf


def _ssh_pids(pm):
    names = ("sshd.exe",) if IS_WIN else ("sshd", "sshd-session")
    return sorted(pid for pid, name in pm.items() if (name or "").lower() in names)


def _ssh_sessions_win(pids, ports):
    sessions = []
    code, out = run_cmd(["netstat", "-ano"], timeout=12)
    listen_ports = set(ports) or {22}
    pid_set = set(pids)
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "ESTABLISHED":
            continue
        try:
            lport = int(parts[1].rpartition(":")[2])
            pid = int(parts[4])
        except ValueError:
            continue
        if pid in pid_set and lport in listen_ports:
            peer = parts[2]
            if peer not in sessions:
                sessions.append(peer)
    return sessions


def _ssh_sessions_unix(pids):
    sessions = []
    pid_set = set(pids)
    if not pid_set:
        return sessions
    if shutil.which("ss"):
        code, out = run_cmd(["ss", "-H", "-tnp", "state", "established"], timeout=10)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            m = re.search(r'pid=(\d+)', line)
            if not m or int(m.group(1)) not in pid_set:
                continue
            peer = parts[3]
            if peer not in sessions:
                sessions.append(peer)
        return sessions
    if shutil.which("lsof"):
        code, out = run_cmd(["lsof", "-nP", "-iTCP", "-sTCP:ESTABLISHED", "-Fpn"], timeout=10)
        cur = None
        for line in out.splitlines():
            if line.startswith("p"):
                try:
                    cur = int(line[1:])
                except ValueError:
                    cur = None
            elif line.startswith("n") and cur in pid_set:
                # n<local>-><peer>
                peer = line[1:].split("->")[-1]
                if peer and peer not in sessions:
                    sessions.append(peer)
    return sessions


def ssh_info():
    pm = proc_map()
    pids = _ssh_pids(pm)
    names = ("sshd.exe",) if IS_WIN else ("sshd", "sshd-session")
    ports = sorted({r["port"] for r in port_snapshot()
                    if r["proto"] == "TCP" and (r["name"] or "").lower() in names})
    cfg_path, conf = _read_sshd_config()
    if IS_WIN:
        sessions = _ssh_sessions_win(pids, ports)
    else:
        sessions = _ssh_sessions_unix(pids)
    return {
        "running": bool(pids),
        "pids": pids,
        "ports": ports,
        "address": local_ip(),
        "sessions": sessions,
        "config_path": cfg_path,
        "config": conf,
    }


def save_state():
    st = {}
    for aid, rt in RUNTIME.items():
        pid = rt.get("pid")
        if pid:
            st[aid] = {"pid": int(pid), "started_at": rt.get("started_at", "")}
    try:
        conn = _db()
        try:
            with conn:
                conn.execute("DELETE FROM runtime_state")
                conn.executemany(
                    "INSERT INTO runtime_state(app_id,pid,started_at) VALUES (?,?,?)",
                    [(aid, v["pid"], v.get("started_at", "")) for aid, v in st.items()],
                )
        finally:
            conn.close()
    except Exception:
        logging.exception("save_state failed")


# ----------------------------------------------------------------------------
# 进程列表（tasklist 缓存）
# ----------------------------------------------------------------------------
_proc_cache = {"t": 0.0, "map": {}}


def _proc_map_win():
    code, out = run_cmd(["tasklist", "/FO", "CSV", "/NH"], timeout=15)
    pm = {}
    if out:
        for row in csv.reader(io.StringIO(out)):
            if len(row) >= 2:
                try:
                    pm[int(row[1])] = row[0]
                except ValueError:
                    continue
    if 4 not in pm:
        pm[4] = "System"
    if 0 not in pm:
        pm[0] = "System Idle Process"
    return pm


def _proc_map_unix():
    out = ""
    for args in (["ps", "-eo", "pid=,comm="], ["ps", "-axo", "pid=,comm="]):
        code, out = run_cmd(args, timeout=15)
        if code == 0 and out.strip():
            break
    pm = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        name = os.path.basename(parts[1].strip())
        if pid and name:
            pm[pid] = name
    return pm


def proc_map(force=False):
    with LOCK:
        if not force and _proc_cache["map"] and time.time() - _proc_cache["t"] < 1.2:
            return dict(_proc_cache["map"])
    pm = _proc_map_win() if IS_WIN else _proc_map_unix()
    with LOCK:
        _proc_cache["t"] = time.time()
        _proc_cache["map"] = pm
    return dict(pm)


if IS_WIN:
    _TH32CS_SNAPPROCESS = 0x00000002

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]


def _descendant_pids_win(root_pid):
    """用 Toolhelp 快照枚举 root_pid 的全部子孙进程（不含自身）。"""
    try:
        root_pid = int(root_pid)
    except (TypeError, ValueError):
        return []
    children = {}
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap == wintypes.HANDLE(-1).value:
            return []
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                ppid = int(entry.th32ParentProcessID)
                pid = int(entry.th32ProcessID)
                if pid and pid != ppid:
                    children.setdefault(ppid, []).append(pid)
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
    except Exception:  # noqa: BLE001
        return []
    out, seen, stack = [], set(), [root_pid]
    while stack:
        cur = stack.pop()
        for child in children.get(cur, ()):
            if child not in seen:
                seen.add(child)
                out.append(child)
                stack.append(child)
    return out


def _ps_tree_unix():
    out = ""
    for args in (["ps", "-eo", "pid=,ppid="], ["ps", "-axo", "pid=,ppid="]):
        code, out = run_cmd(args, timeout=15)
        if code == 0 and out.strip():
            break
    children = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        if pid and pid != ppid:
            children.setdefault(ppid, []).append(pid)
    return children


def _descendant_pids_unix(root_pid):
    """用 ps 的 pid/ppid 关系枚举 root_pid 的全部子孙进程（不含自身）。"""
    try:
        root_pid = int(root_pid)
    except (TypeError, ValueError):
        return []
    children = _ps_tree_unix()
    out, seen, stack = [], set(), [root_pid]
    while stack:
        cur = stack.pop()
        for child in children.get(cur, ()):
            if child not in seen:
                seen.add(child)
                out.append(child)
                stack.append(child)
    return out


def _descendant_pids(root_pid):
    return _descendant_pids_win(root_pid) if IS_WIN else _descendant_pids_unix(root_pid)


def _pid_alive(pid):
    if IS_WIN:
        return pid in proc_map()
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _unix_signal(pid, sig):
    """优先向进程组发信号（应用以 start_new_session 启动，pid 即组长），再退回单进程。"""
    try:
        os.killpg(pid, sig)
        return True
    except Exception:
        try:
            os.kill(pid, sig)
            return True
        except Exception:
            return False


def kill_tree(pid):
    """结束整棵进程树。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    descendants = _descendant_pids(pid)
    if IS_WIN:
        # taskkill /T 后再补杀快照里的子孙，避免父进程先退出漏杀子进程
        run_cmd(["taskkill", "/F", "/T", "/PID", str(pid)], timeout=15)
        for dpid in reversed(descendants):
            if dpid in proc_map(force=True):
                run_cmd(["taskkill", "/F", "/PID", str(dpid)], timeout=10)
        return
    targets = [pid] + descendants
    for tp in reversed(targets):
        _unix_signal(tp, signal.SIGTERM)
    deadline = time.time() + 2.0
    while time.time() < deadline:
        time.sleep(0.12)
        if not any(_pid_alive(p) for p in targets):
            return
    for tp in reversed(targets):
        if _pid_alive(tp):
            _unix_signal(tp, signal.SIGKILL)


PROTECTED_PROCS = {
    "system", "system idle process", "registry", "memory compression", "secure system",
    "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe",
    "svchost.exe", "dwm.exe", "sshd.exe", "fontdrvhost.exe", "lsaiso.exe",
    # macOS / Linux
    "init", "systemd", "launchd", "kernel_task", "kthreadd", "sshd", "sshd-session",
}


def kill_port_process(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False, "PID 无效"
    if pid <= (4 if IS_WIN else 1):
        return False, "系统进程不可结束"
    if pid == os.getpid():
        return False, "不能结束监测服务自身"
    pm = proc_map(force=True)
    name = pm.get(pid)
    if not name:
        if not IS_WIN and _pid_alive(pid):
            name = "PID %d" % pid
        else:
            return False, "进程不存在或已退出（PID %d）" % pid
    if name.lower() in PROTECTED_PROCS:
        return False, "受保护进程不可在此结束：%s（PID %d）" % (name, pid)
    if IS_WIN:
        code, out = run_cmd(["taskkill", "/F", "/T", "/PID", str(pid)], timeout=15)
        deadline = time.time() + 2.0
        while time.time() < deadline:
            time.sleep(0.12)
            if pid not in proc_map(force=True):
                logging.info("kill process pid=%s name=%s", pid, name)
                return True, "已结束 %s（PID %d）" % (name, pid)
        detail = ""
        for line in reversed((out or "").splitlines()):
            if line.strip():
                detail = line.strip()
                break
        return False, "结束失败：%s" % (detail or "权限不足或进程拒绝退出")
    if not _unix_signal(pid, signal.SIGTERM):
        return False, "结束失败：权限不足（PID %d）" % pid
    deadline = time.time() + 1.5
    while time.time() < deadline:
        time.sleep(0.12)
        if not _pid_alive(pid):
            logging.info("kill process pid=%s name=%s", pid, name)
            return True, "已结束 %s（PID %d）" % (name, pid)
    _unix_signal(pid, signal.SIGKILL)
    deadline = time.time() + 1.5
    while time.time() < deadline:
        time.sleep(0.12)
        if not _pid_alive(pid):
            logging.info("kill process pid=%s name=%s", pid, name)
            return True, "已结束 %s（PID %d）" % (name, pid)
    return False, "结束失败：权限不足或进程拒绝退出"


def tunnel_pids(pm=None):
    pm = pm if pm is not None else proc_map()
    return sorted(pid for pid, name in pm.items()
                  if any((name or "").lower().startswith(p) for p in TUNNEL_PROC_PATTERNS))


# ----------------------------------------------------------------------------
# 系统信息（Windows: ctypes / Linux: /proc / macOS: sysctl + vm_stat + top）
# ----------------------------------------------------------------------------
_cpu_stat = {"percent": 0.0}


def _cpu_loop_win():
    class _FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    def ft_val(ft):
        return (ft.hi << 32) + ft.lo

    idle, kern, user = _FILETIME(), _FILETIME(), _FILETIME()
    try:
        _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
    except Exception:
        logging.exception("GetSystemTimes init failed")
        return
    pi, pk, pu = ft_val(idle), ft_val(kern), ft_val(user)
    while True:
        time.sleep(0.5)
        try:
            _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
            ni, nk, nu = ft_val(idle), ft_val(kern), ft_val(user)
            di, dk, du = ni - pi, nk - pk, nu - pu
            total = dk + du
            if total > 0:
                _cpu_stat["percent"] = round(max(0.0, min(100.0, (1.0 - di / total) * 100.0)), 1)
            pi, pk, pu = ni, nk, nu
        except Exception:
            logging.exception("cpu sample failed")


def _cpu_loop_proc():
    def read():
        with open("/proc/stat", "r") as fh:
            parts = [float(x) for x in fh.readline().split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0.0)
        return idle, sum(parts)

    try:
        pi, pt = read()
    except Exception:
        logging.exception("proc stat init failed")
        return
    while True:
        time.sleep(0.5)
        try:
            ni, nt = read()
            di, dt = ni - pi, nt - pt
            if dt > 0:
                _cpu_stat["percent"] = round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)
            pi, pt = ni, nt
        except Exception:
            logging.exception("cpu sample failed")


def _cpu_loop_mac():
    while True:
        code, out = run_cmd(["top", "-l", "1", "-n", "0"], timeout=6)
        m = re.search(r"CPU usage:\s*([\d.]+)%\s*user,\s*([\d.]+)%\s*sys,\s*([\d.]+)%\s*idle", out)
        if m:
            _cpu_stat["percent"] = round(max(0.0, min(100.0, 100.0 - float(m.group(3)))), 1)
        time.sleep(1.5)


def _cpu_loop():
    if IS_WIN:
        _cpu_loop_win()
    elif os.path.exists("/proc/stat"):
        _cpu_loop_proc()
    else:
        _cpu_loop_mac()


def _mem_info_win():
    class _MEMSTAT(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.DWORD),
            ("load", wintypes.DWORD),
            ("total_phys", ctypes.c_uint64),
            ("avail_phys", ctypes.c_uint64),
            ("total_page", ctypes.c_uint64),
            ("avail_page", ctypes.c_uint64),
            ("total_virt", ctypes.c_uint64),
            ("avail_virt", ctypes.c_uint64),
            ("avail_ext", ctypes.c_uint64),
        ]

    st = _MEMSTAT()
    st.length = ctypes.sizeof(_MEMSTAT)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
    return int(st.total_phys), int(st.avail_phys)


def _mem_info_proc():
    vals = {}
    try:
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                bits = v.strip().split()
                if bits and bits[0].isdigit():
                    vals[k.strip()] = int(bits[0]) * 1024
    except OSError:
        return 0, 0
    total = vals.get("MemTotal", 0)
    avail = vals.get("MemAvailable")
    if avail is None:
        avail = vals.get("MemFree", 0) + vals.get("Buffers", 0) + vals.get("Cached", 0)
    return total, avail


def _mem_info_mac():
    code, out = run_cmd(["sysctl", "-n", "hw.memsize"], timeout=6)
    try:
        total = int(out.strip())
    except ValueError:
        total = 0
    code, vm = run_cmd(["vm_stat"], timeout=6)
    m = re.search(r"page size of (\d+) bytes", vm)
    page = int(m.group(1)) if m else 16384

    def pages(label):
        mm = re.search(re.escape(label) + r":\s+(\d+)", vm)
        return int(mm.group(1)) if mm else 0

    avail = (pages("Pages free") + pages("Pages inactive")
             + pages("Pages speculative") + pages("Pages purgeable")) * page
    if avail > total:
        avail = total
    return total, avail


def mem_info():
    if IS_WIN:
        total, avail = _mem_info_win()
    elif os.path.exists("/proc/meminfo"):
        total, avail = _mem_info_proc()
    else:
        total, avail = _mem_info_mac()
    used = max(0, total - avail)
    pct = round(used / total * 100.0, 1) if total else 0.0
    return {"total": total, "avail": avail, "used": used, "percent": pct}


def _disk_info_win():
    out = []
    for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = ch + ":\\"
        try:
            if _k32.GetDriveTypeW(root) != 3:
                continue
            u = shutil.disk_usage(root)
            pct = round(u.used / u.total * 100.0, 1) if u.total else 0.0
            out.append({"mount": root, "total": u.total, "used": u.used, "free": u.free, "percent": pct})
        except Exception:
            continue
    return out


def _disk_info_unix():
    out = []
    code, text = run_cmd(["df", "-kP"], timeout=10)
    skip_fs = {"tmpfs", "devtmpfs", "devfs", "udev", "none", "proc", "sysfs", "cgroup", "cgroup2", "autofs", "map"}
    skip_prefix = ("/proc", "/sys", "/dev", "/run", "/snap", "/var/lib/docker/")
    for line in text.splitlines()[1:]:
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        fs, blocks, used, avail, _cap, mount = parts
        if fs in skip_fs or mount.startswith(skip_prefix):
            continue
        # macOS 的系统卷只保留主数据卷，避免重复显示
        if mount.startswith("/System/Volumes/") and not (
                mount == "/System/Volumes/Data" or mount.startswith("/System/Volumes/Data/")):
            continue
        try:
            total = int(blocks) * 1024
            used_b = int(used) * 1024
            avail_b = int(avail) * 1024
        except ValueError:
            continue
        if total <= 0:
            continue
        pct = round(used_b / total * 100.0, 1)
        out.append({"mount": mount, "total": total, "used": used_b, "free": avail_b, "percent": pct})
    return out


def disk_info():
    return _disk_info_win() if IS_WIN else _disk_info_unix()


def _uptime_seconds():
    if IS_WIN:
        try:
            return int(_k32.GetTickCount64()) / 1000.0
        except Exception:
            return 0.0
    if os.path.exists("/proc/uptime"):
        try:
            with open("/proc/uptime", "r") as fh:
                return float(fh.read().split()[0])
        except Exception:
            return 0.0
    if IS_MAC:
        code, out = run_cmd(["sysctl", "-n", "kern.boottime"], timeout=6)
        m = re.search(r"sec\s*=\s*(\d+)", out)
        if m:
            return max(0.0, time.time() - float(m.group(1)))
    return 0.0


def sys_status():
    uptime = _uptime_seconds()
    boot_ts = time.time() - uptime
    return {
        "cpu": _cpu_stat["percent"],
        "cpu_count": os.cpu_count() or 0,
        "mem": mem_info(),
        "disks": disk_info(),
        "uptime": round(uptime, 0),
        "boot_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(boot_ts)) if uptime > 0 else "",
        "platform": OS_NAME,
        "version": VERSION,
    }


# ----------------------------------------------------------------------------
# 端口快照（netstat -ano）
# ----------------------------------------------------------------------------
_ports_cache = {"t": 0.0, "rows": None}


def _split_hostport(local):
    addr, sep, port_s = local.rpartition(":")
    if not sep or not port_s.isdigit():
        return None, None
    if addr.startswith("[") and addr.endswith("]"):
        addr = addr[1:-1]
    if "%" in addr:
        addr = addr.split("%", 1)[0]
    return addr, int(port_s)


def _ports_win(pm):
    code, out = run_cmd(["netstat", "-ano"], timeout=12)
    rows = []
    seen = set()
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        proto = parts[0].upper()
        local = None
        pid_s = None
        if proto == "TCP" and len(parts) >= 5 and parts[3].upper() == "LISTENING":
            local = parts[1]
            pid_s = parts[4]
        elif proto == "UDP" and len(parts) >= 4:
            local = parts[1]
            pid_s = parts[3]
        else:
            continue
        if not pid_s or not pid_s.isdigit():
            continue
        pid = int(pid_s)
        addr, sep, port_s = local.rpartition(":")
        if not sep or not port_s.isdigit():
            continue
        addr = addr.strip("[]")
        port = int(port_s)
        key = (proto, addr, port, pid)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "proto": proto,
            "addr": addr,
            "port": port,
            "pid": pid,
            "name": pm.get(pid, "PID %d" % pid),
        })
    return rows


def _ports_ss():
    """Linux：解析 ss -H -tulnp。"""
    code, out = run_cmd(["ss", "-H", "-tulnp"], timeout=12)
    rows = []
    seen = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        proto = parts[0].lower()
        if proto not in ("tcp", "udp"):
            continue
        if proto == "tcp" and parts[1].upper() != "LISTEN":
            continue
        addr, port = _split_hostport(parts[4])
        if addr is None:
            continue
        procs = re.findall(r'\("([^"]*)",pid=(\d+)', line)
        if not procs:
            procs = [("(未知)", "0")]
        for pname, ppid in procs:
            pid = int(ppid)
            key = (proto.upper(), addr, port, pid)
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "proto": proto.upper(),
                "addr": addr,
                "port": port,
                "pid": pid,
                "name": pname or ("PID %d" % pid),
            })
    return rows


def _ports_lsof():
    """macOS：解析 lsof -iTCP -sTCP:LISTEN 与 lsof -iUDP。"""
    rows = []
    seen = set()
    for proto, args in (("TCP", ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"]),
                        ("UDP", ["lsof", "-nP", "-iUDP"])):
        code, out = run_cmd(args, timeout=12)
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 9:
                continue
            try:
                pid = int(parts[1])
            except ValueError:
                continue
            try:
                pidx = parts.index(proto)
            except ValueError:
                continue
            if pidx + 1 >= len(parts):
                continue
            addr, port = _split_hostport(parts[pidx + 1])
            if addr is None:
                continue
            key = (proto, addr, port, pid)
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "proto": proto,
                "addr": addr,
                "port": port,
                "pid": pid,
                "name": parts[0] or ("PID %d" % pid),
            })
    return rows


def port_snapshot():
    with LOCK:
        if _ports_cache["rows"] is not None and time.time() - _ports_cache["t"] < 1.5:
            return list(_ports_cache["rows"])
    if IS_WIN:
        rows = _ports_win(proc_map())
    elif shutil.which("ss"):
        rows = _ports_ss()
    elif shutil.which("lsof"):
        rows = _ports_lsof()
    else:
        rows = []
    rows.sort(key=lambda r: (r["port"], r["proto"], r["addr"]))
    with LOCK:
        _ports_cache["t"] = time.time()
        _ports_cache["rows"] = rows
    return list(rows)


# ----------------------------------------------------------------------------
# 日志读取
# ----------------------------------------------------------------------------
def decode_log_bytes(raw):
    if not raw:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("gbk")
    except Exception:
        return raw.decode("utf-8", "replace")


def log_chunk(path, offset):
    if not os.path.exists(path):
        return {"offset": 0, "data": "", "size": 0}
    try:
        size = os.path.getsize(path)
    except OSError:
        return {"offset": 0, "data": "", "size": 0}
    if offset < 0 or offset > size:
        offset = 0
    if offset == size:
        return {"offset": size, "data": "", "size": size}
    try:
        with open(path, "rb") as fh:
            fh.seek(offset)
            raw = fh.read(65536)
    except OSError:
        return {"offset": 0, "data": "", "size": size}
    return {"offset": offset + len(raw), "data": decode_log_bytes(raw), "size": size}


def prep_log(path):
    """日志超过 3MB 轮转为 .old，并写入启动分隔行。"""
    try:
        if os.path.exists(path) and os.path.getsize(path) > 3 * 1024 * 1024:
            old = path + ".old"
            if os.path.exists(old):
                os.remove(old)
            os.replace(path, old)
    except OSError:
        pass
    try:
        with open(path, "ab") as fh:
            fh.write(("\n===== %s 启动 =====\n" % now_str()).encode("utf-8"))
    except OSError:
        pass


# ----------------------------------------------------------------------------
# 自定义启动项
# ----------------------------------------------------------------------------
def _split_args(text):
    return [m.group(1) if m.group(1) is not None else m.group(2)
            for m in re.finditer(r'"([^"]*)"|(\S+)', text or "")]


def _build_cmd(app):
    path = app["path"]
    ext = os.path.splitext(path)[1].lower()
    extra = _split_args(app.get("args", ""))
    if IS_WIN:
        if ext in (".bat", ".cmd"):
            return ["cmd.exe", "/c", path] + extra
        if ext == ".ps1":
            return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path] + extra
        if ext == ".py":
            return [sys.executable, path] + extra
        return [path] + extra
    # macOS / Linux
    if ext in (".sh", ".bash", ".command"):
        shell = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
        return [shell, path] + extra
    if ext == ".zsh":
        return ["/bin/zsh", path] + extra
    if ext == ".ps1":
        return [shutil.which("pwsh") or "pwsh", "-NoProfile", "-File", path] + extra
    if ext == ".py":
        return [sys.executable, path] + extra
    if os.access(path, os.X_OK):
        return [path] + extra
    return ["/bin/sh", path] + extra


def _app_status(app, pm):
    rt = RUNTIME.get(app["id"])
    running = False
    pid = None
    started = ""
    exit_code = None
    last_exit_at = ""
    if rt:
        proc = rt.get("proc")
        if proc is not None:
            rc = proc.poll()
            if rc is None:
                running = True
                pid = rt.get("pid")
                started = rt.get("started_at", "")
            else:
                exit_code = rc
                rt["proc"] = None
                rt["pid"] = None
                rt["started_at"] = ""
                rt["exit"] = rc
                rt["ended_at"] = now_str()
                save_state()
        else:
            rpid = rt.get("pid")
            exit_code = rt.get("exit")
            if rpid and rpid in pm:
                running = True
                pid = rpid
                started = rt.get("started_at", "")
            elif rpid:
                # 被 adopt 的进程已退出
                rt["pid"] = None
                rt["started_at"] = ""
                rt["ended_at"] = now_str()
                save_state()
        last_exit_at = rt.get("ended_at", "")
    return {
        "id": app["id"],
        "name": app["name"],
        "path": app["path"],
        "args": app.get("args", ""),
        "autostart": bool(app.get("autostart")),
        "running": running,
        "pid": pid,
        "started_at": started,
        "exit_code": exit_code,
        "last_exit_at": last_exit_at,
    }


def _find_app(aid):
    for a in APPS:
        if a["id"] == aid:
            return a
    return None


def start_app(aid):
    with LOCK:
        app = _find_app(aid)
        if not app:
            return False, "找不到该启动项"
        st = _app_status(app, proc_map())
        if st["running"]:
            return False, "已在运行中（PID %s）" % st["pid"]
        path = app["path"]
        if not os.path.isfile(path):
            return False, "脚本不存在：%s" % path
        cmd = _build_cmd(app)
        logfile = os.path.join(LOG_DIR, aid + ".log")
        prep_log(logfile)
        try:
            fh = open(logfile, "ab", buffering=0)
        except OSError as exc:
            return False, "无法写入日志：%s" % exc
        popen_kw = dict(
            cwd=os.path.dirname(path) or BASE,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
        if IS_WIN:
            popen_kw["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            popen_kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kw)
        except OSError as exc:
            fh.close()
            if IS_WIN:
                return False, "启动失败：%s" % exc
            return False, "启动失败（%s）：请检查解释器路径或执行权限" % exc
        fh.close()
        RUNTIME[aid] = {"proc": proc, "pid": proc.pid, "started_at": now_str(), "exit": None, "ended_at": ""}
        save_state()
        logging.info("start app [%s] pid=%s cmd=%s", app["name"], proc.pid, cmd)
    time.sleep(0.25)
    with LOCK:
        rt = RUNTIME.get(aid)
        if rt and rt.get("proc") is not None:
            rc = rt["proc"].poll()
            if rc is not None:
                rt["proc"] = None
                rt["pid"] = None
                rt["exit"] = rc
                rt["ended_at"] = now_str()
                save_state()
                return False, "进程启动后立即退出（代码 %s），请查看日志" % rc
    return True, "已启动"


def stop_app(aid):
    with LOCK:
        app = _find_app(aid)
        if not app:
            return False, "找不到该启动项"
        pm = proc_map(force=True)
        st = _app_status(app, pm)
        if not st["running"]:
            return True, "当前未运行"
        pid = st["pid"]
        rt = RUNTIME.get(aid)
        if rt and rt.get("proc") is not None:
            try:
                rt["proc"].terminate()
            except Exception:
                pass
        kill_tree(pid)
        deadline = time.time() + 3.0
        while time.time() < deadline:
            time.sleep(0.15)
            if pid not in proc_map(force=True):
                break
        if rt:
            rt["proc"] = None
            rt["pid"] = None
            rt["started_at"] = ""
            rt["exit"] = None
            rt["ended_at"] = now_str()
        save_state()
        logging.info("stop app [%s] pid=%s", app["name"], pid)
    return True, "已停止"


def restart_app(aid):
    with LOCK:
        app = _find_app(aid)
        if not app:
            return False, "找不到该启动项"
        st = _app_status(app, proc_map())
        if st["running"]:
            stop_app(aid)
            time.sleep(0.3)
    return start_app(aid)


def create_app(body):
    with LOCK:
        name = str(body.get("name") or "").strip()[:60]
        path = str(body.get("path") or "").strip().strip('"').strip("'")
        args = str(body.get("args") or "").strip()[:200]
        autostart = bool(body.get("autostart", True))
        path = os.path.expandvars(path)
        if not path:
            return False, "请填写脚本路径", None
        if not os.path.isabs(path):
            example = r"C:\scripts\start.bat" if IS_WIN else "/opt/scripts/start.sh"
            return False, "请填写完整的绝对路径（例如 %s）" % example, None
        path = os.path.normpath(path)
        if not os.path.isfile(path):
            return False, "文件不存在：%s" % path, None
        ext = os.path.splitext(path)[1].lower()
        if ext not in ALLOWED_EXT:
            return False, "不支持的脚本类型 %s，仅支持 %s" % (ext or "(无扩展名)", " / ".join(sorted(ALLOWED_EXT))), None
        if any(os.path.normcase(a.get("path", "")) == os.path.normcase(path) for a in APPS):
            return False, "该脚本路径已经添加过了", None
        aid = uuid.uuid4().hex[:8]
        if not name:
            name = os.path.splitext(os.path.basename(path))[0][:60]
        app = {"id": aid, "name": name, "path": path, "args": args, "autostart": autostart}
        APPS.append(app)
        save_apps()
    ok, msg = start_app(aid)
    with LOCK:
        st = _app_status(app, proc_map())
    return True, (msg if ok else "已保存，但启动失败：" + msg), {"app": st, "started": ok, "message": msg}


def delete_app(aid):
    with LOCK:
        app = _find_app(aid)
        if not app:
            return False, "找不到该启动项"
        st = _app_status(app, proc_map())
        if st["running"]:
            stop_app(aid)
        try:
            APPS.remove(app)
        except ValueError:
            pass
        RUNTIME.pop(aid, None)
        save_apps()
        save_state()
        logfile = os.path.join(LOG_DIR, aid + ".log")
        try:
            if os.path.exists(logfile):
                os.remove(logfile)
        except OSError:
            pass
    return True, "已删除"


# ----------------------------------------------------------------------------
# Cloudflare Tunnel
# ----------------------------------------------------------------------------
def tunnel_state(pm=None):
    pm = pm if pm is not None else proc_map()
    pids = tunnel_pids(pm)
    rt = TUN
    if rt.get("proc") is not None:
        rc = rt["proc"].poll()
        if rc is not None:
            rt["proc"] = None
            rt["pid"] = None
            rt["exit"] = rc
            rt["ended_at"] = now_str()
    running = bool(pids)
    pid = None
    started = ""
    if running:
        pid = rt.get("pid") if rt.get("pid") in pids else pids[0]
        if rt.get("pid") == pid:
            started = rt.get("started_at", "")
    return {
        "running": running,
        "pid": pid,
        "pids": pids,
        "count": len(pids),
        "started_at": started,
        "exit_code": rt.get("exit"),
    }


def _tunnel_cmd_and_env():
    """返回 (命令, 环境变量)。Windows 用自带 exe + --token-file；Unix 用 cloudflared + TUNNEL_TOKEN 环境变量。"""
    if IS_WIN:
        return [TUNNEL_EXE, "tunnel", "run", "--token-file", TUNNEL_TOKEN], None
    env = dict(os.environ)
    try:
        with open(TUNNEL_TOKEN, "r", encoding="utf-8") as fh:
            tok = fh.read().strip()
        if tok:
            env["TUNNEL_TOKEN"] = tok
            return [TUNNEL_EXE, "tunnel", "run"], env
    except OSError:
        pass
    return [TUNNEL_EXE, "tunnel", "run"], env


def start_tunnel():
    with LOCK:
        pids = tunnel_pids(proc_map(force=True))
        if pids:
            return True, "Tunnel 已在运行（PID %s）" % pids[0]
        if not os.path.isfile(TUNNEL_EXE) and not shutil.which(TUNNEL_EXE):
            return False, "找不到 Tunnel 程序：%s" % TUNNEL_EXE
        if not os.path.isfile(TUNNEL_TOKEN):
            return False, "找不到 token 文件：%s" % TUNNEL_TOKEN
        logfile = os.path.join(LOG_DIR, "tunnel.log")
        prep_log(logfile)
        try:
            fh = open(logfile, "ab", buffering=0)
        except OSError as exc:
            return False, "无法写入日志：%s" % exc
        cmd, env = _tunnel_cmd_and_env()
        popen_kw = dict(
            cwd=os.path.dirname(TUNNEL_EXE) or BASE,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
        )
        if env is not None:
            popen_kw["env"] = env
        if IS_WIN:
            popen_kw["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        else:
            popen_kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kw)
        except OSError as exc:
            fh.close()
            return False, "启动失败：%s" % exc
        fh.close()
        TUN.update({"proc": proc, "pid": proc.pid, "started_at": now_str(), "exit": None, "ended_at": ""})
        logging.info("start tunnel pid=%s cmd=%s", proc.pid, cmd)
    time.sleep(0.3)
    with LOCK:
        proc = TUN.get("proc")
        if proc is not None and proc.poll() is not None:
            rc = proc.returncode
            TUN.update({"proc": None, "pid": None, "exit": rc, "ended_at": now_str()})
            return False, "Tunnel 启动后立即退出（代码 %s），请查看日志" % rc
    return True, "Tunnel 已启动"


def stop_tunnel():
    with LOCK:
        pids = tunnel_pids(proc_map(force=True))
        if not pids and TUN.get("pid"):
            pids = [TUN["pid"]]
        if not pids:
            return True, "Tunnel 当前未运行"
        for pid in pids:
            kill_tree(pid)
        deadline = time.time() + 3.0
        while time.time() < deadline:
            time.sleep(0.15)
            if not tunnel_pids(proc_map(force=True)):
                break
        proc = TUN.get("proc")
        if proc is not None:
            proc.poll()
        TUN.update({"proc": None, "pid": None, "started_at": "", "exit": None, "ended_at": now_str()})
        logging.info("stop tunnel pids=%s", pids)
    return True, "Tunnel 已停止"


def restart_tunnel():
    stop_tunnel()
    time.sleep(0.4)
    return start_tunnel()


# ----------------------------------------------------------------------------
# 定时任务：cron 解析 + 调度 + 执行
# ----------------------------------------------------------------------------
def _parse_cron_field(field, lo, hi):
    values = set()
    for part in str(field).split(","):
        part = part.strip()
        if not part:
            raise ValueError("cron 字段为空")
        step = 1
        if "/" in part:
            rng, step_s = part.split("/", 1)
            step_s = step_s.strip()
            if not step_s.isdigit() or int(step_s) <= 0:
                raise ValueError("步长无效：%s" % field)
            step = int(step_s)
            rng = rng.strip()
        else:
            rng = part
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            a, b = rng.split("-", 1)
            a, b = a.strip(), b.strip()
            if not (a.isdigit() and b.isdigit()):
                raise ValueError("范围无效：%s" % field)
            start, end = int(a), int(b)
        else:
            if not rng.isdigit():
                raise ValueError("数值无效：%s" % field)
            v = int(rng)
            if step > 1:
                start, end = v, hi
            else:
                start = end = v
        if start < lo or end > hi or start > end:
            raise ValueError("超出范围 %d-%d：%s" % (lo, hi, field))
        values.update(range(start, end + 1, step))
    return values


def parse_schedule(expr):
    """解析调度表达式：5 段 cron（分 时 日 月 周），或 HH:MM / */N 简写。"""
    text = str(expr or "").strip()
    if not text:
        raise ValueError("调度表达式不能为空")
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            raise ValueError("时间无效：%s" % text)
        text = "%d %d * * *" % (mm, hh)
    else:
        m = re.fullmatch(r"\*/(\d{1,3})", text)
        if m:
            n = int(m.group(1))
            if n <= 0 or n > 59:
                raise ValueError("间隔需在 1-59 分钟：%s" % text)
            text = "*/%d * * * *" % n
    parts = text.split()
    if len(parts) != 5:
        raise ValueError("需为 5 段 cron（分 时 日 月 周），或 HH:MM / */N")
    parsed = {
        "minute": _parse_cron_field(parts[0], 0, 59),
        "hour": _parse_cron_field(parts[1], 0, 23),
        "dom": _parse_cron_field(parts[2], 1, 31),
        "month": _parse_cron_field(parts[3], 1, 12),
        "dow": _parse_cron_field(parts[4], 0, 7),
        "dom_star": parts[2].strip() == "*",
        "dow_star": parts[4].strip() == "*",
        "expr": text,
    }
    if 7 in parsed["dow"]:
        parsed["dow"].discard(7)
        parsed["dow"].add(0)
    return parsed


def _cron_day_ok(parsed, tm):
    dow = (tm.tm_wday + 1) % 7  # Python 周一=0 -> cron 周日=0
    dom_ok = tm.tm_mday in parsed["dom"]
    dow_ok = dow in parsed["dow"]
    if parsed["dom_star"] and parsed["dow_star"]:
        return True
    if parsed["dom_star"]:
        return dow_ok
    if parsed["dow_star"]:
        return dom_ok
    return dom_ok or dow_ok


def cron_match(parsed, tm):
    return (tm.tm_mon in parsed["month"] and tm.tm_hour in parsed["hour"]
            and tm.tm_min in parsed["minute"] and _cron_day_ok(parsed, tm))


def cron_next(parsed, start_ts=None):
    """返回下一次触发时间 'YYYY-MM-DD HH:MM'，一年内无匹配返回空串。"""
    t = time.time() if start_ts is None else start_ts
    t = (int(t) // 60 + 1) * 60
    limit = t + 366 * 86400
    while t <= limit:
        tm = time.localtime(t)
        if tm.tm_mon not in parsed["month"]:
            t = int(time.mktime((tm.tm_year, tm.tm_mon + 1, 1, 0, 0, 0, 0, 0, -1)))
            continue
        if not _cron_day_ok(parsed, tm):
            t = int(time.mktime((tm.tm_year, tm.tm_mon, tm.tm_mday + 1, 0, 0, 0, 0, 0, -1)))
            continue
        if tm.tm_hour not in parsed["hour"]:
            t = int(time.mktime((tm.tm_year, tm.tm_mon, tm.tm_mday, tm.tm_hour + 1, 0, 0, 0, 0, -1)))
            continue
        if tm.tm_min in parsed["minute"]:
            return time.strftime("%Y-%m-%d %H:%M", tm)
        t += 60
    return ""


def db_load_tasks():
    tasks = []
    conn = _db()
    try:
        for row in conn.execute(
            "SELECT id,name,schedule,path,args,enabled,last_run,last_exit,last_dur,last_msg "
            "FROM tasks ORDER BY rowid"
        ):
            tasks.append({
                "id": row["id"],
                "name": row["name"] or "",
                "schedule": row["schedule"] or "",
                "path": row["path"] or "",
                "args": row["args"] or "",
                "enabled": bool(row["enabled"]),
                "last_run": row["last_run"] or "",
                "last_exit": row["last_exit"],
                "last_dur": row["last_dur"],
                "last_msg": row["last_msg"] or "",
            })
    finally:
        conn.close()
    return tasks


def db_save_task(t):
    conn = _db()
    try:
        with conn:
            conn.execute(
                "INSERT INTO tasks(id,name,schedule,path,args,enabled,last_run,last_exit,last_dur,last_msg) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, schedule=excluded.schedule, "
                "path=excluded.path, args=excluded.args, enabled=excluded.enabled, "
                "last_run=excluded.last_run, last_exit=excluded.last_exit, "
                "last_dur=excluded.last_dur, last_msg=excluded.last_msg",
                (
                    t["id"], t.get("name", ""), t.get("schedule", ""), t.get("path", ""),
                    t.get("args", ""), 1 if t.get("enabled", True) else 0,
                    t.get("last_run", ""), t.get("last_exit"), t.get("last_dur"),
                    t.get("last_msg", ""),
                ),
            )
    finally:
        conn.close()


def db_delete_task(tid):
    conn = _db()
    try:
        with conn:
            conn.execute("DELETE FROM tasks WHERE id=?", (tid,))
    finally:
        conn.close()


def _find_task(tid):
    for t in TASKS:
        if t["id"] == tid:
            return t
    return None


_nr_cache = {}


def task_next_run(t):
    if not t.get("enabled"):
        return ""
    expr = t.get("schedule", "")
    cached = _nr_cache.get(t["id"])
    now_min = time.strftime("%Y-%m-%d %H:%M", time.localtime())
    if cached and cached[0] == expr and cached[1] and cached[1] >= now_min:
        return cached[1]
    try:
        nr = cron_next(parse_schedule(expr))
    except Exception:
        nr = ""
    _nr_cache[t["id"]] = (expr, nr)
    return nr


def task_view(t):
    v = dict(t)
    v["running"] = t["id"] in TASKS_RUNNING
    v["next_run"] = task_next_run(t)
    try:
        parse_schedule(t.get("schedule", ""))
        v["valid"] = True
    except Exception:
        v["valid"] = False
    return v


def _task_validate(t):
    if not t.get("schedule"):
        return "请填写调度表达式"
    try:
        parse_schedule(t["schedule"])
    except ValueError as exc:
        return "调度表达式无效：%s" % exc
    path = os.path.expandvars(t.get("path") or "")
    if not path:
        return "请填写脚本路径"
    if not os.path.isabs(path):
        return "请填写完整的绝对路径（例如 C:\\scripts\\backup.bat）"
    path = os.path.normpath(path)
    if not os.path.isfile(path):
        return "文件不存在：%s" % path
    ext = os.path.splitext(path)[1].lower()
    if ext not in ALLOWED_EXT:
        return "不支持的脚本类型 %s，仅支持 %s" % (ext or "(无扩展名)", " / ".join(sorted(ALLOWED_EXT)))
    t["path"] = path
    if not t.get("name"):
        t["name"] = os.path.splitext(os.path.basename(path))[0][:60]
    return ""


def _task_from_body(body, base=None):
    out = dict(base) if base else {
        "name": "", "schedule": "", "path": "", "args": "", "enabled": True,
        "last_run": "", "last_exit": None, "last_dur": None, "last_msg": "",
    }
    if "name" in body:
        out["name"] = str(body.get("name") or "").strip()[:60]
    if "schedule" in body:
        out["schedule"] = str(body.get("schedule") or "").strip()[:80]
    if "path" in body:
        out["path"] = str(body.get("path") or "").strip().strip('"').strip("'")
    if "args" in body:
        out["args"] = str(body.get("args") or "").strip()[:200]
    if "enabled" in body:
        out["enabled"] = bool(body.get("enabled"))
    return out


def create_task(body):
    with LOCK:
        t = _task_from_body(body)
        err = _task_validate(t)
        if err:
            return False, err, None
        t["id"] = uuid.uuid4().hex[:8]
        TASKS.append(t)
        db_save_task(t)
    logging.info("create task [%s] schedule=%s path=%s", t["name"], t["schedule"], t["path"])
    return True, "已添加定时任务", task_view(t)


def update_task(tid, body):
    with LOCK:
        old = _find_task(tid)
        if not old:
            return False, "找不到该定时任务", None
        t = _task_from_body(body, base=dict(old))
        err = _task_validate(t)
        if err:
            return False, err, None
        old.update(t)
        db_save_task(old)
        _nr_cache.pop(tid, None)
    logging.info("update task [%s] schedule=%s enabled=%s", old["name"], old["schedule"], old["enabled"])
    return True, "已保存修改", task_view(old)


def delete_task(tid):
    with LOCK:
        old = _find_task(tid)
        if not old:
            return False, "找不到该定时任务"
        TASKS.remove(old)
        TASK_FIRE.pop(tid, None)
        _nr_cache.pop(tid, None)
        db_delete_task(tid)
    try:
        logfile = os.path.join(LOG_DIR, "task_%s.log" % tid)
        if os.path.exists(logfile):
            os.remove(logfile)
    except OSError:
        pass
    logging.info("delete task [%s]", old.get("name"))
    return True, "已删除"


def run_task(tid, trigger="manual"):
    """同步执行一次任务并记录结果；同一任务同时只允许一个实例。"""
    with LOCK:
        t = _find_task(tid)
        if not t:
            return False, "找不到该定时任务", None
        if tid in TASKS_RUNNING:
            return False, "任务正在运行中", task_view(t)
        if not os.path.isfile(t["path"]):
            return False, "脚本不存在：%s" % t["path"], task_view(t)
        TASKS_RUNNING.add(tid)
        tcopy = dict(t)
    started_at = now_str()
    t0 = time.time()
    logfile = os.path.join(LOG_DIR, "task_%s.log" % tid)
    rc = None
    msg = "已执行"
    try:
        try:
            if os.path.exists(logfile) and os.path.getsize(logfile) > 3 * 1024 * 1024:
                old = logfile + ".old"
                if os.path.exists(old):
                    os.remove(old)
                os.replace(logfile, old)
        except OSError:
            pass
        header = "\n===== %s %s 启动 =====\n" % (started_at, "定时触发" if trigger == "schedule" else "手动运行")
        try:
            with open(logfile, "ab") as fh:
                fh.write(header.encode("utf-8"))
        except OSError:
            pass
        cmd = _build_cmd(tcopy)
        fh = None
        try:
            fh = open(logfile, "ab", buffering=0)
        except OSError as exc:
            msg = "无法写入日志：%s" % exc
        if fh is not None:
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=os.path.dirname(tcopy["path"]) or BASE,
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    **({"creationflags": CREATE_NO_WINDOW} if IS_WIN else {"start_new_session": True}),
                )
            except OSError as exc:
                msg = "启动失败：%s" % exc
            else:
                try:
                    rc = proc.wait(timeout=TASK_TIMEOUT)
                    msg = "执行成功" if rc == 0 else ("退出代码 %s" % rc)
                except subprocess.TimeoutExpired:
                    kill_tree(proc.pid)
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
                    rc = None
                    msg = "运行超过 %d 秒，已强制终止" % TASK_TIMEOUT
            finally:
                try:
                    fh.close()
                except OSError:
                    pass
    except Exception as exc:  # noqa: BLE001
        rc = None
        msg = "执行异常：%s" % exc
        logging.exception("run task failed [%s]", tcopy.get("name"))
    finally:
        dur = round(time.time() - t0, 2)
        ended = now_str()
        try:
            with open(logfile, "ab") as fh2:
                fh2.write(("\n===== %s 结束 · %s · 用时 %.2fs =====\n" % (ended, msg, dur)).encode("utf-8"))
        except OSError:
            pass
        with LOCK:
            TASKS_RUNNING.discard(tid)
            cur = _find_task(tid)
            if cur:
                cur["last_run"] = started_at
                cur["last_exit"] = rc
                cur["last_dur"] = dur
                cur["last_msg"] = msg
                try:
                    db_save_task(cur)
                except Exception:
                    logging.exception("save task result failed")
        logging.info("task [%s] trigger=%s rc=%s dur=%.2fs msg=%s", tcopy.get("name"), trigger, rc, dur, msg)
    with LOCK:
        cur = _find_task(tid)
        view = task_view(cur) if cur else None
    return True, msg, view


def _scheduler_loop():
    logging.info("task scheduler started")
    while True:
        try:
            tm = time.localtime()
            key = time.strftime("%Y%m%d%H%M", tm)
            with LOCK:
                snapshot = [dict(t) for t in TASKS]
            fire = []
            for t in snapshot:
                if not t.get("enabled"):
                    continue
                if TASK_FIRE.get(t["id"]) == key:
                    continue
                try:
                    parsed = parse_schedule(t["schedule"])
                except Exception:
                    continue
                if cron_match(parsed, tm):
                    TASK_FIRE[t["id"]] = key
                    fire.append(t["id"])
            for tid in fire:
                threading.Thread(target=run_task, args=(tid, "schedule"), daemon=True,
                                 name="task-%s" % tid).start()
        except Exception:  # noqa: BLE001
            logging.exception("scheduler loop error")
        time.sleep(5)


# ----------------------------------------------------------------------------
# 启动初始化：接管上次运行的进程 + 自启动项
# ----------------------------------------------------------------------------
def init_apps():
    global APPS, PINS, TASKS
    db_init()
    APPS, PINS, st = db_load()
    TASKS = db_load_tasks()
    pm = proc_map(force=True)
    for app in APPS:
        info = st.get(app["id"])
        if info and info.get("pid") in pm:
            RUNTIME[app["id"]] = {
                "proc": None,
                "pid": info["pid"],
                "started_at": info.get("started_at", ""),
                "exit": None,
                "ended_at": "",
            }
    for app in APPS:
        if app.get("id") in RUNTIME:
            continue
        if app.get("autostart"):
            try:
                ok, msg = start_app(app["id"])
                logging.info("autostart [%s] -> %s %s", app.get("name"), ok, msg)
            except Exception:
                logging.exception("autostart failed [%s]", app.get("name"))


# ----------------------------------------------------------------------------
# HTTP 服务
# ----------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ServerMonitor/1.0"

    def log_message(self, fmt, *args):
        logging.info("%s %s", self.address_string(), fmt % args)

    def _send(self, data, ctype, code=200, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, obj, code=200, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(data, "application/json; charset=utf-8", code, headers)

    # ------------------------------ 访问密码 ------------------------------
    def _authed(self):
        try:
            cookie = self.headers.get("Cookie") or ""
        except Exception:
            cookie = ""
        for part in cookie.split(";"):
            k, sep, v = part.strip().partition("=")
            if sep and k == auth.COOKIE_NAME:
                if auth.check_cookie(v.strip()):
                    return True
        return False

    def _login_page(self):
        try:
            with open(LOGIN_FILE, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send(b"login.html missing", "text/plain; charset=utf-8", 500)
            return
        self._send(data, "text/html; charset=utf-8")

    def _auth_state(self):
        st = auth.state()
        st["authed"] = (not st.get("enabled")) or self._authed()
        st["ok"] = True
        return st

    def _guard(self, path):
        """未登录时拦截：API/WS 返回 401，页面返回登录页。返回 True 表示已响应。"""
        if self._authed() or not auth.enabled():
            return False
        if path.startswith("/api/") or path.startswith("/ws/"):
            self._json({"ok": False, "auth": True, "error": "需要登录"}, 401)
        else:
            self._login_page()
        return True

    def _auth_login(self, body):
        ip = (self.client_address or ["?"])[0]
        allowed, wait = auth.throttle_check(ip)
        if not allowed:
            return self._json({"ok": False, "error": "尝试次数过多，请 %d 秒后再试" % wait}, 429)
        password = body.get("password")
        if auth.verify(password):
            auth.throttle_ok(ip)
            return self._json({"ok": True}, 200,
                              {"Set-Cookie": auth.cookie_header(auth.make_cookie())})
        auth.throttle_fail(ip)
        time.sleep(0.35)
        return self._json({"ok": False, "error": "密码不正确"}, 401)

    def _auth_logout(self):
        return self._json({"ok": True}, 200,
                          {"Set-Cookie": auth.cookie_header(clear=True)})

    def _html(self):
        try:
            with open(HTML_FILE, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send(b"monitor.html missing", "text/plain; charset=utf-8", 500)
            return
        self._send(data, "text/html; charset=utf-8")

    def _redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _body(self):
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            ln = 0
        raw = self.rfile.read(ln) if ln > 0 else b""
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _raw_body(self, limit=256 * 1024 * 1024):
        try:
            ln = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            ln = 0
        if ln <= 0:
            return b""
        chunks = []
        remain = min(ln, limit)
        while remain > 0:
            chunk = self.rfile.read(min(remain, 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remain -= len(chunk)
        return b"".join(chunks)

    # ------------------------------ GET ------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path == "/login":
                if auth.enabled() and self._authed():
                    return self._redirect("/")
                return self._login_page()
            if path == "/api/auth/state":
                return self._json(self._auth_state())
            if path == "/favicon.ico":
                return self._send(b"", "image/x-icon", 204)
            if self._guard(path):
                return
            if path in ("/", "/index.html"):
                return self._html()
            if path == "/api/status":
                with LOCK:
                    pm = proc_map()
                    payload = {
                        "ok": True,
                        "now": now_str(),
                        "host": socket.gethostname(),
                        "os": platform.platform(),
                        "platform": OS_NAME,
                        "version": VERSION,
                        "processes": len(pm),
                        "tunnel": tunnel_state(pm),
                        "apps": [_app_status(a, pm) for a in list(APPS)],
                    }
                    payload.update(sys_status())
                return self._json(payload)
            if path == "/api/ports":
                rows = port_snapshot()
                with LOCK:
                    pins = list(PINS)
                return self._json({"ok": True, "ports": rows, "count": len(rows), "pins": pins})
            if path == "/api/ssh":
                with LOCK:
                    info = ssh_info()
                return self._json({"ok": True, **info})
            if path == "/api/apps":
                with LOCK:
                    pm = proc_map()
                    apps = [_app_status(a, pm) for a in list(APPS)]
                return self._json({"ok": True, "apps": apps})
            m = re.fullmatch(r"/api/apps/([0-9a-f]{4,32})/log", path)
            if m:
                aid = m.group(1)
                off = self._offset(qs)
                return self._json({"ok": True, **log_chunk(os.path.join(LOG_DIR, aid + ".log"), off)})
            if path == "/api/tunnel/log":
                off = self._offset(qs)
                return self._json({"ok": True, **log_chunk(os.path.join(LOG_DIR, "tunnel.log"), off)})
            if path == "/api/tasks":
                with LOCK:
                    tasks = [task_view(t) for t in TASKS]
                return self._json({"ok": True, "tasks": tasks})
            m = re.fullmatch(r"/api/tasks/([0-9a-f]{4,32})/log", path)
            if m:
                tid = m.group(1)
                off = self._offset(qs)
                return self._json({"ok": True, **log_chunk(os.path.join(LOG_DIR, "task_%s.log" % tid), off)})
            if path in ("/desktop.css", "/desktop.js", "/remote.css", "/remote.js"):
                fn = os.path.join(BASE, path.lstrip("/"))
                try:
                    with open(fn, "rb") as fh:
                        data = fh.read()
                except OSError:
                    return self._json({"ok": False, "error": "not found"}, 404)
                ctype = "text/css; charset=utf-8" if path.endswith(".css") else "application/javascript; charset=utf-8"
                return self._send(data, ctype)
            if path == "/api/remote":
                refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true")
                return self._json(remote_desktop.info(refresh=refresh))
            if path == "/api/files":
                return self._json(desktop_api.files_list((qs.get("path") or [""])[0]))
            if path == "/api/file":
                target = (qs.get("path") or [""])[0]
                try:
                    real, raw = desktop_api.file_read_bytes(target)
                except FileNotFoundError as exc:
                    return self._json({"ok": False, "error": str(exc)}, 404)
                except OSError as exc:
                    return self._json({"ok": False, "error": "读取失败：%s" % exc}, 400)
                ctype = desktop_api.file_content_type(real)
                dl = (qs.get("download") or ["0"])[0] == "1"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if dl or not (ctype.startswith("text/") or ctype.startswith("image/")):
                    self.send_header("Content-Disposition",
                                     "attachment; filename*=UTF-8''" + quote(os.path.basename(real)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            if path == "/api/serverinfo":
                return self._json(desktop_api.server_info())
            if path == "/api/processes":
                sort = (qs.get("sort") or ["cpu"])[0]
                q = (qs.get("q") or [""])[0]
                return self._json(desktop_api.processes(sort, q))
            if path == "/ws/pty":
                cwd = (qs.get("cwd") or [""])[0]
                if not desktop_api.handle_ws_pty(self, cwd):
                    return self._json({"ok": False, "error": "websocket upgrade required"}, 400)
                return
            if path == "/ws/remote":
                if not remote_desktop.handle_ws_remote(self):
                    return self._json({"ok": False, "error": "websocket upgrade required"}, 400)
                return
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            logging.exception("GET %s failed", path)
            return self._json({"ok": False, "error": str(exc)}, 500)

    @staticmethod
    def _offset(qs):
        try:
            return max(0, int((qs.get("offset") or ["0"])[0]))
        except (TypeError, ValueError):
            return 0

    # ------------------------------ POST ------------------------------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        body = {} if path == "/api/files/upload" else self._body()
        try:
            if path == "/api/auth/login":
                return self._auth_login(body)
            if path == "/api/auth/logout":
                return self._auth_logout()
            if self._guard(path):
                return
            if path == "/api/auth/password":
                ok, msg = auth.set_custom_password(body.get("current"), body.get("new"))
                if not ok:
                    return self._json({"ok": False, "error": msg}, 400)
                return self._json({"ok": True, "message": msg, "state": self._auth_state()})
            if path == "/api/auth/password/clear":
                ok, msg = auth.clear_custom_password(body.get("current"))
                if not ok:
                    return self._json({"ok": False, "error": msg}, 400)
                return self._json({"ok": True, "message": msg, "state": self._auth_state()})
            if path == "/api/files/upload":
                raw = self._raw_body()
                res = desktop_api.files_upload((qs.get("dir") or [""])[0],
                                               (qs.get("name") or [""])[0], raw)
                return self._json(res, 200 if res.get("ok") else 400)
            if path == "/api/files/mkdir":
                res = desktop_api.files_mkdir(body.get("path"), body.get("name"))
                return self._json(res, 200 if res.get("ok") else 400)
            if path == "/api/files/newfile":
                res = desktop_api.files_newfile(body.get("path"), body.get("name"))
                return self._json(res, 200 if res.get("ok") else 400)
            if path == "/api/files/rename":
                res = desktop_api.files_rename(body.get("path"), body.get("new_name"))
                return self._json(res, 200 if res.get("ok") else 400)
            if path == "/api/files/delete":
                res = desktop_api.files_delete(body.get("path"))
                return self._json(res, 200 if res.get("ok") else 400)
            if path == "/api/files/save":
                res = desktop_api.files_save(body.get("path"), body.get("content", ""))
                return self._json(res, 200 if res.get("ok") else 400)
            if path == "/api/processes/kill":
                ok, msg = kill_port_process(body.get("pid"))
                return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
            if path == "/api/ports/kill":
                ok, msg = kill_port_process(body.get("pid"))
                return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
            if path == "/api/pins":
                try:
                    port = int(body.get("port"))
                except (TypeError, ValueError):
                    port = -1
                if not 1 <= port <= 65535:
                    return self._json({"ok": False, "error": "端口号无效"}, 400)
                pin = bool(body.get("pin", True))
                with LOCK:
                    if pin:
                        if port not in PINS:
                            PINS.append(port)
                            save_pins()
                    else:
                        if port in PINS:
                            PINS.remove(port)
                            save_pins()
                    pins = list(PINS)
                return self._json({"ok": True, "pins": pins})
            if path == "/api/apps":
                ok, msg, extra = create_app(body)
                if not ok:
                    return self._json({"ok": False, "error": msg}, 400)
                return self._json({"ok": True, "message": msg, **extra})
            m = re.fullmatch(r"/api/apps/([0-9a-f]{4,32})/(start|stop|restart)", path)
            if m:
                aid, action = m.group(1), m.group(2)
                if action == "start":
                    ok, msg = start_app(aid)
                elif action == "stop":
                    ok, msg = stop_app(aid)
                else:
                    ok, msg = restart_app(aid)
                with LOCK:
                    app = _find_app(aid)
                    st = _app_status(app, proc_map()) if app else None
                return self._json({"ok": ok, "message": msg, "app": st}, 200 if ok else 400)
            m = re.fullmatch(r"/api/tunnel/(start|stop|restart)", path)
            if m:
                action = m.group(1)
                if action == "start":
                    ok, msg = start_tunnel()
                elif action == "stop":
                    ok, msg = stop_tunnel()
                else:
                    ok, msg = restart_tunnel()
                with LOCK:
                    st = tunnel_state(proc_map(force=True))
                return self._json({"ok": ok, "message": msg, "tunnel": st}, 200 if ok else 400)
            if path == "/api/tasks":
                ok, msg, task = create_task(body)
                if not ok:
                    return self._json({"ok": False, "error": msg}, 400)
                return self._json({"ok": True, "message": msg, "task": task})
            m = re.fullmatch(r"/api/tasks/([0-9a-f]{4,32})/run", path)
            if m:
                ok, msg, task = run_task(m.group(1), "manual")
                if not ok:
                    return self._json({"ok": False, "error": msg, "task": task}, 400)
                return self._json({"ok": True, "message": msg, "task": task})
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            logging.exception("POST %s failed", path)
            return self._json({"ok": False, "error": str(exc)}, 500)

    # ------------------------------ PUT ------------------------------
    def do_PUT(self):
        parsed = urlparse(self.path)
        path = parsed.path
        body = self._body()
        try:
            if self._guard(path):
                return
            m = re.fullmatch(r"/api/tasks/([0-9a-f]{4,32})", path)
            if m:
                ok, msg, task = update_task(m.group(1), body)
                if not ok:
                    return self._json({"ok": False, "error": msg}, 400)
                return self._json({"ok": True, "message": msg, "task": task})
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            logging.exception("PUT %s failed", path)
            return self._json({"ok": False, "error": str(exc)}, 500)

    # ------------------------------ DELETE ------------------------------
    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if self._guard(path):
                return
            m = re.fullmatch(r"/api/apps/([0-9a-f]{4,32})", path)
            if m:
                ok, msg = delete_app(m.group(1))
                return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
            m = re.fullmatch(r"/api/tasks/([0-9a-f]{4,32})", path)
            if m:
                ok, msg = delete_task(m.group(1))
                if not ok:
                    return self._json({"ok": False, "error": msg}, 400)
                return self._json({"ok": True, "message": msg})
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            logging.exception("DELETE %s failed", path)
            return self._json({"ok": False, "error": str(exc)}, 500)


def main():
    init_apps()
    threading.Thread(target=_cpu_loop, daemon=True, name="cpu-sampler").start()
    threading.Thread(target=_scheduler_loop, daemon=True, name="task-scheduler").start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    logging.info("Server Monitor listening on http://%s:%s", HOST, PORT)
    print("Server Monitor v%s (%s) listening on http://%s:%s" % (VERSION, OS_NAME, HOST, PORT), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
