#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Server Monitor 虚拟桌面后端：文件管理 / PTY 终端 WebSocket / 进程与服务器信息。

仅依赖 Python 标准库；通过 ``init(monitor_module)`` 复用 monitor.py 的进程/磁盘/命令工具。
"""

import base64
import errno
import hashlib
import json
import mimetypes
import os
import platform
import re
import select
import shutil
import signal
import socket
import stat
import string
import subprocess
import sys
import threading
import time
import uuid

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
if IS_WIN:
    OS_NAME = "windows"
elif IS_MAC:
    OS_NAME = "macos"
else:
    OS_NAME = "linux"

core = None
STARTED_AT = time.strftime("%Y-%m-%d %H:%M:%S")
_panel_info = {"panel_port": 8899}

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".avif"}
TEXT_EXT = {
    ".txt", ".md", ".markdown", ".log", ".json", ".py", ".js", ".mjs", ".css", ".html", ".htm",
    ".xml", ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".env", ".sh", ".bash", ".zsh",
    ".bat", ".cmd", ".ps1", ".c", ".h", ".cpp", ".hpp", ".java", ".go", ".rs", ".ts", ".tsx",
    ".csv", ".tsv", ".sql", ".gitignore", ".dockerfile", ".service", ".properties", ".vue",
}
MAX_EDIT_SIZE = 4 * 1024 * 1024


def init(monitor_module):
    global core
    core = monitor_module


def _core():
    if core is None:
        raise RuntimeError("desktop_api not initialized")
    return core


# ----------------------------------------------------------------------------
# 文件管理
# ----------------------------------------------------------------------------
def _default_dir():
    return os.path.abspath(os.path.expanduser("~"))


def _norm_path(path, default=None):
    p = (path or "").strip()
    if not p:
        return os.path.abspath(default or _default_dir())
    if IS_WIN and re.fullmatch(r"[A-Za-z]:", p):
        p = p + "\\"
    p = os.path.expanduser(p)
    return os.path.abspath(p)


def _roots():
    roots = []
    home = _default_dir()
    roots.append({"label": "主目录", "path": home})
    if IS_WIN:
        for ch in string.ascii_uppercase:
            drive = ch + ":\\"
            if os.path.isdir(drive):
                roots.append({"label": drive, "path": drive})
    else:
        roots.append({"label": "/", "path": "/"})
        if home != "/":
            roots.append({"label": home, "path": home})
    return roots


def _entry(path, name=None):
    name = name or os.path.basename(path)
    try:
        st = os.stat(path)
        is_dir = stat.S_ISDIR(st.st_mode)
        size = 0 if is_dir else st.st_size
        mtime = st.st_mtime
    except OSError:
        try:
            st = os.lstat(path)
            is_dir = stat.S_ISDIR(st.st_mode)
            size = st.st_size
            mtime = st.st_mtime
        except OSError:
            is_dir = False
            size = 0
            mtime = 0
    ext = "" if is_dir else os.path.splitext(name)[1].lower()
    return {
        "name": name,
        "path": path,
        "is_dir": is_dir,
        "size": size,
        "mtime": mtime,
        "ext": ext,
        "is_image": ext in IMAGE_EXT,
        "is_text": ext in TEXT_EXT,
    }


def files_list(path=None):
    target = _norm_path(path)
    if not os.path.isdir(target):
        if os.path.isfile(target):
            target = os.path.dirname(target)
        else:
            return {"ok": False, "error": "目录不存在：%s" % target}
    try:
        names = os.listdir(target)
    except PermissionError:
        return {"ok": False, "error": "没有权限读取该目录：%s" % target}
    except OSError as exc:
        return {"ok": False, "error": "读取目录失败：%s" % exc}
    entries = []
    for n in names:
        entries.append(_entry(os.path.join(target, n), n))
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    parent = os.path.dirname(target.rstrip("\\/")) or target
    if IS_WIN and parent == target:
        parent = None
    if not IS_WIN and target == "/":
        parent = None
    return {
        "ok": True,
        "path": target,
        "parent": parent,
        "sep": os.sep,
        "is_windows": IS_WIN,
        "home": _default_dir(),
        "roots": _roots(),
        "entries": entries,
        "count": len(entries),
    }


def file_read_bytes(path):
    target = _norm_path(path)
    if not os.path.isfile(target):
        raise FileNotFoundError("文件不存在：%s" % target)
    with open(target, "rb") as fh:
        return target, fh.read()


def file_content_type(path, name=None):
    ext = os.path.splitext(name or path)[1].lower()
    if ext == ".svg":
        return "image/svg+xml"
    ctype, _ = mimetypes.guess_type(name or path)
    if not ctype:
        ctype = "application/octet-stream"
    if ext in TEXT_EXT or ctype.startswith("text/"):
        if ctype.startswith("text/") and "charset" not in ctype:
            ctype += "; charset=utf-8"
    return ctype


def files_save(path, content):
    target = _norm_path(path)
    if os.path.isdir(target):
        return {"ok": False, "error": "目标是目录，无法保存"}
    d = os.path.dirname(target)
    if not os.path.isdir(d):
        return {"ok": False, "error": "所在目录不存在：%s" % d}
    try:
        tmp = "%s.tmp.%s" % (target, uuid.uuid4().hex[:6])
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            fh.write(content if isinstance(content, str) else str(content))
        os.replace(tmp, target)
    except OSError as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return {"ok": False, "error": "写入失败：%s" % exc}
    return {"ok": True, "path": target, "size": os.path.getsize(target)}


def files_mkdir(path, name=None):
    if name:
        base = _norm_path(path)
        name = str(name).replace("\\", "/")
        if not name or "/" in name or name in (".", ".."):
            return {"ok": False, "error": "名称无效"}
        target = os.path.join(base, name)
    else:
        target = _norm_path(path)
    if os.path.exists(target):
        return {"ok": False, "error": "已存在同名文件或目录"}
    try:
        os.makedirs(target, exist_ok=False)
    except OSError as exc:
        return {"ok": False, "error": "创建失败：%s" % exc}
    return {"ok": True, "path": target, "entry": _entry(target)}


def files_newfile(path, name=None):
    if name:
        base = _norm_path(path)
        name = str(name).replace("\\", "/")
        if not name or "/" in name or name in (".", ".."):
            return {"ok": False, "error": "名称无效"}
        target = os.path.join(base, name)
    else:
        target = _norm_path(path)
    if os.path.exists(target):
        return {"ok": False, "error": "已存在同名文件或目录"}
    try:
        with open(target, "x", encoding="utf-8"):
            pass
    except OSError as exc:
        return {"ok": False, "error": "创建失败：%s" % exc}
    return {"ok": True, "path": target, "entry": _entry(target)}


def files_rename(path, new_name):
    target = _norm_path(path)
    new_name = str(new_name or "").strip()
    if not new_name or new_name in (".", "..") or re.search(r'[\\/]', new_name):
        return {"ok": False, "error": "名称无效"}
    if not os.path.exists(target):
        return {"ok": False, "error": "文件不存在"}
    dest = os.path.join(os.path.dirname(target), new_name)
    if os.path.normcase(dest) == os.path.normcase(target):
        return {"ok": True, "path": target, "entry": _entry(target)}
    if os.path.exists(dest):
        return {"ok": False, "error": "已存在同名文件或目录"}
    try:
        os.rename(target, dest)
    except OSError as exc:
        return {"ok": False, "error": "重命名失败：%s" % exc}
    return {"ok": True, "path": dest, "old": target, "entry": _entry(dest)}


def files_delete(path):
    target = _norm_path(path)
    if not os.path.exists(target) and not os.path.islink(target):
        return {"ok": False, "error": "文件不存在"}
    try:
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        else:
            os.remove(target)
    except OSError as exc:
        return {"ok": False, "error": "删除失败：%s" % exc}
    return {"ok": True, "path": target}


def files_upload(directory, name, raw):
    base = _norm_path(directory)
    if not os.path.isdir(base):
        return {"ok": False, "error": "目标目录不存在"}
    name = os.path.basename(str(name or "").replace("\\", "/")).strip()
    if not name or name in (".", ".."):
        return {"ok": False, "error": "文件名无效"}
    dest = os.path.join(base, name)
    tmp = dest + ".uploading"
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, dest)
    except OSError as exc:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": "上传失败：%s" % exc}
    return {"ok": True, "path": dest, "name": name, "size": len(raw), "entry": _entry(dest)}


# ----------------------------------------------------------------------------
# 加载 CPU 型号 / 交换分区 / 网络接口 / 服务器信息
# ----------------------------------------------------------------------------
def _cpu_model():
    if IS_WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                val, _ = winreg.QueryValueEx(k, "ProcessorNameString")
                if val:
                    return str(val).strip()
        except Exception:
            pass
        return platform.processor() or platform.machine()
    if IS_MAC:
        code, out = _core().run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=6)
        if code == 0 and out.strip():
            return out.strip()
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or platform.machine()


def _parse_size_text(text):
    m = re.match(r"\s*([\d.]+)\s*([KMGTP]?)", str(text or ""))
    if not m:
        return 0
    val = float(m.group(1))
    mult = {"": 1, "K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}[m.group(2)]
    return int(val * mult)


def _swap_info():
    total = used = free = 0
    if IS_WIN:
        try:
            import ctypes
            from ctypes import wintypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_uint64), ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64), ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64), ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            st = MEMORYSTATUSEX()
            st.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st))
            phys_used = max(0, st.ullTotalPhys - st.ullAvailPhys)
            commit_used = max(0, st.ullTotalPageFile - st.ullAvailPageFile)
            total = max(0, st.ullTotalPageFile - st.ullTotalPhys)
            used = max(0, commit_used - phys_used)
            free = max(0, total - used)
        except Exception:
            pass
        return {"total": total, "used": used, "free": free}
    if IS_MAC:
        code, out = _core().run_cmd(["sysctl", "-n", "vm.swapusage"], timeout=6)
        m = re.search(r"total\s*=\s*([\d.]+[KMGT]?)\s+used\s*=\s*([\d.]+[KMGT]?)\s+free\s*=\s*([\d.]+[KMGT]?)", out)
        if m:
            total, used, free = (_parse_size_text(m.group(i)) for i in (1, 2, 3))
        return {"total": total, "used": used, "free": free}
    try:
        vals = {}
        with open("/proc/meminfo", "r") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                bits = v.strip().split()
                if bits and bits[0].isdigit():
                    vals[k.strip()] = int(bits[0]) * 1024
        total = vals.get("SwapTotal", 0)
        free = vals.get("SwapFree", 0)
        used = max(0, total - free)
    except OSError:
        pass
    return {"total": total, "used": used, "free": free}


def _parse_ifconfig(text):
    ifaces = []
    cur = None
    for line in text.splitlines():
        if not line:
            continue
        if not line[0].isspace():
            name = line.split(":", 1)[0].strip()
            name = re.sub(r"^\d+:\s*", "", name)
            name = name.split("@")[0]
            cur = {"name": name, "mac": "", "addresses": [], "loopback": "LOOPBACK" in line.upper() or name == "lo"}
            ifaces.append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("ether ") or s.startswith("link/ether "):
            cur["mac"] = s.split()[1]
        elif s.startswith("inet "):
            parts = s.split()
            addr = parts[1]
            prefix = ""
            mm = re.search(r"prefixlen\s+(\d+)", s)
            if mm:
                prefix = mm.group(1)
            else:
                mm = re.search(r"netmask\s+(\S+)", s)
                if mm:
                    prefix = mm.group(1)
            cur["addresses"].append({"family": "IPv4", "address": addr, "netmask": prefix})
        elif s.startswith("inet6 "):
            parts = s.split()
            addr = parts[1].split("/")[0]
            prefix = parts[1].split("/")[1] if "/" in parts[1] else ""
            cur["addresses"].append({"family": "IPv6", "address": addr, "netmask": prefix})
    return ifaces


def _net_info_unix():
    cmd = _core().run_cmd
    if shutil.which("ip"):
        code, out = cmd(["ip", "-j", "addr"], timeout=8)
        if code == 0 and out.strip().startswith("["):
            try:
                data = json.loads(out)
                res = []
                for it in data:
                    adds = []
                    for a in it.get("addr_info") or []:
                        fam = "IPv4" if a.get("family") == "inet" else "IPv6"
                        adds.append({"family": fam, "address": a.get("local", ""),
                                     "netmask": str(a.get("prefixlen", ""))})
                    res.append({
                        "name": it.get("ifname", ""),
                        "mac": (it.get("address") or "") if it.get("addr_info") and it.get("address") else "",
                        "addresses": adds,
                        "loopback": "LOOPBACK" in (it.get("flags") or []),
                    })
                if res:
                    return res
            except Exception:
                pass
    if shutil.which("ifconfig"):
        code, out = cmd(["ifconfig", "-a"], timeout=8)
        if code == 0 and out.strip():
            return _parse_ifconfig(out)
    return []


_netwin = {}


def _net_info_win_native():
    """iphlpapi.GetAdaptersAddresses 原生枚举网卡与地址（毫秒级，含 MAC / 回环标记）。"""
    if not _netwin:
        import ctypes
        from ctypes import wintypes

        class SOCKET_ADDRESS(ctypes.Structure):
            _fields_ = [("lpSockaddr", ctypes.c_void_p), ("iSockaddrLength", ctypes.c_int)]

        class UNICAST(ctypes.Structure):
            pass

        UNICAST._fields_ = [
            ("Length", wintypes.ULONG), ("Flags", wintypes.DWORD),
            ("Next", ctypes.POINTER(UNICAST)), ("Address", SOCKET_ADDRESS),
            ("PrefixOrigin", ctypes.c_int), ("SuffixOrigin", ctypes.c_int),
            ("DadState", ctypes.c_int), ("ValidLifetime", wintypes.ULONG),
            ("PreferredLifetime", wintypes.ULONG), ("LeaseLifetime", wintypes.ULONG),
            ("OnLinkPrefixLength", ctypes.c_ubyte),
        ]

        class ADAPTER(ctypes.Structure):
            pass

        ADAPTER._fields_ = [
            ("Length", wintypes.ULONG), ("IfIndex", wintypes.ULONG),
            ("Next", ctypes.POINTER(ADAPTER)), ("AdapterName", ctypes.c_char_p),
            ("FirstUnicastAddress", ctypes.POINTER(UNICAST)),
            ("FirstAnycastAddress", ctypes.c_void_p), ("FirstMulticastAddress", ctypes.c_void_p),
            ("FirstDnsServerAddress", ctypes.c_void_p), ("DnsSuffix", ctypes.c_wchar_p),
            ("Description", ctypes.c_wchar_p), ("FriendlyName", ctypes.c_wchar_p),
            ("PhysicalAddress", ctypes.c_ubyte * 8), ("PhysicalAddressLength", wintypes.ULONG),
            ("Flags", wintypes.ULONG), ("Mtu", wintypes.ULONG), ("IfType", wintypes.ULONG),
            ("OperStatus", wintypes.ULONG), ("Ipv6IfIndex", wintypes.ULONG),
            ("ZoneIndices", wintypes.ULONG * 16), ("FirstPrefix", ctypes.c_void_p),
        ]

        func = ctypes.windll.iphlpapi.GetAdaptersAddresses
        func.argtypes = [wintypes.ULONG, wintypes.ULONG, ctypes.c_void_p,
                         ctypes.POINTER(ADAPTER), ctypes.POINTER(wintypes.ULONG)]
        func.restype = wintypes.ULONG
        _netwin.update({"ctypes": ctypes, "wintypes": wintypes, "func": func,
                        "ADAPTER": ADAPTER, "UNICAST": UNICAST})

    ctypes = _netwin["ctypes"]
    wintypes = _netwin["wintypes"]
    func = _netwin["func"]
    ADAPTER = _netwin["ADAPTER"]
    flags = 0x2 | 0x4 | 0x8  # SKIP_ANYCAST | SKIP_MULTICAST | SKIP_DNS_SERVER
    size = wintypes.ULONG(32 * 1024)
    buf = None
    ret = -1
    for _ in range(5):
        buf = ctypes.create_string_buffer(size.value)
        ret = func(0, flags, None, ctypes.cast(buf, ctypes.POINTER(ADAPTER)), ctypes.byref(size))
        if ret == 0:
            break
        if ret != 111:  # ERROR_BUFFER_OVERFLOW
            return []
    if ret != 0:
        return []
    adapters = []
    node = ctypes.cast(buf, ctypes.POINTER(ADAPTER)).contents
    guard = 0
    while guard < 256:
        guard += 1
        plen = int(node.PhysicalAddressLength)
        mac = "-".join("%02X" % node.PhysicalAddress[i] for i in range(min(max(plen, 0), 8)))
        addrs = []
        u = node.FirstUnicastAddress
        ug = 0
        while u and ug < 256:
            ug += 1
            ua = u.contents
            sa = ua.Address
            if sa.lpSockaddr and sa.iSockaddrLength >= 8:
                fam = ctypes.cast(sa.lpSockaddr, ctypes.POINTER(wintypes.USHORT)).contents.value
                raw = ctypes.string_at(sa.lpSockaddr, sa.iSockaddrLength)
                if fam == 2 and len(raw) >= 8:
                    addrs.append({"family": "IPv4",
                                  "address": socket.inet_ntop(socket.AF_INET, raw[4:8]),
                                  "netmask": str(ua.OnLinkPrefixLength)})
                elif fam == 23 and len(raw) >= 24:
                    addrs.append({"family": "IPv6",
                                  "address": socket.inet_ntop(socket.AF_INET6, raw[8:24]),
                                  "netmask": str(ua.OnLinkPrefixLength)})
            u = ua.Next
        adapters.append({"name": node.FriendlyName or "", "mac": mac, "addresses": addrs,
                         "loopback": int(node.IfType) == 24})
        if not node.Next:
            break
        node = node.Next.contents
    return adapters


def _net_info_win_ps():
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "$a = Get-NetIPAddress -AddressFamily IPv4,IPv6 | Select-Object InterfaceAlias,IPAddress,PrefixLength;"
        "$m = Get-NetAdapter | Select-Object Name,MacAddress;"
        "@{addrs=$a; macs=$m} | ConvertTo-Json -Compress -Depth 4"
    )
    try:
        code, out = _core().run_cmd(["powershell.exe", "-NoProfile", "-Command", ps], timeout=12)
    except Exception:
        return []
    if code != 0 or not out.strip():
        return []
    try:
        data = json.loads(out.strip())
    except Exception:
        return []
    macs = {}
    for it in data.get("macs") or []:
        if it.get("Name"):
            macs[it["Name"]] = it.get("MacAddress") or ""
    grouped = {}
    order = []
    for a in data.get("addrs") or []:
        alias = a.get("InterfaceAlias") or "?"
        if alias not in grouped:
            grouped[alias] = {"name": alias, "mac": macs.get(alias, ""), "addresses": [], "loopback": False}
            order.append(alias)
        fam = "IPv6" if ":" in (a.get("IPAddress") or "") else "IPv4"
        grouped[alias]["addresses"].append({"family": fam, "address": a.get("IPAddress", ""),
                                            "netmask": str(a.get("PrefixLength", ""))})
    return [grouped[n] for n in order]


def _net_info_win():
    """优先原生枚举（快），失败时退回 PowerShell。"""
    try:
        items = _net_info_win_native()
        if items:
            return items
    except Exception:
        pass
    return _net_info_win_ps()


def _net_info():
    try:
        return _net_info_win() if IS_WIN else _net_info_unix()
    except Exception:
        return []


def _load_avg():
    try:
        return [round(x, 2) for x in os.getloadavg()]
    except Exception:
        return None


def server_info():
    c = _core()
    panel = {
        "name": "Server Monitor",
        "version": c.VERSION,
        "os": OS_NAME,
        "host": c.HOST,
        "port": c.PORT,
        "uptime": round(c._uptime_seconds(), 0),
        "started_at": STARTED_AT,
        "python": platform.python_version(),
        "pid": os.getpid(),
    }
    return {
        "ok": True,
        "hostname": socket.gethostname(),
        "system": platform.system(),
        "os": platform.platform(),
        "release": platform.release(),
        "version": platform.version(),
        "machine": platform.machine(),
        "arch": platform.machine(),
        "processor": _cpu_model(),
        "cpu_count": os.cpu_count() or 0,
        "python": platform.python_version(),
        "mem": c.mem_info(),
        "swap": _swap_info(),
        "disks": c.disk_info(),
        "net": _net_info(),
        "load": _load_avg(),
        "panel": panel,
    }


# ----------------------------------------------------------------------------
# 进程列表（含 CPU%/内存%）
# ----------------------------------------------------------------------------
_proc_cache = {"t": 0.0, "rows": []}
_proc_cpu_prev = {}
_proc_cpu_lock = threading.Lock()


def _processes_unix():
    rows = []
    out = ""
    args_list = (["ps", "-eo", "pid=,user=,pcpu=,pmem=,rss=,comm="],
                 ["ps", "-axo", "pid=,user=,pcpu=,pmem=,rss=,comm="])
    for args in args_list:
        code, out = _core().run_cmd(args, timeout=10)
        if code == 0 and out.strip():
            break
    for line in out.splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        try:
            pid = int(parts[0])
            cpu = float(parts[2])
            mem = float(parts[3])
            rss = int(parts[4]) * 1024
        except ValueError:
            continue
        name = os.path.basename(parts[5].strip())
        rows.append({"pid": pid, "name": name, "user": parts[1], "cpu": round(cpu, 1),
                     "mem": round(mem, 1), "rss": rss})
    return rows


_winproc = {}


def _winproc_api():
    """懒加载 Windows 进程枚举所需的 ctypes 结构与函数原型。"""
    if _winproc:
        return _winproc
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    meminfo = getattr(k32, "K32GetProcessMemoryInfo", None)
    if meminfo is not None:
        meminfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
        meminfo.restype = wintypes.BOOL
    _winproc.update({"ctypes": ctypes, "wintypes": wintypes, "k32": k32,
                     "PE": PROCESSENTRY32W, "PMC": PROCESS_MEMORY_COUNTERS, "meminfo": meminfo})
    return _winproc


def _processes_win_native():
    """Toolhelp 快照 + GetProcessTimes/GetProcessMemoryInfo 枚举进程（毫秒级，无需 PowerShell）。"""
    api = _winproc_api()
    ctypes = api["ctypes"]
    wintypes = api["wintypes"]
    k32 = api["k32"]
    PE = api["PE"]
    PMC = api["PMC"]
    meminfo = api["meminfo"]
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    entries = []
    try:
        pe = PE()
        pe.dwSize = ctypes.sizeof(PE)
        ok = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            entries.append((int(pe.th32ProcessID), pe.szExeFile))
            ok = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)

    c = _core()
    now = time.time()
    try:
        total_mem = c.mem_info().get("total") or 0
    except Exception:
        total_mem = 0
    cur = {}
    rows = []
    for pid, name in entries:
        if pid == 0:
            continue
        cputime = 0.0
        rss = 0
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if h:
            try:
                ct_buf, et_buf = wintypes.FILETIME(), wintypes.FILETIME()
                kt_buf, ut_buf = wintypes.FILETIME(), wintypes.FILETIME()
                if k32.GetProcessTimes(h, ctypes.byref(ct_buf), ctypes.byref(et_buf),
                                       ctypes.byref(kt_buf), ctypes.byref(ut_buf)):
                    kt = (kt_buf.dwHighDateTime << 32) | kt_buf.dwLowDateTime
                    ut = (ut_buf.dwHighDateTime << 32) | ut_buf.dwLowDateTime
                    cputime = (kt + ut) / 1e7
                if meminfo is not None:
                    pmc = PMC()
                    pmc.cb = ctypes.sizeof(PMC)
                    if meminfo(h, ctypes.byref(pmc), pmc.cb):
                        rss = int(pmc.WorkingSetSize)
            except Exception:
                pass
            finally:
                k32.CloseHandle(h)
        cur[pid] = cputime
        rows.append({"pid": pid, "name": name, "user": "", "cpu": 0.0,
                     "mem": round(rss / total_mem * 100.0, 1) if total_mem else 0.0,
                     "rss": rss})
    with _proc_cpu_lock:
        prev_t = _proc_cpu_prev.get("t")
        prev = _proc_cpu_prev.get("map", {})
        if prev_t and now > prev_t:
            dt = now - prev_t
            cores = os.cpu_count() or 1
            for r in rows:
                old = prev.get(r["pid"])
                if old is not None:
                    r["cpu"] = round(max(0.0, (cur[r["pid"]] - old) / dt / cores * 100.0), 1)
        _proc_cpu_prev["t"] = now
        _proc_cpu_prev["map"] = cur
    return rows


def _processes_win_ps():
    c = _core()
    ps = ("Get-Process | ForEach-Object { $_.Id.ToString() + '|' + $_.ProcessName + '|' + "
          "[string]$_.WorkingSet64 + '|' + [string]$_.CPU }")
    code, out = c.run_cmd(["powershell.exe", "-NoProfile", "-Command", ps], timeout=12)
    now = time.time()
    cur = {}
    rows = []
    total_mem = 0
    try:
        total_mem = c.mem_info().get("total") or 0
    except Exception:
        pass
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            rss = int(float(parts[2] or 0))
            cputime = float(parts[3] or 0)
        except ValueError:
            continue
        cur[pid] = cputime
        rows.append({"pid": pid, "name": parts[1], "user": "", "cpu": 0.0,
                     "mem": round(rss / total_mem * 100.0, 1) if total_mem else 0.0, "rss": rss,
                     "_ct": cputime})
        rows[-1]["_ct"] = cputime
    with _proc_cpu_lock:
        prev_t = _proc_cpu_prev.get("t")
        prev = _proc_cpu_prev.get("map", {})
        if prev_t and now > prev_t:
            dt = now - prev_t
            cores = os.cpu_count() or 1
            for r in rows:
                old = prev.get(r["pid"])
                r.pop("_ct", None)
                if old is not None:
                    r["cpu"] = round(max(0.0, (cur[r["pid"]] - old) / dt / cores * 100.0), 1)
        else:
            for r in rows:
                r.pop("_ct", None)
        _proc_cpu_prev["t"] = now
        _proc_cpu_prev["map"] = cur
    return rows


def _processes_win():
    """优先使用原生 API 枚举（快），失败时退回 PowerShell。"""
    try:
        rows = _processes_win_native()
        if rows:
            return rows
    except Exception:
        pass
    return _processes_win_ps()


def processes(sort="cpu", query=""):
    now = time.time()
    cache = _proc_cache
    if cache["rows"] and now - cache["t"] < (1.5 if IS_WIN else 1.2):
        rows = [dict(r) for r in cache["rows"]]
    else:
        try:
            rows = _processes_win() if IS_WIN else _processes_unix()
        except Exception:
            rows = []
        cache["t"] = now
        cache["rows"] = [dict(r) for r in rows]
    q = (query or "").strip().lower()
    if q:
        rows = [r for r in rows if q in r["name"].lower() or q == str(r["pid"]) or q in r["user"].lower()]
    keymap = {"cpu": lambda r: (-r["cpu"], r["pid"]), "mem": lambda r: (-r["mem"], r["pid"]),
              "pid": lambda r: r["pid"], "name": lambda r: (r["name"].lower(), r["pid"])}
    rows.sort(key=keymap.get(sort, keymap["cpu"]))
    return {"ok": True, "processes": rows, "count": len(rows), "sort": sort, "is_windows": IS_WIN}


# ----------------------------------------------------------------------------
# WebSocket / PTY
# ----------------------------------------------------------------------------
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class _WSClosed(Exception):
    pass


class _WS:
    def __init__(self, sock, rfile):
        self.sock = sock
        self.rfile = rfile
        self.lock = threading.Lock()
        self.closed = False

    def _send_frame(self, opcode, payload=b""):
        if self.closed:
            raise _WSClosed()
        b1 = 0x80 | opcode
        n = len(payload)
        if n < 126:
            header = bytes([b1, n])
        elif n < 65536:
            header = bytes([b1, 126]) + n.to_bytes(2, "big")
        else:
            header = bytes([b1, 127]) + n.to_bytes(8, "big")
        with self.lock:
            self.sock.sendall(header + payload)

    def send_bin(self, data):
        self._send_frame(0x2, data)

    def send_text(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def send_close(self):
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        self.closed = True

    def _read_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.rfile.read(n - len(buf))
            if not chunk:
                raise EOFError
            buf += chunk
        return buf

    def read_frame(self):
        """返回 (opcode, payload)，连接关闭返回 (None, b'')。"""
        try:
            h = self._read_exact(2)
            b1, b2 = h[0], h[1]
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            ln = b2 & 0x7F
            if ln == 126:
                ln = int.from_bytes(self._read_exact(2), "big")
            elif ln == 127:
                ln = int.from_bytes(self._read_exact(8), "big")
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(ln) if ln else b""
            if masked:
                payload = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
            return opcode, payload
        except (EOFError, OSError, ValueError):
            return None, b""


class _UnixPty:
    def __init__(self, cwd, cols=100, rows=30):
        import fcntl
        import pty
        import struct
        import termios
        self._fcntl = fcntl
        self._struct = struct
        self._termios = termios
        shell = os.environ.get("SHELL") or ("/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh")
        if not os.path.exists(shell):
            shell = "/bin/sh"
        pid, fd = pty.fork()
        if pid == 0:  # 子进程
            try:
                if cwd and os.path.isdir(cwd):
                    os.chdir(cwd)
                env = dict(os.environ)
                env["TERM"] = "xterm-256color"
                env["COLORTERM"] = "truecolor"
                env.setdefault("LANG", "en_US.UTF-8")
                os.execvpe(shell, [os.path.basename(shell)], env)
            except Exception:
                pass
            os._exit(127)
        self.pid = pid
        self.fd = fd
        self.closed = False
        self.resize(cols, rows)

    def resize(self, cols, rows):
        try:
            winsz = self._struct.pack("HHHH", max(1, int(rows)), max(1, int(cols)), 0, 0)
            self._fcntl.ioctl(self.fd, self._termios.TIOCSWINSZ, winsz)
            try:
                os.kill(self.pid, signal.SIGWINCH)
            except OSError:
                pass
        except Exception:
            pass

    def read_chunk(self, timeout=0.2):
        if self.closed:
            return b""
        try:
            r, _, _ = select.select([self.fd], [], [], timeout)
        except (OSError, ValueError):
            return b""
        if not r:
            return None
        try:
            data = os.read(self.fd, 65536)
            return data
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return None
            return b""

    def write(self, data):
        if self.closed:
            return
        try:
            os.write(self.fd, data)
        except OSError:
            pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            os.close(self.fd)
        except OSError:
            pass
        try:
            os.kill(self.pid, signal.SIGHUP)
        except OSError:
            pass
        deadline = time.time() + 1.0
        while time.time() < deadline:
            try:
                wpid, _ = os.waitpid(self.pid, os.WNOHANG)
                if wpid:
                    return
            except ChildProcessError:
                return
            time.sleep(0.05)
        try:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        except OSError:
            pass


if IS_WIN:
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _COORD(ctypes.Structure):
        _fields_ = [("X", ctypes.c_short), ("Y", ctypes.c_short)]

    class _STARTUPINFOW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
        ]

    class _STARTUPINFOEXW(ctypes.Structure):
        _fields_ = [("StartupInfo", _STARTUPINFOW), ("lpAttributeList", ctypes.c_void_p)]

    class _PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD),
        ]

    class _SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", ctypes.c_void_p),
            ("bInheritHandle", wintypes.BOOL),
        ]

    _k32.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE), ctypes.POINTER(wintypes.HANDLE),
                                ctypes.POINTER(_SECURITY_ATTRIBUTES), wintypes.DWORD]
    _k32.CreatePipe.restype = wintypes.BOOL
    _k32.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    _k32.SetHandleInformation.restype = wintypes.BOOL
    _k32.CreatePseudoConsole.argtypes = [_COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.HANDLE)]
    _k32.CreatePseudoConsole.restype = ctypes.c_long
    _k32.ResizePseudoConsole.argtypes = [wintypes.HANDLE, _COORD]
    _k32.ResizePseudoConsole.restype = ctypes.c_long
    _k32.ClosePseudoConsole.argtypes = [wintypes.HANDLE]
    _k32.ClosePseudoConsole.restype = None
    _k32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                       ctypes.POINTER(ctypes.c_size_t)]
    _k32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    _k32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
                                               ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                               ctypes.c_void_p]
    _k32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    _k32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    _k32.DeleteProcThreadAttributeList.restype = None
    _k32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                    wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                    ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION)]
    _k32.CreateProcessW.restype = wintypes.BOOL
    _k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.ReadFile.restype = wintypes.BOOL
    _k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.WriteFile.restype = wintypes.BOOL
    _k32.PeekNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                   ctypes.POINTER(wintypes.DWORD)]
    _k32.PeekNamedPipe.restype = wintypes.BOOL
    _k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k32.TerminateProcess.restype = wintypes.BOOL
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.restype = wintypes.BOOL
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD


class _WinPty:
    """Windows 10 1809+ ConPTY；失败时由 _PipePty 兜底。"""

    PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    STARTF_USESTDHANDLES = 0x00000100

    def __init__(self, cwd, cols=100, rows=30):
        self.hPC = wintypes.HANDLE()
        self.hIn = wintypes.HANDLE()
        self.hOut = wintypes.HANDLE()
        self.hProcess = wintypes.HANDLE()
        self.closed = False
        in_read = wintypes.HANDLE()
        out_write = wintypes.HANDLE()
        sa = _SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
        sa.bInheritHandle = True
        if not _k32.CreatePipe(ctypes.byref(in_read), ctypes.byref(self.hIn), ctypes.byref(sa), 0):
            raise OSError("CreatePipe(in) failed: %s" % ctypes.get_last_error())
        if not _k32.CreatePipe(ctypes.byref(self.hOut), ctypes.byref(out_write), ctypes.byref(sa), 0):
            raise OSError("CreatePipe(out) failed: %s" % ctypes.get_last_error())
        _k32.SetHandleInformation(self.hIn, 1, 0)
        _k32.SetHandleInformation(self.hOut, 1, 0)
        size = _COORD(max(1, int(cols)), max(1, int(rows)))
        hr = _k32.CreatePseudoConsole(size, in_read, out_write, 0, ctypes.byref(self.hPC))
        _k32.CloseHandle(in_read)
        _k32.CloseHandle(out_write)
        if hr != 0:
            raise OSError("CreatePseudoConsole failed: 0x%08x" % (hr & 0xFFFFFFFF))
        # 设置属性列表
        attr_size = ctypes.c_size_t(0)
        _k32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        self._attr_buf = ctypes.create_string_buffer(attr_size.value)
        if not _k32.InitializeProcThreadAttributeList(self._attr_buf, 1, 0, ctypes.byref(attr_size)):
            raise OSError("InitializeProcThreadAttributeList failed")
        if not _k32.UpdateProcThreadAttribute(self._attr_buf, 0, self.PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                                              self.hPC, ctypes.sizeof(wintypes.HANDLE),
                                              None, None):
            raise OSError("UpdateProcThreadAttribute failed")
        si = _STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        si.StartupInfo.dwFlags = self.STARTF_USESTDHANDLES
        si.lpAttributeList = ctypes.cast(self._attr_buf, ctypes.c_void_p)
        pi = _PROCESS_INFORMATION()
        override = os.environ.get("MONITOR_SHELL")
        if override:
            cmdarg = override
        else:
            shell = os.environ.get("COMSPEC") or "cmd.exe"
            exe = shell if os.path.exists(shell) else (shutil.which(shell) or shell)
            base = os.path.basename(exe).lower()
            if base in ("cmd.exe", "cmd"):
                # 注意：裸 `/K`（后面不带命令）在 Windows 上不会连接到伪控制台，必须带一个占位命令
                cmdarg = '"%s" /K cd .' % exe
            elif base in ("powershell.exe", "powershell", "pwsh.exe", "pwsh"):
                cmdarg = '"%s" -NoLogo' % exe
            else:
                cmdarg = '"%s"' % exe
        cmdbuf = ctypes.create_unicode_buffer(cmdarg)
        cwd_w = ctypes.c_wchar_p(cwd) if (cwd and os.path.isdir(cwd)) else None
        ok = _k32.CreateProcessW(None, ctypes.cast(cmdbuf, wintypes.LPWSTR), None, None, False,
                                 self.EXTENDED_STARTUPINFO_PRESENT, None, cwd_w, ctypes.byref(si),
                                 ctypes.byref(pi))
        err = ctypes.get_last_error()
        _k32.DeleteProcThreadAttributeList(self._attr_buf)
        if not ok:
            raise OSError("CreateProcessW failed: %s" % err)
        _k32.CloseHandle(pi.hThread)
        self.hProcess = pi.hProcess
        self.pid = int(pi.dwProcessId)

    def resize(self, cols, rows):
        if self.closed:
            return
        try:
            _k32.ResizePseudoConsole(self.hPC, _COORD(max(1, int(cols)), max(1, int(rows))))
        except Exception:
            pass

    def read_chunk(self, timeout=0.2):
        if self.closed:
            return b""
        deadline = time.time() + timeout
        while True:
            avail = wintypes.DWORD(0)
            ok = _k32.PeekNamedPipe(self.hOut, None, 0, None, ctypes.byref(avail), None)
            if not ok:
                return b""
            if avail.value:
                buf = ctypes.create_string_buffer(min(int(avail.value), 65536))
                got = wintypes.DWORD(0)
                if not _k32.ReadFile(self.hOut, buf, len(buf), ctypes.byref(got), None):
                    return b""
                if got.value:
                    return buf.raw[:got.value]
            if time.time() >= deadline:
                return None
            time.sleep(0.015)

    def write(self, data):
        if self.closed or not data:
            return
        written = wintypes.DWORD(0)
        try:
            buf = ctypes.create_string_buffer(data, len(data))
            _k32.WriteFile(self.hIn, buf, len(data), ctypes.byref(written), None)
        except Exception:
            pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            _k32.ClosePseudoConsole(self.hPC)
        except Exception:
            pass
        try:
            _k32.TerminateProcess(self.hProcess, 1)
        except Exception:
            pass
        try:
            _k32.WaitForSingleObject(self.hProcess, 500)
        except Exception:
            pass
        for h in (self.hIn, self.hOut, self.hProcess):
            try:
                _k32.CloseHandle(h)
            except Exception:
                pass


class _PipePty:
    """无 ConPTY 时的兜底：普通管道 shell（非交互全屏程序不可用）。"""

    def __init__(self, cwd, cols=100, rows=30):
        if IS_WIN:
            shell = os.environ.get("COMSPEC") or "cmd.exe"
            self.proc = subprocess.Popen([shell], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, creationflags=0x08000000,
                                         cwd=cwd if (cwd and os.path.isdir(cwd)) else None)
            self._fd = self.proc.stdout.fileno()
        else:
            shell = os.environ.get("SHELL") or ("/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh")
            self.proc = subprocess.Popen([os.path.basename(shell)], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         env=dict(os.environ, TERM="xterm-256color"),
                                         cwd=cwd if (cwd and os.path.isdir(cwd)) else None,
                                         start_new_session=True)
            self._fd = self.proc.stdout.fileno()
        self.closed = False
        self.pid = self.proc.pid

    def resize(self, cols, rows):
        pass

    def read_chunk(self, timeout=0.2):
        if self.closed:
            return b""
        if IS_WIN:
            import msvcrt
            handle = wintypes.HANDLE(msvcrt.get_osfhandle(self._fd))
            deadline = time.time() + timeout
            while True:
                avail = wintypes.DWORD(0)
                if not _k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
                    return b""
                if avail.value:
                    buf = ctypes.create_string_buffer(min(int(avail.value), 65536))
                    got = wintypes.DWORD(0)
                    if not _k32.ReadFile(handle, buf, len(buf), ctypes.byref(got), None):
                        return b""
                    if got.value:
                        return buf.raw[:got.value]
                if time.time() >= deadline:
                    return None
                time.sleep(0.015)
        try:
            r, _, _ = select.select([self._fd], [], [], timeout)
        except Exception:
            return b""
        if not r:
            return None
        try:
            data = os.read(self._fd, 65536)
        except OSError:
            return b""
        return data

    def write(self, data):
        if self.closed:
            return
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except Exception:
            pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.proc.kill()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=1)
        except Exception:
            pass


def _spawn_pty(cwd, cols=100, rows=30):
    if IS_WIN:
        if os.environ.get("MONITOR_NO_CONPTY"):
            return _PipePty(cwd, cols, rows)
        try:
            return _WinPty(cwd, cols, rows)
        except Exception:
            return _PipePty(cwd, cols, rows)
    return _UnixPty(cwd, cols, rows)


class _PtyHolder:
    def __init__(self, cwd, cols=100, rows=30):
        self.cwd = cwd
        self.cols = cols
        self.rows = rows
        self.lock = threading.Lock()
        self.gen = 0
        self.sess = _spawn_pty(cwd, cols, rows)

    def read_chunk(self, timeout=0.2):
        with self.lock:
            s = self.sess
        return s.read_chunk(timeout)

    def write(self, data):
        with self.lock:
            s = self.sess
        s.write(data)

    def resize(self, cols, rows):
        cols = max(2, min(1000, int(cols or 100)))
        rows = max(1, min(500, int(rows or 30)))
        with self.lock:
            self.cols, self.rows = cols, rows
            s = self.sess
        s.resize(cols, rows)

    def restart(self):
        with self.lock:
            old = self.sess
            self.sess = _spawn_pty(self.cwd, self.cols, self.rows)
            self.gen += 1
        try:
            old.close()
        except Exception:
            pass

    def close(self):
        with self.lock:
            s = self.sess
        try:
            s.close()
        except Exception:
            pass


def handle_ws_pty(handler, cwd=None):
    """处理 /ws/pty 升级；返回 True 表示已接管连接。"""
    key = handler.headers.get("Sec-WebSocket-Key")
    if not key:
        return False
    accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
    resp = ("HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n\r\n" % accept)
    sock = handler.connection
    try:
        sock.sendall(resp.encode("ascii"))
    except OSError:
        return True
    handler.close_connection = True
    ws = _WS(sock, handler.rfile)
    holder = _PtyHolder(_norm_path(cwd) if cwd else _default_dir(), 100, 30)
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            gen = holder.gen
            try:
                data = holder.read_chunk(0.2)
            except Exception:
                break
            if data is None:
                continue
            if data == b"":
                # 旧会话在重启时被关闭也会读到 EOF：会话代数变了就继续读新会话
                if holder.gen != gen:
                    continue
                break
            try:
                ws.send_bin(data)
            except Exception:
                break
        stop.set()
        ws.send_close()
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    rt = threading.Thread(target=reader, daemon=True, name="pty-reader")
    rt.start()
    try:
        while not stop.is_set():
            op, payload = ws.read_frame()
            if op is None or op == 0x8:
                break
            if op == 0x9:
                try:
                    ws._send_frame(0xA, payload)
                except Exception:
                    break
                continue
            if op not in (0x1, 0x2):
                continue
            try:
                msg = json.loads(payload.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "input":
                holder.write(str(msg.get("data", "")).encode("utf-8"))
            elif mtype == "resize":
                holder.resize(msg.get("cols"), msg.get("rows"))
            elif mtype == "restart":
                holder.restart()
            elif mtype == "ping":
                try:
                    ws.send_text(json.dumps({"type": "pong"}))
                except Exception:
                    break
    finally:
        stop.set()
        holder.close()
        try:
            ws.send_close()
        except Exception:
            pass
    return True
