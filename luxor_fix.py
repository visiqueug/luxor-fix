#!/usr/bin/env python3
"""Community compatibility patcher for the Steam release of Luxor 1.

No copyrighted game files are included. Requires an existing UPX executable.
"""
import argparse
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile

from luxor_fullscreen import assets_ready, fullscreen_status, install_fullscreen, restore_fullscreen
from luxor_cursor import (MANIFEST_NAME as CURSOR_MANIFEST_NAME, asset_ready as cursor_asset_ready,
                          cursor_preflight, cursor_status, install_cursor, restore_cursor)

# Both launcher builds contain the same call and need the same replacement, but at
# different addresses: call [VirtualProtectEx] -> add esp,14h / push 1 / pop eax.
_CALL = bytes.fromhex('FF 15 04 B1 41 00')
_REPORT_SUCCESS = bytes.fromhex('83 C4 14 6A 01 58')


@dataclass(frozen=True)
class GameProfile:
    """One explicitly validated launcher build. Nothing else is ever patched."""
    key: str
    label: str
    original_size: int
    original_sha256: str
    unpacked_size: int
    patched_sha256: str
    # game.dmg shipped with this launcher; each launcher only decrypts its own.
    game_sha256: str
    patches: dict  # RVA -> (expected bytes, replacement bytes)
    cursor_supported: bool


PROFILE_DE = GameProfile(
    key='de',
    label='Deutsche Steam-Version',
    original_size=91728,
    original_sha256='334e7cc50d81500a2bf59d1592b063d1a2da43bb7f672a6ac4da60f0030747cc',
    unpacked_size=157264,
    patched_sha256='a14894451ca5f127a4df715bd3b00c8d0aa92379441468c202598a64e51f511a',
    game_sha256='e19d6e89d62c8766223279c5d01ffb9d4733d98ace58587792afb75b9d03787d',
    patches={0x17C0: (_CALL, _REPORT_SUCCESS), 0x17EC: (_CALL, _REPORT_SUCCESS)},
    cursor_supported=True,
)
PROFILE_EN = GameProfile(
    key='en',
    label='Englische Steam-Version',
    original_size=92240,
    original_sha256='6c49bffbaf0e803d02c5deb4fd64bb90d8ef581139cda97565eb0c8ca46a048c',
    unpacked_size=160336,
    patched_sha256='9d916dbf0210eafd159448ad4216e60349abbfed7a07b045fbac18340ea7e7be',
    game_sha256='4ecd19b9212a574455cf440ced57093a929198bebab1b055d95c34ceaeec14e6',
    patches={0x1643: (_CALL, _REPORT_SUCCESS), 0x166F: (_CALL, _REPORT_SUCCESS)},
    # visique_cursor.dll only knows the ui2.dll build of the German version.
    cursor_supported=False,
)
PROFILES = (PROFILE_DE, PROFILE_EN)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def identify(digest):
    """Return (profile, 'original' | 'patched') or (None, None) for a launcher hash."""
    for profile in PROFILES:
        if digest == profile.original_sha256:
            return profile, 'original'
        if digest == profile.patched_sha256:
            return profile, 'patched'
    return None, None


def find_conflict(folder, profile):
    """Describe why this folder does not belong to profile, or return None.

    Changing the language in Steam replaces LUXOR.exe but leaves our backup behind.
    A launcher of the other version cannot decrypt the installed game.dmg.
    Unknown files are not a conflict here; only a match with another profile is.
    """
    backup = folder / 'LUXOR.exe.backup'
    if backup.is_file():
        owner, state = identify(sha256(backup.read_bytes()))
        if state == 'original' and owner is not profile:
            return (f'LUXOR.exe.backup gehoert zu "{owner.label}", die Installation zu "{profile.label}". '
                    'Bitte die Backup-Datei in einen anderen Ordner verschieben.')
    game = folder / 'game.dmg'
    if game.is_file():
        digest = sha256(game.read_bytes())
        owner = next((p for p in PROFILES if p.game_sha256 == digest), None)
        if owner is not None and owner is not profile:
            return (f'game.dmg gehoert zu "{owner.label}", der Launcher zu "{profile.label}". '
                    'Bitte die Spieldateien in Steam ueberpruefen lassen.')
    return None


def section_offset(data, rva):
    if data[:2] != b'MZ':
        raise ValueError('Keine gueltige Windows-EXE (MZ fehlt).')
    pe = struct.unpack_from('<I', data, 0x3c)[0]
    if data[pe:pe+4] != b'PE\0\0':
        raise ValueError('Keine gueltige PE-Datei.')
    count = struct.unpack_from('<H', data, pe+6)[0]
    optsize = struct.unpack_from('<H', data, pe+20)[0]
    imagebase = struct.unpack_from('<I', data, pe+24+28)[0]
    if imagebase != 0x400000:
        raise ValueError('Unerwartete Image Base; diese Version wird nicht unterstuetzt.')
    for i in range(count):
        s = pe + 24 + optsize + 40*i
        vsize, va, rawsize, raw = struct.unpack_from('<IIII', data, s+8)
        if va <= rva < va + min(vsize, rawsize):
            off = raw + rva - va
            if off+6 > len(data):
                break
            return off
    raise ValueError(f'RVA 0x{rva:X} nicht in Dateidaten gefunden.')


# SHA256 of the verified UPX 5.2.1 executable shipped with this project.
EXPECTED_UPX_SHA256 = "d20ebe0b7b22b6be968c8c34be61f94ddea12cb11462e2cec27f548ef9574df8"


def find_upx(explicit=None):
    """Use only the bundled, hash-verified UPX executable."""
    if explicit is not None:
        raise ValueError('Externe UPX-Programme sind aus Sicherheitsgruenden nicht erlaubt.')
    bundled_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    bundled_upx = bundled_dir / "tools" / "upx.exe"
    if not bundled_upx.is_file():
        raise FileNotFoundError('Die mitgelieferte tools/upx.exe fehlt. Abbruch.')
    if sha256(bundled_upx.read_bytes()) != EXPECTED_UPX_SHA256:
        raise ValueError('UPX-Integritaetspruefung fehlgeschlagen (SHA256). Abbruch.')
    return str(bundled_upx)


def game_running():
    if os.name != 'nt':
        return False
    try:
        r = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'], capture_output=True, text=True, timeout=10)
        names = {'luxor.exe', 'luxor_patched.exe', 'game.dmg'}
        return any(line.strip().lower().startswith('"'+name+'"') for line in r.stdout.splitlines() for name in names)
    except Exception:
        return False


def unpack_exe(original, upx):
    with tempfile.TemporaryDirectory(prefix='luxorfix_') as tmp:
        working = Path(tmp) / 'LUXOR.exe'
        working.write_bytes(original)
        result = subprocess.run([upx, '-d', str(working)], capture_output=True, text=True, timeout=90)
        if result.returncode:
            raise RuntimeError('UPX-Entpacken fehlgeschlagen:\n'+result.stdout+'\n'+result.stderr)
        return working.read_bytes()


def patch_unpacked(unpacked, profile):
    """Return (patched bytes, {rva: file offset}); raise unless everything matches profile."""
    data = bytearray(unpacked)
    if len(data) != profile.unpacked_size:
        raise ValueError(f'Entpackte EXE hat unerwartete Groesse: {len(data)} Bytes. Abbruch.')
    offsets = {}
    for rva, (expected, replacement) in profile.patches.items():
        offset = section_offset(data, rva)
        if data[offset:offset+len(expected)] != expected:
            raise ValueError(f'Unerwartete Bytes bei RVA 0x{rva:X}. Abbruch ohne Dateiaenderung.')
        offsets[rva] = offset
    for rva, (expected, replacement) in profile.patches.items():
        offset = offsets[rva]
        data[offset:offset+len(replacement)] = replacement
    if sha256(data) != profile.patched_sha256:
        raise ValueError('Gepatchte EXE hat nicht den erwarteten SHA256. Abbruch ohne Dateiaenderung.')
    return bytes(data), offsets


def replace_exe(exe, data, expected_sha256):
    """Stage next to the destination, verify the written file, then replace atomically."""
    staged = exe.with_name('LUXOR.exe.luxorfix.tmp')
    try:
        staged.write_bytes(data)
        if sha256(staged.read_bytes()) != expected_sha256:
            raise RuntimeError('Geschriebene EXE hat nicht den erwarteten SHA256. Abbruch.')
        os.replace(staged, exe)
    finally:
        staged.unlink(missing_ok=True)


def addons_complete(folder, profile):
    return fullscreen_status(folder) and (not profile.cursor_supported or cursor_status(folder))


def install_addons(folder, profile):
    install_fullscreen(folder)
    if profile.cursor_supported:
        install_cursor(folder)
        return
    if (folder / CURSOR_MANIFEST_NAME).exists():
        # Left over from another language version; must not stay active here.
        restore_cursor(folder)
    print(f'Hinweis: Cursor-Fix ist fuer "{profile.label}" noch nicht verfuegbar und wurde nicht installiert.')


def install(folder, upx_arg, steam_dll):
    exe = folder / 'LUXOR.exe'
    backup = folder / 'LUXOR.exe.backup'
    dll = folder / 'Steam.dll'
    if not exe.is_file():
        raise FileNotFoundError(f'LUXOR.exe fehlt in {folder}')
    if game_running():
        raise RuntimeError('Luxor scheint noch zu laufen. Bitte Spiel und Debugger zuerst schliessen.')
    original = exe.read_bytes()
    if backup.exists() and identify(sha256(backup.read_bytes()))[1] != 'original':
        raise RuntimeError('Vorhandenes Backup ist unbekannt. Es wird nichts veraendert.')
    profile, state = identify(sha256(original))
    if profile is None:
        raise ValueError('Nicht unterstuetzte LUXOR.exe (SHA256 stimmt nicht). Abbruch.')
    conflict = find_conflict(folder, profile)
    if conflict:
        raise RuntimeError(conflict + ' Es wird nichts veraendert.')
    addons = 'Vollbild- und Cursor-Fix' if profile.cursor_supported else 'Vollbild-Fix'
    if state == 'patched':
        if addons_complete(folder, profile):
            print(f'Bereits installiert: EXE, {addons}.')
            return
        if not assets_ready():
            raise RuntimeError('EXE ist bereits gepatcht; dgVoodoo-Paket fehlt oder ist ungueltig.')
        if profile.cursor_supported:
            if not cursor_asset_ready():
                raise RuntimeError('EXE ist bereits gepatcht; visique_cursor.dll fehlt oder ist ungueltig.')
            cursor_preflight(folder)
        install_addons(folder, profile)
        print(f'ERFOLG: {addons} nachinstalliert. EXE blieb unveraendert.')
        return
    if len(original) != profile.original_size:
        raise ValueError(f'Nicht unterstuetzte Originaldatei ({len(original)} Bytes statt {profile.original_size}). Abbruch.')
    if not assets_ready():
        raise RuntimeError('dgVoodoo-Paket fehlt oder ist ungueltig; keine Aenderungen vorgenommen.')
    # Conflict check before changing the executable.
    for source, dest in zip((__import__('luxor_fullscreen').asset_paths()), (folder / 'D3D8.dll', folder / 'dgVoodoo.conf')):
        if dest.exists() and sha256(source.read_bytes()) != sha256(dest.read_bytes()):
            raise RuntimeError(f'Konflikt bei {dest.name}: Datei existiert bereits und wird nicht ueberschrieben.')
    if profile.cursor_supported:
        if not cursor_asset_ready():
            raise RuntimeError('visique_cursor.dll fehlt oder ist ungueltig; keine Aenderungen vorgenommen.')
        cursor_preflight(folder)
    upx = find_upx(upx_arg)
    data, offsets = patch_unpacked(unpack_exe(original, upx), profile)
    # Preflight Steam.dll, if absent; never download or overwrite it.
    dll_source = None
    if not dll.exists():
        candidates = ([Path(steam_dll)] if steam_dll else [])
        candidates += [folder.parents[2] / 'Steam.dll'] if len(folder.parents) > 2 else []
        # Typical folder: Steam/steamapps/common/Luxor -> Steam is parents[2].
        dll_source = next((p for p in candidates if p.is_file()), None)
        if dll_source is None:
            raise FileNotFoundError('Steam.dll fehlt im Spielordner. Gib --steam-dll "C:\\...\\Steam.dll" an.')
    print(f'Erkannt: {profile.label}')
    print(f'Original SHA256: {sha256(original)}')
    print(f'Gepatcht SHA256: {sha256(data)}')
    print('Patchstellen:', ', '.join(f'RVA 0x{rva:X} -> Datei 0x{off:X}' for rva, off in offsets.items()))
    if not backup.exists():
        # Backup nicht ueberschreiben, falls es bereits von einem frueheren Test stammt.
        with backup.open('xb') as handle:
            handle.write(original)
    try:
        replace_exe(exe, data, profile.patched_sha256)
        if dll_source:
            shutil.copy2(dll_source, dll)
            print(f'Steam.dll kopiert aus {dll_source}')
        install_addons(folder, profile)
    except Exception:
        # Recover original if anything failed after creating the backup.
        exe.write_bytes(original)
        raise
    print('ERFOLG: LUXOR.exe gepatcht. Original gesichert als LUXOR.exe.backup.')
    print('Zum Rueckgaengigmachen: py luxor_fix.py --folder "..." --restore')


def restore(folder):
    exe = folder / 'LUXOR.exe'
    backup = folder / 'LUXOR.exe.backup'
    if game_running():
        raise RuntimeError('Luxor zuerst schliessen.')
    if not backup.is_file():
        raise FileNotFoundError('Keine LUXOR.exe.backup gefunden.')
    original = backup.read_bytes()
    profile, state = identify(sha256(original))
    if state != 'original':
        raise ValueError('Backup entspricht nicht der erwarteten Originalversion. Abbruch.')
    installed = profile
    if exe.exists():
        installed, _ = identify(sha256(exe.read_bytes()))
        if installed is None:
            raise ValueError('Aktuelle LUXOR.exe ist unbekannt; Wiederherstellung verweigert.')
    conflict = find_conflict(folder, installed)
    if conflict:
        raise RuntimeError(conflict + ' Wiederherstellung verweigert.')
    replace_exe(exe, original, profile.original_sha256)
    restore_cursor(folder)
    restore_fullscreen(folder)
    print('Original LUXOR.exe wiederhergestellt. Backup bleibt erhalten.')
    print('Eine ggf. kopierte Steam.dll wird aus Sicherheitsgruenden nicht automatisch geloescht.')


def main():
    p = argparse.ArgumentParser(description='Luxor 1 Windows 11 Compatibility Fix (Steam)')
    p.add_argument('--folder', required=True, type=Path, help='Luxor-Spielordner')
    p.add_argument('--steam-dll', help='Pfad zur vorhandenen Steam.dll')
    p.add_argument('--restore', action='store_true', help='Original aus Backup wiederherstellen')
    args = p.parse_args()
    try:
        if args.restore:
            restore(args.folder)
        else:
            install(args.folder, None, args.steam_dll)
    except Exception as exc:
        print('FEHLER:', exc, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
