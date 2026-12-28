"""Tests for version profiles, patching, backup protection and GUI state.

Install and restore run against small synthetic games in temporary folders. Tests
against real game files need LUXOR_DE_EXE / LUXOR_EN_EXE, the cursor DLL test also
needs LUXOR_CURSOR_TEST (see README and cursorfix/README.md); they are skipped
otherwise. Game files are only ever read or copied to temporary folders.
"""
import contextlib
import dataclasses
import io
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import luxor_cursor
import luxor_fix
import luxor_fullscreen
import luxor_info
import luxor_status
from luxor_fix import PROFILE_DE, PROFILE_EN, identify, sha256

INI = (b'[Graphics]\r\n; Fullscreen or windowed mode\r\nFullscreen=%d\r\n\r\n[Game]\r\nGraphicsAPI_1=gfx2d_dx8.dll\r\n'
       b'GraphicsAPI_2=gfx2d_ogl.dll\r\nGraphicsAPI_3=gfx2d_dd7.dll\r\nCurrentProfile=-1\r\n')
INI_PATCHED = INI.replace(b'_1=gfx2d_dx8', b'_1=visique_cursor').replace(b'_2=gfx2d_ogl', b'_2=gfx2d_dx8')
LEGACY_DLL = b'visique_cursor.dll of v0.3.0'
CALL = bytes.fromhex('FF1504B14100')
REPLACEMENT = bytes.fromhex('83C4146A0158')


def synthetic_exe(patches, filler):
    """Minimal PE: one .text section, RVA 0x1000 at file offset 0x400, calls in place."""
    data = bytearray([filler]) * 0x1400
    data[:0x400] = bytes(0x400)
    data[:2] = b'MZ'
    struct.pack_into('<I', data, 0x3c, 0x80)
    data[0x80:0x84] = b'PE\0\0'
    struct.pack_into('<H', data, 0x86, 1)
    struct.pack_into('<H', data, 0x94, 0xE0)
    struct.pack_into('<I', data, 0x80 + 24 + 28, 0x400000)
    struct.pack_into('<IIII', data, 0x80 + 24 + 0xE0 + 8, 0x1000, 0x1000, 0x1000, 0x400)
    for rva, (expected, _) in patches.items():
        data[rva - 0xC00:rva - 0xC00 + len(expected)] = expected
    return bytes(data)


class Fake:
    """Synthetic counterpart of a real profile; keeps its RVAs."""
    def __init__(self, real, filler, fullscreen):
        self.unpacked = synthetic_exe(real.patches, filler)
        self.packed = b'packed ' + real.key.encode()
        self.game = b'game.dmg ' + real.key.encode()
        self.ui2 = b'ui2.dll ' + real.key.encode()
        self.ini, self.ini_installed = INI % fullscreen, INI_PATCHED % 1
        patched = bytearray(self.unpacked)
        for rva, (_, new) in real.patches.items():
            patched[rva - 0xC00:rva - 0xC00 + len(new)] = new
        self.patched = bytes(patched)
        self.profile = dataclasses.replace(
            real, original_size=len(self.packed), original_sha256=sha256(self.packed),
            unpacked_size=len(self.unpacked), patched_sha256=sha256(self.patched),
            game_sha256=sha256(self.game), ui2_sha256=sha256(self.ui2))


class ProfileTest(unittest.TestCase):
    def test_german_profile_is_unchanged_from_v030(self):
        self.assertEqual(PROFILE_DE.original_size, 91728)
        self.assertEqual(PROFILE_DE.unpacked_size, 157264)
        self.assertEqual(PROFILE_DE.original_sha256, '334e7cc50d81500a2bf59d1592b063d1a2da43bb7f672a6ac4da60f0030747cc')
        self.assertEqual(PROFILE_DE.patched_sha256, 'a14894451ca5f127a4df715bd3b00c8d0aa92379441468c202598a64e51f511a')
        self.assertEqual(PROFILE_DE.patches, {0x17C0: (CALL, REPLACEMENT), 0x17EC: (CALL, REPLACEMENT)})

    def test_english_profile(self):
        self.assertEqual(PROFILE_EN.patches, {0x1643: (CALL, REPLACEMENT), 0x166F: (CALL, REPLACEMENT)})

    def test_identify(self):
        for profile in (PROFILE_DE, PROFILE_EN):
            self.assertEqual(identify(profile.original_sha256), (profile, 'original'))
            self.assertEqual(identify(profile.patched_sha256), (profile, 'patched'))
        self.assertEqual(identify(sha256(b'something else')), (None, None))


class RealLauncherTest(unittest.TestCase):
    def check(self, variable, profile, offsets):
        path = os.environ.get(variable)
        upx = Path(os.environ.get('LUXOR_UPX') or ROOT / 'tools' / 'upx.exe')
        if not path or not upx.is_file():
            self.skipTest(f'{variable} or upx.exe not available')
        self.assertEqual(sha256(upx.read_bytes()), luxor_fix.EXPECTED_UPX_SHA256)
        original = Path(path).read_bytes()
        self.assertEqual(identify(sha256(original)), (profile, 'original'))
        self.assertEqual(len(original), profile.original_size)
        unpacked = luxor_fix.unpack_exe(original, str(upx))
        patched, found = luxor_fix.patch_unpacked(unpacked, profile)
        self.assertEqual(found, offsets)
        self.assertEqual(sha256(patched), profile.patched_sha256)
        changed = {i for i, (a, b) in enumerate(zip(unpacked, patched)) if a != b}
        self.assertEqual(changed, {o + i for o in offsets.values() for i in range(6)})
        other = PROFILE_EN if profile is PROFILE_DE else PROFILE_DE
        with self.assertRaises(ValueError):
            luxor_fix.patch_unpacked(unpacked, other)

    def test_german(self):
        self.check('LUXOR_DE_EXE', PROFILE_DE, {0x17C0: 0xBC0, 0x17EC: 0xBEC})

    def test_english(self):
        self.check('LUXOR_EN_EXE', PROFILE_EN, {0x1643: 0xA43, 0x166F: 0xA6F})


def game_folder(variable):
    """Folder of a real game copy with DLLs next to the launcher, or None."""
    path = os.environ.get(variable)
    folder = Path(path).parent if path else None
    return folder if folder and (folder / 'ui2.dll').is_file() else None


GAMES = (('LUXOR_DE_EXE', PROFILE_DE, 'German Steam version'), ('LUXOR_EN_EXE', PROFILE_EN, 'English Steam version'))


class CursorDllTest(unittest.TestCase):
    def test_bundled_dll_is_the_pinned_one(self):
        self.assertTrue(luxor_cursor.asset_ready())
        data = luxor_cursor.ASSET.read_bytes()
        for _, _, label in GAMES:
            self.assertIn(label.encode(), data)

    def test_build_table_matches_real_ui2(self):
        source = (ROOT / 'cursorfix' / 'visique_cursor.c').read_text(encoding='utf-8')
        table = re.findall(r'\{ "([^"]+)", ((?:0x[0-9a-f]+,\s+){5})\{ ([^}]+) \}', source)
        self.assertEqual([row[0] for row in table], [label for _, _, label in GAMES])
        for (variable, profile, label), (_, numbers, code) in zip(GAMES, table):
            with self.subTest(label):
                folder = game_folder(variable)
                if not folder:
                    self.skipTest(f'{variable} has no ui2.dll next to it')
                timestamp, size, _, top_dialog, name_copy = (int(n, 16) for n in re.findall('0x[0-9a-f]+', numbers))
                data = (folder / 'ui2.dll').read_bytes()
                self.assertEqual(sha256(data), profile.ui2_sha256)
                pe = struct.unpack_from('<I', data, 0x3c)[0]
                self.assertEqual(struct.unpack_from('<I', data, pe + 8)[0], timestamp)
                self.assertEqual(struct.unpack_from('<I', data, pe + 24 + 56)[0], size)
                self.assertEqual(self.at(data, pe, top_dialog, 11), bytes.fromhex('8b412c85c07501c38b00c3'))
                self.assertEqual(self.at(data, pe, name_copy, 7), bytes(int(b, 16) for b in code.split(',')))

    @staticmethod
    def at(data, pe, rva, length):
        count, optional = struct.unpack_from('<H', data, pe + 6)[0], struct.unpack_from('<H', data, pe + 20)[0]
        for i in range(count):
            vsize, va, _, raw = struct.unpack_from('<IIII', data, pe + 24 + optional + 40 * i + 8)
            if va <= rva < va + vsize:
                return data[raw + rva - va:raw + rva - va + length]

    def run_harness(self, variable, expectation, change=None):
        folder, tools = game_folder(variable), os.environ.get('LUXOR_CURSOR_TEST')
        if not folder or not tools:
            self.skipTest(f'{variable} or LUXOR_CURSOR_TEST not available')
        with tempfile.TemporaryDirectory() as tmp:
            for dll in folder.glob('*.dll'):
                shutil.copyfile(dll, Path(tmp) / dll.name)
            shutil.copyfile(Path(tools) / 'gfx2d_dx8.dll', Path(tmp) / 'gfx2d_dx8.dll')
            shutil.copyfile(luxor_cursor.ASSET, Path(tmp) / luxor_cursor.DLL_NAME)
            if change:
                offset, value = change
                data = bytearray((Path(tmp) / 'ui2.dll').read_bytes())
                data[offset(data)] ^= value
                (Path(tmp) / 'ui2.dll').write_bytes(data)
            result = subprocess.run([str(Path(tools) / 'test_cursor.exe'), tmp, expectation],
                                    capture_output=True, text=True, timeout=30)
        if result.returncode == 3:
            self.skipTest(result.stdout.strip().splitlines()[-1])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_runtime_german(self):
        self.run_harness('LUXOR_DE_EXE', 'known')

    def test_runtime_english(self):
        self.run_harness('LUXOR_EN_EXE', 'known')

    def test_runtime_unknown_timestamp(self):
        self.run_harness('LUXOR_EN_EXE', 'unknown', (lambda d: struct.unpack_from('<I', d, 0x3c)[0] + 8, 1))

    def test_runtime_unknown_code(self):
        self.run_harness('LUXOR_EN_EXE', 'unknown', (lambda d: d.index(bytes.fromhex('6a208d461c5250')) + 1, 1))


class FolderTest(unittest.TestCase):
    def setUp(self):
        self.de, self.en = Fake(PROFILE_DE, 0x90, 1), Fake(PROFILE_EN, 0xCC, 0)
        self.both = (self.de, self.en)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.game = Path(tmp.name) / 'Luxor'
        self.game.mkdir()
        assets = Path(tmp.name) / 'assets'
        assets.mkdir()
        (assets / 'D3D8.dll').write_bytes(b'dgVoodoo stand-in')
        (assets / 'dgVoodoo.conf').write_bytes((ROOT / 'dgvoodoo' / 'dgVoodoo.conf').read_bytes())
        unpacked = {f.packed: f.unpacked for f in self.both}
        legacy = sha256(LEGACY_DLL)
        for patcher in (
                mock.patch.object(luxor_fix, 'PROFILES', (self.de.profile, self.en.profile)),
                mock.patch.object(luxor_fix, 'game_running', lambda: False),
                mock.patch.object(luxor_fix, 'find_upx', lambda explicit=None: 'upx'),
                mock.patch.object(luxor_fix, 'unpack_exe', lambda original, upx: unpacked[original]),
                mock.patch.object(luxor_fullscreen, 'ASSET_DIR', assets),
                mock.patch.object(luxor_fullscreen, 'EXPECTED_D3D8_SHA256', sha256(b'dgVoodoo stand-in')),
                mock.patch.object(luxor_cursor, 'LEGACY_DLL_SHA256', legacy),
                mock.patch.object(luxor_cursor, 'OWN_DLLS', (luxor_cursor.EXPECTED_DLL_SHA256, legacy)),
                contextlib.redirect_stdout(io.StringIO())):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def populate(self, fake):
        for path in self.game.iterdir():
            path.unlink()
        self.steam_files(fake)

    def steam_files(self, fake):
        """What Steam writes on installation, language change or file verification."""
        for name, data in (('LUXOR.exe', fake.packed), ('game.dmg', fake.game), ('ui2.dll', fake.ui2),
                           ('gfx2d_dx8.dll', b'original renderer'), ('luxor.ini', fake.ini), ('Steam.dll', b'steam')):
            (self.game / name).write_bytes(data)

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.game.iterdir()}

    def install(self):
        luxor_fix.install(self.game, None, None)

    def restore(self):
        luxor_fix.restore(self.game)

    def assert_refused(self, action, message):
        before = self.snapshot()
        with self.assertRaisesRegex(Exception, message):
            action()
        self.assertEqual(self.snapshot(), before)

    def install_v030(self, fake):
        """Folder as left behind by the published v0.3.0 (German version only)."""
        self.populate(fake)
        self.install()
        (self.game / luxor_cursor.DLL_NAME).write_bytes(LEGACY_DLL)
        (self.game / luxor_cursor.MANIFEST_NAME).write_text(json.dumps(
            {'version': 1, 'dll': sha256(LEGACY_DLL), 'created_dll': True}))


class InstallTest(FolderTest):
    def test_install_and_restore_are_identical_for_both_versions(self):
        for fake in self.both:
            with self.subTest(fake.profile.key):
                self.populate(fake)
                before = self.snapshot()
                self.install()
                files = self.snapshot()
                self.assertEqual(files['LUXOR.exe'], fake.patched)
                self.assertEqual(files['LUXOR.exe.backup'], fake.packed)
                self.assertEqual(files['luxor.ini'], fake.ini_installed)  # Fullscreen=1 and cursor DLL
                self.assertEqual(files['luxor.ini.visique-backup'], fake.ini)
                self.assertEqual(sha256(files['visique_cursor.dll']), luxor_cursor.EXPECTED_DLL_SHA256)
                self.assertEqual(files['D3D8.dll'], b'dgVoodoo stand-in')
                self.assertEqual(files['dgVoodoo.conf'], (ROOT / 'dgvoodoo' / 'dgVoodoo.conf').read_bytes())
                self.assertEqual(set(files) - set(before), {
                    'LUXOR.exe.backup', 'luxor.ini.visique-backup', 'visique_cursor.dll', 'D3D8.dll',
                    'dgVoodoo.conf', '.visique_luxor_cursor.json', '.visique_luxor_fullscreen.json'})
                self.assertTrue(luxor_fix.addons_complete(self.game, fake.profile))
                self.install()  # already installed: nothing to do
                self.assertEqual(self.snapshot(), files)
                self.restore()
                self.assertEqual(self.snapshot(), {**before, 'LUXOR.exe.backup': fake.packed,
                                                   'luxor.ini.visique-backup': fake.ini})

    def test_game_settings_survive_restore(self):
        self.populate(self.en)
        self.install()
        ini = self.game / 'luxor.ini'
        ini.write_bytes(ini.read_bytes().replace(b'CurrentProfile=-1', b'CurrentProfile=2'))
        self.restore()
        self.assertEqual(ini.read_bytes(), self.en.ini.replace(b'CurrentProfile=-1', b'CurrentProfile=2'))

    def test_windowed_mode_chosen_in_game_is_respected(self):
        for fake in self.both:
            with self.subTest(fake.profile.key):
                self.populate(fake)
                self.install()
                ini = self.game / 'luxor.ini'
                windowed = ini.read_bytes().replace(b'Fullscreen=1', b'Fullscreen=0')
                ini.write_bytes(windowed)
                self.assertTrue(luxor_fix.addons_complete(self.game, fake.profile))
                (self.game / 'visique_cursor.dll').unlink()
                self.install()
                self.assertEqual(ini.read_bytes(), windowed)
                self.restore()
                self.assertIn(b'Fullscreen=0', ini.read_bytes())

    def test_repair_after_steam_file_verification(self):
        for fake in self.both:
            with self.subTest(fake.profile.key):
                self.populate(fake)
                before = self.snapshot()
                self.install()
                installed = self.snapshot()
                self.steam_files(fake)
                self.install()
                self.assertEqual(self.snapshot(), installed)
                self.restore()
                self.assertEqual({n: d for n, d in self.snapshot().items() if n in before}, before)

    def test_v030_installation_is_updated(self):
        self.install_v030(self.de)
        ini = self.game / 'luxor.ini'
        ini.write_bytes(ini.read_bytes().replace(b'Fullscreen=1', b'Fullscreen=0'))
        before = self.snapshot()
        self.assertIn('aktualisiert', luxor_status.evaluate(self.game).status)
        self.install()
        after = self.snapshot()
        self.assertTrue(luxor_cursor.cursor_status(self.game, self.de.profile.ui2_sha256))
        changed = {n for n in after if after[n] != before.get(n)}
        self.assertEqual(changed, {'visique_cursor.dll', '.visique_luxor_cursor.json'})
        self.restore()
        self.assertNotIn('visique_cursor.dll', self.snapshot())

    def test_v030_installation_can_be_restored_directly(self):
        self.install_v030(self.de)
        self.restore()
        files = self.snapshot()
        self.assertEqual((files['LUXOR.exe'], files['luxor.ini']), (self.de.packed, self.de.ini))
        self.assertNotIn('visique_cursor.dll', files)

    def test_unsupported_game_dlls_are_refused(self):
        for fake in self.both:
            other = self.en if fake is self.de else self.de
            for name, data, message in (('ui2.dll', b'unknown', 'ui2.dll'), ('ui2.dll', other.ui2, 'ui2.dll'),
                                        ('ui2.dll', None, 'ui2.dll'), ('gfx2d_dx8.dll', None, 'gfx2d_dx8.dll')):
                with self.subTest(fake.profile.key, file=name, data=data):
                    self.populate(fake)
                    (self.game / name).unlink()
                    if data:
                        (self.game / name).write_bytes(data)
                    self.assert_refused(self.install, message)

    def test_foreign_files_are_not_overwritten(self):
        for name, message in (('D3D8.dll', 'Konflikt bei D3D8.dll'), ('dgVoodoo.conf', 'Konflikt bei dgVoodoo.conf'),
                              ('visique_cursor.dll', 'unterscheidet sich'),
                              ('.visique_luxor_cursor.json', 'Unbekannte Cursor-Fix-Markierung')):
            with self.subTest(name):
                self.populate(self.en)
                (self.game / name).write_bytes(b'foreign')
                self.assert_refused(self.install, message)

    def test_unexpected_ini_is_refused(self):
        for old, new, message in ((b'_1=gfx2d_dx8', b'_1=other', 'GraphicsAPI'),
                                  (b'Fullscreen=0', b'', 'Fullscreen')):
            with self.subTest(message):
                self.populate(self.en)
                (self.game / 'luxor.ini').write_bytes(self.en.ini.replace(old, new))
                self.assert_refused(self.install, message)

    def test_failed_cursor_fix_rolls_back_everything(self):
        for fake in self.both:
            with self.subTest(fake.profile.key):
                self.populate(fake)
                before = self.snapshot()
                with mock.patch.object(luxor_cursor.json, 'dumps', side_effect=OSError('disk full')):
                    # The fullscreen marker uses json.dump, so only the cursor step fails.
                    with self.assertRaisesRegex(OSError, 'disk full'):
                        self.install()
                self.assertEqual(self.snapshot(), {**before, 'LUXOR.exe.backup': fake.packed})

    def test_german_installation_from_launcher_only_version_is_completed(self):
        self.populate(self.de)
        (self.game / 'LUXOR.exe').write_bytes(self.de.patched)
        (self.game / 'LUXOR.exe.backup').write_bytes(self.de.packed)
        self.install()
        self.assertTrue(luxor_fix.addons_complete(self.game, self.de.profile))

    def test_unknown_launcher_is_refused(self):
        self.populate(self.de)
        (self.game / 'LUXOR.exe').write_bytes(b'unknown build')
        self.assert_refused(self.install, 'Nicht unterstuetzte')

    def test_unknown_backup_is_refused(self):
        self.populate(self.en)
        (self.game / 'LUXOR.exe.backup').write_bytes(b'unknown')
        self.assert_refused(self.install, 'Backup ist unbekannt')
        self.assert_refused(self.restore, 'Backup entspricht nicht')

    def test_backup_of_other_version_is_never_used(self):
        for installed, other in ((self.de, self.en), (self.en, self.de)):
            for exe in (installed.packed, installed.patched):
                with self.subTest(installed=installed.profile.key, patched=exe is installed.patched):
                    self.populate(installed)
                    (self.game / 'LUXOR.exe').write_bytes(exe)
                    (self.game / 'LUXOR.exe.backup').write_bytes(other.packed)
                    self.assert_refused(self.install, 'LUXOR.exe.backup gehoert zu')
                    self.assert_refused(self.restore, 'LUXOR.exe.backup gehoert zu')

    def test_game_data_of_other_version_is_refused(self):
        self.populate(self.de)
        (self.game / 'game.dmg').write_bytes(self.en.game)
        self.assert_refused(self.install, 'game.dmg gehoert zu')
        # Launcher missing: the backup alone must not decide which version this is.
        (self.game / 'LUXOR.exe').unlink()
        (self.game / 'LUXOR.exe.backup').write_bytes(self.de.packed)
        self.assert_refused(self.restore, 'game.dmg gehoert zu')

    def test_unknown_game_data_does_not_block(self):
        self.populate(self.de)
        (self.game / 'game.dmg').write_bytes(b'unknown')
        self.install()
        self.assertEqual((self.game / 'LUXOR.exe').read_bytes(), self.de.patched)

    def test_unexpected_result_hash_changes_nothing(self):
        self.populate(self.en)
        broken = dataclasses.replace(self.en.profile, patched_sha256='0' * 64)
        with mock.patch.object(luxor_fix, 'PROFILES', (self.de.profile, broken)):
            self.assert_refused(self.install, 'nicht den erwarteten SHA256')

    def test_unexpected_original_bytes_change_nothing(self):
        self.populate(self.en)
        damaged = bytearray(self.en.unpacked)
        damaged[0xA43] ^= 0xFF
        with mock.patch.object(luxor_fix, 'unpack_exe', lambda original, upx: bytes(damaged)):
            self.assert_refused(self.install, 'Unerwartete Bytes bei RVA 0x1643')

    def test_failed_addon_rolls_back_launcher(self):
        self.populate(self.en)
        with mock.patch.object(luxor_fix, 'install_fullscreen', side_effect=RuntimeError('disk full')):
            with self.assertRaisesRegex(RuntimeError, 'disk full'):
                self.install()
        self.assertEqual((self.game / 'LUXOR.exe').read_bytes(), self.en.packed)

    def test_language_change(self):
        for old, new in (self.both, self.both[::-1]):
            with self.subTest(f'{old.profile.key} to {new.profile.key}'):
                self.populate(old)
                self.install()
                self.steam_files(new)
                self.assert_refused(self.install, 'LUXOR.exe.backup gehoert zu')
                (self.game / 'LUXOR.exe.backup').unlink()
                self.install()
                self.assertTrue(luxor_fix.addons_complete(self.game, new.profile))
                self.restore()
                files = self.snapshot()
                self.assertEqual((files['LUXOR.exe'], files['luxor.ini']), (new.packed, new.ini))


class StatusTest(FolderTest):
    def state(self):
        return luxor_status.evaluate(self.game)

    def assert_state(self, text, can_install, can_restore):
        state = self.state()
        self.assertIn(text, state.status)
        self.assertEqual((state.can_install, state.can_restore), (can_install, can_restore), state)
        return state

    def test_no_launcher(self):
        self.assertIsNone(self.assert_state('Keine LUXOR.exe gefunden', False, False).digest)

    def test_unknown_launcher(self):
        self.populate(self.de)
        (self.game / 'LUXOR.exe').write_bytes(b'unknown build')
        self.assert_state('Unbekannte Spielversion', False, False)

    def test_both_versions_report_the_same_features(self):
        for fake in self.both:
            with self.subTest(fake.profile.key):
                label = fake.profile.label
                self.populate(fake)
                self.assert_state(f'{label} erkannt. Kompatibilitäts-, Vollbild- und Cursor-Fix verfügbar.', True, False)
                self.install()
                self.assert_state(f'{label}: EXE, Vollbild- und Cursor-Fix installiert.', False, True)
                (self.game / 'D3D8.dll').unlink()
                self.assert_state(f'{label}: EXE gepatcht.', True, True)
                (self.game / 'D3D8.dll').write_bytes(b'dgVoodoo stand-in')
                self.restore()
                self.assert_state(f'{label} erkannt.', True, True)

    def test_success_is_not_reported_for_damaged_components(self):
        for name in ('visique_cursor.dll', 'D3D8.dll', 'dgVoodoo.conf', 'ui2.dll'):
            with self.subTest(name):
                self.populate(self.en)
                self.install()
                (self.game / name).write_bytes(b'damaged')
                self.assertNotIn('installiert.', self.state().status)

    def test_unsupported_ui2_locks_installation(self):
        self.populate(self.en)
        (self.game / 'ui2.dll').write_bytes(b'unknown')
        state = self.assert_state('Installation nicht möglich', False, False)
        self.assertIn('ui2.dll', state.detail)

    def test_missing_cursor_asset(self):
        with mock.patch.object(luxor_cursor, 'ASSET', self.game / 'missing.dll'):
            for fake in self.both:
                self.populate(fake)
                self.assert_state('dgVoodoo- oder Cursor-Dateien fehlen', False, False)

    def test_backup_of_other_version(self):
        self.populate(self.en)
        (self.game / 'LUXOR.exe.backup').write_bytes(self.de.packed)
        state = self.assert_state('gehören zu einer anderen Version', False, False)
        self.assertIn('LUXOR.exe.backup gehoert zu "Deutsche Steam-Version"', state.detail)


class InfoTest(unittest.TestCase):
    URL = 'https://steamcommunity.com/sharedfiles/filedetails/?id=3826929937'
    STEAM_URL = 'steam://url/CommunityFilePage/3826929937'

    def click(self, url=None, start_error=None, **system):
        """Open the guide on a simulated system. Returns the links passed to Steam and to the browser.

        By default Steam is running, signed in and registered for steam:// links.
        """
        state = {'signed_in_steam_pid': 4711, 'process_path': sys.executable, 'protocol_program': sys.executable}
        state.update(system)
        with contextlib.ExitStack() as stack:
            for name, value in state.items():
                stack.enter_context(mock.patch.object(luxor_info, name, return_value=value))
            steam = stack.enter_context(mock.patch.object(luxor_info.os, 'startfile', side_effect=start_error))
            browser = stack.enter_context(mock.patch.object(luxor_info.webbrowser, 'open', return_value=True))
            error = None
            try:
                self.assertTrue(luxor_info.open_steam_guide(*([] if url is None else [url])))
            except ValueError as exc:
                error = exc
        self.assertEqual(error is not None, url is not None, 'only foreign URLs are rejected')
        return [call.args for call in steam.mock_calls], [call.args for call in browser.mock_calls]

    def test_version_is_defined_once(self):
        self.assertRegex(luxor_info.APP_VERSION, r'^\d+\.\d+\.\d+$')
        self.assertIn(f'**Version:** {luxor_info.APP_VERSION}\n', (ROOT / 'README.md').read_text(encoding='utf-8'))
        self.assertNotRegex((ROOT / 'luxor_gui.py').read_text(encoding='utf-8'), r'v\d+\.\d+\.\d+')

    def test_running_steam_gets_the_guide_and_the_browser_stays_closed(self):
        self.assertEqual(self.click(), ([(self.STEAM_URL,)], []))

    def test_browser_is_used_without_calling_steam(self):
        other = str(ROOT / 'luxor_info.py')
        for name, system in {
            'closed, signed out or not installed': {'signed_in_steam_pid': None},
            'process ID left over from a crash': {'process_path': None},
            'process ID reused by another program': {'process_path': other},
            'protocol not registered': {'protocol_program': None},
            'protocol opens another program': {'protocol_program': other},
            'registered program is missing': {'protocol_program': str(ROOT / 'missing' / 'steam.exe')},
        }.items():
            with self.subTest(name):
                self.assertEqual(self.click(**system), ([], [(self.URL,)]))

    def test_browser_is_used_if_the_steam_call_fails(self):
        self.assertEqual(self.click(start_error=OSError('no application')), ([(self.STEAM_URL,)], [(self.URL,)]))

    def test_other_links_are_rejected(self):
        for url in ('http://steamcommunity.com/sharedfiles/filedetails/?id=1',
                    'https://steamcommunity.com.example.org/sharedfiles/filedetails/?id=1',
                    'https://example.org/steamcommunity.com', 'https://user@steamcommunity.com/x',
                    'https://steamcommunity.com:8443/x', 'steam://url/x', 'file:///C:/x.exe', 'https://[', '',
                    'https://steamcommunity.com/', self.URL + '/../x', self.URL + '&x=1', self.URL + '\n',
                    self.URL + '#x', self.URL.replace('3826929937', ''), self.URL.replace('3826929937', '0'),
                    self.URL.replace('3826929937', '1/x'), self.URL.replace('3826929937', '\u0661')):
            with self.subTest(url):
                self.assertEqual(self.click(url), ([], []))

    def test_registry_states(self):
        import winreg
        for values, expected in (((4711, 99), 4711), ((0, 0), None), ((4711, 0), None), ((0, 99), None)):
            with self.subTest(values), mock.patch.object(winreg, 'OpenKey'), \
                    mock.patch.object(winreg, 'QueryValueEx', side_effect=[(value, 4) for value in values]):
                self.assertEqual(luxor_info.signed_in_steam_pid(), expected)
        with mock.patch.object(winreg, 'OpenKey', side_effect=FileNotFoundError):
            self.assertIsNone(luxor_info.signed_in_steam_pid())

    def test_windows_queries(self):
        """Real Windows calls, without mocks."""
        child = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
        try:
            self.assertTrue(os.path.samefile(luxor_info.process_path(child.pid), sys.executable))
        finally:
            child.communicate(b'\n')
        # The open handle in child keeps the ID valid, so this covers a process that has ended.
        self.assertIsNone(luxor_info.process_path(child.pid))
        self.assertIsNone(luxor_info.protocol_program('visique-not-registered'))


class GuiTest(unittest.TestCase):
    def setUp(self):
        import tkinter
        import luxor_gui
        self.gui = luxor_gui
        with mock.patch.object(luxor_gui, 'steam_folders', lambda: None):
            try:
                self.app = luxor_gui.App()
            except tkinter.TclError as exc:
                self.skipTest(f'no display: {exc}')
        self.addCleanup(self.app.destroy)
        # Never open real links from here, even if Steam is running.
        for name in ('steam_is_ready', 'os.startfile', 'webbrowser.open'):
            patcher = mock.patch(f'luxor_info.{name}', return_value=False)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Tk only delivers generated events to mapped windows, so make it invisible instead.
        self.app.attributes('-alpha', 0)
        self.app.update()

    def labels(self, widget=None):
        for child in (widget or self.app).winfo_children():
            if child.winfo_class() == 'Label':
                yield child
            yield from self.labels(child)

    def label(self, text):
        return next(label for label in self.labels() if label.cget('text') == text)

    def test_header_shows_version(self):
        self.label(f'v{luxor_info.APP_VERSION}')

    def test_every_part_of_the_link_opens_the_guide(self):
        link = self.label('Rate our Steam guide').master
        self.assertEqual(str(link.cget('cursor')), 'hand2')
        for part in link.winfo_children():
            with mock.patch.object(luxor_info.webbrowser, 'open', return_value=True) as browser:
                part.event_generate('<Button-1>')
            browser.assert_called_once_with(luxor_info.STEAM_GUIDE_URL)

    def test_link_prefers_steam(self):
        with mock.patch.object(luxor_info, 'steam_is_ready', return_value=True):
            self.label('Rate our Steam guide').event_generate('<Button-1>')
        luxor_info.os.startfile.assert_called_once_with('steam://url/CommunityFilePage/3826929937')
        luxor_info.webbrowser.open.assert_not_called()

    def test_hover_highlights_and_resets(self):
        text = self.label('Rate our Steam guide')
        before = text.cget('fg'), text.winfo_reqwidth()
        self.assertEqual(before[0], '#FDCA40')
        text.master.event_generate('<Enter>')
        self.assertEqual((text.cget('fg'), text.winfo_reqwidth()), ('#FFFFFF', before[1]))
        text.master.event_generate('<Leave>')
        self.assertEqual((text.cget('fg'), text.winfo_reqwidth()), before)

    def test_url_is_logged_if_no_browser_opens(self):
        for behaviour in ({'return_value': False}, {'side_effect': OSError('no browser')}):
            with mock.patch.object(luxor_info.webbrowser, 'open', **behaviour):
                self.app.open_guide()
            self.assertIn(luxor_info.STEAM_GUIDE_URL, self.app.log.get('1.0', 'end'))
            self.app.log.configure(state='normal')
            self.app.log.delete('1.0', 'end')


if __name__ == '__main__':
    unittest.main()
