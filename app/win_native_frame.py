"""Native Windows 10/11 borderless window hook preserving 100% native Aero Snap & resize.

Unlike WinForms `FormBorderStyle.None` (which strips `WS_THICKFRAME`/`WS_MAXIMIZEBOX` and breaks
Windows Aero Snap, Snap Layouts, Win+Arrow snapping, and native resize), this module keeps the
standard resizable Win32 window style and removes ONLY the OS titlebar via `WM_NCCALCSIZE` while
invoking real Win32 `WM_NCLBUTTONDOWN` for titlebar drag and top-edge resizing.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
from typing import Any

GWL_STYLE = -16
GWLP_WNDPROC = -4

WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_SYSMENU = 0x00080000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020

WM_NCDESTROY = 0x0082
WM_NCCALCSIZE = 0x0083
WM_NCLBUTTONDOWN = 0x00A1
WM_SYSCOMMAND = 0x0112

HTCAPTION = 2
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14

SM_CXSIZEFRAME = 32
SM_CYSIZEFRAME = 33
SM_CXPADDEDBORDER = 92
MONITOR_DEFAULTTONEAREST = 2

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2

RESIZE_EDGE_MAP = {
    "top": HTTOP,
    "top-left": HTTOPLEFT,
    "top-right": HTTOPRIGHT,
}


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wt.LONG),
        ("top", wt.LONG),
        ("right", wt.LONG),
        ("bottom", wt.LONG),
    ]


class _NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [
        ("rgrc", _RECT * 3),
        ("lppos", ctypes.c_void_p),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wt.DWORD),
    ]


class _MARGINS(ctypes.Structure):
    _fields_ = [
        ("cxLeftWidth", ctypes.c_int),
        ("cxRightWidth", ctypes.c_int),
        ("cyTopHeight", ctypes.c_int),
        ("cyBottomHeight", ctypes.c_int),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


# Keep references to installed WndProc callbacks so GC never collects active delegates
_ACTIVE_HOOKS: dict[int, dict[str, Any]] = {}


def _configure_win32_apis() -> tuple[Any, Any]:
    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi

    user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.CallWindowProcW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
    user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wt.LONG
    user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, wt.LONG]
    user32.SetWindowLongW.restype = wt.LONG
    user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    user32.SetWindowPos.restype = wt.BOOL
    user32.IsZoomed.argtypes = [wt.HWND]
    user32.IsZoomed.restype = wt.BOOL
    user32.GetDpiForWindow.argtypes = [wt.HWND]
    user32.GetDpiForWindow.restype = wt.UINT
    user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wt.UINT]
    user32.GetSystemMetricsForDpi.restype = ctypes.c_int
    user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
    user32.MonitorFromWindow.restype = wt.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    user32.GetMonitorInfoW.restype = wt.BOOL
    user32.ReleaseCapture.argtypes = []
    user32.ReleaseCapture.restype = wt.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
    user32.GetCursorPos.restype = wt.BOOL
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.PostMessageW.restype = wt.BOOL

    dwmapi.DwmExtendFrameIntoClientArea.argtypes = [wt.HWND, ctypes.POINTER(_MARGINS)]
    dwmapi.DwmExtendFrameIntoClientArea.restype = ctypes.c_long
    dwmapi.DwmSetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
    dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    return user32, dwmapi


def _invoke_on_ui_thread(form: Any, fn: Any) -> None:
    """Marshal a Win32 call safely onto the WinForms UI thread when needed."""
    try:
        if getattr(form, "InvokeRequired", False):
            from System import Action  # type: ignore[import-not-found]

            form.Invoke(Action(fn))
            return
    except Exception:
        pass
    fn()


def get_winforms_instance(pywebview_window: Any) -> Any | None:
    if os.name != "nt" or pywebview_window is None:
        return None
    try:
        import webview.platforms.winforms as wf  # type: ignore[import-untyped]

        return wf.BrowserView.instances.get(pywebview_window.uid)
    except Exception:
        return None


def install_native_frameless_snap(pywebview_window: Any) -> bool:
    """Install Win32 WM_NCCALCSIZE frameless hook while preserving full Windows Aero Snap."""
    if os.name != "nt":
        return False
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return False

    result = [False]

    def _apply() -> None:
        user32, dwmapi = _configure_win32_apis()
        hwnd = int(form.Handle.ToInt64())
        if hwnd in _ACTIVE_HOOKS:
            result[0] = True
            return

        # Keep native sizable & Aero Snap flags intact
        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        snap_style = style | WS_THICKFRAME | WS_CAPTION | WS_MAXIMIZEBOX | WS_MINIMIZEBOX | WS_SYSMENU
        user32.SetWindowLongW(hwnd, GWL_STYLE, snap_style)

        wndproc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t)
        state: dict[str, Any] = {"orig": 0}

        def _wndproc(h: int, msg: int, wp: int, lp: int) -> int:
            if msg == WM_NCCALCSIZE and wp:
                params = ctypes.cast(lp, ctypes.POINTER(_NCCALCSIZE_PARAMS)).contents
                if user32.IsZoomed(h):
                    # Align maximized client area exactly to monitor work area (never bleeds behind taskbar!)
                    mon = user32.MonitorFromWindow(h, MONITOR_DEFAULTTONEAREST)
                    mi = _MONITORINFO()
                    mi.cbSize = ctypes.sizeof(_MONITORINFO)
                    if user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
                        params.rgrc[0].left = mi.rcWork.left
                        params.rgrc[0].top = mi.rcWork.top
                        params.rgrc[0].right = mi.rcWork.right
                        params.rgrc[0].bottom = mi.rcWork.bottom
                        return 0
                else:
                    # Keep native left/right/bottom resize border while removing ONLY the OS top titlebar
                    dpi = user32.GetDpiForWindow(h) or 96
                    pad = user32.GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi)
                    fx = user32.GetSystemMetricsForDpi(SM_CXSIZEFRAME, dpi) + pad
                    fy = user32.GetSystemMetricsForDpi(SM_CYSIZEFRAME, dpi) + pad
                    params.rgrc[0].left += fx
                    params.rgrc[0].right -= fx
                    params.rgrc[0].bottom -= fy
                    return 0
            elif msg == WM_NCDESTROY:
                orig_proc = state["orig"]
                if orig_proc:
                    user32.SetWindowLongPtrW(h, GWLP_WNDPROC, orig_proc)
                _ACTIVE_HOOKS.pop(h, None)
                return user32.CallWindowProcW(orig_proc, h, msg, wp, lp)
            return user32.CallWindowProcW(state["orig"], h, msg, wp, lp)

        cb = wndproc_type(_wndproc)
        orig = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p).value)
        state["orig"] = orig
        state["cb"] = cb
        _ACTIVE_HOOKS[hwnd] = state

        # Enable crisp Windows 11 native rounded corners + subtle 1px DWM drop shadow
        corner_pref = ctypes.c_int(DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner_pref), 4)
        margins = _MARGINS(0, 0, 1, 0)
        dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)
        result[0] = True

    _invoke_on_ui_thread(form, _apply)
    return result[0]


def begin_native_drag(pywebview_window: Any) -> bool:
    """Hand off mouse drag directly to Windows native HTCAPTION loop (enables full Aero Snap!)."""
    if os.name != "nt":
        return False
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return False

    def _trigger() -> None:
        user32, _ = _configure_win32_apis()
        hwnd = int(form.Handle.ToInt64())
        pt = _POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        lparam = (pt.y << 16) | (pt.x & 0xFFFF)
        user32.ReleaseCapture()
        user32.PostMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, lparam)

    _invoke_on_ui_thread(form, _trigger)
    return True


def begin_native_resize(pywebview_window: Any, edge: str) -> bool:
    """Hand off top-edge or top-corner drag directly to Windows native resize loop."""
    hit_code = RESIZE_EDGE_MAP.get(edge)
    if os.name != "nt" or hit_code is None:
        return False
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return False

    def _trigger() -> None:
        user32, _ = _configure_win32_apis()
        hwnd = int(form.Handle.ToInt64())
        pt = _POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        lparam = (pt.y << 16) | (pt.x & 0xFFFF)
        user32.ReleaseCapture()
        user32.PostMessageW(hwnd, WM_NCLBUTTONDOWN, hit_code, lparam)

    _invoke_on_ui_thread(form, _trigger)
    return True


def query_native_maximized(pywebview_window: Any) -> bool | None:
    if os.name != "nt":
        return None
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return None
    try:
        user32, _ = _configure_win32_apis()
        hwnd = int(form.Handle.ToInt64())
        return bool(user32.IsZoomed(hwnd))
    except Exception:
        return None
