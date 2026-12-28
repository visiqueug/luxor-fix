"""Installation state shown by the GUI. No tkinter, so it can be tested directly."""
from dataclasses import dataclass
from pathlib import Path

from luxor_cursor import asset_ready as cursor_asset_ready, cursor_preflight
from luxor_fix import addons_complete, find_conflict, identify, sha256
from luxor_fullscreen import assets_ready as fullscreen_assets_ready


@dataclass(frozen=True)
class GameState:
    status: str
    can_install: bool = False
    can_restore: bool = False
    digest: str | None = None
    detail: str | None = None


def assets_ready():
    return fullscreen_assets_ready() and cursor_asset_ready()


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
    if state == 'patched' and addons_complete(folder, profile):
        return GameState(f'{profile.label}: EXE, Vollbild- und Cursor-Fix installiert.', False, can_restore, digest)
    if not assets_ready():
        text = 'erkannt' if state == 'original' else 'EXE gepatcht'
        return GameState(f'{profile.label}: {text}. dgVoodoo- oder Cursor-Dateien fehlen (README).',
                         False, can_restore, digest)
    try:
        cursor_preflight(folder, profile.ui2_sha256)
    except RuntimeError as exc:
        return GameState(f'{profile.label}: Installation nicht möglich, siehe Protokoll.',
                         False, can_restore, digest, str(exc))
    if state == 'original':
        status = f'{profile.label} erkannt. Kompatibilitäts-, Vollbild- und Cursor-Fix verfügbar.'
    else:
        status = f'{profile.label}: EXE gepatcht. Vollbild-/Cursor-Fix kann ergänzt oder aktualisiert werden.'
    return GameState(status, True, can_restore, digest)
