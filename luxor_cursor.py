"""Hash-verified gameplay cursor fix (visique_cursor.dll) and luxor.ini settings.

The DLL is registered as GraphicsAPI_1 in luxor.ini and forwards to
gfx2d_dx8.dll; GraphicsAPI_2 points to gfx2d_dx8.dll as fallback. In the same
step a luxor.ini that still has its original GraphicsAPI lines is switched to
Fullscreen=1, because dgVoodoo only follows the screen mode the game asks for.
Later changes by the player (in-game options) are respected.

Only these three lines are touched, because the game itself rewrites luxor.ini
(CurrentProfile, graphics settings). All changes to luxor.ini are made here.
"""
from pathlib import Path
import hashlib
import json
import re
import sys

EXPECTED_DLL_SHA256 = "0dd8f61c71f42418ea8e6e6fb18d4007d585a844104c97638d9967ca15f6108c"
# DLL of v0.3.0 (German ui2.dll only). Replaced on install, removable on restore.
LEGACY_DLL_SHA256 = "119bbf21f5f4220f006131641883a6de6d08f47d0db04cd14d8533b9f888d239"
OWN_DLLS = (EXPECTED_DLL_SHA256, LEGACY_DLL_SHA256)
ASSET = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "cursorfix" / "visique_cursor.dll"
DLL_NAME = "visique_cursor.dll"
UI2_NAME = "ui2.dll"
FORWARD_NAME = "gfx2d_dx8.dll"
INI_NAME = "luxor.ini"
INI_BACKUP_NAME = "luxor.ini.visique-backup"
LOG_NAME = "visique_cursor.log"
MANIFEST_NAME = ".visique_luxor_cursor.json"
MANIFEST_VERSION = 1
ORIGINAL_LINES = (b"GraphicsAPI_1=gfx2d_dx8.dll", b"GraphicsAPI_2=gfx2d_ogl.dll")
PATCHED_LINES = (b"GraphicsAPI_1=" + DLL_NAME.encode(), b"GraphicsAPI_2=gfx2d_dx8.dll")
_FULLSCREEN = re.compile(rb"^(Fullscreen=)(\d+)(?=[ \t]*\r?$)", re.M)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def _file_digest(path):
    return digest(path.read_bytes()) if path.is_file() else None


def asset_ready():
    return _file_digest(ASSET) == EXPECTED_DLL_SHA256


def _lines_present(data, lines):
    """True if every line occurs exactly once as a complete ini line."""
    rows = [row.rstrip(b"\r") for row in data.split(b"\n")]
    return all(rows.count(line) == 1 for line in lines)


def _swap_lines(data, old, new):
    rows = data.split(b"\n")
    for i, row in enumerate(rows):
        stripped = row.rstrip(b"\r")
        if stripped in old:
            rows[i] = new[old.index(stripped)] + row[len(stripped):]
    return b"\n".join(rows)


def read_fullscreen(data):
    """Value of the only Fullscreen line as text, or None if it is not unique."""
    values = _FULLSCREEN.findall(data)
    return values[0][1].decode() if len(values) == 1 else None


def _set_fullscreen(data, value):
    return _FULLSCREEN.sub(lambda m: m[1] + value.encode(), data)


def _load_manifest(folder):
    path = folder / MANIFEST_NAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        data = None
    was = data.get("fullscreen_was") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION
            or data.get("dll") not in OWN_DLLS
            or not (was is None or isinstance(was, str) and was.isascii() and was.isdigit())):
        raise RuntimeError("Unbekannte Cursor-Fix-Markierung; keine Aenderung.")
    return data


def cursor_status(folder, ui2_sha256):
    """True only if the current DLL is active and the game files support it."""
    folder = Path(folder)
    ini = folder / INI_NAME
    return (_file_digest(folder / DLL_NAME) == EXPECTED_DLL_SHA256
            and ini.is_file() and _lines_present(ini.read_bytes(), PATCHED_LINES)
            and _file_digest(folder / UI2_NAME) == ui2_sha256
            and (folder / FORWARD_NAME).is_file())


def cursor_preflight(folder, ui2_sha256):
    """Raise if the cursor fix cannot be installed cleanly. Changes nothing."""
    folder = Path(folder)
    if not asset_ready():
        raise RuntimeError("visique_cursor.dll fehlt oder ist nicht verifiziert.")
    if _file_digest(folder / UI2_NAME) != ui2_sha256:
        raise RuntimeError("ui2.dll fehlt oder gehoert nicht zu dieser Spielversion. "
                           "Bitte die Spieldateien in Steam ueberpruefen lassen.")
    if not (folder / FORWARD_NAME).is_file():
        raise RuntimeError("gfx2d_dx8.dll fehlt. Bitte die Spieldateien in Steam ueberpruefen lassen.")
    if cursor_status(folder, ui2_sha256):
        return
    manifest = _load_manifest(folder)
    if _file_digest(folder / DLL_NAME) not in (None, *OWN_DLLS):
        raise RuntimeError(f"Vorhandene Datei {DLL_NAME} unterscheidet sich. Keine Ueberschreibung.")
    ini = folder / INI_NAME
    data = ini.read_bytes() if ini.is_file() else b""
    # Already switched lines are only ours if the marker says so.
    if not (_lines_present(data, ORIGINAL_LINES) or manifest and _lines_present(data, PATCHED_LINES)):
        raise RuntimeError("luxor.ini enthaelt nicht die erwartete GraphicsAPI-Reihenfolge. Keine Aenderung.")
    if read_fullscreen(data) is None:
        raise RuntimeError("luxor.ini enthaelt keine eindeutige Fullscreen-Einstellung. Keine Aenderung.")


def install_cursor(folder, ui2_sha256):
    """Install, complete or update the fix. Rolls back its own changes on failure."""
    folder = Path(folder)
    cursor_preflight(folder, ui2_sha256)
    if cursor_status(folder, ui2_sha256):
        return False
    dll, ini, backup, marker = (folder / n for n in (DLL_NAME, INI_NAME, INI_BACKUP_NAME, MANIFEST_NAME))
    before = {p: p.read_bytes() if p.exists() else None for p in (dll, ini, backup, marker)}
    old = _load_manifest(folder) or {}
    record = {"version": MANIFEST_VERSION, "dll": EXPECTED_DLL_SHA256,
              "created_dll": bool(old.get("created_dll")) or before[dll] is None}
    data = before[ini]
    if _lines_present(data, ORIGINAL_LINES):
        value = read_fullscreen(data)
        if value != "1":
            record["fullscreen_was"] = value
            data = _set_fullscreen(data, "1")
        data = _swap_lines(data, ORIGINAL_LINES, PATCHED_LINES)
    elif old.get("fullscreen_was") is not None:
        record["fullscreen_was"] = old["fullscreen_was"]
    try:
        # Keep the oldest backup; it is never overwritten.
        if before[backup] is None:
            backup.write_bytes(before[ini])
        dll.write_bytes(ASSET.read_bytes())
        ini.write_bytes(data)
        marker.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        if not cursor_status(folder, ui2_sha256):
            raise RuntimeError("Cursor-Fix konnte nach der Installation nicht verifiziert werden.")
    except Exception:
        for path, content in before.items():
            if content is None:
                path.unlink(missing_ok=True)
            elif path.read_bytes() != content:
                path.write_bytes(content)
        raise
    return True


def restore_cursor(folder):
    folder = Path(folder)
    data = _load_manifest(folder)
    if data is None:
        print("Keine Cursor-Fix-Markierung: luxor.ini und visique_cursor.dll bleiben unveraendert.")
        return False
    ini, dll = folder / INI_NAME, folder / DLL_NAME
    if ini.is_file() and _lines_present(ini.read_bytes(), PATCHED_LINES):
        # Only our own lines are reverted; game-written settings stay.
        content = _swap_lines(ini.read_bytes(), PATCHED_LINES, ORIGINAL_LINES)
        if data.get("fullscreen_was") is not None and read_fullscreen(content) == "1":
            content = _set_fullscreen(content, data["fullscreen_was"])
        ini.write_bytes(content)
    else:
        print("Hinweis: GraphicsAPI-Zeilen in luxor.ini wurden veraendert und bleiben unangetastet.")
    if data.get("created_dll") and dll.is_file():
        if _file_digest(dll) in OWN_DLLS:
            dll.unlink()
        else:
            print(f"Hinweis: {DLL_NAME} wurde veraendert und wird nicht geloescht.")
    (folder / LOG_NAME).unlink(missing_ok=True)
    (folder / MANIFEST_NAME).unlink()
    print("Cursor-Fix entfernt. Sicherung bleibt als luxor.ini.visique-backup erhalten.")
    return True
