"""Tests for version profiles, patching, backup protection and GUI state.

Install and restore run against small synthetic launchers in temporary folders.
Tests against the real launchers need LUXOR_DE_EXE / LUXOR_EN_EXE (see README)
and are skipped otherwise. Game files are only ever read.
"""
import contextlib
import dataclasses
import io
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import luxor_cursor
import luxor_fix
import luxor_fullscreen
import luxor_status
from luxor_fix import PROFILE_DE, PROFILE_EN, identify, sha256

INI = b'[Game]\r\nGraphicsAPI_1=gfx2d_dx8.dll\r\nGraphicsAPI_2=gfx2d_ogl.dll\r\nGraphicsAPI_3=gfx2d_dd7.dll\r\n'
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
    """Synthetic counterpart of a real profile; keeps its RVAs and cursor flag."""
    def __init__(self, real, filler):
        self.unpacked = synthetic_exe(real.patches, filler)
        self.packed = b'packed ' + real.key.encode()
        self.game = b'game.dmg ' + real.key.encode()
        patched = bytearray(self.unpacked)
        for rva, (_, new) in real.patches.items():
            patched[rva - 0xC00:rva - 0xC00 + len(new)] = new
        self.patched = bytes(patched)
        self.profile = dataclasses.replace(
            real, original_size=len(self.packed), original_sha256=sha256(self.packed),
            unpacked_size=len(self.unpacked), patched_sha256=sha256(self.patched),
            game_sha256=sha256(self.game))


class ProfileTest(unittest.TestCase):
    def test_german_profile_is_unchanged_from_v030(self):
        self.assertEqual(PROFILE_DE.original_size, 91728)
        self.assertEqual(PROFILE_DE.unpacked_size, 157264)
        self.assertEqual(PROFILE_DE.original_sha256, '334e7cc50d81500a2bf59d1592b063d1a2da43bb7f672a6ac4da60f0030747cc')
        self.assertEqual(PROFILE_DE.patched_sha256, 'a14894451ca5f127a4df715bd3b00c8d0aa92379441468c202598a64e51f511a')
        self.assertEqual(PROFILE_DE.patches, {0x17C0: (CALL, REPLACEMENT), 0x17EC: (CALL, REPLACEMENT)})
        self.assertTrue(PROFILE_DE.cursor_supported)

    def test_english_profile(self):
        self.assertEqual(PROFILE_EN.patches, {0x1643: (CALL, REPLACEMENT), 0x166F: (CALL, REPLACEMENT)})
        self.assertFalse(PROFILE_EN.cursor_supported)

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


class FolderTest(unittest.TestCase):
    def setUp(self):
        self.de, self.en = Fake(PROFILE_DE, 0x90), Fake(PROFILE_EN, 0xCC)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.game = Path(tmp.name) / 'Luxor'
        self.game.mkdir()
        assets = Path(tmp.name) / 'assets'
        assets.mkdir()
        (assets / 'D3D8.dll').write_bytes(b'dgVoodoo stand-in')
        (assets / 'dgVoodoo.conf').write_bytes((ROOT / 'dgvoodoo' / 'dgVoodoo.conf').read_bytes())
        unpacked = {f.packed: f.unpacked for f in (self.de, self.en)}
        for patcher in (
                mock.patch.object(luxor_fix, 'PROFILES', (self.de.profile, self.en.profile)),
                mock.patch.object(luxor_fix, 'game_running', lambda: False),
                mock.patch.object(luxor_fix, 'find_upx', lambda explicit=None: 'upx'),
                mock.patch.object(luxor_fix, 'unpack_exe', lambda original, upx: unpacked[original]),
                mock.patch.object(luxor_fullscreen, 'ASSET_DIR', assets),
                mock.patch.object(luxor_fullscreen, 'EXPECTED_D3D8_SHA256', sha256(b'dgVoodoo stand-in')),
                contextlib.redirect_stdout(io.StringIO())):
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)

    def populate(self, fake):
        for name, data in (('LUXOR.exe', fake.packed), ('game.dmg', fake.game),
                           ('luxor.ini', INI), ('Steam.dll', b'steam')):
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


class InstallTest(FolderTest):
    def test_german_install_and_restore(self):
        self.populate(self.de)
        before = self.snapshot()
        self.install()
        files = self.snapshot()
        self.assertEqual(files['LUXOR.exe'], self.de.patched)
        self.assertEqual(files['LUXOR.exe.backup'], self.de.packed)
        self.assertIn(luxor_cursor.DLL_NAME, files)
        self.assertTrue(luxor_cursor.cursor_status(self.game))
        self.assertTrue(luxor_fullscreen.fullscreen_status(self.game))
        self.restore()
        after = self.snapshot()
        self.assertEqual({n: after[n] for n in before}, before)
        self.assertEqual(set(after) - set(before), {'LUXOR.exe.backup', 'luxor.ini.visique-backup'})

    def test_english_install_and_restore_without_cursor_fix(self):
        self.populate(self.en)
        before = self.snapshot()
        self.install()
        files = self.snapshot()
        self.assertEqual(files['LUXOR.exe'], self.en.patched)
        self.assertEqual(files['LUXOR.exe.backup'], self.en.packed)
        self.assertEqual(files['luxor.ini'], INI)
        self.assertNotIn(luxor_cursor.DLL_NAME, files)
        self.assertNotIn(luxor_cursor.MANIFEST_NAME, files)
        self.assertTrue(luxor_fullscreen.fullscreen_status(self.game))
        self.install()  # already installed: nothing to do
        self.assertEqual(self.snapshot(), files)
        self.restore()
        self.assertEqual(self.snapshot(), {**before, 'LUXOR.exe.backup': self.en.packed})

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

    def test_german_cursor_fix_is_removed_after_language_change(self):
        self.populate(self.de)
        self.install()
        # Steam replaces the game files but leaves ours; luxor.ini may survive too.
        (self.game / 'LUXOR.exe').write_bytes(self.en.packed)
        (self.game / 'game.dmg').write_bytes(self.en.game)
        self.assert_refused(self.install, 'LUXOR.exe.backup gehoert zu')
        (self.game / 'LUXOR.exe.backup').unlink()
        self.install()
        files = self.snapshot()
        self.assertEqual(files['LUXOR.exe'], self.en.patched)
        self.assertEqual(files['luxor.ini'], INI)
        self.assertNotIn(luxor_cursor.DLL_NAME, files)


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

    def test_german(self):
        self.populate(self.de)
        self.assert_state('Originalversion erkannt. Kompatibilitäts-, Vollbild- und Cursor-Fix verfügbar.', True, False)
        self.install()
        self.assert_state('EXE, Vollbild- und Cursor-Fix installiert.', False, True)
        self.restore()
        self.assert_state('Originalversion erkannt.', True, True)

    def test_english_never_claims_cursor_fix(self):
        self.populate(self.en)
        state = self.assert_state('Englische Steam-Version erkannt.', True, False)
        self.assertIn('Cursor-Fix für diese Version noch nicht verfügbar', state.status)
        self.install()
        state = self.assert_state('EXE und Vollbild-Fix installiert.', False, True)
        self.assertIn('Cursor-Fix für diese Version noch nicht verfügbar', state.status)
        (self.game / 'D3D8.dll').unlink()
        self.assert_state('Vollbild-Fix kann ergänzt werden.', True, True)

    def test_missing_cursor_asset_only_blocks_german(self):
        with mock.patch.object(luxor_cursor, 'ASSET', self.game / 'missing.dll'):
            self.populate(self.en)
            self.assert_state('verfügbar', True, False)
            self.populate(self.de)
            self.assert_state('dgVoodoo- oder Cursor-Dateien fehlen', False, False)

    def test_backup_of_other_version(self):
        self.populate(self.en)
        (self.game / 'LUXOR.exe.backup').write_bytes(self.de.packed)
        state = self.assert_state('gehören zu einer anderen Version', False, False)
        self.assertIn('LUXOR.exe.backup gehoert zu "Deutsche Steam-Version"', state.detail)


if __name__ == '__main__':
    unittest.main()
