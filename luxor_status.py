"""Installation state shown by the GUI. No tkinter, so it can be tested directly."""
from dataclasses import dataclass
from pathlib import Path

from luxor_cursor import asset_ready as cursor_asset_ready
from luxor_fix import addons_complete, find_conflict, identify, sha256
from luxor_fullscreen import assets_ready as fullscreen_assets_ready

NO_CURSOR = ' Cursor-Fix für diese Version noch nicht verfügbar.'


@dataclass(frozen=True)
class GameState:
    status: str
    can_install: bool = False
    can_restore: bool = False
    digest: str | None = None
    detail: str | None = None


def assets_ready(profile):
    return fullscreen_assets_ready() and (not profile.cursor_supported or cursor_asset_ready())


def evaluate(folder):
    """Read-only. Raises OSError if a file cannot be read."""
    folder = Path(folder)
    exe = folder / 'LUXOR.exe'
    if not exe.is_file():
        return GameState('Keine LUXOR.exe gefunden. Bitte den richtigen Spielordner auswählen.')
    digest = sha256(exe.read_bytes())
    profile, state = identify(digest)
    if profile is None:
        return GameState('Unbekannte Spielversion. Änderungen sind gesperrt.', digest=digest)
    conflict = find_conflict(folder, profile)
    if conflict:
        return GameState(f'{profile.label} erkannt, aber Backup oder Spieldateien gehören zu einer anderen '
                         'Version. Änderungen sind gesperrt.', digest=digest, detail=conflict)

    backup = folder / 'LUXOR.exe.backup'
    can_restore = backup.is_file() and sha256(backup.read_bytes()) == profile.original_sha256
    assets = assets_ready(profile)
    if state == 'original':
        can_install = assets
        if profile.cursor_supported:
            status = ('Originalversion erkannt. Kompatibilitäts-, Vollbild- und Cursor-Fix verfügbar.' if assets
                      else 'Originalversion erkannt. dgVoodoo- oder Cursor-Dateien fehlen (README).')
        else:
            status = (f'{profile.label} erkannt. Kompatibilitäts- und Vollbild-Fix verfügbar.{NO_CURSOR}' if assets
                      else f'{profile.label} erkannt. dgVoodoo-Dateien fehlen (README).')
    else:
        ready = addons_complete(folder, profile)
        can_install = assets and not ready
        if profile.cursor_supported:
            status = ('EXE, Vollbild- und Cursor-Fix installiert.' if ready
                      else 'EXE gepatcht. Vollbild-/Cursor-Fix kann ergänzt werden.' if assets
                      else 'EXE gepatcht. dgVoodoo- oder Cursor-Dateien fehlen (README).')
        else:
            status = (f'EXE und Vollbild-Fix installiert.{NO_CURSOR}' if ready
                      else f'EXE gepatcht. Vollbild-Fix kann ergänzt werden.{NO_CURSOR}' if assets
                      else 'EXE gepatcht. dgVoodoo-Dateien fehlen (README).')
    return GameState(status, can_install, can_restore, digest)
