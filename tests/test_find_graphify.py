from __future__ import annotations

import os
import sys
import sysconfig

import pytest

from graphnav.multirepo import find_graphify

pytestmark = pytest.mark.skipif(os.name == "nt", reason="uses POSIX executable bits")


def _make_exe(directory, name="graphify", executable=True):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755 if executable else 0o644)
    return str(path)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    interp_dir = tmp_path / "interp"
    interp_dir.mkdir()
    path_dir = tmp_path / "pathdir"
    path_dir.mkdir()
    monkeypatch.setattr(sys, "executable", str(interp_dir / "python"))
    monkeypatch.setattr(sysconfig, "get_scheme_names", lambda: [])
    monkeypatch.setenv("PATH", str(path_dir))
    monkeypatch.delenv("GRAPHNAV_GRAPHIFY", raising=False)
    return interp_dir, path_dir


class TestFindGraphifyOrder:
    def test_env_override_wins_over_interpreter_and_path(self, isolated, tmp_path, monkeypatch):
        interp_dir, path_dir = isolated
        _make_exe(interp_dir)
        _make_exe(path_dir)
        custom = _make_exe(tmp_path / "custom", name="my-graphify")
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", custom)
        assert find_graphify() == custom

    def test_env_override_expands_tilde(self, isolated, tmp_path, monkeypatch):
        home = tmp_path / "home"
        exe = _make_exe(home / "bin", name="gfy")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", "~/bin/gfy")
        assert find_graphify() == exe

    def test_env_surrounding_whitespace_is_stripped(self, isolated, tmp_path, monkeypatch):
        custom = _make_exe(tmp_path / "custom", name="gfy")
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", f"  {custom}  ")
        assert find_graphify() == custom

    def test_env_pointing_to_missing_file_falls_through(self, isolated, tmp_path, monkeypatch):
        interp_dir, _ = isolated
        local = _make_exe(interp_dir)
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", str(tmp_path / "nope" / "graphify"))
        assert find_graphify() == local

    def test_env_pointing_to_non_executable_falls_through(self, isolated, tmp_path, monkeypatch):
        interp_dir, _ = isolated
        local = _make_exe(interp_dir)
        not_exec = _make_exe(tmp_path / "custom", name="gfy", executable=False)
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", not_exec)
        assert find_graphify() == local

    def test_env_pointing_to_directory_falls_through(self, isolated, tmp_path, monkeypatch):
        interp_dir, _ = isolated
        local = _make_exe(interp_dir)
        (tmp_path / "adir").mkdir()
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", str(tmp_path / "adir"))
        assert find_graphify() == local

    @pytest.mark.parametrize("value", ["", "   ", "\t\n"])
    def test_blank_env_is_ignored(self, isolated, monkeypatch, value):
        interp_dir, _ = isolated
        local = _make_exe(interp_dir)
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", value)
        assert find_graphify() == local

    def test_invalid_env_with_nothing_else_returns_none(self, isolated, tmp_path, monkeypatch):
        monkeypatch.setenv("GRAPHNAV_GRAPHIFY", str(tmp_path / "nope"))
        assert find_graphify() is None

    def test_interpreter_dir_preferred_over_path(self, isolated):
        interp_dir, path_dir = isolated
        local = _make_exe(interp_dir)
        _make_exe(path_dir)
        assert find_graphify() == local

    def test_path_fallback_when_no_interpreter_binary(self, isolated):
        _, path_dir = isolated
        on_path = _make_exe(path_dir)
        assert find_graphify() == on_path

    def test_non_executable_interpreter_binary_is_skipped(self, isolated):
        interp_dir, path_dir = isolated
        _make_exe(interp_dir, executable=False)
        on_path = _make_exe(path_dir)
        assert find_graphify() == on_path

    def test_sysconfig_scripts_dir_preferred_over_path(self, isolated, tmp_path, monkeypatch):
        _, path_dir = isolated
        scripts = tmp_path / "scripts"
        scripted = _make_exe(scripts)
        _make_exe(path_dir)
        monkeypatch.setattr(sysconfig, "get_scheme_names", lambda: ["fake"])
        monkeypatch.setattr(sysconfig, "get_path", lambda name, scheme=None: str(scripts))
        assert find_graphify() == scripted

    def test_sysconfig_errors_are_tolerated(self, isolated, monkeypatch):
        _, path_dir = isolated
        on_path = _make_exe(path_dir)

        def boom(name, scheme=None):
            raise KeyError(scheme)

        monkeypatch.setattr(sysconfig, "get_scheme_names", lambda: ["bad"])
        monkeypatch.setattr(sysconfig, "get_path", boom)
        assert find_graphify() == on_path

    def test_nothing_found_returns_none(self, isolated):
        assert find_graphify() is None
