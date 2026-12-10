"""Display and mouse settings that decide whether the model's mouse hits what it aims at.

Lumine 2 was trained on games at 1920 x 1080, 100 % display scaling and with
pointer acceleration off. Its mouse actions are relative movements in pixels:
at another resolution or scaling they come out too long or too short, and
with acceleration on, fast movements overshoot. These checks find such
settings so that the page can tell the user what to change.

Facts are gathered per platform (user32 on Windows; X11/XWayland, KWin and
GNOME settings on Linux) and judged by evaluate(), which the tests drive.
"""

import ast
import ctypes
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import time

from lumine2_panel import desktop

TRAINED_SIZE = (1920, 1080)
# The client's virtual mouse, as KWin lists it (lumine2_client/env/linux_input.py).
VIRTUAL_MOUSE_NAME = "Lumine2 virtual input"
VIRTUAL_MOUSE_VENDOR, VIRTUAL_MOUSE_PRODUCT = 0x4C32, 0x0001
TOOL_SECONDS = 5
WINDOWED_SLACK = 0.97  # a window this much smaller than its monitor does not fill it
WINDOWS_DEFAULT_MOUSE_SPEED = 10


# --- Judging ------------------------------------------------------------------------

def evaluate(facts):
    """Checks from gathered facts.

    `facts`: {"monitor": {name, width, height, scale, area} or None,
              "window": {x, y, width, height} or None (area and window in the same units),
              "mouse": {kind, flat, speed, fixable}}.
    Each check is {"code", "level" ("warn" or "info"), "details", "fix"}; no check
    means the setting is fine. `code` names the page's text ("display.<code>").
    """
    checks = []
    monitor, window, mouse = facts.get("monitor"), facts.get("window"), facts.get("mouse") or {}
    if monitor:
        name = monitor.get("name") or "?"
        size = (monitor.get("width"), monitor.get("height"))
        if all(size) and size != TRAINED_SIZE:
            checks.append(_check("resolution", "warn", monitor=name, width=size[0], height=size[1]))
        scale = monitor.get("scale")
        if scale is not None and abs(scale - 1) > 0.01:
            checks.append(_check("scaling", "warn", monitor=name, percent=round(scale * 100)))
        area = monitor.get("area")
        if window and area and (window["width"] < area[2] * WINDOWED_SLACK
                                or window["height"] < area[3] * WINDOWED_SLACK):
            checks.append(_check("windowed", "warn", width=window["width"],
                                 height=window["height"], monitor_width=area[2],
                                 monitor_height=area[3]))
    elif facts.get("window_unknown"):
        checks.append(_check("no_window", "info"))
    kind = mouse.get("kind", "unknown")
    if kind == "unknown":
        checks.append(_check("acceleration_unknown", "info"))
    elif mouse.get("flat") is False or (mouse.get("speed") not in (None, 0)
                                        and kind != "windows"):
        checks.append(_check(f"acceleration_{kind}", "warn",
                             fix="acceleration" if mouse.get("fixable") else None))
    if kind == "windows" and mouse.get("speed") not in (None, WINDOWS_DEFAULT_MOUSE_SPEED):
        checks.append(_check("mouse_speed_windows", "warn", speed=mouse["speed"]))
    return checks


def _check(code, level, fix=None, **details):
    return {"code": code, "level": level, "details": details, "fix": fix}


def monitor_of(window, monitors):
    """The monitor (name, x, y, width, height) holding the window's center, or None."""
    center_x = window["x"] + window["width"] // 2
    center_y = window["y"] + window["height"] // 2
    for monitor in monitors:
        _, x, y, width, height = monitor
        if x <= center_x < x + width and y <= center_y < y + height:
            return monitor
    return None


def check(window=None):
    """The display and mouse checks for a game window (an id from desktop.list_windows)."""
    facts = _windows_facts(window) if sys.platform == "win32" else _linux_facts(window)
    return {"checks": evaluate(facts)}


# --- Linux ----------------------------------------------------------------------------

def _wayland():
    return bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE") == "wayland"


def _desktop_name():
    return os.environ.get("XDG_CURRENT_DESKTOP", "").upper()


def _run(command, timeout=TOOL_SECONDS):
    """A tool's output, or None if it is missing or fails."""
    if shutil.which(command[0]) is None:
        return None
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                                timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _gdbus_string(output):
    """The string in gdbus' answer "('text',)"."""
    try:
        value = ast.literal_eval(output.strip())
    except (ValueError, SyntaxError):
        return None
    return value[0] if isinstance(value, tuple) and value and isinstance(value[0], str) else None


def kwin_screens(text):
    """{name: (logical width, logical height, scale)} from KWin's support information.

    The block looks like "Screen 0:\\n---------\\nName: DP-3\\n...Geometry: 0,0,3440x1440
    \\n...Scale: 1.5"; its labels are not translated.
    """
    screens = {}
    for block in re.split(r"^Screen \d+:\s*$", text, flags=re.MULTILINE)[1:]:
        name = re.search(r"^Name: (.+)$", block, re.MULTILINE)
        geometry = re.search(r"^Geometry: -?\d+,-?\d+,(\d+)x(\d+)$", block, re.MULTILINE)
        scale = re.search(r"^Scale: ([\d.]+)$", block, re.MULTILINE)
        if name and geometry:
            screens[name[1].strip()] = (int(geometry[1]), int(geometry[2]),
                                        float(scale[1]) if scale else 1.0)
    return screens


def _kwin_support_information():
    for command in (["qdbus6", "org.kde.KWin", "/KWin", "supportInformation"],
                    ["qdbus", "org.kde.KWin", "/KWin", "supportInformation"]):
        output = _run(command)
        if output:
            return output
    output = _run(["gdbus", "call", "--session", "--dest", "org.kde.KWin", "--object-path",
                   "/KWin", "--method", "org.kde.KWin.supportInformation"])
    return _gdbus_string(output) if output else None


def kde_mouse_settings(config_home=None):
    """(flat, speed) for the client's virtual mouse, as KWin keeps it in kcminputrc.

    KWin remembers settings per device ([Libinput][vendor][product][name]); a
    device without an entry gets libinput's default, the adaptive profile.
    """
    base = Path(config_home or os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    group = (f"[Libinput][{VIRTUAL_MOUSE_VENDOR}][{VIRTUAL_MOUSE_PRODUCT}]"
             f"[{VIRTUAL_MOUSE_NAME}]")
    values, inside = {}, False
    try:
        lines = (base / "kcminputrc").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        line = line.strip()
        if line.startswith("["):
            inside = line == group
        elif inside and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    profile = values.get("PointerAccelerationProfile")
    try:
        speed = float(values.get("PointerAcceleration", "0"))
    except ValueError:
        speed = 0.0
    return profile == "1", speed  # 1 = flat, 2 = adaptive (libinput's flags)


# Desktops whose mouse settings live in GSettings: (XDG_CURRENT_DESKTOP part, kind, schema).
# Both apply to every mouse, so the panel only says where to change them.
GSETTINGS_MOUSE = (("GNOME", "gnome", "org.gnome.desktop.peripherals.mouse"),
                   ("CINNAMON", "cinnamon", "org.cinnamon.desktop.peripherals.mouse"))


def _gsettings_mouse_settings(schema):
    profile = _run(["gsettings", "get", schema, "accel-profile"])
    if profile is None:
        return None
    speed = _run(["gsettings", "get", schema, "speed"])
    try:
        speed = float(speed) if speed is not None else 0.0
    except ValueError:
        speed = 0.0
    return profile.strip().strip("'") == "flat", speed


def _linux_mouse():
    name = _desktop_name()
    if "KDE" in name and _wayland():
        flat, speed = kde_mouse_settings()
        return {"kind": "kde", "flat": flat, "speed": speed,
                "fixable": shutil.which("gdbus") is not None and os.access("/dev/uinput", os.W_OK)}
    for part, kind, schema in GSETTINGS_MOUSE:
        if part in name:
            settings = _gsettings_mouse_settings(schema)
            if settings is not None:
                return {"kind": kind, "flat": settings[0], "speed": settings[1], "fixable": False}
    return {"kind": "unknown"}


def _x11_window_and_monitors(window):
    """(window {x, y, width, height}, [(name, x, y, width, height)]) in X11 coordinates."""
    name = os.environ.get("DISPLAY")
    if not name:
        return None, []
    with desktop._x_lock:
        lib = desktop._xlib()
        display = lib.XOpenDisplay(name.encode())
        if not display:
            return None, []
        try:
            return _x11_geometry(lib, display, window), _x11_monitors(lib, display)
        finally:
            lib.XCloseDisplay(display)


def _x11_geometry(lib, display, window):
    if not window:
        return None
    lib.XGetGeometry.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)] + \
        [ctypes.POINTER(ctypes.c_int)] * 2 + [ctypes.POINTER(ctypes.c_uint)] * 4
    lib.XTranslateCoordinates.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                                          ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int),
                                          ctypes.POINTER(ctypes.c_int),
                                          ctypes.POINTER(ctypes.c_ulong)]
    root, child = ctypes.c_ulong(), ctypes.c_ulong()
    x, y, left, top = ctypes.c_int(), ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
    width, height, border, depth = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
    desktop._x_error[0] = 0
    if not lib.XGetGeometry(display, window, ctypes.byref(root), ctypes.byref(x), ctypes.byref(y),
                            ctypes.byref(width), ctypes.byref(height), ctypes.byref(border),
                            ctypes.byref(depth)) or desktop._x_error[0]:
        return None
    lib.XTranslateCoordinates(display, window, root.value, 0, 0, ctypes.byref(left),
                              ctypes.byref(top), ctypes.byref(child))
    if desktop._x_error[0]:
        return None
    return {"x": left.value, "y": top.value, "width": width.value, "height": height.value}


class _XRRMonitorInfo(ctypes.Structure):
    _fields_ = [("name", ctypes.c_ulong), ("primary", ctypes.c_int), ("automatic", ctypes.c_int),
                ("noutput", ctypes.c_int), ("x", ctypes.c_int), ("y", ctypes.c_int),
                ("width", ctypes.c_int), ("height", ctypes.c_int), ("mwidth", ctypes.c_int),
                ("mheight", ctypes.c_int), ("outputs", ctypes.c_void_p)]


def _x11_monitors(lib, display):
    try:
        randr = ctypes.CDLL("libXrandr.so.2")
    except OSError:
        return []
    randr.XRRGetMonitors.restype = ctypes.POINTER(_XRRMonitorInfo)
    randr.XRRGetMonitors.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int,
                                     ctypes.POINTER(ctypes.c_int)]
    randr.XRRFreeMonitors.argtypes = [ctypes.POINTER(_XRRMonitorInfo)]
    lib.XGetAtomName.restype = ctypes.c_void_p
    lib.XGetAtomName.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    count = ctypes.c_int()
    found = randr.XRRGetMonitors(display, lib.XDefaultRootWindow(display), True, ctypes.byref(count))
    if not found:
        return []
    monitors = []
    try:
        for index in range(count.value):
            info = found[index]
            name_pointer = lib.XGetAtomName(display, info.name) if info.name else None
            name = ""
            if name_pointer:
                name = ctypes.string_at(name_pointer).decode("utf-8", "replace")
                lib.XFree(name_pointer)
            monitors.append((name, info.x, info.y, info.width, info.height))
    finally:
        randr.XRRFreeMonitors(found)
    return monitors


def _linux_facts(window):
    facts = {"mouse": _linux_mouse(), "monitor": None, "window": None,
             "window_unknown": not window}
    if not window:
        return facts
    try:
        geometry, monitors = _x11_window_and_monitors(window)
    except OSError:
        geometry, monitors = None, []
    if geometry is None:
        facts["window_unknown"] = True
        return facts
    found = monitor_of(geometry, monitors)
    if found is None:
        return facts
    name, x, y, width, height = found
    monitor = {"name": name, "width": width, "height": height, "scale": None,
               "area": (x, y, width, height)}
    if "KDE" in _desktop_name() and _wayland():
        # X11 shows XWayland's view of the monitor; KWin knows its mode and scaling.
        information = _kwin_support_information()
        screen = kwin_screens(information).get(name) if information else None
        if screen:
            logical_width, logical_height, scale = screen
            monitor.update(width=round(logical_width * scale), height=round(logical_height * scale),
                           scale=scale)
    facts.update(window=geometry, monitor=monitor)
    return facts


# --- Fixing KDE's acceleration for the client's virtual mouse ----------------------

_UI_DEV_CREATE, _UI_DEV_DESTROY = 0x5501, 0x5502
_UI_SET_EVBIT, _UI_SET_KEYBIT, _UI_SET_RELBIT = 0x40045564, 0x40045565, 0x40045566
_SETUP = struct.Struct("HHHH80sI")  # struct uinput_setup
_UI_DEV_SETUP = 0x405C5503
_EV_KEY, _EV_REL, _BTN_LEFT, _REL_X, _REL_Y = 0x01, 0x02, 0x110, 0x00, 0x01


def _kwin_input_devices():
    output = _run(["gdbus", "call", "--session", "--dest", "org.kde.KWin", "--object-path",
                   "/org/kde/KWin/InputDevice", "--method", "org.freedesktop.DBus.Properties.Get",
                   "org.kde.KWin.InputDeviceManager", "devicesSysNames"])
    return re.findall(r"'(event\d+)'", output or "")


def _kwin_device_property(device, name, value=None):
    path = f"/org/kde/KWin/InputDevice/{device}"
    base = ["gdbus", "call", "--session", "--dest", "org.kde.KWin", "--object-path", path,
            "--method"]
    if value is None:
        return _run(base + ["org.freedesktop.DBus.Properties.Get", "org.kde.KWin.InputDevice",
                            name])
    return _run(base + ["org.freedesktop.DBus.Properties.Set", "org.kde.KWin.InputDevice",
                        name, value])


def fix_kde_acceleration(wait_seconds=5.0):
    """Turn pointer acceleration off for the client's virtual mouse; KWin keeps the setting.

    KWin only takes settings for devices it sees, and the client's device exists
    only during a run. So a device with the same name and ids is created for a
    moment, and KWin is told the setting for it, which it stores in kcminputrc
    and applies to the client's device from then on. Returns None, or why not.
    """
    if shutil.which("gdbus") is None:
        return "gdbus is not installed"
    import fcntl

    try:
        descriptor = os.open("/dev/uinput", os.O_WRONLY)
    except OSError as exc:
        return f"/dev/uinput: {exc.strerror or exc}"
    try:
        fcntl.ioctl(descriptor, _UI_SET_EVBIT, _EV_KEY)
        fcntl.ioctl(descriptor, _UI_SET_KEYBIT, _BTN_LEFT)
        fcntl.ioctl(descriptor, _UI_SET_EVBIT, _EV_REL)
        for code in (_REL_X, _REL_Y):
            fcntl.ioctl(descriptor, _UI_SET_RELBIT, code)
        fcntl.ioctl(descriptor, _UI_DEV_SETUP,
                    _SETUP.pack(0x06, VIRTUAL_MOUSE_VENDOR, VIRTUAL_MOUSE_PRODUCT, 1,
                                VIRTUAL_MOUSE_NAME.encode(), 0))
        fcntl.ioctl(descriptor, _UI_DEV_CREATE)
        try:
            deadline = time.monotonic() + wait_seconds
            while True:
                device = next((device for device in _kwin_input_devices()
                               if VIRTUAL_MOUSE_NAME in (_kwin_device_property(device, "name")
                                                         or "")), None)
                if device or time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
            if device is None:
                return "KWin did not list the virtual mouse"
            _kwin_device_property(device, "pointerAccelerationProfileFlat", "<true>")
            _kwin_device_property(device, "pointerAcceleration", "<0.0>")
            answer = _kwin_device_property(device, "pointerAccelerationProfileFlat") or ""
            if "true" not in answer:
                return "KWin did not take the setting"
        finally:
            fcntl.ioctl(descriptor, _UI_DEV_DESTROY)
    except OSError as exc:
        return f"/dev/uinput: {exc.strerror or exc}"
    finally:
        os.close(descriptor)
    return None


def fix(code):
    """Apply the fix of a check; None, or why it failed."""
    if code == "acceleration" and sys.platform != "win32" and "KDE" in _desktop_name():
        return fix_kde_acceleration()
    return "this setting cannot be changed from the panel"


# --- Windows --------------------------------------------------------------------------

def _windows_facts(window):
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    facts = {"mouse": _windows_mouse(user32), "monitor": None, "window": None,
             "window_unknown": not window}
    if not window:
        return facts
    user32.IsWindow.argtypes = [wintypes.HWND]
    if not user32.IsWindow(wintypes.HWND(window)):
        facts["window_unknown"] = True
        return facts
    # Measure in physical pixels whatever this process' own DPI awareness is.
    set_context = getattr(user32, "SetThreadDpiAwarenessContext", None)
    previous = None
    if set_context is not None:
        set_context.restype = ctypes.c_void_p
        set_context.argtypes = [ctypes.c_void_p]
        previous = set_context(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    try:
        facts.update(_windows_monitor(user32, window))
    finally:
        if set_context is not None and previous:
            set_context(ctypes.c_void_p(previous))
    return facts


def _windows_structures():
    """MONITORINFOEXW and DEVMODEW (the display variant); defined on first use on Windows."""
    from ctypes import wintypes as w

    class MonitorInfo(ctypes.Structure):
        _fields_ = [("cbSize", w.DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT),
                    ("dwFlags", w.DWORD), ("szDevice", ctypes.c_wchar * 32)]

    class DevMode(ctypes.Structure):
        _fields_ = [("dmDeviceName", ctypes.c_wchar * 32), ("dmSpecVersion", w.WORD),
                    ("dmDriverVersion", w.WORD), ("dmSize", w.WORD), ("dmDriverExtra", w.WORD),
                    ("dmFields", w.DWORD), ("dmPositionX", ctypes.c_long),
                    ("dmPositionY", ctypes.c_long), ("dmDisplayOrientation", w.DWORD),
                    ("dmDisplayFixedOutput", w.DWORD), ("dmColor", ctypes.c_short),
                    ("dmDuplex", ctypes.c_short), ("dmYResolution", ctypes.c_short),
                    ("dmTTOption", ctypes.c_short), ("dmCollate", ctypes.c_short),
                    ("dmFormName", ctypes.c_wchar * 32), ("dmLogPixels", w.WORD),
                    ("dmBitsPerPel", w.DWORD), ("dmPelsWidth", w.DWORD),
                    ("dmPelsHeight", w.DWORD), ("dmDisplayFlags", w.DWORD),
                    ("dmDisplayFrequency", w.DWORD), ("dmICMMethod", w.DWORD),
                    ("dmICMIntent", w.DWORD), ("dmMediaType", w.DWORD),
                    ("dmDitherType", w.DWORD), ("dmReserved1", w.DWORD),
                    ("dmReserved2", w.DWORD), ("dmPanningWidth", w.DWORD),
                    ("dmPanningHeight", w.DWORD)]

    return MonitorInfo, DevMode


def _windows_monitor(user32, window):
    from ctypes import wintypes

    _MonitorInfo, _DevMode = _windows_structures()
    hwnd = wintypes.HWND(window)
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
    user32.EnumDisplaySettingsW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                            ctypes.POINTER(_DevMode)]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    handle = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
    info = _MonitorInfo()
    info.cbSize = ctypes.sizeof(_MonitorInfo)
    if not handle or not user32.GetMonitorInfoW(handle, ctypes.byref(info)):
        return {"window_unknown": True}
    rect = info.rcMonitor
    area = (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
    mode = _DevMode()
    mode.dmSize = ctypes.sizeof(_DevMode)
    width, height = area[2], area[3]
    if user32.EnumDisplaySettingsW(info.szDevice, 0xFFFFFFFF, ctypes.byref(mode)):  # CURRENT
        width, height = mode.dmPelsWidth, mode.dmPelsHeight
    scale = None
    try:
        shcore = ctypes.WinDLL("shcore")
        dpi_x, dpi_y = wintypes.UINT(), wintypes.UINT()
        shcore.GetDpiForMonitor.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                            ctypes.POINTER(wintypes.UINT),
                                            ctypes.POINTER(wintypes.UINT)]
        if shcore.GetDpiForMonitor(handle, 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)) == 0:
            scale = dpi_x.value / 96
    except (OSError, AttributeError):
        scale = None
    client, corner = wintypes.RECT(), wintypes.POINT(0, 0)
    geometry = None
    if user32.GetClientRect(hwnd, ctypes.byref(client)) and \
            user32.ClientToScreen(hwnd, ctypes.byref(corner)):
        geometry = {"x": corner.x, "y": corner.y, "width": client.right - client.left,
                    "height": client.bottom - client.top}
    name = info.szDevice.removeprefix("\\\\.\\")
    return {"monitor": {"name": name, "width": width, "height": height, "scale": scale,
                        "area": area},
            "window": geometry}


def _windows_mouse(user32):
    from ctypes import wintypes

    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                                             wintypes.UINT]
    values, speed = (ctypes.c_int * 3)(), ctypes.c_int()
    flat = speed_value = None
    if user32.SystemParametersInfoW(0x0003, 0, values, 0):  # SPI_GETMOUSE
        flat = values[2] == 0  # "Enhance pointer precision" off
    if user32.SystemParametersInfoW(0x0070, 0, ctypes.byref(speed), 0):  # SPI_GETMOUSESPEED
        speed_value = speed.value
    return {"kind": "windows", "flat": flat, "speed": speed_value, "fixable": False}
