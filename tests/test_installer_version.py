"""go-librespot is pinned: a node with an older bundled copy downloads the pinned one, swapped in by
rename so a running daemon's binary is never written over."""

import io
import tarfile
from pathlib import Path
from typing import Any

import pytest

from spotify_shared import installer


@pytest.fixture
def bindir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(installer, "install_dir", lambda: tmp_path)
    monkeypatch.delenv("JARVIS_SPOTIFY_BIN", raising=False)
    monkeypatch.setattr(installer.shutil, "which", lambda name: None)
    return tmp_path


def _tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"#!/bin/sh\necho new\n"
        info = tarfile.TarInfo("go-librespot")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_an_older_bundled_copy_is_not_used(bindir: Path) -> None:
    (bindir / "go-librespot").write_text("old")
    assert installer.binary_path() is None  # no marker: from before the pin
    (bindir / "VERSION").write_text("v0.7.2")
    assert installer.binary_path() is None
    (bindir / "VERSION").write_text(installer.GO_LIBRESPOT_VERSION)
    assert installer.binary_path() == bindir / "go-librespot"


def test_install_replaces_by_rename_and_records_the_version(bindir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = bindir / "go-librespot"
    old.write_text("old")
    held = old.open()  # a running daemon's binary: replaced, never written over
    asked: list[str] = []

    class Resp(io.BytesIO):
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

    def urlopen(url: str, timeout: int = 0) -> Resp:
        asked.append(url)
        return Resp(_tarball())

    monkeypatch.setattr(installer.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(installer, "_detect_asset", lambda: installer._PlatformAsset("go-librespot_linux_x86_64.tar.gz", "go-librespot"))
    monkeypatch.setattr(installer.platform, "system", lambda: "Linux")
    path = installer.ensure_installed()
    assert path == old and "echo new" in path.read_text()
    assert held.read() == "old"  # the old inode is untouched
    held.close()
    assert (bindir / "VERSION").read_text() == installer.GO_LIBRESPOT_VERSION
    assert installer.GO_LIBRESPOT_VERSION in asked[0]
    assert path.stat().st_mode & 0o111
    assert installer.ensure_installed() == path and len(asked) == 1  # current: no download


@pytest.mark.parametrize("body", [None, b"<html>rate limited</html>"])
def test_a_failed_update_keeps_the_installed_binary(bindir: Path, monkeypatch: pytest.MonkeyPatch, body: bytes | None) -> None:
    old = bindir / "go-librespot"
    old.write_text("old")
    (bindir / "VERSION").write_text("v0.7.2")

    class Resp(io.BytesIO):
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *a: Any) -> None:
            return None

    def urlopen(url: str, timeout: int = 0) -> Resp:
        if body is None:
            raise OSError("offline")
        return Resp(body)  # not a tarball

    monkeypatch.setattr(installer.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(installer, "_detect_asset", lambda: installer._PlatformAsset("go-librespot_linux_x86_64.tar.gz", "go-librespot"))
    monkeypatch.setattr(installer.platform, "system", lambda: "Linux")
    assert installer.ensure_installed() == old and old.read_text() == "old"
    assert (bindir / "VERSION").read_text() == "v0.7.2"  # the next start tries again
    old.unlink()
    with pytest.raises(RuntimeError, match="Failed to download"):
        installer.ensure_installed()  # nothing to fall back on
