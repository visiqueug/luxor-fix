# visique_cursor.dll

Hides the Windows cursor during Luxor 1 gameplay. Loaded by `core.dll!LoadGraphicsAPI`
through `luxor.ini` (`GraphicsAPI_1=visique_cursor.dll`) and forwards
`CreateGfxSubsystem` to `gfx2d_dx8.dll` unchanged.

## How it works

- A thread timer (100 ms) on the game's main thread reads the top ui2 dialog:
  `g_ui` → `[ui+0x2C]` → `[node]` → name at `+0x1C`. Name `Game` means gameplay.
- A thread-local `WH_CALLWNDPROCRET` hook calls `SetCursor(NULL)` after
  `WM_SETCURSOR` has been handled, while in gameplay.
- The window procedure chain (game → dgVoodoo) is never modified. An earlier
  subclassing prototype recursed with dgVoodoo's own subclass and crashed
  (`0xC000041D`).
- One DLL supports two `ui2.dll` builds, listed in `g_builds` in `visique_cursor.c`:

  | | German Steam version | English Steam version |
  |---|---|---|
  | Timestamp / image size | `0x42CB840F` / `0x2E000` | `0x42667674` / `0x2E000` |
  | `g_ui` (export) | `0x28BC0` | `0x29280` |
  | `topDialog` (export), contains `+0x2C` | `0xAA50` | `0xBF90` |
  | Name copy in `allocWidget`, contains `+0x1C` | `0xE618` | `0xF978` |

  The structure offsets are the same in both builds, but were read from the code of
  each build. The DLL compares all of these values, including the instruction bytes,
  with the loaded module. If anything differs, it only forwards and leaves the cursor
  untouched.
- Game memory is read with `ReadProcessMemory`, so an invalid pointer means "no
  dialog" instead of an access violation.
- `visique_cursor.log` in the game folder names the detected build and every change of
  the top dialog.

## Build

Requires Zig 0.13.0 (portable, `zig-windows-x86_64-0.13.0.zip`,
SHA256 `d859994725ef9402381e557c60bb57497215682e355204d754ee3df75ee3c158`).

```
zig cc -target x86-windows-gnu -O2 -shared -s -Wall ^
    -o visique_cursor.dll visique_cursor.c visique_cursor.def -luser32
```

The linker writes the build time into the 4-byte timestamp at offset `0x80`, so every
build has a different SHA256. All other bytes are identical; to verify the committed DLL,
rebuild it and compare the files without these 4 bytes. The patcher pins the
committed `visique_cursor.dll`; after a rebuild, update `EXPECTED_DLL_SHA256` in
`luxor_cursor.py` and the hash in the main `README.md`. Hashes of published DLLs must
remain accepted there (`LEGACY_DLL_SHA256`), otherwise old installations cannot be
updated or restored.

## Test without the game

`test_cursor.c` loads the original `core.dll` and `ui2.dll`, lets the game's own code
create and stack the dialogs, and checks whether the cursor is hidden. A small window
appears under the mouse pointer for a few seconds; do not move the mouse meanwhile.
It does not cover the launcher, Direct3D or dgVoodoo.

```
mkdir harness
zig cc -target x86-windows-gnu -O2 -shared -s -DSTUB -o harness/gfx2d_dx8.dll test_cursor.c stub.def
zig cc -target x86-windows-gnu -O2 -s -Wno-incompatible-function-pointer-types ^
    -o harness/test_cursor.exe test_cursor.c -luser32
```

`stub.def` is `visique_cursor.def` with `LIBRARY gfx2d_dx8`. Set `LUXOR_CURSOR_TEST` to
the `harness` folder and run the tests as described in the main `README.md`.
