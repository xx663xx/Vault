"""Cross-platform utilities for macOS and Windows (file locks, hidden processes, executables, alerts)."""
from __future__ import annotations

import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

IS_WINDOWS = os.name == "nt"


def safe_umask(mask: int = 0o077) -> None:
    if not IS_WINDOWS:
        try:
            os.umask(mask)
        except OSError:
            pass


def safe_chmod(path: Path, mode: int) -> None:
    if not IS_WINDOWS:
        try:
            Path(path).chmod(mode)
        except OSError:
            pass


def hidden_subprocess_kwargs() -> dict:
    """Prevent black console windows from flashing on Windows during background runs."""
    if IS_WINDOWS:
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flag:
            return {"creationflags": flag}
    return {}


@contextmanager
def file_lock(lock_path: Path):
    """Non-blocking cross-platform exclusive file lock (fcntl on POSIX, msvcrt on Windows)."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT
    fd = os.open(lock_path, flags, 0o600)
    locked_ok = False
    try:
        if IS_WINDOWS:
            import msvcrt
            try:
                # Ensure file has at least 1 byte to lock on Windows; write inside try so contention raises BlockingIOError.
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked_ok = True
            except OSError:
                raise BlockingIOError("Файл заблокирован другим процессом.") from None
        else:
            import fcntl
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked_ok = True
            except BlockingIOError:
                raise
        yield
    finally:
        if locked_ok and IS_WINDOWS:
            import msvcrt
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def find_executable(name: str, *, project_root: Path | None = None) -> str | None:
    """Locate an executable on macOS, Linux, or Windows (including project/bin and common install dirs)."""
    found = shutil.which(name)
    if found:
        return found

    names = [name + ".exe", name] if IS_WINDOWS and not name.lower().endswith(".exe") else [name]
    search_dirs: list[Path] = []
    if project_root is not None:
        search_dirs.append(Path(project_root) / "bin")
    if IS_WINDOWS:
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        user_profile = os.environ.get("USERPROFILE", "")
        for candidate in (
            Path(local_app) / "Microsoft" / "WinGet" / "Links" if local_app else None,
            Path(user_profile) / "scoop" / "shims" if user_profile else None,
            Path(r"C:\ffmpeg\bin"),
            Path(prog_files) / "ffmpeg" / "bin",
            Path(prog_files) / "nodejs",
            Path(prog_x86) / "nodejs",
            Path(r"C:\ProgramData\chocolatey\bin"),
        ):
            if candidate is not None:
                search_dirs.append(candidate)
    else:
        search_dirs.extend([Path("/opt/homebrew/bin"), Path("/usr/local/bin")])

    for directory in search_dirs:
        for exe_name in names:
            candidate = directory / exe_name
            if candidate.is_file() and (IS_WINDOWS or os.access(candidate, os.X_OK)):
                return str(candidate)
    return None


def send_os_notification(title: str, message: str) -> bool:
    """Show a non-intrusive system notification on macOS or Windows without flashing windows."""
    clean_title = " ".join(str(title).splitlines()).strip()[:120]
    clean_msg = " ".join(str(message).splitlines()).strip()[:300]
    try:
        if IS_WINDOWS:
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Warning; "
                "$n.Visible = $true; "
                "$n.ShowBalloonTip(8000, $env:YM_NOTIFY_TITLE, $env:YM_NOTIFY_MSG, "
                "[System.Windows.Forms.ToolTipIcon]::Warning); "
                "Start-Sleep -Seconds 2; $n.Dispose()"
            )
            env = {**os.environ, "YM_NOTIFY_TITLE": clean_title, "YM_NOTIFY_MSG": clean_msg}
            subprocess.run(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
                **hidden_subprocess_kwargs(),
            )
            return True
        if shutil.which("osascript"):
            esc_t = clean_title.replace("\\", "\\\\").replace('"', '\\"')
            esc_m = clean_msg.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display notification "{esc_m}" with title "{esc_t}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            return True
    except (OSError, subprocess.SubprocessError):
        return False
    return False
