"""The desktop around the panel: the open windows, the game's focus and the client's stop hotkey.

Only the standard library is used. Windows is reached through user32, an X11
or XWayland server through libX11. A native Wayland window cannot be listed;
that is the same limit the Lumine 2 client has for following a window.
"""

import ctypes
import os
import re
import shutil
import subprocess
import sys
import threading
import time


def list_windows():
    """Describe the windows an operator could pick as the game, topmost first.

    Each entry has the window handle ("id"), its title, its class (X11 only)
    and the owning process (pid and executable name, where the window names
    one). Raises RuntimeError where the windows cannot be listed at all.
    """
    windows = _windows_windows() if sys.platform == "win32" else _x11_windows()
    own = os.getpid()
    return [window for window in windows if window["pid"] != own]


def press_stop_hotkey(hold_seconds=0.25):
    """Press Ctrl+F12, the client's stop hotkey, as a keyboard would (Windows).

    This stops a client that cannot be stopped through its standard input. The
    client looks at the keyboard state every 10 ms, so a short press is seen.
    """
    if sys.platform != "win32":
        raise RuntimeError("The stop hotkey can only be pressed on Windows")
    user32 = ctypes.WinDLL("user32")
    control, f12, key_up = 0x11, 0x7B, 0x0002
    user32.keybd_event(control, 0, 0, 0)
    user32.keybd_event(f12, 0, 0, 0)
    time.sleep(hold_seconds)
    user32.keybd_event(f12, 0, key_up, 0)
    user32.keybd_event(control, 0, key_up, 0)


def bring_to_front(window, wait_seconds=1.0):
    """Bring the game window to the front for the client the panel just started (Windows).

    Windows lets only the program the user is working in move another window to
    the front. After a click on Start that is the browser showing the panel, not
    the client: its own attempt is refused and the run fails unless the user
    switches to the game in time. Returns True when the window is in front.
    """
    if sys.platform != "win32":
        return False
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, arguments in (("IsWindow", [wintypes.HWND]), ("IsIconic", [wintypes.HWND]),
                            ("ShowWindow", [wintypes.HWND, ctypes.c_int]),
                            ("BringWindowToTop", [wintypes.HWND]),
                            ("SetForegroundWindow", [wintypes.HWND]),
                            ("GetWindowThreadProcessId",
                             [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]),
                            ("AttachThreadInput", [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]),
                            ("GetWindowRect", [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]),
                            ("SetCursorPos", [ctypes.c_int, ctypes.c_int])):
        getattr(user32, name).argtypes = arguments
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = wintypes.HWND(window)
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE

    def in_front():
        deadline = time.monotonic() + wait_seconds
        while True:
            if (user32.GetForegroundWindow() or 0) == window:
                # The click on Start left the pointer over the panel. The model moves
                # the pointer relative to where it is and clicks there, so in a game
                # that does not capture the mouse its first click would land on the
                # panel (on Stop, even). Start from the middle of the game instead.
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    user32.SetCursorPos((rect.left + rect.right) // 2,
                                        (rect.top + rect.bottom) // 2)
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    # First try: share the input state of the window in front, which carries its right
    # to change the foreground. No input is sent to any window.
    front = user32.GetForegroundWindow()
    front_thread = user32.GetWindowThreadProcessId(front, None) if front else 0
    own_thread = kernel32.GetCurrentThreadId()
    attached = bool(front_thread and front_thread != own_thread
                    and user32.AttachThreadInput(own_thread, front_thread, True))
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(own_thread, front_thread, False)
    if in_front():
        return True
    # Second try: a tap of Alt counts as input to this process, after which Windows
    # accepts the request.
    alt, key_up = 0x12, 0x0002
    user32.keybd_event(alt, 0, 0, 0)
    user32.keybd_event(alt, 0, key_up, 0)
    user32.SetForegroundWindow(hwnd)
    return in_front()


def folder_dialog_command(title, *, which=None):
    """The command that shows this desktop's own folder dialog, or None if there is none."""
    if sys.platform == "win32":
        script = ("Add-Type -AssemblyName System.Windows.Forms; "
                  "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                  "$dialog = New-Object System.Windows.Forms.FolderBrowserDialog; "
                  "$dialog.Description = $env:LUMINE2_PANEL_DIALOG_TITLE; "
                  "$dialog.ShowNewFolderButton = $false; "
                  "$owner = New-Object System.Windows.Forms.Form -Property @{TopMost = $true}; "
                  "if ($dialog.ShowDialog($owner) -eq 'OK') { $dialog.SelectedPath }")
        return ["powershell.exe", "-NoProfile", "-STA", "-Command", script]
    which = which or shutil.which
    if which("kdialog"):
        return ["kdialog", "--title", title, "--getexistingdirectory", os.path.expanduser("~")]
    if which("zenity"):
        return ["zenity", "--file-selection", "--directory", "--title", title]
    return None


def choose_folder(title, timeout=600):
    """Let the operator pick a folder in the desktop's own dialog.

    Returns the path, "" if the dialog was cancelled, or None where no dialog
    can be shown (the page then keeps to its text field).
    """
    command = folder_dialog_command(title)
    if command is None:
        return None
    try:
        result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace",
                                timeout=timeout, stdin=subprocess.DEVNULL,
                                env={**os.environ, "LUMINE2_PANEL_DIALOG_TITLE": title})
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = result.stdout.strip().splitlines()
    return lines[-1].strip() if result.returncode == 0 and lines else ""


# --- Windows ---------------------------------------------------------------

_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x80
_DWMWA_CLOAKED = 14
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _windows_windows():
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    try:
        get_attribute = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
        get_attribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        get_attribute.restype = ctypes.c_long  # HRESULT
    except (AttributeError, OSError):
        get_attribute = None

    def cloaked(hwnd):
        # A suspended Store app or a window on another virtual desktop still
        # reports itself visible, but cannot be brought to the front.
        if get_attribute is None:
            return False
        value = wintypes.DWORD(0)
        result = get_attribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value))
        return result == 0 and bool(value.value)

    def title(hwnd):
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value

    def process_name(pid):
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""  # a process of another user, or one that just ended
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
            return re.split(r"[\\/]", buffer.value)[-1]
        finally:
            kernel32.CloseHandle(handle)

    windows = []

    @callback_type
    def collect(hwnd, _):
        text = title(hwnd) if user32.IsWindowVisible(hwnd) else ""
        # Tool windows (floating palettes, tray helpers) are not on the taskbar.
        if (text and not user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW
                and not cloaked(hwnd)):
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            windows.append({"id": int(hwnd), "title": text, "wm_class": "",
                            "pid": pid.value or None,
                            "process": process_name(pid.value) if pid.value else ""})
        return True

    user32.EnumWindows(collect, 0)
    return windows


# --- X11 and XWayland --------------------------------------------------------

class _XErrorEvent(ctypes.Structure):
    _fields_ = [("type", ctypes.c_int), ("display", ctypes.c_void_p),
                ("resourceid", ctypes.c_ulong), ("serial", ctypes.c_ulong),
                ("error_code", ctypes.c_ubyte), ("request_code", ctypes.c_ubyte),
                ("minor_code", ctypes.c_ubyte)]


_X_ERROR_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_XErrorEvent))
_x_lock = threading.Lock()  # one listing at a time: the error flag below is shared
_x_error = [0]
_x_library = None


@_X_ERROR_HANDLER
def _on_x_error(_display, event):
    # Xlib's own handler ends the process, e.g. for a window that just closed.
    _x_error[0] = event.contents.error_code
    return 0


def _xlib():
    global _x_library
    if _x_library is None:
        lib = ctypes.CDLL("libX11.so.6")
        pointer, window, atom = ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong
        ulong_p = ctypes.POINTER(ctypes.c_ulong)
        for name, restype, argtypes in (
            ("XInitThreads", ctypes.c_int, []),
            ("XSetErrorHandler", ctypes.c_void_p, [_X_ERROR_HANDLER]),
            ("XOpenDisplay", pointer, [ctypes.c_char_p]),
            ("XCloseDisplay", ctypes.c_int, [pointer]),
            ("XDefaultRootWindow", window, [pointer]),
            ("XInternAtom", atom, [pointer, ctypes.c_char_p, ctypes.c_int]),
            ("XGetWindowProperty", ctypes.c_int,
             [pointer, window, atom, ctypes.c_long, ctypes.c_long, ctypes.c_int, atom,
              ulong_p, ctypes.POINTER(ctypes.c_int), ulong_p, ulong_p,
              ctypes.POINTER(ctypes.c_void_p)]),
            ("XFree", ctypes.c_int, [pointer]),
        ):
            function = getattr(lib, name)
            function.restype, function.argtypes = restype, argtypes
        lib.XInitThreads()
        lib.XSetErrorHandler(_on_x_error)
        _x_library = lib
    return _x_library


def _x_property(lib, display, window, name):
    """A 32-bit property as a list, an 8-bit one as bytes, anything else as None."""
    actual_type, actual_format = ctypes.c_ulong(), ctypes.c_int()
    count, remaining = ctypes.c_ulong(), ctypes.c_ulong()
    data = ctypes.c_void_p()
    _x_error[0] = 0
    status = lib.XGetWindowProperty(
        display, window, lib.XInternAtom(display, name.encode(), False), 0, 4096, False, 0,
        ctypes.byref(actual_type), ctypes.byref(actual_format),
        ctypes.byref(count), ctypes.byref(remaining), ctypes.byref(data))
    try:
        if status != 0 or _x_error[0] or not data.value or not count.value:
            return None
        if actual_format.value == 32:  # Xlib widens 32-bit items to C long
            return list((ctypes.c_ulong * count.value).from_address(data.value))
        if actual_format.value == 8:
            return ctypes.string_at(data.value, count.value)
        return None
    finally:
        if data.value:
            lib.XFree(data)


def _x11_windows():
    name = os.environ.get("DISPLAY")
    if not name:
        raise RuntimeError("No X server is reachable (DISPLAY is not set), so open windows "
                           "cannot be listed")
    with _x_lock:
        try:
            lib = _xlib()
        except OSError as exc:
            raise RuntimeError(f"libX11 is not available, so open windows cannot be listed: "
                               f"{exc}") from None
        display = lib.XOpenDisplay(name.encode())
        if not display:
            raise RuntimeError(f"The X server {name} does not answer, so open windows cannot "
                               f"be listed")
        try:
            def numbers(window, prop):
                value = _x_property(lib, display, window, prop)
                return value if isinstance(value, list) else []

            def text(window, *properties):
                for prop, encoding in properties:
                    value = _x_property(lib, display, window, prop)
                    if isinstance(value, bytes):
                        return value.decode(encoding, "replace")
                return ""

            root = lib.XDefaultRootWindow(display)
            stacked = (numbers(root, "_NET_CLIENT_LIST_STACKING")[::-1]
                       or numbers(root, "_NET_CLIENT_LIST"))
            windows = []
            for window in stacked:
                title = text(window, ("_NET_WM_NAME", "utf-8"), ("WM_NAME", "latin-1"))
                classes = [part for part in text(window, ("WM_CLASS", "latin-1")).split("\0")
                           if part]
                if not (title or classes):
                    continue
                pid = (numbers(window, "_NET_WM_PID") or [None])[0]
                windows.append({"id": int(window), "title": title,
                                "wm_class": classes[-1] if classes else "",
                                "pid": pid, "process": process_label(pid)})
            return windows
        finally:
            lib.XCloseDisplay(display)


def process_label(pid, proc="/proc"):
    """The executable name of a Linux process; for Wine/Proton, its Windows executable."""
    if not pid:
        return ""
    try:
        with open(f"{proc}/{pid}/comm", encoding="utf-8", errors="replace") as stream:
            name = stream.read().strip()
        with open(f"{proc}/{pid}/cmdline", "rb") as stream:
            first = stream.read().split(b"\0")[0].decode("utf-8", "replace")
    except OSError:
        return ""
    executable = re.split(r"[\\/]", first)[-1] if first else ""
    if executable.casefold().endswith(".exe"):
        return executable
    # The kernel cuts process names to 15 characters; the command line has the rest.
    if len(name) == 15 and executable.startswith(name):
        return executable
    return name
