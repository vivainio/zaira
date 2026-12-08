"""Windows Credential Manager backend for WSL.

Wraps the `wincred.exe` CLI (https://github.com/vivainio/wincred) so zaira can
store its Jira API token in the Windows Credential Manager when running under
WSL, instead of the Linux keyring (which typically isn't a real secret store
on WSL distros).
"""

import os
import shutil
import subprocess
import time
from pathlib import Path

WINCRED_BINARY = "wincred.exe"
WINCRED_TIMEOUT = 5.0
WINCRED_INTEROP_RETRIES = 2
WINCRED_INTEROP_RETRY_DELAY = 0.5
INSTALL_URL = "https://github.com/vivainio/wincred/releases/latest/download/wincred.exe"
INSTALL_HINT = (
    "wincred.exe is required to use Windows Credential Manager from WSL.\n"
    "Install it with:\n"
    "\n"
    "    zaira init --install-wincred\n"
)


class WincredNotInstalled(RuntimeError):
    """Raised when wincred.exe cannot be found on PATH while running on WSL."""

    def __init__(self) -> None:
        super().__init__(INSTALL_HINT)


class WslInteropUnavailable(RuntimeError):
    """Raised when WSL can't launch wincred.exe because the interop socket is unreachable.

    Typically happens when running inside a sandbox that blocks /run/WSL/*_interop —
    e.g. Claude Code's sandbox mode. wincred.exe exits rc=1 with stderr like
    `WSL (...) ERROR: UtilConnectUnix:524: socket failed 1`.
    """

    def __init__(self, stderr: str) -> None:
        super().__init__(
            "Cannot reach Windows Credential Manager: WSL interop is unavailable.\n"
            "This usually means you're running in a sandbox that blocks the WSL "
            "interop socket (e.g. Claude Code's sandbox mode).\n"
            f"wincred.exe stderr: {stderr.strip()}"
        )


class WincredTimeout(RuntimeError):
    """Raised when wincred.exe doesn't return within the allotted time.

    Seen when WSL's interop session is stuck (stale /run/WSL/*_interop sockets) —
    the Windows-side process is never launched and wincred.exe never starts or
    exits, so there's no stderr to inspect, only silence. Restarting WSL
    (`wsl --shutdown` from Windows, then reopening the terminal) clears it.
    """

    def __init__(self, timeout: float) -> None:
        super().__init__(
            f"wincred.exe did not respond within {timeout:.0f}s.\n"
            "This usually means WSL's interop session is stuck. Fix: from Windows, "
            "run `wsl --shutdown`, then reopen your WSL terminal."
        )


def is_wsl() -> bool:
    """Return True when running on WSL.

    Env vars (`WSL_INTEROP`, `WSL_DISTRO_NAME`) are checked first, but they are
    not inherited when zaira is launched from a process outside the WSL login
    session (e.g. a desktop terminal multiplexer, ssh, cron), so fall back to
    the kernel's own marker in /proc.
    """
    if os.environ.get("WSL_INTEROP") or os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        release = Path("/proc/sys/kernel/osrelease").read_text()
    except OSError:
        return False
    return "microsoft" in release.lower()


def _windows_profile_dir() -> Path | None:
    """Ask cmd.exe for %USERPROFILE% and convert it to a /mnt path, or None."""
    try:
        r = subprocess.run(
            ["/mnt/c/Windows/System32/cmd.exe", "/c", "echo %USERPROFILE%"],
            capture_output=True,
            text=True,
            check=False,
            timeout=WINCRED_TIMEOUT,
            cwd="/mnt/c",  # cmd.exe rejects UNC (\\wsl.localhost) working dirs
        )
        win_path = r.stdout.strip()
        if r.returncode != 0 or not win_path:
            return None
        w = subprocess.run(
            ["wslpath", "-u", win_path],
            capture_output=True,
            text=True,
            check=False,
            timeout=WINCRED_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(w.stdout.strip()) if w.returncode == 0 and w.stdout.strip() else None


def find_binary() -> str | None:
    """Locate wincred.exe: on PATH first, else in the user's Windows .local/bin.

    Launchers that don't pass through the Windows PATH entries would otherwise
    make an installed wincred.exe look missing. cmd.exe tells us the current
    user's profile, so no directory searching is needed.
    """
    found = shutil.which(WINCRED_BINARY)
    if found:
        return found
    profile = _windows_profile_dir()
    if profile is None:
        return None
    exe = profile / ".local" / "bin" / WINCRED_BINARY
    return str(exe) if exe.is_file() else None


def _run(args: list[str], stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run wincred.exe, retrying on transient WSL interop failures.

    The WSL interop socket occasionally drops a single call (seen as
    `UtilConnectUnix: socket failed`) and then works again immediately after
    — a brief retry clears it without the user needing to `wsl --shutdown`.
    """
    last_interop_error: WslInteropUnavailable | None = None
    for attempt in range(WINCRED_INTEROP_RETRIES + 1):
        try:
            r = subprocess.run(
                [find_binary() or WINCRED_BINARY, *args],
                input=stdin,
                capture_output=True,
                text=True,
                check=False,
                timeout=WINCRED_TIMEOUT,
            )
        except FileNotFoundError as e:
            raise WincredNotInstalled() from e
        except subprocess.TimeoutExpired as e:
            raise WincredTimeout(WINCRED_TIMEOUT) from e
        if r.returncode != 0 and _is_wsl_interop_failure(r.stderr):
            last_interop_error = WslInteropUnavailable(r.stderr)
            if attempt < WINCRED_INTEROP_RETRIES:
                time.sleep(WINCRED_INTEROP_RETRY_DELAY)
                continue
            raise last_interop_error
        return r
    raise last_interop_error  # pragma: no cover - loop always returns or raises above


def _is_wsl_interop_failure(stderr: str) -> bool:
    return "UtilConnectUnix" in stderr or (
        "WSL" in stderr and "socket failed" in stderr
    )


# Per-process cache of get results (including "not stored" = None). Each
# wincred.exe call is a slow cross-OS process launch that may prompt, so a
# run should hit Credential Manager at most once per target.
_get_cache: dict[str, str | None] = {}


def get_password(service: str, username: str) -> str | None:
    """Return the secret stored under `service`, or None if not stored.

    Results are cached for the life of the process; set/delete invalidate.

    The `username` argument is accepted for keyring API parity, but the lookup
    is by service only — Windows Credential Manager stores at most one entry
    per target name. This matches Python `keyring`'s Windows backend, so
    entries set from Windows-side zaira are visible here.
    """
    del username
    if service in _get_cache:
        return _get_cache[service]
    r = _run(["get", service])
    if r.returncode == 1:
        value = None
    elif r.returncode != 0:
        raise RuntimeError(f"wincred get failed: {r.stderr.strip()}")
    else:
        value = r.stdout.rstrip("\r\n")
    _get_cache[service] = value
    return value


def set_password(service: str, username: str, password: str) -> None:
    """Store the secret in Windows Credential Manager under `service`."""
    _get_cache.pop(service, None)
    r = _run(["set", service, "--user", username], stdin=password)
    if r.returncode != 0:
        raise RuntimeError(f"wincred set failed: {r.stderr.strip()}")


def delete_password(service: str, username: str) -> None:
    """Remove the secret. No-op if it doesn't exist."""
    del username
    _get_cache.pop(service, None)
    r = _run(["delete", service])
    if r.returncode not in (0, 1):
        raise RuntimeError(f"wincred delete failed: {r.stderr.strip()}")


def backend_info() -> tuple[str, str] | None:
    """Return (version, path) for the installed wincred.exe, or None if missing."""
    path = find_binary()
    if not path:
        return None
    try:
        r = subprocess.run(
            [path, "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    return r.stdout.strip().replace("\r", ""), path


def install() -> str:
    """Download wincred.exe to a Windows-side .local/bin found on PATH.

    Returns the version string reported by `wincred.exe --version` after install.
    Raises RuntimeError if not running on WSL or if any step fails.
    """
    import urllib.request

    if not is_wsl():
        raise RuntimeError("--install-wincred only runs under WSL")

    install_dir = _windows_local_bin()
    install_dir.mkdir(parents=True, exist_ok=True)
    target = install_dir / "wincred.exe"
    urllib.request.urlretrieve(INSTALL_URL, target)

    try:
        v = subprocess.run(
            [str(target), "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError as e:
        raise RuntimeError(
            f"wincred.exe was downloaded to {target} but won't run."
        ) from e
    return v.stdout.strip().replace("\r", "")


def _windows_local_bin() -> Path:
    """Find a .local/bin under /mnt/c on the inherited Windows PATH.

    Raises RuntimeError if none is found — installing somewhere not on PATH
    wouldn't make wincred.exe callable anyway.
    """
    for entry in os.environ.get("PATH", "").split(":"):
        if entry.startswith("/mnt/") and entry.rstrip("/").lower().endswith(
            "/.local/bin"
        ):
            return Path(entry.rstrip("/"))
    raise RuntimeError(
        "No Windows-side .local/bin found on PATH. Install uv on Windows first "
        "(it adds %USERPROFILE%\\.local\\bin to PATH), or add such a directory yourself."
    )
