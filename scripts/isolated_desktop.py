"""Run a Windows desktop Electron smoke test strictly on a private non-interactive desktop.

Never launches any GUI process on the user's interactive desktop. Always verifies
desktop isolation first with a windowless child probe; if OS isolation is
unavailable, exits with dedicated code 75 without starting the target executable.
"""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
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


def own_desktop() -> str:
    tid = _bind(kernel, "GetCurrentThreadId", w.DWORD)()
    desktop = _checked(_bind(user, "GetThreadDesktop", w.HANDLE, w.DWORD)(tid))
    name = c.create_unicode_buffer(256)
    fn = _bind(user, "GetUserObjectInformationW", w.BOOL, w.HANDLE, c.c_int,
               w.LPVOID, w.DWORD, c.POINTER(w.DWORD))
    _checked(fn(desktop, 2, name, c.sizeof(name), c.byref(w.DWORD())))
    return name.value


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
                # ERROR_ACCESS_DENIED (5) or ERROR_INVALID_HANDLE (6) can occur if the process already exited.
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

    desktop_name = "HSCopilotAccept_" + uuid.uuid4().hex
    try:
        desktop = _checked(_create_desktop(desktop_name, None, None, 0, 0xC3, None))
    except OSError as exc:
        print(f"OS private desktop creation failed: {exc}", file=sys.stderr, flush=True)
        return ISOLATION_UNAVAILABLE_RC

    try:
        probe = PrivateProcess(
            desktop_name,
            [sys.executable, "-B", str(Path(__file__).resolve()), "--probe-child", desktop_name],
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
        if smoke_path.parent != Path(__file__).resolve().parent or not re.fullmatch(r"desktop_[\w-]+\.py", smoke_path.name):
            raise ValueError(f"Untrusted smoke script: {smoke_path}")
        if expected_exe.name != "HS Copilot.exe":
            raise ValueError(f"Unexpected executable name: {expected_exe.name}")
        if workspace_dir.exists():
            raise ValueError(f"Workspace directory already exists: {workspace_dir}")

        expected_user_data = f"--user-data-dir={workspace_dir / 'profile'}"
        original_popen = subprocess.Popen

        class IsolatedLaunch(original_popen):
            def __new__(cls, args, *, cwd, env, **kwargs):
                arg_list = [str(a) for a in args]
                exe = Path(arg_list[0]).resolve(strict=True)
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
