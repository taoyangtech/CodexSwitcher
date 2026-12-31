# -*- coding: utf-8 -*-
"""
纯标准库 Win32 单实例防多开 + 原生系统托盘（tray_win32.py）
零外部依赖（纯 ctypes），支持：
1. Named Mutex 单实例锁定 + 唤醒已有窗口（包括已隐藏到托盘的窗口）；
2. 系统托盘图标、左键/双击唤起、右键动态快捷切换菜单（官方账号/中转站/重启 Codex/退出）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
from pathlib import Path
from typing import Any, Callable

# Win32 常量
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_USER = 0x0400
WM_TRAYICON = WM_USER + 20
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205

NIM_ADD = 0x00000000
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
MF_POPUP = 0x00000010
MF_CHECKED = 0x00000008
MF_DISABLED = 0x00000002
MF_GRAYED = 0x00000001
TPM_LEFTALIGN = 0x0000
TPM_BOTTOMALIGN = 0x0020
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080

SW_SHOW = 5
SW_RESTORE = 9
WM_SETICON = 0x0080
ICON_SMALL = 0
ICON_BIG = 1
ERROR_ALREADY_EXISTS = 183

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
shell32 = ctypes.windll.shell32

# 64 位安全的句柄与指针签名声明
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.c_void_p]
user32.RegisterClassExW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = [wt.HWND]
user32.DestroyWindow.restype = wt.BOOL
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostMessageW.restype = wt.BOOL
user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SendMessageW.restype = LRESULT
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.GetMessageW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.c_void_p]
user32.TranslateMessage.restype = wt.BOOL
user32.DispatchMessageW.argtypes = [ctypes.c_void_p]
user32.DispatchMessageW.restype = LRESULT
user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, wt.UINT, ctypes.c_int, ctypes.c_int, wt.UINT]
user32.LoadImageW.restype = wt.HANDLE
user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wt.HICON
user32.CreatePopupMenu.argtypes = []
user32.CreatePopupMenu.restype = wt.HMENU
user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.AppendMenuW.restype = wt.BOOL
user32.DestroyMenu.argtypes = [wt.HMENU]
user32.DestroyMenu.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.c_void_p]
user32.GetCursorPos.restype = wt.BOOL
user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p]
user32.TrackPopupMenu.restype = wt.BOOL
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.EnumWindows.argtypes = [ctypes.c_void_p, wt.LPARAM]
user32.EnumWindows.restype = wt.BOOL
user32.RegisterWindowMessageW.argtypes = [wt.LPCWSTR]
user32.RegisterWindowMessageW.restype = wt.UINT

kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE

shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.c_void_p]
shell32.Shell_NotifyIconW.restype = wt.BOOL
try:
    shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [wt.LPCWSTR]
    shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
except Exception:
    pass

_MUTEX_HANDLE = None
_WINDOW_ICONS: list[int] = []


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uID", wt.UINT),
        ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT),
        ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128),
        ("dwState", wt.DWORD),
        ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256),
        ("uTimeoutOrVersion", wt.UINT),
        ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD),
    ]


def set_app_user_model_id(app_id: str = "taoyangtech.CodexSwitcher") -> None:
    """设置独立 AppUserModelID，避免任务栏在源码运行时显示默认 Python 图标。"""
    try:
        shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def apply_window_icon(icon_path: Path, title_prefix: str = "Codex Switcher") -> bool:
    """为运行中的主窗口设置左上角标题栏图标（16x16）与任务栏/Alt+Tab 图标（32x32）。"""
    if not icon_path.exists():
        return False
    found_hwnd: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if buf.value.startswith(title_prefix):
                found_hwnd.append(hwnd)
                return False
        return True

    user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
    if not found_hwnd:
        return False

    hwnd = found_hwnd[0]
    h_small = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
    h_big = user32.LoadImageW(None, str(icon_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
    if h_small:
        _WINDOW_ICONS.append(h_small)
        user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, h_small)
    if h_big:
        _WINDOW_ICONS.append(h_big)
        user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, h_big)
    return bool(h_small or h_big)


def focus_existing_window(title_prefix: str = "Codex Switcher") -> bool:
    """查找已存在的 Codex Switcher 顶层窗口（即使已隐藏至托盘）并将其显示置顶。"""
    found_hwnd: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        length = user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if buf.value.startswith(title_prefix):
                found_hwnd.append(hwnd)
                return False
        return True

    user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
    if not found_hwnd:
        return False

    hwnd = found_hwnd[0]
    user32.ShowWindow(hwnd, SW_SHOW)
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetForegroundWindow(hwnd)
    return True


def acquire_single_instance(
    mutex_name: str = "Local\\CodexSwitcher_SingleInstance_Mutex",
    title_prefix: str = "Codex Switcher",
) -> bool:
    """
    尝试获取单实例互斥锁：
    - 返回 True：本进程为唯一主实例，继续启动；
    - 返回 False：已有实例运行，已自动唤醒置顶原窗口，调用方应直接退出。
    """
    global _MUTEX_HANDLE
    handle = kernel32.CreateMutexW(None, False, mutex_name)
    last_err = kernel32.GetLastError()
    if handle and last_err == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        focus_existing_window(title_prefix)
        return False
    _MUTEX_HANDLE = handle
    return True


class Win32TrayIcon:
    """运行在后台线程中的原生 Windows 系统托盘图标与动态右键菜单。"""

    def __init__(
        self,
        icon_path: Path,
        tooltip: str,
        on_show: Callable[[], None],
        on_switch_profile: Callable[[str], None],
        on_restart_codex: Callable[[], None],
        on_quit: Callable[[], None],
        get_menu_snapshot: Callable[[], dict[str, Any]],
    ) -> None:
        self.icon_path = icon_path
        self.tooltip = tooltip
        self.on_show = on_show
        self.on_switch_profile = on_switch_profile
        self.on_restart_codex = on_restart_codex
        self.on_quit = on_quit
        self.get_menu_snapshot = get_menu_snapshot

        self._hwnd: int | None = None
        self._thread: threading.Thread | None = None
        self._wndproc_ref = None
        self._nid: NOTIFYICONDATAW | None = None
        self._started = threading.Event()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._started.wait(timeout=2.0)

    def stop(self) -> None:
        if self._nid:
            try:
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            except Exception:
                pass
        if self._hwnd:
            try:
                user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.5)

    def _show_context_menu(self, hwnd: int) -> None:
        hmenu = user32.CreatePopupMenu()
        if not hmenu:
            return
        sub_menu = None
        cmd_to_pid: dict[int, str] = {}

        try:
            snap = self.get_menu_snapshot() or {}
            profiles = snap.get("profiles") or []
            active_id = snap.get("active_id") or ""

            user32.AppendMenuW(hmenu, MF_STRING, 1001, "显示主窗口")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)

            # 动态“快速切换”子菜单
            sub_menu = user32.CreatePopupMenu()
            cmd_id = 2000
            officials = [p for p in profiles if p.get("mode") == "official"]
            relays = [p for p in profiles if p.get("mode") != "official"]

            if officials:
                user32.AppendMenuW(sub_menu, MF_STRING | MF_DISABLED | MF_GRAYED, 0, "── 官方账号 ──")
                for p in officials:
                    flags = MF_STRING | (MF_CHECKED if p.get("id") == active_id else 0)
                    label = str(p.get("name") or p.get("id"))
                    q = p.get("last_quota") or {}
                    if q.get("ok") and (q.get("primary") or {}).get("remaining_percent") is not None:
                        label += f"  ({q['primary']['remaining_percent']}%)"
                    user32.AppendMenuW(sub_menu, flags, cmd_id, label)
                    cmd_to_pid[cmd_id] = str(p.get("id"))
                    cmd_id += 1

            if relays:
                if officials:
                    user32.AppendMenuW(sub_menu, MF_SEPARATOR, 0, None)
                user32.AppendMenuW(sub_menu, MF_STRING | MF_DISABLED | MF_GRAYED, 0, "── 中转站 ──")
                for p in relays:
                    flags = MF_STRING | (MF_CHECKED if p.get("id") == active_id else 0)
                    label = str(p.get("name") or p.get("id"))
                    bal = p.get("last_balance") or {}
                    if bal.get("ok") and bal.get("label"):
                        label += f"  ({bal['label']})"
                    user32.AppendMenuW(sub_menu, flags, cmd_id, label)
                    cmd_to_pid[cmd_id] = str(p.get("id"))
                    cmd_id += 1

            user32.AppendMenuW(hmenu, MF_POPUP, sub_menu, "快速切换")
            user32.AppendMenuW(hmenu, MF_STRING, 1003, "重启 Codex 桌面版")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, 1099, "退出 Codex Switcher")

            pt = wt.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            chosen = user32.TrackPopupMenu(
                hmenu,
                TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            user32.PostMessageW(hwnd, 0, 0, 0)

            if chosen == 1001:
                threading.Thread(target=self.on_show, daemon=True).start()
            elif chosen == 1003:
                threading.Thread(target=self.on_restart_codex, daemon=True).start()
            elif chosen == 1099:
                threading.Thread(target=self.on_quit, daemon=True).start()
            elif chosen in cmd_to_pid:
                pid = cmd_to_pid[chosen]
                threading.Thread(target=lambda target_id=pid: self.on_switch_profile(target_id), daemon=True).start()
        finally:
            if sub_menu:
                user32.DestroyMenu(sub_menu)
            user32.DestroyMenu(hmenu)

    def _run_loop(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        class_name = f"CodexSwitcherTrayWnd_{threading.get_ident()}"
        wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if wm_taskbar_created and msg == wm_taskbar_created:
                # Windows 资源管理器重启后自动重新注册托盘图标，防止图标凭空消失
                if self._nid:
                    shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(self._nid))
                return 0
            if msg == WM_TRAYICON:
                ev = lparam & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    threading.Thread(target=self.on_show, daemon=True).start()
                elif ev == WM_RBUTTONUP:
                    self._show_context_menu(hwnd)
                return 0
            if msg == WM_CLOSE:
                if self._nid:
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(_wnd_proc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(
            0, class_name, "CodexSwitcherTray", 0, 0, 0, 0, 0, None, None, hinst, None
        )
        self._hwnd = hwnd

        hicon = None
        if self.icon_path.exists():
            hicon = user32.LoadImageW(
                None, str(self.icon_path), IMAGE_ICON, 32, 32, LR_LOADFROMFILE
            )
        if not hicon:
            hicon = user32.LoadIconW(None, 32512)  # IDI_APPLICATION

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = self.tooltip[:127]
        self._nid = nid
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        self._started.set()

        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
