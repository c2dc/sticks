"""Backend launcher used by scripts/dev.mjs.

Equivalent to:
    python -m uvicorn app.main:app --host 127.0.0.1 --port $STICKS_BACKEND_PORT --reload --reload-dir app

The port comes from STICKS_BACKEND_PORT (the repository-root .env, passed through
by dev.mjs), falling back to 6310 when unset.

On Windows, dev.mjs spawns this process detached (no console) so the uvicorn
reloader's CTRL_C_EVENT never reaches Vite. A console-less parent makes every
child that uvicorn's reloader spawns open a NEW VISIBLE console window. To avoid
that, we allocate a console here and hide it before starting uvicorn, so the
reloader and its worker inherit the hidden console.

Run with cwd = apps/backend.
"""

import os
import sys

DEFAULT_BACKEND_PORT = 6310


def _backend_port() -> int:
    """Backend port from STICKS_BACKEND_PORT, else the 6310 default."""
    raw = os.environ.get("STICKS_BACKEND_PORT", "")
    try:
        port = int(raw)
    except ValueError:
        return DEFAULT_BACKEND_PORT
    return port if 0 < port < 65536 else DEFAULT_BACKEND_PORT


def _hide_console_windows() -> None:
    import ctypes

    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    # Fails (returns 0) if a console already exists; that is fine.
    kernel32.AllocConsole()
    hwnd = kernel32.GetConsoleWindow()
    if hwnd:
        user32.ShowWindow(hwnd, 0)  # SW_HIDE


def main() -> None:
    if sys.platform == "win32":
        _hide_console_windows()

    import uvicorn

    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=_backend_port(),
        reload=True,
        reload_dirs=["app"],
    )


if __name__ == "__main__":
    main()
