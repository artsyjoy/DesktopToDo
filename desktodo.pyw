"""
DeskTodo - to-do list, notes and an "at a glance" dashboard for your Windows desktop.

The window is drawn with Microsoft Edge WebView2 (via pywebview), so scrolling, transitions and the
light/dark crossfade are GPU-accelerated and smooth. All data handling lives in core.py:
tasks, notes and settings are saved to %APPDATA%\\DeskTodo\\data.json.

    python desktodo.pyw              run the app
    python desktodo.pyw --selftest   check weather, city search and calendar parsing
    DeskTodo.exe --smoketest         open the window, confirm the UI loads, then close (used in CI)
"""

import json
import logging
import os
import sys
import tempfile
import threading
import traceback
import webbrowser

import core

SMOKE = "--smoketest" in sys.argv
# Every start writes a short log next to the data file (the CI smoke test logs to %TEMP%).
LOG_FILE = os.path.join(tempfile.gettempdir() if SMOKE else core.data_dir(), "desktodo.log")
try:
    logging.basicConfig(filename=LOG_FILE, filemode="w",
                        level=logging.DEBUG if SMOKE or os.environ.get("DESKTODO_LOG") else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
except OSError:
    pass
log = logging.getLogger("desktodo")
WEBVIEW2_URL = "https://developer.microsoft.com/microsoft-edge/webview2/"
DEFAULT_W, DEFAULT_H = 420, 780


class Api:
    """Everything the interface (ui/app.js) can ask Python to do."""

    def __init__(self):
        self._data = core.load_data()
        core.roll_over(self._data)
        core.upgrade_notes(self._data)
        core.save_data(self._data)
        self._window = None
        self._css_width = None
        self._lock = threading.Lock()
        self._hwnd = None          # native window handle, set once the window is shown
        self._resizing = False
        self._fg = None            # the app in front, as last seen by the desktop-layer task
        s = self._data.setdefault("settings", {})
        # where the widget lives; older versions only had "keep on top" (on_top)
        self._layer = s.get("layer") or ("top" if s.get("on_top") else "desktop")
        s["layer"] = self._layer

    # ---- data ------------------------------------------------------------------------
    def get_state(self):
        return {"data": self._data, "smoke": SMOKE, "platform": sys.platform, "version": core.APP_VERSION}

    def save(self, data):
        with self._lock:
            self._data = data
            core.save_data(self._data)
        return True

    # ---- online ----------------------------------------------------------------------
    def weather(self, lat, lon):
        try:
            return {"ok": True, "weather": core.fetch_weather(lat, lon)}
        except Exception as exc:  # offline, service down, ...
            return {"ok": False, "error": str(exc)}

    def geocode(self, query):
        try:
            return {"ok": True, "places": core.geocode(query)}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def events(self, url):
        """Check one calendar link (used when adding it)."""
        try:
            name, events = core.fetch_calendar(url)
            return {"ok": True, "events": events, "name": name}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def calendars(self, urls):
        """All connected calendars, merged. ok is true if at least one of them could be read."""
        try:
            events, names, errors = core.fetch_calendars(list(urls or []))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        ok = len(errors) < len(urls or [])
        first = next(iter(errors.values()), "")
        return {"ok": ok, "events": events, "names": names,
                "errors": {str(k): v for k, v in errors.items()}, "error": first}

    def open_url(self, url):
        if url.startswith("https://"):
            webbrowser.open(url)

    # ---- window ----------------------------------------------------------------------
    def report_size(self, css_width, dpr=1):
        """The page reports its width in layout pixels (on start and whenever the window or scaling changes).

        The design is DEFAULT_W wide. If the page is wider or narrower (display scaling changed, Remote Desktop
        from a screen with other scaling, Windows Snap, ...), resize the window so the page is DEFAULT_W again.
        Height and position are left alone; the request is posted without waiting, like every window change."""
        self._css_width = css_width
        log.info("Page width %s css px at %sx", css_width, dpr)
        self._fix_width()

    def _fix_width(self):
        """Resize the window so the page is DEFAULT_W wide. Called when the page reports its width and again
        once the window handle is known (the page can report before that; 1.5.13 then skipped the fix)."""
        css_width = self._css_width
        if sys.platform != "win32" or not self._hwnd or self._resizing or not css_width:
            return
        if abs(css_width - DEFAULT_W) <= 2:
            return
        try:
            import ctypes
            from ctypes import wintypes as wt
            u32 = win32()
            u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
            rect = wt.RECT()
            u32.GetWindowRect(self._hwnd, ctypes.byref(rect))
            cur_w, cur_h = rect.right - rect.left, rect.bottom - rect.top
            new_w = round(cur_w * DEFAULT_W / css_width)
            log.info("Width fix: window %s px wide shows %s css px; resizing to %s px", cur_w, css_width, new_w)
            u32.SetWindowPos(self._hwnd, 0, 0, 0, new_w, cur_h, 0x0002 | 0x0004 | 0x0010 | SWP_ASYNC)
        except Exception:
            log.warning("Width fix failed: %s", traceback.format_exc())

    def begin_resize(self):
        """Start a height-only resize from the bottom handle.

        Python follows the mouse with plain Win32 calls until the left button is released. The page sends
        just this one message, so nothing piles up between the page and the window (that froze 1.5.x)."""
        if sys.platform != "win32" or not self._hwnd or self._resizing:
            return
        self._resizing = True
        threading.Thread(target=self._resize_loop, daemon=True).start()

    def _resize_loop(self):
        import ctypes
        import time
        from ctypes import wintypes as wt
        u32 = ctypes.windll.user32

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]
        # exact signatures, so 64-bit window handles are passed intact
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
        u32.GetDpiForWindow.argtypes = [wt.HWND]
        u32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
        u32.MonitorFromWindow.restype = wt.HANDLE
        u32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(MONITORINFO)]
        u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
        u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u32.GetAsyncKeyState.restype = ctypes.c_short
        try:
            hwnd = self._hwnd
            rect, pt = wt.RECT(), wt.POINT()
            u32.GetWindowRect(hwnd, ctypes.byref(rect))
            u32.GetCursorPos(ctypes.byref(pt))
            width, start_h, start_y = rect.right - rect.left, rect.bottom - rect.top, pt.y
            scale = (u32.GetDpiForWindow(hwnd) or 96) / 96
            min_h = int(440 * scale)
            mi = MONITORINFO(); mi.cbSize = ctypes.sizeof(MONITORINFO)
            u32.GetMonitorInfoW(u32.MonitorFromWindow(hwnd, 2), ctypes.byref(mi))
            # stop at the bottom of the screen, but never shrink just because the drag started
            max_h = max(min_h, start_h, mi.rcWork.bottom - rect.top)
            flags = 0x0002 | 0x0004 | 0x0010 | 0x4000                 # no move, no z-order, no activate, async
            last = start_h
            while u32.GetAsyncKeyState(0x01) & 0x8000:                # until the mouse button is released
                u32.GetCursorPos(ctypes.byref(pt))
                h = int(max(min_h, min(max_h, start_h + pt.y - start_y)))
                if h != last:
                    u32.SetWindowPos(hwnd, None, 0, 0, width, h, flags)
                    last = h
                time.sleep(1 / 120)
        except Exception:
            log.warning("Resize failed: %s", traceback.format_exc())
        finally:
            self._resizing = False

    def set_on_top(self, on):
        self.set_layer("top" if on else "desktop")

    def set_layer(self, layer):
        """Where the widget lives: "top" (above all apps), "desktop" (behind apps, like a desktop widget)
        or "normal" (an ordinary window)."""
        self._layer = layer if layer in ("top", "desktop", "normal") else "desktop"
        self._fg = None                       # let the background task look again right away
        self._apply_layer()
        log.info("Window layer: %s", self._layer)

    def _apply_layer(self):
        """Set or clear "always on top" with a plain Win32 request that never waits for the window
        (pywebview's on_top waits on the window's thread, which could freeze 1.5.6)."""
        if sys.platform != "win32" or not self._hwnd:
            return
        try:
            u32 = win32()
            after = HWND_TOPMOST if self._layer == "top" else HWND_NOTOPMOST
            u32.SetWindowPos(self._hwnd, after, 0, 0, 0, 0, SWP_KEEP | SWP_ASYNC)
        except Exception:
            log.warning("Layer change failed: %s", traceback.format_exc())

    def _layer_loop(self):
        """Desktop mode: keep the widget behind other apps, and bring it back when the desktop is shown
        (for example with Win+D). Runs in the background a few times a second. Every window change it
        makes is posted without waiting, so it can never block the window."""
        import ctypes
        import time
        u32 = win32()
        name = ctypes.create_unicode_buffer(64)
        hwnd = self._hwnd
        while self._hwnd and u32.IsWindow(hwnd):
            try:
                if self._layer == "desktop" and not self._resizing:
                    fg = u32.GetForegroundWindow()
                    if fg and fg != hwnd:
                        u32.GetClassNameW(fg, name, 64)
                        on_desktop = name.value in ("WorkerW", "Progman")
                        if on_desktop and (u32.IsIconic(hwnd) or not u32.IsWindowVisible(hwnd)):
                            u32.ShowWindowAsync(hwnd, 4)                # SW_SHOWNOACTIVATE
                            self._fg = None
                        if fg != self._fg:                              # something new is in front
                            after = HWND_TOP if on_desktop else HWND_BOTTOM
                            u32.SetWindowPos(hwnd, after, 0, 0, 0, 0, SWP_KEEP | SWP_ASYNC)
                    self._fg = fg                                       # (your own clicks leave it alone)
                else:
                    self._fg = None
            except Exception:
                log.warning("Layer loop: %s", traceback.format_exc())
            time.sleep(0.25)

    def minimize(self):
        if self._window:
            self._window.minimize()

    def close(self):
        if self._window:
            self.remember_geometry()
            self._window.destroy()

    def remember_geometry(self):
        """Save height and position in unscaled units, so they come back the same size on the next start.

        pywebview reports the window in physical pixels but creates it from unscaled ones, so saving what it
        reports made the widget grow by the display scaling (e.g. 125%) on every restart (1.5.x and older)."""
        w = self._window
        try:
            self._data.setdefault("settings", {})["window"] = to_unscaled(
                {"x": w.x, "y": w.y, "h": w.height}, size_scale=self._size_scale(),
                pos_scale=float(getattr(w.native, "scale_factor", 1) or 1))
            core.save_data(self._data)
        except Exception:
            log.warning("Could not save the window size: %s", traceback.format_exc())

    def _size_scale(self):
        """Display scaling of the monitor the widget is on (1.0 at 100%, 1.25 at 125%, ...)."""
        if sys.platform != "win32" or not self._hwnd:
            return 1.0
        try:
            import ctypes
            from ctypes import wintypes as wt
            u32 = ctypes.windll.user32
            u32.GetDpiForWindow.argtypes = [wt.HWND]
            return (u32.GetDpiForWindow(self._hwnd) or 96) / 96
        except Exception:
            return 1.0

    # ---- backups ---------------------------------------------------------------------
    def export_backup(self):
        import webview
        name = f"DeskTodo backup {core.date.today().isoformat()}.json"
        path = self._window.create_file_dialog(webview.SAVE_DIALOG, save_filename=name,
                                              directory=os.path.join(os.path.expanduser("~"), "Documents"))
        if not path:
            return {"ok": False, "cancelled": True}
        path = path if isinstance(path, str) else path[0]
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=1, ensure_ascii=False)
            return {"ok": True, "path": path}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    def import_backup(self):
        import webview
        paths = self._window.create_file_dialog(webview.OPEN_DIALOG, file_types=("DeskTodo backup (*.json)",),
                                               directory=os.path.join(os.path.expanduser("~"), "Documents"))
        if not paths:
            return {"ok": False, "cancelled": True}
        try:
            with open(paths[0], "r", encoding="utf-8") as f:
                new = json.load(f)
            if not isinstance(new, dict) or "days" not in new or "notes" not in new:
                raise ValueError("That file isn't a DeskTodo backup.")
            new.setdefault("settings", {})
            core.upgrade_notes(new)
            return {"ok": True, "data": new}
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}

    # ---- diagnostics -----------------------------------------------------------------
    def log(self, message):
        log.warning("UI: %s", message)

    # ---- CI smoke test ---------------------------------------------------------------
    def smoke(self, info):
        """CI: the page loaded. On Windows also drag-resize for real, then check the window still responds."""
        def run():
            if sys.platform == "win32" and self._hwnd:
                time.sleep(0.8)
                info.update(self._smoke_startup_width())
                info.update(self._smoke_resize())
                info["ok"] = bool(info.get("ok") and info.get("resize_ok") and info.get("responsive")
                                  and info.get("layers_ok") and info.get("responsive_after_layers")
                                  and info.get("width_ok") and info.get("startup_width_ok"))
            out = os.path.join(tempfile.gettempdir(), "desktodo_smoke.json")
            with open(out, "w", encoding="utf-8") as f:
                json.dump(info, f)
            time.sleep(1.0)
            if self._window:
                self._window.destroy()
        import time
        threading.Thread(target=run, daemon=True).start()

    def _smoke_resize(self):
        import ctypes
        import time
        from ctypes import wintypes as wt
        u32 = ctypes.windll.user32
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
        rect = wt.RECT()
        u32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        # start from the top-left at a moderate height, so even a small test screen has room to grow
        scale = (u32.GetDpiForWindow(self._hwnd) or 96) / 96
        u32.SetWindowPos(self._hwnd, None, 20, 20, rect.right - rect.left, int(480 * scale), 0x0004 | 0x0010)
        time.sleep(0.4)
        u32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        before = rect.bottom - rect.top
        x, y = (rect.left + rect.right) // 2, rect.bottom + 5     # just below the window: clicks nothing in it
        u32.SetCursorPos(x, y)
        u32.mouse_event(0x0002, 0, 0, 0, 0)                       # left button down
        self.begin_resize()
        for step in range(1, 21):                                 # drag 120 px down over ~0.4 s
            u32.SetCursorPos(x, y + step * 6)
            time.sleep(0.02)
        time.sleep(0.2)
        u32.mouse_event(0x0004, 0, 0, 0, 0)                       # left button up
        time.sleep(0.4)
        u32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        after = rect.bottom - rect.top
        result = {}
        t = threading.Thread(target=lambda: result.update(js=self._window.evaluate_js("1 + 1")), daemon=True)
        t.start(); t.join(5)                                      # the page must still answer quickly
        info = {"height_before": before, "height_after": after, "resize_ok": after - before >= 60,
                "resize_finished": not self._resizing, "responsive": result.get("js") == 2}
        info.update(self._smoke_layers())
        info.update(self._smoke_width())
        return info

    def _smoke_startup_width(self):
        """CI opens the window 40% too wide (as Remote Desktop scaling did); by now it must be the designed width."""
        import ctypes
        from ctypes import wintypes as wt
        u32 = ctypes.windll.user32
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        scale = (u32.GetDpiForWindow(self._hwnd) or 96) / 96
        rect = wt.RECT()
        u32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        w = rect.right - rect.left
        return {"startup_width": w, "startup_width_ok": abs(w - DEFAULT_W * scale) <= 4}

    def _smoke_width(self):
        """Stretch the window wider, as Snap or a scaling change would; it must return to the designed width."""
        import ctypes
        import time
        from ctypes import wintypes as wt
        u32 = ctypes.windll.user32
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
        scale = (u32.GetDpiForWindow(self._hwnd) or 96) / 96
        rect = wt.RECT()
        u32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        stretched = int((rect.right - rect.left) * 1.4)
        u32.SetWindowPos(self._hwnd, None, 0, 0, stretched, rect.bottom - rect.top, 0x0002 | 0x0004 | 0x0010)
        time.sleep(2.0)
        u32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        after = rect.right - rect.left
        return {"width_stretched_to": stretched, "width_after": after, "width_target": round(DEFAULT_W * scale),
                "width_ok": abs(after - DEFAULT_W * scale) <= 4}

    def _smoke_layers(self):
        """Toggle the pin back and forth like a person would; the flag must follow and the page must answer."""
        import time
        seen, start = [], self._layer
        for layer in ("top", "desktop", "top", "normal", "desktop") * 2:
            threading.Thread(target=self.set_layer, args=(layer,), daemon=True).start()
            time.sleep(0.35)
            seen.append(is_topmost(self._hwnd) == (layer == "top"))
        self.set_layer(start)
        result = {}
        t = threading.Thread(target=lambda: result.update(js=self._window.evaluate_js("1 + 1")), daemon=True)
        t.start(); t.join(5)
        return {"layers_ok": all(seen), "layer_checks": seen, "responsive_after_layers": result.get("js") == 2}


HWND_TOP, HWND_BOTTOM, HWND_TOPMOST, HWND_NOTOPMOST = 0, 1, -1, -2
SWP_KEEP = 0x0001 | 0x0002 | 0x0010        # no size, no move, no activate
SWP_ASYNC = 0x4000                          # post the change; never wait for the window's thread
_u32 = None


def win32():
    """user32 with exact signatures, so 64-bit window handles and the special -1/-2 handles pass intact."""
    global _u32
    if _u32 is None:
        import ctypes
        from ctypes import wintypes as wt
        u32 = ctypes.WinDLL("user32", use_last_error=True)      # our own copy: no clashes with other code
        u32.SetWindowPos.argtypes = [wt.HWND, ctypes.c_ssize_t, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, wt.UINT]
        u32.SetWindowPos.restype = wt.BOOL
        u32.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
        u32.GetForegroundWindow.restype = wt.HWND
        u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.IsWindow.argtypes = u32.IsIconic.argtypes = u32.IsWindowVisible.argtypes = [wt.HWND]
        u32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
        u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        _u32 = u32
    return _u32


def is_topmost(hwnd):
    return bool(win32().GetWindowLongPtrW(hwnd, -20) & 0x8)     # GWL_EXSTYLE has WS_EX_TOPMOST


def to_unscaled(raw, size_scale, pos_scale):
    """Window geometry as pywebview reports it (physical pixels) -> what create_window expects."""
    return {"x": round(raw["x"] / pos_scale), "y": round(raw["y"] / pos_scale),
            "h": round(raw["h"] / size_scale), "v": 2}


def startup_scale():
    """pywebview's own factor for positions (the primary display's scaling), before any window exists."""
    if sys.platform != "win32":
        return 1.0
    try:
        import ctypes
        return (ctypes.windll.shcore.GetScaleFactorForDevice(0) or 100) / 100
    except Exception:
        return 1.0


def restore_geometry(geo, scale):
    """Saved geometry -> create_window size/position. The width is always the designed width (the widget
    only resizes in height). Sizes saved before version 2 were physical pixels: convert them once."""
    if not isinstance(geo, dict) or not isinstance(geo.get("h"), (int, float)):
        return {"width": DEFAULT_W, "height": DEFAULT_H}
    if geo.get("v") != 2:
        geo = to_unscaled({"x": geo.get("x", 0), "y": geo.get("y", 0), "h": geo["h"]}, scale, scale) | \
            ({} if "x" in geo else {"x": None})
    h = geo["h"]
    if not 300 <= h <= 4000:
        return {"width": DEFAULT_W, "height": DEFAULT_H}   # a broken saved size (e.g. saved while minimised)
    out = {"width": DEFAULT_W, "height": max(440, int(h))}
    if isinstance(geo.get("x"), (int, float)) and isinstance(geo.get("y"), (int, float)):
        out.update(x=int(geo["x"]), y=int(geo["y"]))
    return out


def on_shown(window, api):
    """Once the window exists: remember its handle (for resizing) and round its corners."""
    if sys.platform != "win32":
        return
    try:
        api._hwnd = int(window.native.Handle.ToInt64())
    except Exception:
        log.warning("Could not read the window handle: %s", traceback.format_exc())
    round_corners(window, api._hwnd)
    if api._hwnd:
        api._apply_layer()
        api._fix_width()          # in case the page already reported a wrong width
        threading.Thread(target=api._layer_loop, daemon=True).start()


def round_corners(window, hwnd=None):
    """Windows 11: ask the compositor for rounded, antialiased corners with a soft shadow."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = hwnd or int(window.native.Handle.ToInt64())
        pref = ctypes.c_int(2)  # DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
    except Exception:
        pass


def on_screen(geo):
    """Make sure a remembered position is still on a connected screen."""
    import webview
    try:
        for s in webview.screens:
            if s.x - 100 <= geo["x"] <= s.x + s.width - 120 and s.y - 20 <= geo["y"] <= s.y + s.height - 120:
                return True
    except Exception:
        return True
    return False


def webview2_installed():
    """True if the Edge WebView2 Runtime is registered (machine-wide or for this user)."""
    if sys.platform != "win32":
        return True
    import winreg
    client = "Microsoft\\EdgeUpdate\\Clients\\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    for root, path in ((winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\WOW6432Node\\" + client),
                       (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE\\" + client),
                       (winreg.HKEY_CURRENT_USER, "Software\\" + client)):
        try:
            with winreg.OpenKey(root, path) as key:
                version, _ = winreg.QueryValueEx(key, "pv")
                if version and version != "0.0.0.0":
                    return True
        except OSError:
            continue
    return False


def message_box(text, buttons=0x40):
    """Plain Windows message box (0x40 = OK with an info icon). Returns the button pressed."""
    if SMOKE or sys.platform != "win32":
        return 0
    try:
        import ctypes
        return ctypes.windll.user32.MessageBoxW(None, text, core.APP_NAME, buttons)
    except Exception:
        return 0


def explain_start_failure(exc):
    """Say what actually went wrong, instead of guessing."""
    if not webview2_installed():
        msg = ("DeskTodo needs the Microsoft Edge WebView2 Runtime, which is missing on this PC.\n\n"
               "Click OK to open Microsoft's download page, install the \"Evergreen\" runtime, "
               "then start DeskTodo again.")
        if message_box(msg, 0x41) == 1:  # OK / Cancel
            webbrowser.open(WEBVIEW2_URL)
        return
    if "0x80131515" in str(exc):  # .NET won't load files marked as downloaded
        message_box("Windows is blocking DeskTodo's files because they came from a downloaded zip.\n\n"
                    "Fix: right-click the DeskTodo zip > Properties > tick Unblock > OK, then unzip it "
                    "again and replace the DeskTodo folder.", 0x30)
        return
    message_box("DeskTodo couldn't open its window.\n\n"
                f"{type(exc).__name__}: {str(exc)[:300]}\n\n"
                "If another DeskTodo is still running, close it (Task Manager > DeskTodo > End task) "
                f"and start DeskTodo again.\n\nDetails were saved to:\n{LOG_FILE}", 0x30)


_instance_mutex = None


def already_running():
    """Allow one DeskTodo at a time. If one is open, bring its window to the front."""
    global _instance_mutex
    if sys.platform != "win32" or SMOKE:
        return False
    try:
        import ctypes
        k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
        _instance_mutex = k32.CreateMutexW(None, False, "Local\\DeskTodo.SingleInstance")
        if k32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
            return False
        hwnd = u32.FindWindowW(None, core.APP_NAME)
        if hwnd:
            u32.ShowWindow(hwnd, 9)  # SW_RESTORE
            u32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def main():
    if "--selftest" in sys.argv:
        sys.exit(0 if core.selftest() else 1)
    if already_running():
        log.info("Another DeskTodo is running; brought it to the front.")
        return
    try:
        run()
    except Exception as exc:
        log.error("Crashed: %s", traceback.format_exc())
        if SMOKE:
            with open(os.path.join(tempfile.gettempdir(), "desktodo_smoke.json"), "w", encoding="utf-8") as f:
                json.dump({"ok": False, "error": traceback.format_exc()}, f)
        explain_start_failure(exc)
        sys.exit(1)


def unblock_bundled_files():
    """Clear Windows' "downloaded from the internet" mark from the app's own DLLs.

    Files unzipped from a downloaded zip carry that mark unless the zip was unblocked first,
    and .NET then refuses to load them (FileLoadException, HRESULT 0x80131515)."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    cleared = 0
    for root, _dirs, files in os.walk(core.resource_dir()):
        for name in files:
            if name.lower().endswith((".dll", ".exe", ".pyd")):
                try:
                    os.remove(os.path.join(root, name) + ":Zone.Identifier")
                    cleared += 1
                except OSError:
                    pass  # no mark on this file
    if cleared:
        log.info("Cleared the downloaded-file mark from %d bundled files", cleared)


def run():
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
    unblock_bundled_files()

    import webview

    api = Api()
    settings = api._data.setdefault("settings", {})
    geo = settings.get("window") or {}
    dark = settings.get("theme", "dark") == "dark"
    scale = startup_scale()
    kwargs = restore_geometry(geo, scale)
    if SMOKE:
        kwargs["width"] = int(DEFAULT_W * 1.4)   # CI: start too wide, the width fix must correct it
    log.info("Starting DeskTodo; saved window: %s; display scale %.2f; opening at %s", geo, scale, kwargs)
    if "x" in kwargs and not on_screen({"x": kwargs["x"] * scale, "y": kwargs["y"] * scale}):
        kwargs.pop("x"); kwargs.pop("y")

    window = webview.create_window(
        core.APP_NAME,
        url=os.path.join(core.resource_dir(), "ui", "index.html"),
        js_api=api,
        frameless=True,
        easy_drag=False,
        min_size=(360, 440),
        on_top=False,                 # the layer is applied natively once the window is shown
        background_color="#0f0f0f" if dark else "#e8e8e6",
        text_select=True,
        **kwargs,
    )
    api._window = window
    window.events.shown += lambda: on_shown(window, api)
    window.events.closing += api.remember_geometry
    window.events.loaded += lambda: log.info("Page loaded with renderer: %s", getattr(webview, "renderer", "?"))
    if SMOKE:  # never hang a CI run: give up after 60 s and report why
        def give_up():
            out = os.path.join(tempfile.gettempdir(), "desktodo_smoke.json")
            if not os.path.exists(out):
                with open(out, "w", encoding="utf-8") as f:
                    json.dump({"ok": False, "error": "timeout", "renderer": getattr(webview, "renderer", "?")}, f)
            window.destroy()
        t = threading.Timer(60, give_up)
        t.daemon = True  # don't keep the app alive after its window closes
        t.start()
    # WebView2 only: the old Internet Explorer engine can't run this interface.
    gui = "edgechromium" if sys.platform == "win32" else None
    log.info("Starting DeskTodo %s (gui=%s)", core.APP_VERSION, gui)
    # Remove the browser cache older versions kept in the data folder: it could keep showing an old
    # interface after an update. (Tasks and notes live in data.json, which is never touched here.)
    import shutil
    shutil.rmtree(os.path.join(core.data_dir(), "EBWebView"), ignore_errors=True)
    # private_mode: WebView2 keeps no cache on disk, so every update shows its new interface right away.
    webview.start(gui=gui, private_mode=True, debug=SMOKE)


if __name__ == "__main__":
    main()
