/*
 * VISIQUE Luxor Fix - gameplay cursor hider.
 *
 * Loaded by core.dll!LoadGraphicsAPI via luxor.ini (GraphicsAPI_1). Forwards
 * CreateGfxSubsystem to the original gfx2d_dx8.dll unchanged and hides the
 * Windows cursor while the "Game" dialog is the top-most ui2 dialog
 * (i.e. during actual gameplay).
 *
 * The window procedure chain (game -> dgVoodoo) is never modified. Instead a
 * thread timer polls the dialog state and a thread-local WH_CALLWNDPROCRET
 * hook re-applies SetCursor(NULL) after each WM_SETCURSOR has been handled.
 * Both run on the game's main thread (Platform::MessagePump dispatches all
 * thread messages), so ui2 state is only read from the thread that owns it.
 *
 * Two ui2.dll builds are supported, German and English Steam version. Both use
 *   g_ui -> uiSubsystem*, [ui+0x2C] -> dialog stack node,
 *   [node] -> uiDialog*, widget name char[32] at +0x1C
 * This was derived from the code of each build separately. Before the cursor
 * logic is armed, the loaded module must match one entry of g_builds including
 * the instructions that contain these offsets. Any other ui2.dll build disables
 * the cursor logic (forwarding only).
 */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>

#define OFS_DIALOG_TOP  0x2C
#define OFS_WIDGET_NAME 0x1C
#define WIDGET_NAME_LEN 0x20
#define TIMER_MS        100

typedef void *(__stdcall *CreateGfxFn)(void);
typedef HWND (__cdecl *GetWindowFn)(void);

typedef struct {
    const char *label;
    DWORD timestamp, imageSize;
    DWORD rvaUi;         /* exported ?g_ui@@3PAVuiSubsystem@@A */
    DWORD rvaTopDialog;  /* exported ?topDialog@uiSubsystem@@QAEPAVuiDialog@@XZ */
    DWORD rvaNameCopy;   /* inside uiWidget::allocWidget: strncpy(w + 0x1C, name, 0x20) */
    BYTE nameCopy[7];
} Ui2Build;

static const Ui2Build g_builds[] = {
    { "German Steam version", 0x42cb840f, 0x2e000, 0x28bc0, 0xaa50, 0xe618,
      { 0x6a, 0x20, 0x52, 0x8d, 0x46, 0x1c, 0x50 } },
    { "English Steam version", 0x42667674, 0x2e000, 0x29280, 0xbf90, 0xf978,
      { 0x6a, 0x20, 0x8d, 0x46, 0x1c, 0x52, 0x50 } },
};

/* topDialog(): mov eax,[ecx+2Ch]; test eax,eax; jnz +1; ret; mov eax,[eax]; ret */
static const BYTE g_topDialogCode[11] = {
    0x8b, 0x41, OFS_DIALOG_TOP, 0x85, 0xc0, 0x75, 0x01, 0xc3, 0x8b, 0x00, 0xc3
};

static HMODULE g_self;
static CreateGfxFn g_realCreate;
static GetWindowFn g_getWindow;
static void **g_uiPtr;
static HHOOK g_hook;
static int g_armed;
static int g_inGame = -1;
static char g_lastName[WIDGET_NAME_LEN];
static FILE *g_log;

static void vqlog(const char *fmt, ...)
{
    if (!g_log) {
        char path[MAX_PATH];
        DWORD n = GetModuleFileNameA(g_self, path, MAX_PATH);
        while (n && path[n - 1] != '\\') n--;
        strcpy(path + n, "visique_cursor.log");
        g_log = fopen(path, "w");
        if (!g_log) return;
    }
    va_list ap;
    va_start(ap, fmt);
    vfprintf(g_log, fmt, ap);
    va_end(ap);
    fputc('\n', g_log);
    fflush(g_log);
}

/* Returns the matching build only if every check on the loaded module passes. */
static const Ui2Build *identify_ui2(HMODULE ui2)
{
    BYTE *base = (BYTE *)ui2;
    IMAGE_NT_HEADERS *nt = (IMAGE_NT_HEADERS *)(base + ((IMAGE_DOS_HEADER *)base)->e_lfanew);
    DWORD timestamp = nt->FileHeader.TimeDateStamp;
    DWORD size = nt->OptionalHeader.SizeOfImage;
    vqlog("ui2.dll timestamp=0x%08lx size=0x%lx", (unsigned long)timestamp, (unsigned long)size);
    for (unsigned i = 0; i < sizeof g_builds / sizeof *g_builds; i++) {
        const Ui2Build *b = &g_builds[i];
        if (b->timestamp != timestamp || b->imageSize != size) continue;
        if ((BYTE *)GetProcAddress(ui2, "?g_ui@@3PAVuiSubsystem@@A") != base + b->rvaUi ||
            (BYTE *)GetProcAddress(ui2, "?topDialog@uiSubsystem@@QAEPAVuiDialog@@XZ") != base + b->rvaTopDialog ||
            memcmp(base + b->rvaTopDialog, g_topDialogCode, sizeof g_topDialogCode) != 0 ||
            memcmp(base + b->rvaNameCopy, b->nameCopy, sizeof b->nameCopy) != 0) {
            vqlog("ui2.dll looks like the %s, but its code differs", b->label);
            return NULL;
        }
        vqlog("ui2.dll build: %s", b->label);
        return b;
    }
    return NULL;
}

/* Reads game memory without faulting on an invalid address. */
static int safe_read(const void *address, void *out, SIZE_T size)
{
    SIZE_T done = 0;
    return address && ReadProcessMemory(GetCurrentProcess(), address, out, size, &done) && done == size;
}

/* Copies the name of the top-most dialog, "" if there is none. Main thread only. */
static void top_dialog_name(char name[WIDGET_NAME_LEN])
{
    BYTE *ui, *node, *dialog;
    if (!safe_read(g_uiPtr, &ui, sizeof ui) || !ui ||
        !safe_read(ui + OFS_DIALOG_TOP, &node, sizeof node) ||
        !safe_read(node, &dialog, sizeof dialog) || !dialog ||
        !safe_read(dialog + OFS_WIDGET_NAME, name, WIDGET_NAME_LEN)) {
        name[0] = 0;
        return;
    }
    name[WIDGET_NAME_LEN - 1] = 0;
}

/* True if the cursor is inside the client area of the active game window. */
static int cursor_over_game(void)
{
    HWND hwnd = g_getWindow();
    POINT pt;
    RECT rc;
    if (!hwnd || GetForegroundWindow() != hwnd || !GetCursorPos(&pt)) return 0;
    if (!GetClientRect(hwnd, &rc)) return 0;
    ScreenToClient(hwnd, &pt);
    return PtInRect(&rc, pt);
}

static void CALLBACK on_timer(HWND hwnd, UINT msg, UINT_PTR id, DWORD time)
{
    (void)hwnd; (void)msg; (void)id; (void)time;
    char cur[WIDGET_NAME_LEN];
    top_dialog_name(cur);
    if (strcmp(cur, g_lastName) != 0) {
        vqlog("top dialog: \"%s\"", cur);
        strcpy(g_lastName, cur);
    }
    int inGame = strcmp(cur, "Game") == 0;
    if (inGame != g_inGame) {
        g_inGame = inGame;
        vqlog("gameplay cursor %s", inGame ? "hidden" : "shown");
        if (!inGame && cursor_over_game())
            SetCursor(LoadCursorA(NULL, (LPCSTR)IDC_ARROW));
    }
    if (inGame && cursor_over_game())
        SetCursor(NULL);
}

/* Runs after the window procedure handled a message; never alters results. */
static LRESULT CALLBACK on_wndproc_ret(int code, WPARAM wp, LPARAM lp)
{
    if (code == HC_ACTION && g_inGame == 1) {
        const CWPRETSTRUCT *m = (const CWPRETSTRUCT *)lp;
        if (m->message == WM_SETCURSOR && LOWORD(m->lParam) == HTCLIENT &&
            m->hwnd == g_getWindow())
            SetCursor(NULL);
    }
    return CallNextHookEx(g_hook, code, wp, lp);
}

/* Called on the game's main thread (from CreateGfxSubsystem). */
static void init_cursor_logic(void)
{
    HMODULE ui2 = GetModuleHandleA("ui2.dll");
    HMODULE core = GetModuleHandleA("core.dll");
    if (!ui2 || !core) {
        vqlog("ui2.dll/core.dll not loaded - cursor logic disabled");
        return;
    }
    const Ui2Build *build = identify_ui2(ui2);
    if (!build) {
        vqlog("unsupported ui2.dll build - cursor logic disabled");
        return;
    }
    g_uiPtr = (void **)((BYTE *)ui2 + build->rvaUi);
    g_getWindow = (GetWindowFn)GetProcAddress(core, "?GetWindow@Platform@@YAPAUHWND__@@XZ");
    if (!g_getWindow) {
        vqlog("required export missing - cursor logic disabled");
        return;
    }
    HWND hwnd = g_getWindow();
    DWORD tid = GetCurrentThreadId();
    vqlog("init on thread %lu, window %p (owner thread %lu)", (unsigned long)tid,
          (void *)hwnd, hwnd ? (unsigned long)GetWindowThreadProcessId(hwnd, NULL) : 0ul);
    if (!SetTimer(NULL, 0, TIMER_MS, on_timer)) {
        vqlog("SetTimer failed (%lu) - cursor logic disabled", GetLastError());
        return;
    }
    g_hook = SetWindowsHookExA(WH_CALLWNDPROCRET, on_wndproc_ret, NULL, tid);
    vqlog("cursor logic armed (hook %s)", g_hook ? "ok" : "failed");
}

__declspec(dllexport) void *__stdcall CreateGfxSubsystem(void)
{
    if (!g_realCreate) {
        char path[MAX_PATH];
        DWORD n = GetModuleFileNameA(g_self, path, MAX_PATH);
        while (n && path[n - 1] != '\\') n--;
        strcpy(path + n, "gfx2d_dx8.dll");
        HMODULE real = LoadLibraryExA(path, NULL, LOAD_WITH_ALTERED_SEARCH_PATH);
        if (!real) {
            vqlog("failed to load %s (error %lu)", path, GetLastError());
            return NULL;
        }
        g_realCreate = (CreateGfxFn)GetProcAddress(real, "CreateGfxSubsystem");
        if (!g_realCreate) {
            vqlog("gfx2d_dx8.dll has no CreateGfxSubsystem");
            return NULL;
        }
        vqlog("VISIQUE cursor fix: forwarding to %s", path);
    }
    if (!g_armed) {
        g_armed = 1;
        init_cursor_logic();
    }
    return g_realCreate();
}

BOOL WINAPI DllMain(HINSTANCE inst, DWORD reason, LPVOID reserved)
{
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        g_self = inst;
        DisableThreadLibraryCalls(inst);
    }
    return TRUE;
}
