"""Run a Windows desktop Electron smoke test strictly on a private non-interactive desktop.

Never launches any GUI process on the user's interactive desktop. Always verifies
desktop isolation first with a windowless child probe; if OS isolation is
unavailable, exits with dedicated code 75 without starting the target executable.

Also provides a built-in `--verify-topmost <out_json>` probe that runs strictly
inside the same private desktop to create a borderless fullscreen dummy target
window and verify the HS Copilot overlay's real Win32 Z-order, WS_EX_TOPMOST,
WS_EX_TRANSPARENT (click-through lock), and non-focus-stealing behavior.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time
import uuid

ISOLATION_UNAVAILABLE_RC = 75

if sys.platform != "win32":
    raise SystemExit(ISOLATION_UNAVAILABLE_RC)

user = c.WinDLL("user32", use_last_error=True)
kernel = c.WinDLL("kernel32", use_last_error=True)


def _bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype, fn.argtypes = result, args
    return fn


def _checked(result):
    if not result:
        raise c.WinError(c.get_last_error())
    return result


class _Startup(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR),
        ("title", w.LPWSTR), ("geometry", w.DWORD * 7), ("flags", w.DWORD),
        ("show", w.WORD), ("length", w.WORD), ("data", w.LPVOID),
        ("stdio", w.HANDLE * 3),
    ]


class _ProcessInfo(c.Structure):
    _fields_ = [
        ("process", w.HANDLE), ("thread", w.HANDLE),
        ("pid", w.DWORD), ("tid", w.DWORD),
    ]


class _Rect(c.Structure):
    _fields_ = [("left", w.LONG), ("top", w.LONG), ("right", w.LONG), ("bottom", w.LONG)]


_create_desktop = _bind(user, "CreateDesktopW", w.HANDLE, w.LPCWSTR, w.LPCWSTR,
                        w.LPVOID, w.DWORD, w.DWORD, w.LPVOID)
_close_desktop = _bind(user, "CloseDesktop", w.BOOL, w.HANDLE)
_create_process = _bind(kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR,
                        w.LPVOID, w.LPVOID, w.BOOL, w.DWORD, w.LPVOID, w.LPCWSTR,
                        c.POINTER(_Startup), c.POINTER(_ProcessInfo))
_wait = _bind(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
_get_rc = _bind(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
_terminate = _bind(kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
_terminate_job = _bind(kernel, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
_close = _bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
_create_job = _bind(kernel, "CreateJobObjectW", w.HANDLE, w.LPVOID, w.LPCWSTR)
_set_job_info = _bind(kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, w.LPVOID, w.DWORD)
_assign_job = _bind(kernel, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
_resume_thread = _bind(kernel, "ResumeThread", w.DWORD, w.HANDLE)

_get_system_metrics = _bind(user, "GetSystemMetrics", c.c_int, c.c_int)
_create_window_ex = _bind(user, "CreateWindowExW", w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
                          c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
_destroy_window = _bind(user, "DestroyWindow", w.BOOL, w.HWND)
_show_window = _bind(user, "ShowWindow", w.BOOL, w.HWND, c.c_int)
_set_foreground = _bind(user, "SetForegroundWindow", w.BOOL, w.HWND)
_get_foreground = _bind(user, "GetForegroundWindow", w.HWND)
_is_window_visible = _bind(user, "IsWindowVisible", w.BOOL, w.HWND)
_get_window_long_ptr = _bind(user, "GetWindowLongPtrW", c.c_ssize_t, w.HWND, c.c_int)
_get_window_rect = _bind(user, "GetWindowRect", w.BOOL, w.HWND, c.POINTER(_Rect))
_get_window_thread_pid = _bind(user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD))
_get_window_text = _bind(user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
_ENUM_PROC = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
_enum_windows = _bind(user, "EnumWindows", w.BOOL, _ENUM_PROC, w.LPARAM)

_GWL_EXSTYLE = -20
_WS_POPUP = 0x80000000
_WS_VISIBLE = 0x10000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_LAYERED = 0x00080000


def own_desktop() -> str:
    tid = _bind(kernel, "GetCurrentThreadId", w.DWORD)()
    desktop = _checked(_bind(user, "GetThreadDesktop", w.HANDLE, w.DWORD)(tid))
    name = c.create_unicode_buffer(256)
    fn = _bind(user, "GetUserObjectInformationW", w.BOOL, w.HANDLE, c.c_int,
               w.LPVOID, w.DWORD, c.POINTER(w.DWORD))
    _checked(fn(desktop, 2, name, c.sizeof(name), c.byref(w.DWORD())))
    return name.value


def _verify_topmost_child(out_json: Path, target_pid: int) -> int:
    """Run strictly inside the private desktop to verify overlay Z-order & styles over a borderless fullscreen target."""
    if not own_desktop().startswith("HSCopilotAccept_"):
        raise RuntimeError("Refusing to create mock borderless window outside isolated desktop")
    width = max(800, _get_system_metrics(0))
    height = max(600, _get_system_metrics(1))
    # Built-in 'STATIC' class requires no WndProc registration and renders a pure borderless popup target.
    hwnd_target = _checked(_create_window_ex(
        0, "STATIC", "HSCopilotMockBorderlessTarget",
        _WS_POPUP | _WS_VISIBLE, 0, 0, width, height,
        None, None, None, None,
    ))
    try:
        _show_window(hwnd_target, 5)  # SW_SHOW
        _set_foreground(hwnd_target)
        time.sleep(0.15)

        windows: list[dict] = []

        @_ENUM_PROC
        def _cb(hwnd, _lparam):
            if not _is_window_visible(hwnd):
                return True
            pid = w.DWORD()
            _get_window_thread_pid(hwnd, c.byref(pid))
            ex_style = int(_get_window_long_ptr(hwnd, _GWL_EXSTYLE))
            rect = _Rect()
            _get_window_rect(hwnd, c.byref(rect))
            buf = c.create_unicode_buffer(128)
            _get_window_text(hwnd, buf, 128)
            windows.append({
                "hwnd": int(hwnd),
                "pid": int(pid.value),
                "ex_style": ex_style,
                "topmost": bool(ex_style & _WS_EX_TOPMOST),
                "transparent": bool(ex_style & _WS_EX_TRANSPARENT),
                "layered": bool(ex_style & _WS_EX_LAYERED),
                "width": rect.right - rect.left,
                "height": rect.bottom - rect.top,
                "title": buf.value,
            })
            return True

        _enum_windows(_cb, 0)
        fg = int(_get_foreground() or 0)
        target_idx = next((i for i, item in enumerate(windows) if item["hwnd"] == int(hwnd_target)), None)
        overlay_idx = next(
            (i for i, item in enumerate(windows) if item["pid"] == target_pid and item["topmost"]),
            None,
        )
        overlay_info = windows[overlay_idx] if overlay_idx is not None else None
        result = {
            "desktop": own_desktop(),
            "borderless_target_size": [width, height],
            "target_found": target_idx is not None,
            "overlay_found": overlay_info is not None,
            "overlay_topmost": bool(overlay_info and overlay_info["topmost"]),
            "overlay_transparent": bool(overlay_info and overlay_info["transparent"]),
            "overlay_layered": bool(overlay_info and overlay_info["layered"]),
            "above_borderless_fullscreen": (
                overlay_idx is not None and target_idx is not None and overlay_idx < target_idx
            ),
            "stole_focus": bool(overlay_info and fg == overlay_info["hwnd"]),
            "overlay_size": [overlay_info["width"], overlay_info["height"]] if overlay_info else None,
        }
        out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0
    finally:
        _destroy_window(hwnd_target)


class PrivateProcess:
    """Process launched on an isolated Windows desktop inside a kill-on-close JobObject."""

    def __init__(self, desktop_name: str, args: list[str], cwd: Path, env: dict[str, str], monitored: bool = True):
        self.args = args
        self.handle = None
        self.job = None
        self.pid = 0
        si = _Startup(
            cb=c.sizeof(_Startup),
            desktop=desktop_name,
            flags=subprocess.STARTF_USESHOWWINDOW,
            show=subprocess.SW_HIDE,
        )
        pi = _ProcessInfo()
        cmd = c.create_unicode_buffer(subprocess.list2cmdline(args))
        env_block = c.create_unicode_buffer(
            "".join(f"{key}={env[key]}\0" for key in sorted(env, key=str.upper)) + "\0"
        )
        flags = subprocess.CREATE_NO_WINDOW | 0x400  # CREATE_UNICODE_ENVIRONMENT
        thread_handle = None
        try:
            if monitored:
                self.job = _checked(_create_job(None, None))
                limits = (c.c_ubyte * 144)()
                limits[17] = 0x20  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                assert c.sizeof(c.c_void_p) == 8
                _checked(_set_job_info(self.job, 9, c.byref(limits), c.sizeof(limits)))
                flags |= 0x04  # CREATE_SUSPENDED
            _checked(_create_process(
                str(args[0]), cmd, None, None, False, flags, env_block,
                str(cwd), c.byref(si), c.byref(pi),
            ))
            self.handle = pi.process
            thread_handle = pi.thread
            self.pid = pi.pid
            if monitored:
                _checked(_assign_job(self.job, self.handle))
                if _resume_thread(thread_handle) != 1:
                    raise RuntimeError("resume isolated process failed")
        except BaseException:
            self.terminate()
            self.close()
            raise
        finally:
            if thread_handle:
                _close(thread_handle)

    def wait(self, timeout: float) -> int:
        if not self.handle:
            return 0
        status = _wait(self.handle, int(timeout * 1000))
        if status == 258:
            raise subprocess.TimeoutExpired(self.args, timeout)
        if status:
            raise c.WinError(c.get_last_error())
        code = w.DWORD()
        _checked(_get_rc(self.handle, c.byref(code)))
        self.close()
        return int(code.value)

    def terminate(self) -> None:
        if self.job:
            _terminate_job(self.job, 1)
        if self.handle:
            if not _terminate(self.handle, 1):
                err = c.get_last_error()
                if err not in (5, 6):
                    raise c.WinError(err)

    def close(self) -> None:
        if self.handle:
            _close(self.handle)
            self.handle = None
        if self.job:
            _close(self.job)
            self.job = None


def main() -> int:
    if not __debug__:
        raise RuntimeError("Test assertions must be enabled (do not run with -O / PYTHONOPTIMIZE)")
    if sys.argv[1:2] == ["--probe-child"]:
        return 0 if own_desktop() == sys.argv[2] else 1
    if sys.argv[1:2] == ["--verify-topmost"] and len(sys.argv) == 4:
        return _verify_topmost_child(Path(sys.argv[2]), int(sys.argv[3]))

    self_path = Path(__file__).resolve()
    desktop_name = "HSCopilotAccept_" + uuid.uuid4().hex
    try:
        desktop = _checked(_create_desktop(desktop_name, None, None, 0, 0xC3, None))
    except OSError as exc:
        print(f"OS private desktop creation failed: {exc}", file=sys.stderr, flush=True)
        return ISOLATION_UNAVAILABLE_RC

    try:
        probe = PrivateProcess(
            desktop_name,
            [sys.executable, "-B", str(self_path), "--probe-child", desktop_name],
            Path.cwd(),
            dict(os.environ),
            monitored=True,
        )
        try:
            rc = probe.wait(15)
        except subprocess.TimeoutExpired:
            probe.terminate()
            try:
                probe.wait(5)
            finally:
                probe.close()
            print("Private desktop isolation probe timed out", file=sys.stderr, flush=True)
            return ISOLATION_UNAVAILABLE_RC
        if rc:
            print(f"Private desktop isolation probe failed ({rc})", file=sys.stderr, flush=True)
            return ISOLATION_UNAVAILABLE_RC
        print("Private desktop verified by windowless Python child", flush=True)
        if sys.argv[1:] == ["--probe"]:
            return 0

        if len(sys.argv) != 5 or sys.argv[1] != "--run":
            raise ValueError("Usage: isolated_desktop.py --probe | --run <smoke.py> <exe_path> <workspace_dir>")

        smoke_path = Path(sys.argv[2]).resolve(strict=True)
        expected_exe = Path(sys.argv[3]).resolve(strict=True)
        workspace_dir = Path(sys.argv[4]).resolve()
        if smoke_path.parent != self_path.parent or not re.fullmatch(r"desktop_[\w-]+\.py", smoke_path.name):
            raise ValueError(f"Untrusted smoke script: {smoke_path}")
        if expected_exe.name != "HS Copilot.exe":
            raise ValueError(f"Unexpected executable name: {expected_exe.name}")
        if workspace_dir.exists():
            raise ValueError(f"Workspace directory already exists: {workspace_dir}")

        expected_user_data = f"--user-data-dir={workspace_dir / 'profile'}"
        py_resolved = Path(sys.executable).resolve(strict=True)
        original_popen = subprocess.Popen

        class IsolatedLaunch(original_popen):
            def __new__(cls, args, *, cwd, env, **kwargs):
                arg_list = [str(a) for a in args]
                exe = Path(arg_list[0]).resolve(strict=True)
                # Allow either the target HS Copilot.exe OR our own --verify-topmost probe on the private desktop.
                if exe == py_resolved and len(arg_list) == 6 and arg_list[1:4] == ["-B", str(self_path), "--verify-topmost"]:
                    out_p = Path(arg_list[4]).resolve()
                    if not out_p.is_relative_to(workspace_dir):
                        raise ValueError("verify-topmost output must stay inside workspace_dir")
                    return PrivateProcess(desktop_name, arg_list, Path(cwd), env, monitored=True)
                if (exe != expected_exe
                        or "--disable-gpu" not in arg_list
                        or "--tracker-only" not in arg_list
                        or expected_user_data not in arg_list
                        or Path(env["HS_COPILOT_DATA_DIR"]).resolve() != workspace_dir / "profile" / "data"):
                    raise ValueError("Unexpected desktop test process parameters")
                return PrivateProcess(desktop_name, arg_list, Path(cwd), env, monitored=True)

        sys.argv[:] = [str(smoke_path), str(expected_exe), str(workspace_dir)]
        try:
            subprocess.Popen = IsolatedLaunch
            runpy.run_path(str(smoke_path), run_name="__main__")
        finally:
            subprocess.Popen = original_popen
        return 0
    finally:
        _checked(_close_desktop(desktop))


if __name__ == "__main__":
    sys.exit(main())
