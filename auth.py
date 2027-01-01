# -*- coding: utf-8 -*-
"""Server Monitor 访问密码模块。

登录密码来源（按优先级）：
  1. 环境变量 MONITOR_PASSWORD（明文，仅用于部署/测试覆盖，面板内不可修改）；
  2. 面板内设置的自定义密码（PBKDF2-HMAC-SHA256 哈希保存在 auth.json）；
  3. 系统用户密码：
       - Windows：LogonUserW 校验（优先交互式登录会话的用户，如 Administrator）；
       - Linux / macOS：PAM 校验当前用户；
       - 若系统用户本身没有密码（Windows 可直接检测；Linux 仅在可读 /etc/shadow 时检测），
         则不启用登录校验。

只依赖 Python 标准库。
"""

import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

COOKIE_NAME = "sm_auth"
COOKIE_MAX_AGE = 7 * 24 * 3600
PBKDF2_ITER = 240000
MIN_PASSWORD_LEN = 4
MAX_PASSWORD_LEN = 128

_BASE = os.path.dirname(os.path.abspath(__file__))
_STATE_FILE = os.path.join(_BASE, "auth.json")
_LOCK = threading.RLock()
_STATE = None
_SYS_CACHE = {"t": 0.0, "user": "", "domain": ".", "has_password": True, "available": True}
_SYS_TTL = 30.0
_FAILS = {}  # ip -> [fail_count, blocked_until]


# ---------------------------------------------------------------------------
# 初始化 / 状态文件
# ---------------------------------------------------------------------------


def init(base_dir=None):
    """指定数据目录（auth.json 所在目录），并清空缓存。"""
    global _STATE_FILE, _STATE
    if base_dir:
        _STATE_FILE = os.path.join(base_dir, "auth.json")
    with _LOCK:
        _STATE = None
        _SYS_CACHE["t"] = 0.0
        _FAILS.clear()


def _save_state_locked():
    try:
        tmp = _STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_STATE, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, _STATE_FILE)
    except OSError:
        pass


def _load_state():
    global _STATE
    if _STATE is not None:
        return _STATE
    data = {}
    try:
        with open(_STATE_FILE, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        if isinstance(obj, dict):
            data = obj
    except (OSError, ValueError):
        data = {}
    changed = False
    if not isinstance(data.get("secret"), str) or len(data["secret"]) < 32:
        data["secret"] = secrets.token_hex(32)
        changed = True
    custom = data.get("custom")
    if not (isinstance(custom, dict) and custom.get("hash") and custom.get("salt")):
        if "custom" in data:
            data.pop("custom", None)
            changed = True
    _STATE = data
    if changed:
        _save_state_locked()
    return _STATE


def _env_password():
    return os.environ.get("MONITOR_PASSWORD") or ""


# ---------------------------------------------------------------------------
# 系统用户信息与校验
# ---------------------------------------------------------------------------


def _win_target_user():
    """返回 (user, domain)：优先取活动交互式桌面会话的登录用户。"""
    try:
        import ctypes
        from ctypes import wintypes

        wts = ctypes.WinDLL("wtsapi32", use_last_error=True)

        class _WTS_SESSION_INFOW(ctypes.Structure):
            _fields_ = [("SessionId", wintypes.DWORD),
                        ("pWinStationName", wintypes.LPWSTR),
                        ("State", ctypes.c_int)]

        wts.WTSEnumerateSessionsW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
                                              ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFOW)),
                                              ctypes.POINTER(wintypes.DWORD)]
        wts.WTSEnumerateSessionsW.restype = wintypes.BOOL
        wts.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wts.WTSQuerySessionInformationW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
                                                    ctypes.POINTER(ctypes.c_void_p),
                                                    ctypes.POINTER(wintypes.DWORD)]
        wts.WTSQuerySessionInformationW.restype = wintypes.BOOL

        def qstr(session_id, info_class):
            buf = ctypes.c_void_p()
            n = wintypes.DWORD()
            if (wts.WTSQuerySessionInformationW(None, session_id, info_class,
                                                ctypes.byref(buf), ctypes.byref(n))
                    and buf.value):
                try:
                    return ctypes.wstring_at(buf.value) or ""
                finally:
                    wts.WTSFreeMemory(buf)
            return ""

        pp = ctypes.POINTER(_WTS_SESSION_INFOW)()
        count = wintypes.DWORD()
        if wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(pp), ctypes.byref(count)):
            try:
                for i in range(count.value):
                    s = pp[i]
                    if s.SessionId != 0 and s.State == 0:  # WTSActive
                        user = qstr(s.SessionId, 5)  # WTSUserName
                        if user:
                            domain = qstr(s.SessionId, 7)  # WTSDomainName
                            comp = os.environ.get("COMPUTERNAME", "")
                            if (not domain or domain.lower() == comp.lower()
                                    or domain.lower() == "workgroup"):
                                domain = "."
                            return user, domain
            finally:
                wts.WTSFreeMemory(ctypes.cast(pp, ctypes.c_void_p))
    except Exception:
        pass
    user = os.environ.get("USERNAME") or getpass.getuser() or "Administrator"
    domain = os.environ.get("USERDOMAIN") or ""
    comp = os.environ.get("COMPUTERNAME") or ""
    if not domain or domain.lower() == comp.lower() or domain.lower() == "workgroup":
        domain = "."
    return user, domain


def _win_logon(user, domain, password):
    """用 LogonUserW 校验密码，返回 (ok, last_error)。"""
    import ctypes
    from ctypes import wintypes

    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    adv.LogonUserW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                               wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    adv.LogonUserW.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    pwd = "" if password is None else str(password)
    last_err = 0
    for logon_type in (2, 3):  # LOGON32_LOGON_INTERACTIVE, LOGON32_LOGON_NETWORK
        tok = wintypes.HANDLE()
        ok = adv.LogonUserW(user, domain, pwd, logon_type, 0, ctypes.byref(tok))
        err = ctypes.get_last_error()
        if ok:
            k32.CloseHandle(tok)
            return True, 0
        last_err = err
        if logon_type == 2 and err in (1314, 87):  # 权限不足 / 参数问题 → 换 NETWORK
            continue
        return False, last_err
    return False, last_err


_PAM = None
_PAM_LOCK = threading.Lock()


def _pam_lib():
    global _PAM
    if _PAM is not None:
        return _PAM or None
    with _PAM_LOCK:
        if _PAM is not None:
            return _PAM or None
        try:
            import ctypes
            import ctypes.util

            name = ctypes.util.find_library("pam")
            if not name:
                name = "libpam.so.0" if IS_LINUX else "libpam.dylib"
            lib = ctypes.CDLL(name)
            lib.pam_start.argtypes = [ctypes.c_char_p, ctypes.c_char_p,
                                      ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
            lib.pam_start.restype = ctypes.c_int
            lib.pam_authenticate.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.pam_authenticate.restype = ctypes.c_int
            lib.pam_end.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.pam_end.restype = ctypes.c_int
            _PAM = lib
        except Exception:
            _PAM = False
    return _PAM or None


def _pam_verify(user, password, service="login"):
    """通过 PAM 校验系统用户密码；PAM 不可用时返回 None。"""
    lib = _pam_lib()
    if lib is None:
        return None
    import ctypes

    class _PamMessage(ctypes.Structure):
        _fields_ = [("msg_style", ctypes.c_int), ("msg", ctypes.c_char_p)]

    class _PamResponse(ctypes.Structure):
        _fields_ = [("resp", ctypes.c_void_p), ("resp_retcode", ctypes.c_int)]

    class _PamConv(ctypes.Structure):
        _fields_ = [("conv", ctypes.c_void_p), ("appdata_ptr", ctypes.c_void_p)]

    conv_func = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int,
                                 ctypes.POINTER(ctypes.POINTER(_PamMessage)),
                                 ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p)

    try:
        libc = ctypes.CDLL(None)
        libc.calloc.argtypes = [ctypes.c_size_t, ctypes.c_size_t]
        libc.calloc.restype = ctypes.c_void_p
        libc.strdup.argtypes = [ctypes.c_char_p]
        libc.strdup.restype = ctypes.c_void_p
        libc.free.argtypes = [ctypes.c_void_p]
        libc.free.restype = None
    except Exception:
        return None

    pwd_bytes = ("" if password is None else str(password)).encode("utf-8")

    def _conv(num_msg, msg, resp, appdata):
        try:
            if num_msg <= 0:
                return 0
            buf = libc.calloc(num_msg, ctypes.sizeof(_PamResponse))
            if not buf:
                return 1  # PAM_BUF_ERR
            ptr = ctypes.cast(buf, ctypes.POINTER(_PamResponse))
            for i in range(num_msg):
                style = msg[i].contents.msg_style
                if style in (1, 2):  # PAM_PROMPT_ECHO_OFF / PAM_PROMPT_ECHO_ON
                    ptr[i].resp = libc.strdup(pwd_bytes)
                else:
                    ptr[i].resp = None
                ptr[i].resp_retcode = 0
            resp[0] = ctypes.cast(buf, ctypes.c_void_p).value
            return 0
        except Exception:
            return 1

    cb = conv_func(_conv)
    conv = _PamConv()
    conv.conv = ctypes.cast(cb, ctypes.c_void_p)
    conv.appdata_ptr = None
    pamh = ctypes.c_void_p()
    try:
        rc = lib.pam_start(service.encode("ascii"), str(user).encode("utf-8"),
                           ctypes.byref(conv), ctypes.byref(pamh))
    except Exception:
        return None
    if rc != 0:
        return None
    try:
        rc = lib.pam_authenticate(pamh, 0)
        return rc == 0
    except Exception:
        return False
    finally:
        try:
            lib.pam_end(pamh, rc)
        except Exception:
            pass


def _unix_has_password(user):
    """Linux：若可读 /etc/shadow，判断用户是否为空密码；否则保守认为有密码。"""
    if not IS_LINUX:
        return True
    try:
        with open("/etc/shadow", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith(user + ":"):
                    field = line.split(":")[1]
                    return field != ""
    except OSError:
        pass
    return True


def _detect_sys_info():
    info = {"user": "", "domain": ".", "has_password": True, "available": True}
    if IS_WIN:
        user, domain = _win_target_user()
        info["user"], info["domain"] = user, domain
        try:
            ok, _ = _win_logon(user, domain, "")
            info["has_password"] = not ok
        except Exception:
            info["available"] = False
        return info
    user = os.environ.get("SUDO_USER") or getpass.getuser() or "root"
    info["user"] = user
    if _pam_lib() is None:
        info["available"] = False
        return info
    info["has_password"] = _unix_has_password(user)
    return info


def _sys_info(refresh=False):
    now = time.time()
    if not refresh and now - _SYS_CACHE["t"] < _SYS_TTL:
        return dict(_SYS_CACHE)
    with _LOCK:
        if not refresh and now - _SYS_CACHE["t"] < _SYS_TTL:
            return dict(_SYS_CACHE)
        info = _detect_sys_info()
        info["t"] = time.time()
        _SYS_CACHE.update(info)
        return dict(_SYS_CACHE)


# ---------------------------------------------------------------------------
# 状态 / 校验
# ---------------------------------------------------------------------------


def state(refresh=False):
    """返回当前密码策略：{enabled, mode, source, user, hint, editable}。"""
    sysi = _sys_info(refresh)
    with _LOCK:
        custom = _load_state().get("custom")
    custom = custom if isinstance(custom, dict) else None
    if _env_password():
        return {"enabled": True, "mode": "custom", "source": "env", "user": sysi["user"],
                "hint": "使用访问密码登录（由环境变量 MONITOR_PASSWORD 指定）",
                "editable": False}
    if custom:
        return {"enabled": True, "mode": "custom", "source": "file", "user": sysi["user"],
                "hint": "使用自定义访问密码登录", "editable": True}
    if not sysi["available"]:
        return {"enabled": False, "mode": "none", "source": "none", "user": sysi["user"],
                "hint": "无法校验系统用户密码，登录校验未启用（可在「设置 → 访问密码」中设置自定义密码）",
                "editable": True}
    if not sysi["has_password"]:
        return {"enabled": False, "mode": "none", "source": "system", "user": sysi["user"],
                "hint": "系统用户 %s 未设置密码，无需登录（可在「设置 → 访问密码」中设置自定义密码）"
                        % sysi["user"],
                "editable": True}
    return {"enabled": True, "mode": "system", "source": "system", "user": sysi["user"],
            "hint": "使用系统用户 %s 的密码登录" % sysi["user"], "editable": True}


def enabled():
    return bool(state()["enabled"])


def _hash_password(password, salt_hex, iterations=PBKDF2_ITER):
    salt = bytes.fromhex(salt_hex)
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                               int(iterations)).hexdigest()


def _check_pbkdf2(password, custom):
    try:
        calc = _hash_password(password, custom["salt"], custom.get("iter", PBKDF2_ITER))
        return hmac.compare_digest(calc, str(custom["hash"]))
    except Exception:
        return False


def _system_verify(password):
    sysi = _sys_info()
    if not sysi["available"]:
        return False
    if IS_WIN:
        try:
            ok, _ = _win_logon(sysi["user"], sysi.get("domain", "."), password)
            return bool(ok)
        except Exception:
            return False
    if IS_LINUX or IS_MAC:
        return bool(_pam_verify(sysi["user"], password))
    return False


def verify(password):
    """校验密码；未启用密码时始终返回 True。"""
    st = state()
    if not st["enabled"]:
        return True
    password = "" if password is None else str(password)
    if len(password) > MAX_PASSWORD_LEN:
        return False
    if st["mode"] == "custom":
        env_pw = _env_password()
        if env_pw:
            return hmac.compare_digest(password.encode("utf-8"), env_pw.encode("utf-8"))
        with _LOCK:
            custom = _load_state().get("custom")
        return _check_pbkdf2(password, custom or {})
    return _system_verify(password)


def set_custom_password(current, new):
    """设置/修改自定义密码；返回 (ok, message)。"""
    new = "" if new is None else str(new)
    if len(new) < MIN_PASSWORD_LEN:
        return False, "新密码至少 %d 位" % MIN_PASSWORD_LEN
    if len(new) > MAX_PASSWORD_LEN:
        return False, "新密码过长（最多 %d 位）" % MAX_PASSWORD_LEN
    if _env_password():
        return False, "当前密码由环境变量 MONITOR_PASSWORD 指定，无法在面板中修改"
    st = state()
    if st["enabled"] and not verify(current):
        return False, "当前密码不正确"
    salt = secrets.token_hex(16)
    hsh = _hash_password(new, salt)
    with _LOCK:
        data = _load_state()
        data["custom"] = {"salt": salt, "hash": hsh, "iter": PBKDF2_ITER,
                          "updated": int(time.time())}
        _save_state_locked()
    return True, "已设置自定义访问密码"


def clear_custom_password(current):
    """清除自定义密码，恢复使用系统用户密码；返回 (ok, message)。"""
    if _env_password():
        return False, "当前密码由环境变量 MONITOR_PASSWORD 指定，无法在面板中修改"
    with _LOCK:
        custom = _load_state().get("custom")
    if not custom:
        return False, "当前没有自定义密码"
    if not _check_pbkdf2("" if current is None else str(current), custom):
        return False, "当前密码不正确"
    with _LOCK:
        data = _load_state()
        data.pop("custom", None)
        _save_state_locked()
    return True, "已清除自定义密码"


# ---------------------------------------------------------------------------
# 登录 Cookie
# ---------------------------------------------------------------------------


def _secret():
    with _LOCK:
        return _load_state()["secret"].encode("utf-8")


def make_cookie():
    exp = int(time.time()) + COOKIE_MAX_AGE
    payload = "v1.%d" % exp
    sig = hmac.new(_secret(), payload.encode("ascii"), hashlib.sha256).hexdigest()[:40]
    return payload + "." + sig


def check_cookie(value):
    if not value or not isinstance(value, str):
        return False
    parts = value.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    try:
        exp = int(parts[1])
    except ValueError:
        return False
    if exp < time.time():
        return False
    payload = parts[0] + "." + parts[1]
    sig = hmac.new(_secret(), payload.encode("ascii"), hashlib.sha256).hexdigest()[:40]
    return hmac.compare_digest(sig, parts[2])


def cookie_header(value=None, clear=False):
    if clear:
        return "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % COOKIE_NAME
    return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax" % (
        COOKIE_NAME, value or "", COOKIE_MAX_AGE)


# ---------------------------------------------------------------------------
# 登录尝试限流
# ---------------------------------------------------------------------------


def throttle_check(ip):
    """返回 (allowed, wait_seconds)。"""
    now = time.time()
    with _LOCK:
        rec = _FAILS.get(ip)
        if not rec:
            return True, 0
        if rec[1] > now:
            return False, int(rec[1] - now) + 1
        if rec[1] and rec[1] <= now:
            _FAILS[ip] = [0, 0.0]
        return True, 0


def throttle_fail(ip):
    now = time.time()
    with _LOCK:
        rec = _FAILS.setdefault(ip, [0, 0.0])
        rec[0] += 1
        if rec[0] >= 5:
            rec[1] = now + min(300, 15 * (rec[0] - 4))
        if len(_FAILS) > 256:
            for k in [k for k, v in _FAILS.items() if v[1] and v[1] < now - 600]:
                _FAILS.pop(k, None)


def throttle_ok(ip):
    with _LOCK:
        _FAILS.pop(ip, None)
