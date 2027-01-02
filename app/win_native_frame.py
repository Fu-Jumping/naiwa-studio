"""Native Windows 10/11 borderless window hook preserving 100% native Aero Snap & resize.

Unlike WinForms `FormBorderStyle.None` (which strips `WS_THICKFRAME`/`WS_MAXIMIZEBOX` and breaks
Windows Aero Snap, Snap Layouts, Win+Arrow snapping, and native resize), this module keeps the
standard resizable Win32 window style and removes ONLY the OS titlebar via `WM_NCCALCSIZE` while
invoking real Win32 `WM_NCLBUTTONDOWN` for titlebar drag and top-edge resizing.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
from typing import Any

_log = logging.getLogger("naiwa.win_native_frame")
_LOGGED_FRAME_ERRORS: set[str] = set()


def _log_debug_once(key: str, msg: str, exc: BaseException) -> None:
    if key in _LOGGED_FRAME_ERRORS or len(_LOGGED_FRAME_ERRORS) >= 64:
        return
    _LOGGED_FRAME_ERRORS.add(key)
    _log.debug(msg, exc)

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
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

WM_NCDESTROY = 0x0082
WM_NCCALCSIZE = 0x0083
WM_NCLBUTTONDOWN = 0x00A1
WM_DPICHANGED = 0x02E0

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PROCESS_PER_MONITOR_DPI_AWARE = 2

HTCAPTION = 2
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14

SM_CXSIZEFRAME = 32
SM_CYSIZEFRAME = 33
SM_CXPADDEDBORDER = 92
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 0x00000001

ABM_GETSTATE = 0x00000004
ABM_GETAUTOHIDEBAR = 0x00000007
ABM_GETAUTOHIDEBAREX = 0x0000000B
ABS_AUTOHIDE = 0x00000001
ABE_LEFT = 0
ABE_TOP = 1
ABE_RIGHT = 2
ABE_BOTTOM = 3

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


class _APPBARDATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uCallbackMessage", wt.UINT),
        ("uEdge", wt.UINT),
        ("rc", _RECT),
        ("lParam", ctypes.c_ssize_t),
    ]


# Keep references to installed WndProc callbacks so GC never collects active delegates
_ACTIVE_HOOKS: dict[int, dict[str, Any]] = {}


def enable_per_monitor_dpi_awareness() -> str:
    """Enable native Windows Per-Monitor V2 DPI awareness BEFORE any GUI / WinForms / WebView2 init.

    Prevents Windows DWM bitmap-stretching blur when dragging the window across monitors with
    different DPI scaling factors (e.g. 1080p @ 100%/125% <-> 2K/4K @ 125%/150%).
    """
    if os.name != "nt":
        return "non_windows"

    mode = "unknown"
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        if user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            mode = "per_monitor_v2"
    except Exception:
        pass

    if mode == "unknown":
        try:
            shcore = ctypes.windll.shcore
            shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
            shcore.SetProcessDpiAwareness.restype = ctypes.c_long
            hr = shcore.SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE)
            if hr in (0, -2147024891):  # S_OK or E_ACCESSDENIED (already set via EXE manifest)
                mode = "per_monitor"
        except Exception:
            try:
                user32 = ctypes.windll.user32
                user32.SetProcessDPIAware.argtypes = []
                user32.SetProcessDPIAware.restype = wt.BOOL
                user32.SetProcessDPIAware()
                mode = "system"
            except Exception:
                pass

    # Query actual active context in case EXE manifest already locked PerMonitorV2 before main()
    actual = query_process_dpi_awareness()
    return actual if actual != "unknown" else mode


def query_process_dpi_awareness() -> str:
    """Return active Windows DPI awareness level for diagnostics and tests."""
    if os.name != "nt":
        return "non_windows"
    try:
        user32 = ctypes.windll.user32
        user32.GetThreadDpiAwarenessContext.argtypes = []
        user32.GetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        user32.AreDpiAwarenessContextsEqual.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.AreDpiAwarenessContextsEqual.restype = wt.BOOL
        user32.GetAwarenessFromDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.GetAwarenessFromDpiAwarenessContext.restype = ctypes.c_int

        ctx = user32.GetThreadDpiAwarenessContext()
        if user32.AreDpiAwarenessContextsEqual(ctx, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            return "per_monitor_v2"
        level = int(user32.GetAwarenessFromDpiAwarenessContext(ctx))
        return {0: "unaware", 1: "system", 2: "per_monitor"}.get(level, "unknown")
    except Exception:
        return "unknown"


def configure_dotnet_dpi_scaling() -> None:
    """Ensure .NET Framework 4.8 WinForms scales controls cleanly on WM_DPICHANGED."""
    if os.name != "nt":
        return
    try:
        import clr  # type: ignore[import-untyped]

        clr.AddReference("System")
        import System  # type: ignore[import-not-found]

        System.AppContext.SetSwitch("Switch.System.Windows.Forms.DoNotScaleControlOnDpiChange", False)
    except Exception:
        pass


def _configure_win32_apis() -> tuple[Any, Any]:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    dwmapi = ctypes.windll.dwmapi

    user32.CallWindowProcW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.CallWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    if ctypes.sizeof(ctypes.c_void_p) == 8 and hasattr(user32, "SetWindowLongPtrW"):
        user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.SetWindowLongPtrW.restype = ctypes.c_void_p
    if ctypes.sizeof(ctypes.c_void_p) == 8 and hasattr(user32, "GetWindowLongPtrW"):
        user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
        user32.GetWindowLongPtrW.restype = ctypes.c_void_p
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wt.LONG
    user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, wt.LONG]
    user32.SetWindowLongW.restype = wt.LONG
    user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    user32.SetWindowPos.restype = wt.BOOL
    user32.IsZoomed.argtypes = [wt.HWND]
    user32.IsZoomed.restype = wt.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    get_dpi_fn = getattr(user32, "GetDpiForWindow", None)
    if get_dpi_fn is not None:
        get_dpi_fn.argtypes = [wt.HWND]
        get_dpi_fn.restype = wt.UINT
    get_metrics_dpi_fn = getattr(user32, "GetSystemMetricsForDpi", None)
    if get_metrics_dpi_fn is not None:
        get_metrics_dpi_fn.argtypes = [ctypes.c_int, wt.UINT]
        get_metrics_dpi_fn.restype = ctypes.c_int
    user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
    user32.MonitorFromWindow.restype = wt.HMONITOR
    mon_from_rect = getattr(user32, "MonitorFromRect", None)
    if mon_from_rect is not None:
        mon_from_rect.argtypes = [ctypes.POINTER(_RECT), wt.DWORD]
        mon_from_rect.restype = wt.HMONITOR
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


def _get_wndproc(user32: Any, hwnd: int) -> int:
    if ctypes.sizeof(ctypes.c_void_p) == 8 and hasattr(user32, "GetWindowLongPtrW"):
        cur = user32.GetWindowLongPtrW(hwnd, GWLP_WNDPROC)
        return int(cur or 0)
    cur = user32.GetWindowLongW(hwnd, GWLP_WNDPROC)
    return int(cur or 0) & 0xFFFFFFFF


def _set_wndproc(user32: Any, hwnd: int, new_proc: int) -> int:
    if ctypes.sizeof(ctypes.c_void_p) == 8 and hasattr(user32, "SetWindowLongPtrW"):
        prev = user32.SetWindowLongPtrW(hwnd, GWLP_WNDPROC, new_proc)
        return int(prev or 0)
    prev = user32.SetWindowLongW(hwnd, GWLP_WNDPROC, ctypes.c_int32(new_proc).value)
    return int(prev or 0) & 0xFFFFFFFF


def _get_autohide_taskbar_edges(monitor_info: _MONITORINFO, shell32: Any | None = None) -> set[int]:
    """Return ABE_* screen edges with an active auto-hide taskbar on this monitor."""
    edges: set[int] = set()
    try:
        sh = shell32
        if sh is None:
            if os.name != "nt":
                return edges
            sh = ctypes.windll.shell32
            sh.SHAppBarMessage.argtypes = [wt.DWORD, ctypes.POINTER(_APPBARDATA)]
            sh.SHAppBarMessage.restype = ctypes.c_size_t
        state_abd = _APPBARDATA()
        state_abd.cbSize = ctypes.sizeof(_APPBARDATA)
        if not (int(sh.SHAppBarMessage(ABM_GETSTATE, ctypes.byref(state_abd)) or 0) & ABS_AUTOHIDE):
            return edges
        for edge in (ABE_BOTTOM, ABE_TOP, ABE_LEFT, ABE_RIGHT):
            abd = _APPBARDATA()
            abd.cbSize = ctypes.sizeof(_APPBARDATA)
            abd.uEdge = edge
            abd.rc = monitor_info.rcMonitor
            bar_hwnd = int(sh.SHAppBarMessage(ABM_GETAUTOHIDEBAREX, ctypes.byref(abd)) or 0)
            if not bar_hwnd and (int(monitor_info.dwFlags) & MONITORINFOF_PRIMARY):
                bar_hwnd = int(sh.SHAppBarMessage(ABM_GETAUTOHIDEBAR, ctypes.byref(abd)) or 0)
            if bar_hwnd:
                edges.add(edge)
    except Exception:
        pass
    return edges


def _compute_maximized_work_rect(
    user32: Any,
    hwnd: int,
    proposed_rect: _RECT,
    *,
    shell32: Any | None = None,
) -> tuple[int, int, int, int] | None:
    """Resolve destination monitor work rect for a maximized frameless window, keeping auto-hide taskbar reachable."""
    mon = None
    mon_from_rect = getattr(user32, "MonitorFromRect", None)
    if mon_from_rect is not None:
        mon = mon_from_rect(ctypes.byref(proposed_rect), MONITOR_DEFAULTTONEAREST)
    if not mon:
        mon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not mon:
        return None
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    if not user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
        return None
    left = int(mi.rcWork.left)
    top = int(mi.rcWork.top)
    right = int(mi.rcWork.right)
    bottom = int(mi.rcWork.bottom)
    # When taskbar auto-hide is enabled, its screen edge is flush with rcMonitor; leave a 1px reveal trigger
    # Check edge-by-edge so a docked toolbar/AppBar on another edge never hides an auto-hide taskbar
    if (
        left == int(mi.rcMonitor.left)
        or top == int(mi.rcMonitor.top)
        or right == int(mi.rcMonitor.right)
        or bottom == int(mi.rcMonitor.bottom)
    ):
        autohide_edges = _get_autohide_taskbar_edges(mi, shell32=shell32)
        if ABE_LEFT in autohide_edges and left == int(mi.rcMonitor.left) and right - left > 1:
            left += 1
        if ABE_TOP in autohide_edges and top == int(mi.rcMonitor.top) and bottom - top > 1:
            top += 1
        if ABE_RIGHT in autohide_edges and right == int(mi.rcMonitor.right) and right - left > 1:
            right -= 1
        if ABE_BOTTOM in autohide_edges and bottom == int(mi.rcMonitor.bottom) and bottom - top > 1:
            bottom -= 1
    return left, top, right, bottom


def _call_orig_wndproc(user32: Any, orig_proc: int, hwnd: int, msg: int, wp: int, lp: int) -> int:
    if orig_proc:
        return int(user32.CallWindowProcW(orig_proc, hwnd, msg, wp, lp))
    return int(user32.DefWindowProcW(hwnd, msg, wp, lp))


def _get_resize_frame_metrics(user32: Any, hwnd: int) -> tuple[int, int]:
    get_dpi = getattr(user32, "GetDpiForWindow", None)
    get_metrics_dpi = getattr(user32, "GetSystemMetricsForDpi", None)
    if get_dpi is not None and get_metrics_dpi is not None:
        dpi = int(get_dpi(hwnd) or 96)
        pad = int(get_metrics_dpi(SM_CXPADDEDBORDER, dpi))
        fx = int(get_metrics_dpi(SM_CXSIZEFRAME, dpi)) + pad
        fy = int(get_metrics_dpi(SM_CYSIZEFRAME, dpi)) + pad
        return fx, fy
    pad = int(user32.GetSystemMetrics(SM_CXPADDEDBORDER))
    return int(user32.GetSystemMetrics(SM_CXSIZEFRAME)) + pad, int(user32.GetSystemMetrics(SM_CYSIZEFRAME)) + pad


def _scale_min_size_for_dpi(min_w: int, min_h: int, dpi: int) -> tuple[int, int]:
    """Scale logical 96-DPI minimum dimensions to physical pixels for the target monitor DPI."""
    scale = max(0.5, float(dpi or 96) / 96.0)
    return int(min_w * scale), int(min_h * scale)


def _handle_dpi_changed(
    user32: Any,
    orig_proc: int,
    hwnd: int,
    msg: int,
    wp: int,
    lp: int,
    *,
    apply_min_size: Any,
    refresh_layout: Any,
) -> int:
    """Process WM_DPICHANGED: update MinimumSize BEFORE SetWindowPos so WM_GETMINMAXINFO won't clamp."""
    new_dpi = int(wp & 0xFFFF) or 96
    _call_orig_wndproc(user32, orig_proc, hwnd, msg, wp, lp)
    apply_min_size(new_dpi)
    if user32.IsZoomed(hwnd):
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    elif lp:
        suggested = ctypes.cast(lp, ctypes.POINTER(_RECT)).contents
        w = max(320, int(suggested.right - suggested.left))
        ht = max(240, int(suggested.bottom - suggested.top))
        user32.SetWindowPos(
            hwnd,
            0,
            int(suggested.left),
            int(suggested.top),
            w,
            ht,
            SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
    refresh_layout()
    return 0


def _pack_lparam(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def _invoke_on_ui_thread(form: Any, fn: Any) -> bool:
    """Marshal a Win32 call safely onto the WinForms UI thread without cross-thread fallback."""
    try:
        if getattr(form, "IsDisposed", False) or getattr(form, "Disposing", False):
            return False
        needs_invoke = bool(getattr(form, "InvokeRequired", False))
    except Exception:
        return False
    if needs_invoke:
        try:
            from System import Action  # type: ignore[import-not-found]

            form.Invoke(Action(fn))
            return True
        except Exception:
            return False
    fn()
    return True


def get_winforms_instance(pywebview_window: Any) -> Any | None:
    if os.name != "nt" or pywebview_window is None:
        return None
    try:
        import webview.platforms.winforms as wf  # type: ignore[import-untyped]

        return wf.BrowserView.instances.get(pywebview_window.uid)
    except Exception:
        return None


def _get_form_hwnd_if_created(form: Any) -> int:
    """Read `form.Handle` only if the WinForms handle already exists and is not disposing/disposed."""
    try:
        if (
            getattr(form, "IsDisposed", False)
            or getattr(form, "Disposing", False)
            or not getattr(form, "IsHandleCreated", True)
        ):
            return 0
        return int(form.Handle.ToInt64())
    except Exception:
        return 0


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
        if not hwnd:
            result[0] = False
            return
        if hwnd in _ACTIVE_HOOKS:
            result[0] = True
            return

        # Keep native sizable & Aero Snap flags intact
        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        snap_style = style | WS_THICKFRAME | WS_CAPTION | WS_MAXIMIZEBOX | WS_MINIMIZEBOX | WS_SYSMENU
        user32.SetWindowLongW(hwnd, GWL_STYLE, snap_style)

        wndproc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, ctypes.c_size_t, ctypes.c_ssize_t)
        logical_min = getattr(pywebview_window, "min_size", (820, 620)) or (820, 620)
        state: dict[str, Any] = {
            "orig": 0,
            "form": form,
            "min_w": int(logical_min[0]),
            "min_h": int(logical_min[1]),
        }

        def _apply_minimum_size(new_dpi: int) -> None:
            """Rescale WinForms minimum size before SetWindowPos so WM_GETMINMAXINFO uses target DPI."""
            try:
                from System.Drawing import Size  # type: ignore[import-not-found]

                phys_w, phys_h = _scale_min_size_for_dpi(state["min_w"], state["min_h"], new_dpi)
                form.MinimumSize = Size(phys_w, phys_h)
            except Exception as exc:
                _log_debug_once("apply_minimum_size", "缩放窗口最小尺寸失败：%s", exc)

        def _refresh_webview_layout() -> None:
            """Refresh WinForms & WebView2 client bounds after a monitor DPI switch."""
            try:
                form.PerformLayout()
                wv = getattr(form, "webview", None)
                if wv is not None:
                    wv.Bounds = form.ClientRectangle
                    wv.PerformLayout()
                    wv.Update()
            except Exception as exc:
                _log_debug_once("refresh_webview_layout", "刷新 WebView2 布局失败：%s", exc)

        def _wndproc(h: int, msg: int, wp: int, lp: int) -> int:
            try:
                if msg == WM_NCCALCSIZE and wp and lp:
                    params = ctypes.cast(lp, ctypes.POINTER(_NCCALCSIZE_PARAMS)).contents
                    if user32.IsZoomed(h):
                        # Align maximized client area to target monitor work area (preserving auto-hide taskbar reveal)
                        work = _compute_maximized_work_rect(user32, h, params.rgrc[0])
                        if work is not None:
                            params.rgrc[0].left, params.rgrc[0].top, params.rgrc[0].right, params.rgrc[0].bottom = work
                            return 0
                    else:
                        # Keep native left/right/bottom resize border while removing ONLY the OS top titlebar
                        fx, fy = _get_resize_frame_metrics(user32, h)
                        if params.rgrc[0].right - params.rgrc[0].left > fx * 2:
                            params.rgrc[0].left += fx
                            params.rgrc[0].right -= fx
                        if params.rgrc[0].bottom - params.rgrc[0].top > fy:
                            params.rgrc[0].bottom -= fy
                        return 0
                elif msg == WM_DPICHANGED:
                    return _handle_dpi_changed(
                        user32,
                        state["orig"],
                        h,
                        msg,
                        wp,
                        lp,
                        apply_min_size=_apply_minimum_size,
                        refresh_layout=_refresh_webview_layout,
                    )
                elif msg == WM_NCDESTROY:
                    orig_proc = state["orig"]
                    cb_ptr = int(state.get("cb_ptr") or 0)
                    try:
                        # Only restore WndProc if we are still at the head of the subclass chain
                        if orig_proc and (not cb_ptr or _get_wndproc(user32, h) == cb_ptr):
                            _set_wndproc(user32, h, orig_proc)
                        return _call_orig_wndproc(user32, orig_proc, h, msg, wp, lp)
                    finally:
                        _ACTIVE_HOOKS.pop(h, None)
            except Exception as exc:
                _log_debug_once(f"wndproc:{msg}", "原生窗口消息处理异常：%s", exc)
            return _call_orig_wndproc(user32, state["orig"], h, msg, wp, lp)

        cb = wndproc_type(_wndproc)
        cb_ptr = int(ctypes.cast(cb, ctypes.c_void_p).value or 0)
        if not cb_ptr:
            result[0] = False
            return
        state["cb"] = cb
        state["cb_ptr"] = cb_ptr
        ctypes.set_last_error(0)
        orig = _set_wndproc(user32, hwnd, cb_ptr)
        if orig == 0 and ctypes.get_last_error() != 0:
            result[0] = False
            return
        state["orig"] = orig
        _ACTIVE_HOOKS[hwnd] = state

        # Enable crisp Windows 11 native rounded corners + subtle 1px DWM drop shadow
        corner_pref = ctypes.c_int(DWMWCP_ROUND)
        dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner_pref), 4)
        margins = _MARGINS(0, 0, 1, 0)
        dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_FRAMECHANGED)
        result[0] = True

    if not _invoke_on_ui_thread(form, _apply):
        return False
    return result[0]


def begin_native_drag(pywebview_window: Any) -> bool:
    """Hand off mouse drag directly to Windows native HTCAPTION loop (enables full Aero Snap!)."""
    if os.name != "nt":
        return False
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return False

    triggered = [False]

    def _trigger() -> None:
        hwnd = _get_form_hwnd_if_created(form)
        if not hwnd:
            return
        user32, _ = _configure_win32_apis()
        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return
        lparam = _pack_lparam(pt.x, pt.y)
        user32.ReleaseCapture()
        user32.PostMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, lparam)
        triggered[0] = True

    return _invoke_on_ui_thread(form, _trigger) and triggered[0]


def begin_native_resize(pywebview_window: Any, edge: str) -> bool:
    """Hand off top-edge or top-corner drag directly to Windows native resize loop."""
    hit_code = RESIZE_EDGE_MAP.get(edge)
    if os.name != "nt" or hit_code is None:
        return False
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return False

    triggered = [False]

    def _trigger() -> None:
        hwnd = _get_form_hwnd_if_created(form)
        if not hwnd:
            return
        user32, _ = _configure_win32_apis()
        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return
        lparam = _pack_lparam(pt.x, pt.y)
        user32.ReleaseCapture()
        user32.PostMessageW(hwnd, WM_NCLBUTTONDOWN, hit_code, lparam)
        triggered[0] = True

    return _invoke_on_ui_thread(form, _trigger) and triggered[0]


def get_window_hwnd(pywebview_window: Any) -> int:
    """Safely retrieve the Win32 HWND on the WinForms UI thread (returns 0 if unavailable)."""
    if os.name != "nt":
        return 0
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return 0
    holder = [0]

    def _read() -> None:
        holder[0] = _get_form_hwnd_if_created(form)

    if not _invoke_on_ui_thread(form, _read):
        return 0
    return holder[0]


def invoke_on_window_ui_thread(pywebview_window: Any, fn: Any) -> tuple[bool, Any]:
    """Run `fn(hwnd)` synchronously on the WinForms UI thread; returns `(invoked, result)`."""
    if os.name != "nt":
        return False, None
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return False, None
    holder: list[Any] = [None]
    err_holder: list[BaseException | None] = [None]

    def _run() -> None:
        hwnd = _get_form_hwnd_if_created(form)
        try:
            holder[0] = fn(hwnd)
        except BaseException as exc:
            err_holder[0] = exc

    if not _invoke_on_ui_thread(form, _run):
        return False, None
    if err_holder[0] is not None:
        raise err_holder[0]
    return True, holder[0]


def is_window_disposing(pywebview_window: Any) -> bool:
    """Safely check on the WinForms UI thread whether the underlying form is disposing/disposed."""
    if os.name != "nt":
        return False
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return False
    holder = [False]

    def _read() -> None:
        try:
            holder[0] = bool(getattr(form, "IsDisposed", False) or getattr(form, "Disposing", False))
        except Exception:
            holder[0] = True

    if not _invoke_on_ui_thread(form, _read):
        return True
    return holder[0]


def query_native_maximized(pywebview_window: Any) -> bool | None:
    if os.name != "nt":
        return None
    form = get_winforms_instance(pywebview_window)
    if form is None:
        return None
    holder: list[bool | None] = [None]

    def _read() -> None:
        try:
            hwnd = _get_form_hwnd_if_created(form)
            if not hwnd:
                holder[0] = None
                return
            user32, _ = _configure_win32_apis()
            holder[0] = bool(user32.IsZoomed(hwnd))
        except Exception:
            holder[0] = None

    if not _invoke_on_ui_thread(form, _read):
        return None
    return holder[0]
