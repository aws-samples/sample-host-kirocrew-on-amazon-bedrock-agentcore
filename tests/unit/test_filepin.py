from __future__ import annotations

from pathlib import Path

import pytest
from kirocrew_agentcore_runtime import filepin


def test_pins_every_regular_file_under_a_directory(tmp_path: Path) -> None:
    (tmp_path / "a.bin").write_bytes(b"x" * 10_000)
    nested = tmp_path / "engine" / "lib"
    nested.mkdir(parents=True)
    (nested / "b.js").write_bytes(b"y" * 3)
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "link").symlink_to(tmp_path / "a.bin")

    files, total = filepin.pin([str(tmp_path)])

    assert (files, total) == (2, 10_003)


def test_stops_at_the_byte_ceiling_and_the_deadline(tmp_path: Path) -> None:
    for name in ("one", "two", "three"):
        (tmp_path / name).write_bytes(b"z" * 100)

    assert filepin.pin([str(tmp_path)], max_bytes=250) == (2, 200)
    assert filepin.pin([str(tmp_path)], deadline=0.0, clock=lambda: 1.0) == (0, 0)


def test_missing_paths_pin_nothing() -> None:
    assert filepin.pin(["/does/not/exist"]) == (0, 0)


def test_a_single_file_path_is_pinned(tmp_path: Path) -> None:
    target = tmp_path / "kiro-cli"
    target.write_bytes(b"\x7fELF" * 2048)

    assert filepin.pin([str(target)]) == (1, 8192)


def test_no_c_library_pins_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a").write_bytes(b"a")

    def missing() -> object:
        raise OSError("no libc")

    monkeypatch.setattr(filepin, "_libc", missing)
    assert filepin.pin([str(tmp_path)]) == (0, 0)


def test_a_file_that_vanishes_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filepin, "_regular_files", lambda _paths: iter([tmp_path / "gone"]))
    assert filepin.pin([str(tmp_path)]) == (0, 0)


def test_an_unreadable_file_is_skipped(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.write_bytes(b"q" * 10)
    locked.chmod(0)
    try:
        assert filepin.pin([str(tmp_path)]) == (0, 0)
    finally:
        locked.chmod(0o600)


def test_a_failed_mapping_is_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a").write_bytes(b"q" * 10)

    class Libc:
        @staticmethod
        def mmap(*_args: object) -> int | None:
            return filepin._MAP_FAILED

    monkeypatch.setattr(filepin, "_libc", Libc)
    assert filepin.pin([str(tmp_path)]) == (0, 0)


def test_configured_paths() -> None:
    assert filepin.configured_paths({}) == filepin.DEFAULT_PATHS
    assert filepin.configured_paths({"KIROCREW_PIN_FILES": "0"}) == ()
    assert filepin.configured_paths({"KIROCREW_PIN_PATHS": "/a::/b"}) == ("/a", "/b")


def test_a_suffix_filter_pins_only_matching_files(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    (package / "static").mkdir(parents=True)
    (package / "mod.py").write_bytes(b"p" * 5)
    (package / "ext.so").write_bytes(b"s" * 7)
    (package / "static" / "app.js").write_bytes(b"j" * 100)

    assert filepin.pin([f"{package}@.py,.so"]) == (2, 12)
    assert filepin.pin([f"{package}@"]) == (3, 112)


def test_configured_max_bytes() -> None:
    assert filepin.configured_max_bytes({}) == filepin.MAX_BYTES
    assert filepin.configured_max_bytes({"KIROCREW_PIN_MAX_MIB": "2"}) == 2 * 1024 * 1024
    assert filepin.configured_max_bytes({"KIROCREW_PIN_MAX_MIB": "0"}) == filepin.MAX_BYTES
    assert filepin.configured_max_bytes({"KIROCREW_PIN_MAX_MIB": "lots"}) == filepin.MAX_BYTES
