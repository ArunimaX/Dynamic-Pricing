"""Unit tests for platform-aware command resolution & path portability."""
from __future__ import annotations

from pathlib import Path
import pytest

from scripts.cli_resolve import resolve_executable, resolve_npm, resolve_npx, resolve_optional_file


def test_resolve_windows_prefers_cmd_shim() -> None:
    calls: list[str] = []

    def fake_which(name: str) -> str | None:
        calls.append(name)
        return r"C:\Program Files\nodejs\npx.cmd" if name == "npx.cmd" else None

    assert resolve_npx(platform_name="nt", which=fake_which) == r"C:\Program Files\nodejs\npx.cmd"
    assert calls == ["npx.cmd"]


def test_resolve_windows_falls_back_to_exe_then_bare() -> None:
    def fake_which_exe(name: str) -> str | None:
        return r"C:\tools\npm.exe" if name == "npm.exe" else None

    assert resolve_npm(platform_name="nt", which=fake_which_exe) == r"C:\tools\npm.exe"

    def fake_which_bare(name: str) -> str | None:
        return r"C:\tools\npm" if name == "npm" else None

    assert resolve_npm(platform_name="nt", which=fake_which_bare) == r"C:\tools\npm"


def test_resolve_posix_uses_bare_name() -> None:
    calls: list[str] = []

    def fake_which(name: str) -> str | None:
        calls.append(name)
        return "/usr/bin/npm" if name == "npm" else None

    assert resolve_npm(platform_name="posix", which=fake_which) == "/usr/bin/npm"
    assert calls == ["npm"]


def test_resolve_missing_executable_raises_clear_error() -> None:
    with pytest.raises(FileNotFoundError, match="nonexistent-tool"):
        resolve_executable("nonexistent-tool", platform_name="posix", which=lambda _: None)


def test_resolve_optional_file_behavior(tmp_path: Path) -> None:
    assert resolve_optional_file("", label="x") is None
    assert resolve_optional_file(None, label="x") is None
    p = tmp_path / "sample.md"
    p.write_text("ok", encoding="utf-8")
    assert resolve_optional_file(p, label="x") == p.resolve()
    with pytest.raises(FileNotFoundError, match="missing-file"):
        resolve_optional_file(tmp_path / "nope.md", label="missing-file")


def test_active_scripts_free_of_hardcoded_windows_cmds_and_personal_paths() -> None:
    repo = Path(__file__).resolve().parent.parent.parent
    for rel in (
        "scripts/run_live_fullstack_acceptance.py",
        "scripts/run_r3cr4_connected_acceptance.py",
        "scripts/run_phase51_final_connected.py",
        "scripts/build_phase51_final_r2_archive.py",
        "scripts/run_phase51_final_r2_negative_controls.py",
    ):
        txt = (repo / rel).read_text(encoding="utf-8")
        assert '"npx.cmd"' not in txt, f"{rel} hardcodes npx.cmd"
        assert '"npm.cmd"' not in txt, f"{rel} hardcodes npm.cmd"
        assert "PromotheshChatterjee" not in txt, f"{rel} hardcodes personal path"
