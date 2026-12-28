/*
 * Runs visique_cursor.dll against the real core.dll and ui2.dll of one game
 * version, without starting the game. See cursorfix/README.md.
 *
 *   test_cursor.exe <folder> known|unknown
 *
 * <folder> is a TEMPORARY copy of the game DLLs plus visique_cursor.dll, with
 * gfx2d_dx8.dll replaced by a stub (this file, compiled with -DSTUB).
 * Dialogs are created and stacked by the game's own code. Only the game's memory
 * manager is replaced, because the game executable normally sets it up.
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MARKER ((void *)0x1234)

#ifdef STUB
__declspec(dllexport) void *__stdcall CreateGfxSubsystem(void) { return MARKER; }
#else

/* __fastcall with an unused edx has the same calling convention as __thiscall. */
typedef void *(__fastcall *Ctor)(void *self, void *edx);
typedef void (__fastcall *Push)(void *self, void *edx, void *dialog);
typedef void (__fastcall *Pop)(void *self, void *edx);
typedef void *(__cdecl *AllocWidget)(const char *name, const char *type);
typedef void (__cdecl *SetWindowFn)(HWND);
typedef void *(__stdcall *Create)(void);

static int g_failed;
static void check(const char *what, int ok)
{
    printf("  %s %s\n", ok ? "ok  " : "FAIL", what);
    fflush(stdout);
    if (!ok) g_failed = 1;
}

static void *__fastcall mem_alloc(void *self, void *edx, int bank, unsigned size, const char *file, unsigned line)
{
    (void)self; (void)edx; (void)bank; (void)file; (void)line;
    return calloc(1, size);
}
static int __fastcall mem_free(void *self, void *edx, int bank, void *p)
{
    (void)self; (void)edx; (void)bank;
    free(p);
    return 0;
}

static void *need(HMODULE m, const char *name)
{
    void *p = (void *)GetProcAddress(m, name);
    if (!p) { printf("missing export %s\n", name); exit(2); }
    return p;
}

static void replace_import(HMODULE m, void *from, void *to)
{
    BYTE *base = (BYTE *)m;
    IMAGE_NT_HEADERS *nt = (IMAGE_NT_HEADERS *)(base + ((IMAGE_DOS_HEADER *)base)->e_lfanew);
    IMAGE_IMPORT_DESCRIPTOR *d = (IMAGE_IMPORT_DESCRIPTOR *)
        (base + nt->OptionalHeader.DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT].VirtualAddress);
    for (; d->Name; d++)
        for (void **slot = (void **)(base + d->FirstThunk); *slot; slot++)
            if (*slot == from) {
                DWORD old;
                VirtualProtect(slot, sizeof *slot, PAGE_READWRITE, &old);
                *slot = to;
                VirtualProtect(slot, sizeof *slot, old, &old);
            }
}

static void pump(DWORD ms)
{
    DWORD end = GetTickCount() + ms;
    MSG msg;
    while ((int)(end - GetTickCount()) > 0) {
        while (PeekMessageA(&msg, NULL, 0, 0, PM_REMOVE)) DispatchMessageA(&msg);
        Sleep(5);
    }
}

/* Like a mouse move over the playfield: the window procedure sets the arrow. */
static int cursor_visible(HWND hwnd)
{
    pump(220);  /* the DLL polls every 100 ms */
    SendMessageA(hwnd, WM_SETCURSOR, (WPARAM)hwnd, MAKELPARAM(HTCLIENT, WM_MOUSEMOVE));
    return GetCursor() != NULL;
}

int main(int argc, char **argv)
{
    if (argc != 3 || !SetCurrentDirectoryA(argv[1])) return 2;
    int known = strcmp(argv[2], "known") == 0;
    char dir[MAX_PATH], path[MAX_PATH + 32];
    GetCurrentDirectoryA(sizeof dir, dir);
    SetDllDirectoryA(dir);
    HMODULE core = LoadLibraryA("core.dll"), ui2 = LoadLibraryA("ui2.dll");
    if (!core || !ui2) { printf("cannot load game DLLs (%lu)\n", GetLastError()); return 2; }

    replace_import(ui2, need(core, "?alloc@MemoryMgr@@QAEPAXHIPBDI@Z"), (void *)mem_alloc);
    replace_import(ui2, need(core, "?free@MemoryMgr@@QAEHHPAX@Z"), (void *)mem_free);
    void **g_ui = need(ui2, "?g_ui@@3PAVuiSubsystem@@A");
    Push push = need(ui2, "?_pushDialog@uiSubsystem@@IAEXPAVuiDialog@@@Z");
    Pop pop = need(ui2, "?_popDialog@uiSubsystem@@IAEXXZ");
    AllocWidget alloc = need(ui2, "?allocWidget@uiWidget@@SAPAV1@PBD0@Z");
    void *ui = calloc(1, 4096);
    ((Ctor)need(ui2, "??0uiSubsystem@@QAE@XZ"))(ui, NULL);
    check("game constructor sets g_ui", *g_ui == ui);

    WNDCLASSA wc = { 0 };
    wc.lpfnWndProc = DefWindowProcA;
    wc.hInstance = GetModuleHandleA(NULL);
    wc.lpszClassName = "visique_cursor_test";
    wc.hCursor = LoadCursorA(NULL, (LPCSTR)IDC_ARROW);
    wc.hbrBackground = (HBRUSH)(COLOR_WINDOW + 1);
    RegisterClassA(&wc);
    POINT pt;
    GetCursorPos(&pt);
    HWND hwnd = CreateWindowExA(WS_EX_TOPMOST, wc.lpszClassName, "VISIQUE cursor test", WS_POPUP | WS_VISIBLE,
                                pt.x - 200, pt.y - 150, 400, 300, NULL, NULL, wc.hInstance, NULL);
    ((SetWindowFn)need(core, "?SetWindow@Platform@@YAXPAUHWND__@@@Z"))(hwnd);
    SetForegroundWindow(hwnd);
    pump(200);

    snprintf(path, sizeof path, "%s\\visique_cursor.dll", dir);
    HMODULE vq = LoadLibraryA(path);
    if (!vq) { printf("cannot load visique_cursor.dll (%lu)\n", GetLastError()); return 2; }
    check("CreateGfxSubsystem is forwarded", ((Create)need(vq, "CreateGfxSubsystem"))() == MARKER);

    RECT rc;
    GetWindowRect(hwnd, &rc);
    GetCursorPos(&pt);
    if (GetForegroundWindow() != hwnd || !PtInRect(&rc, pt)) {
        printf("INCONCLUSIVE: test window is not in the foreground or the mouse was moved away\n");
        return 3;
    }

    void *menu = alloc("Main", "uiDialog"), *game = alloc("Game", "uiDialog"), *pause = alloc("Banner_Paused", "uiDialog");
    if (!menu || !game || !pause) { printf("allocWidget failed\n"); return 2; }
    check("no dialog: visible", cursor_visible(hwnd));
    push(ui, NULL, menu);
    check("menu: visible", cursor_visible(hwnd));
    push(ui, NULL, game);
    check(known ? "game: hidden" : "game, unknown ui2.dll: stays visible", cursor_visible(hwnd) == !known);
    push(ui, NULL, pause);
    check("pause: visible", cursor_visible(hwnd));
    pop(ui, NULL);
    check(known ? "game resumed: hidden" : "game resumed, unknown ui2.dll: stays visible", cursor_visible(hwnd) == !known);
    *g_ui = (void *)0x10;
    check("invalid ui pointer: visible, no crash", cursor_visible(hwnd));
    *g_ui = ui;
    pop(ui, NULL);
    check("back in menu: visible", cursor_visible(hwnd));

    DestroyWindow(hwnd);
    printf(g_failed ? "FAILED\n" : "PASSED\n");
    fflush(stdout);
    ExitProcess(g_failed);
}
#endif
