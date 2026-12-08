"""Tests for WSL detection and wincred.exe discovery."""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from zaira import wincred


def test_is_wsl_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSL_INTEROP", "/run/WSL/1_interop")
    assert wincred.is_wsl()


def test_is_wsl_falls_back_to_kernel_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Launchers like herdr don't pass WSL_* env vars through."""
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    release = tmp_path / "osrelease"
    release.write_text("6.18.58.1-microsoft-standard-WSL2\n")
    with patch.object(wincred, "Path", side_effect=lambda *_a: release):
        assert wincred.is_wsl()
    release.write_text("6.8.0-generic\n")
    with patch.object(wincred, "Path", side_effect=lambda *_a: release):
        assert not wincred.is_wsl()


def test_find_binary_uses_windows_profile_from_cmd_exe(tmp_path: Path) -> None:
    exe = tmp_path / ".local" / "bin" / "wincred.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    with (
        patch.object(wincred.shutil, "which", return_value=None),
        patch.object(wincred, "_windows_profile_dir", return_value=tmp_path),
    ):
        assert wincred.find_binary() == str(exe)


def test_find_binary_none_when_profile_unknown() -> None:
    with (
        patch.object(wincred.shutil, "which", return_value=None),
        patch.object(wincred, "_windows_profile_dir", return_value=None),
    ):
        assert wincred.find_binary() is None


def _completed(
    returncode: int, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_run_retries_transient_interop_failure_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interop_failure = _completed(
        1, stderr="WSL (1) ERROR: UtilConnectUnix:524: socket failed 1"
    )
    ok = _completed(0, stdout="secret")
    results = iter([interop_failure, ok])
    monkeypatch.setattr(wincred, "find_binary", lambda: "wincred.exe")
    monkeypatch.setattr(wincred.time, "sleep", lambda _seconds: None)
    with patch.object(
        wincred.subprocess, "run", side_effect=lambda *a, **k: next(results)
    ):
        r = wincred._run(["get", "svc"])
    assert r.returncode == 0
    assert r.stdout == "secret"


def test_run_raises_after_exhausting_retries_on_persistent_interop_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    interop_failure = _completed(
        1, stderr="WSL (1) ERROR: UtilConnectUnix:524: socket failed 1"
    )
    monkeypatch.setattr(wincred, "find_binary", lambda: "wincred.exe")
    monkeypatch.setattr(wincred.time, "sleep", lambda _seconds: None)
    with (
        patch.object(
            wincred.subprocess, "run", return_value=interop_failure
        ) as run_mock,
        pytest.raises(wincred.WslInteropUnavailable),
    ):
        wincred._run(["get", "svc"])
    assert run_mock.call_count == wincred.WINCRED_INTEROP_RETRIES + 1


def test_run_does_not_retry_non_interop_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other_failure = _completed(1, stderr="not stored")
    monkeypatch.setattr(wincred, "find_binary", lambda: "wincred.exe")
    with patch.object(
        wincred.subprocess, "run", return_value=other_failure
    ) as run_mock:
        r = wincred._run(["get", "svc"])
    assert r.returncode == 1
    assert run_mock.call_count == 1
