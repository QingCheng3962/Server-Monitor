#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Server Monitor - 内网服务器状态监测面板（零第三方依赖，仅 Python 标准库）

功能：
  - 系统状态：CPU / 内存 / 磁盘 / 运行时长
  - 端口占用监测（TCP LISTENING + UDP 绑定，含进程名）
  - Cloudflare Tunnel 一键启动 / 停止 / 重启 / 日志
  - 自定义启动脚本：填服务器绝对路径 -> 保存并自动启动，转发日志，支持停止/启动/重启/删除
"""

import csv
import ctypes
import io
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE, "logs")
APPS_FILE = os.path.join(BASE, "apps.json")
STATE_FILE = os.path.join(BASE, "state.json")
PINS_FILE = os.path.join(BASE, "pins.json")
HTML_FILE = os.path.join(BASE, "monitor.html")
os.makedirs(LOG_DIR, exist_ok=True)

HOST = os.environ.get("MONITOR_HOST", "0.0.0.0")
PORT = int(os.environ.get("MONITOR_PORT", "8899"))

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
ALLOWED_EXT = {".bat", ".cmd", ".ps1", ".py", ".exe"}

TUNNEL_EXE = r"C:\ProgramData\CloudflareTunnelAutoStart\Cloudflare Tunnel Auto Start For Working.exe"
TUNNEL_TOKEN = r"C:\ProgramData\cloudflared\token"

logging.basicConfig(
    filename=os.path.join(LOG_DIR, "monitor.log"),
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    encoding="utf-8",
)

LOCK = threading.RLock()
APPS = []
PINS = []
RUNTIME = {}   # app_id -> {"proc": Popen|None, "pid": int|None, "started_at": str, "exit": int|None, "ended_at": str}
TUN = {"proc": None, "pid": None, "started_at": "", "exit": None, "ended_at": ""}

try:
    _k32 = ctypes.windll.kernel32
    _k32.GetTickCount64.restype = ctypes.c_uint64
    _k32.GetDriveTypeW.restype = wintypes.UINT
    _k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
except Exception:
    _k32 = None


# ----------------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------------
def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def run_cmd(args, timeout=10):
    """执行外部命令并返回 (returncode, 文本输出)。使用 mbcs 解码中文 Windows 输出。"""
    try:
        p = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        raw = p.stdout or b""
        code = p.returncode
    except Exception:
        return 1, ""
    try:
        text = raw.decode("mbcs", "replace")
    except Exception:
        text = raw.decode("utf-8", "replace")
    return code, text


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def save_apps():
    write_json(APPS_FILE, APPS)


def save_pins():
    write_json(PINS_FILE, PINS)


# ----------------------------------------------------------------------------
# SSH 信息（只读展示）
# ----------------------------------------------------------------------------
SSHD_CONFIG_CANDIDATES = [
    r"C:\ProgramData\ssh\sshd_config",
    r"C:\Windows\System32\OpenSSH\sshd_config",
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


def ssh_info():
    pm = proc_map()
    pids = sorted(pid for pid, name in pm.items() if name.lower() == "sshd.exe")
    ports = sorted({r["port"] for r in port_snapshot()
                    if r["proto"] == "TCP" and (r["name"] or "").lower() == "sshd.exe"})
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
    sessions = []
    if pids:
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
            st[aid] = {"pid": pid, "started_at": rt.get("started_at", "")}
    try:
        write_json(STATE_FILE, st)
    except Exception:
        logging.exception("save_state failed")


# ----------------------------------------------------------------------------
# 进程列表（tasklist 缓存）
# ----------------------------------------------------------------------------
_proc_cache = {"t": 0.0, "map": {}}


def proc_map(force=False):
    with LOCK:
        if not force and _proc_cache["map"] and time.time() - _proc_cache["t"] < 1.2:
            return dict(_proc_cache["map"])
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
    with LOCK:
        _proc_cache["t"] = time.time()
        _proc_cache["map"] = pm
    return dict(pm)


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


def _descendant_pids(root_pid):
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


def kill_tree(pid):
    """结束整棵进程树：taskkill /T 后再补杀快照里的子孙，避免父进程先退出漏杀子进程。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    descendants = _descendant_pids(pid)
    run_cmd(["taskkill", "/F", "/T", "/PID", str(pid)], timeout=15)
    for dpid in reversed(descendants):
        if dpid in proc_map(force=True):
            run_cmd(["taskkill", "/F", "/PID", str(dpid)], timeout=10)


PROTECTED_PROCS = {
    "system", "system idle process", "registry", "memory compression", "secure system",
    "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe",
    "svchost.exe", "dwm.exe", "sshd.exe", "fontdrvhost.exe", "lsaiso.exe",
}


def kill_port_process(pid):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False, "PID 无效"
    if pid <= 4:
        return False, "系统进程不可结束"
    if pid == os.getpid():
        return False, "不能结束监测服务自身"
    pm = proc_map(force=True)
    name = pm.get(pid)
    if not name:
        return False, "进程不存在或已退出（PID %d）" % pid
    if name.lower() in PROTECTED_PROCS:
        return False, "受保护进程不可在此结束：%s（PID %d）" % (name, pid)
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


def tunnel_pids(pm=None):
    pm = pm if pm is not None else proc_map()
    return sorted(pid for pid, name in pm.items() if name.lower().startswith("cloudflare tunnel auto start"))


# ----------------------------------------------------------------------------
# 系统信息（ctypes）
# ----------------------------------------------------------------------------
class _FILETIME(ctypes.Structure):
    _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]


def _ft_val(ft):
    return (ft.hi << 32) + ft.lo


_cpu_stat = {"percent": 0.0}


def _cpu_loop():
    idle, kern, user = _FILETIME(), _FILETIME(), _FILETIME()
    try:
        _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
    except Exception:
        logging.exception("GetSystemTimes init failed")
        return
    pi, pk, pu = _ft_val(idle), _ft_val(kern), _ft_val(user)
    while True:
        time.sleep(0.5)
        try:
            _k32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
            ni, nk, nu = _ft_val(idle), _ft_val(kern), _ft_val(user)
            di, dk, du = ni - pi, nk - pk, nu - pu
            total = dk + du
            if total > 0:
                _cpu_stat["percent"] = round(max(0.0, min(100.0, (1.0 - di / total) * 100.0)), 1)
            pi, pk, pu = ni, nk, nu
        except Exception:
            logging.exception("cpu sample failed")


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


def mem_info():
    st = _MEMSTAT()
    st.length = ctypes.sizeof(_MEMSTAT)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
    total = int(st.total_phys)
    avail = int(st.avail_phys)
    used = max(0, total - avail)
    pct = round(used / total * 100.0, 1) if total else 0.0
    return {"total": total, "avail": avail, "used": used, "percent": pct}


def disk_info():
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


def sys_status():
    tick = 0
    try:
        tick = int(_k32.GetTickCount64())
    except Exception:
        pass
    uptime = tick / 1000.0
    boot_ts = time.time() - uptime
    return {
        "cpu": _cpu_stat["percent"],
        "cpu_count": os.cpu_count() or 0,
        "mem": mem_info(),
        "disks": disk_info(),
        "uptime": round(uptime, 0),
        "boot_time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(boot_ts)) if tick else "",
    }


# ----------------------------------------------------------------------------
# 端口快照（netstat -ano）
# ----------------------------------------------------------------------------
_ports_cache = {"t": 0.0, "rows": None}


def port_snapshot():
    with LOCK:
        if _ports_cache["rows"] is not None and time.time() - _ports_cache["t"] < 1.5:
            return list(_ports_cache["rows"])
    code, out = run_cmd(["netstat", "-ano"], timeout=12)
    pm = proc_map()
    rows = []
    seen = set()
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        proto = parts[0].upper()
        local = None
        pid = None
        if proto == "TCP" and len(parts) >= 5 and parts[3].upper() == "LISTENING":
            local = parts[1]
            pid_s = parts[4]
        elif proto == "UDP" and len(parts) >= 4:
            local = parts[1]
            pid_s = parts[3]
        else:
            continue
        if not pid_s.isdigit():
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
    if ext in (".bat", ".cmd"):
        return ["cmd.exe", "/c", path] + extra
    if ext == ".ps1":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path] + extra
    if ext == ".py":
        return [sys.executable, path] + extra
    return [path] + extra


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
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=os.path.dirname(path) or BASE,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            )
        except OSError as exc:
            fh.close()
            return False, "启动失败：%s" % exc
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
            return False, "请填写完整的绝对路径（例如 C:\\scripts\\start.bat）", None
        path = os.path.normpath(path)
        if not os.path.isfile(path):
            return False, "文件不存在：%s" % path, None
        ext = os.path.splitext(path)[1].lower()
        if ext not in ALLOWED_EXT:
            return False, "不支持的脚本类型 %s，仅支持 %s" % (ext or "(无扩展名)", " / ".join(sorted(ALLOWED_EXT))), None
        if any(a.get("path", "").lower() == path.lower() for a in APPS):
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


def start_tunnel():
    with LOCK:
        pids = tunnel_pids(proc_map(force=True))
        if pids:
            return True, "Tunnel 已在运行（PID %s）" % pids[0]
        if not os.path.isfile(TUNNEL_EXE):
            return False, "找不到 Tunnel 程序：%s" % TUNNEL_EXE
        if not os.path.isfile(TUNNEL_TOKEN):
            return False, "找不到 token 文件：%s" % TUNNEL_TOKEN
        logfile = os.path.join(LOG_DIR, "tunnel.log")
        prep_log(logfile)
        try:
            fh = open(logfile, "ab", buffering=0)
        except OSError as exc:
            return False, "无法写入日志：%s" % exc
        try:
            proc = subprocess.Popen(
                [TUNNEL_EXE, "tunnel", "run", "--token-file", TUNNEL_TOKEN],
                cwd=os.path.dirname(TUNNEL_EXE),
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
            )
        except OSError as exc:
            fh.close()
            return False, "启动失败：%s" % exc
        fh.close()
        TUN.update({"proc": proc, "pid": proc.pid, "started_at": now_str(), "exit": None, "ended_at": ""})
        logging.info("start tunnel pid=%s", proc.pid)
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
# 启动初始化：接管上次运行的进程 + 自启动项
# ----------------------------------------------------------------------------
def init_apps():
    global APPS, PINS
    APPS = load_json(APPS_FILE, [])
    if not isinstance(APPS, list):
        APPS = []
    APPS = [a for a in APPS if isinstance(a, dict) and a.get("id") and a.get("path")]
    PINS = []
    raw_pins = load_json(PINS_FILE, [])
    if isinstance(raw_pins, list):
        for p in raw_pins:
            try:
                p = int(p)
            except (TypeError, ValueError):
                continue
            if 1 <= p <= 65535 and p not in PINS:
                PINS.append(p)
    st = load_json(STATE_FILE, {})
    if not isinstance(st, dict):
        st = {}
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

    def _send(self, data, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(data, "application/json; charset=utf-8", code)

    def _html(self):
        try:
            with open(HTML_FILE, "rb") as fh:
                data = fh.read()
        except OSError:
            self._send(b"monitor.html missing", "text/plain; charset=utf-8", 500)
            return
        self._send(data, "text/html; charset=utf-8")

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

    # ------------------------------ GET ------------------------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                return self._html()
            if path == "/favicon.ico":
                return self._send(b"", "image/x-icon", 204)
            if path == "/api/status":
                with LOCK:
                    pm = proc_map()
                    payload = {
                        "ok": True,
                        "now": now_str(),
                        "host": socket.gethostname(),
                        "os": platform.platform(),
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
        body = self._body()
        try:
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
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            logging.exception("POST %s failed", path)
            return self._json({"ok": False, "error": str(exc)}, 500)

    # ------------------------------ DELETE ------------------------------
    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            m = re.fullmatch(r"/api/apps/([0-9a-f]{4,32})", path)
            if m:
                ok, msg = delete_app(m.group(1))
                return self._json({"ok": ok, "message": msg}, 200 if ok else 400)
            return self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            logging.exception("DELETE %s failed", path)
            return self._json({"ok": False, "error": str(exc)}, 500)


def main():
    init_apps()
    threading.Thread(target=_cpu_loop, daemon=True, name="cpu-sampler").start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    logging.info("Server Monitor listening on http://%s:%s", HOST, PORT)
    print("Server Monitor listening on http://%s:%s" % (HOST, PORT), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
