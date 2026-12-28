"""Version and links shown in the GUI. The version is defined only here."""
import ctypes
from ctypes import wintypes
import os
import re
from urllib.parse import urlsplit
import webbrowser

APP_VERSION = '0.3.1'
STEAM_GUIDE_URL = 'https://steamcommunity.com/sharedfiles/filedetails/?id=3826929937'


def is_steam_community_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    # Comparing netloc also rules out ports, credentials and subdomains.
    return parts.scheme == 'https' and parts.netloc == 'steamcommunity.com'


def guide_id(url):
    """Published file ID of a guide URL. Any other URL, even with extra parameters, is rejected."""
    if is_steam_community_url(url):
        match = re.fullmatch(r'https://steamcommunity\.com/sharedfiles/filedetails/\?id=([1-9][0-9]{0,19})', url)
        if match:
            return match[1]
    raise ValueError('Nur HTTPS-Links zu Guides auf steamcommunity.com sind erlaubt.')


def signed_in_steam_pid():
    """Process ID the Steam client has registered, None if it is closed, signed out or not installed."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam\ActiveProcess') as key:
            pid, user = (winreg.QueryValueEx(key, name)[0] for name in ('pid', 'ActiveUser'))
    except OSError:
        return None
    return pid if pid and user else None


def process_path(pid):
    """Program file of a running process, None if it has ended or cannot be queried."""
    kernel32 = ctypes.WinDLL('kernel32')
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = wintypes.DWORD, wintypes.BOOL, wintypes.DWORD
    kernel32.GetExitCodeProcess.argtypes = wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)
    kernel32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD))
    kernel32.CloseHandle.argtypes = wintypes.HANDLE,
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        code, size = wintypes.DWORD(), wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(size.value)
        running = kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value == 259  # STILL_ACTIVE
        if running and kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return path.value
        return None
    finally:
        kernel32.CloseHandle(handle)


def protocol_program(protocol):
    """Program file Windows starts for a URL protocol, None if the protocol is not registered."""
    size = wintypes.DWORD(32768)
    path = ctypes.create_unicode_buffer(size.value)
    # ASSOCF_INIT_IGNOREUNKNOWN | ASSOCF_IS_PROTOCOL, ASSOCSTR_EXECUTABLE
    result = ctypes.WinDLL('shlwapi').AssocQueryStringW(0x1400, 2, protocol, 'open', path, ctypes.byref(size))
    return path.value if result == 0 and path.value else None


def steam_is_ready():
    """True if steam:// links go to a Steam client that is already running and signed in.

    Comparing the program files also covers a process ID that is left over from a crash and
    reused by another program, and a second Steam installation that the link would start.
    """
    try:
        pid = signed_in_steam_pid()
        running, handler = pid and process_path(pid), protocol_program('steam')
        return bool(running and handler and os.path.samefile(running, handler))
    except (OSError, ImportError, AttributeError):  # the last two: not on Windows
        return False


def open_steam_guide(url=STEAM_GUIDE_URL):
    """Open the guide in the running Steam client, otherwise in the default browser.

    Steam does not report whether it shows the page. Only a rejected call leads to the browser.
    Rating the guide is left to the user.
    """
    steam_url = 'steam://url/CommunityFilePage/' + guide_id(url)
    if steam_is_ready():
        try:
            os.startfile(steam_url)
            return True
        except OSError:
            pass
    return webbrowser.open(url)
