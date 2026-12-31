"""An unpaired node answers "pair this node" at once instead of polling out the 12 s deadline."""
from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from commands.spotify import command as cmd_mod
from commands.spotify.command import SpotifyCommand


@pytest.fixture
def cmd() -> Any:
    with patch("commands.spotify.command.JarvisStorage"):
        return SpotifyCommand()


def test_unpaired_daemon_fails_after_one_poll(cmd: Any) -> None:
    local = MagicMock()
    local.is_ready.return_value = False
    with patch("spotify_shared.go_librespot_manager.has_cached_credentials", return_value=False), \
         patch.object(cmd_mod.time, "sleep") as sleep:
        assert cmd._wait_for_ready(local) is False
    assert local.is_ready.call_count == 1
    sleep.assert_not_called()


def test_paired_daemon_still_waits_for_a_cold_start(cmd: Any) -> None:
    local = MagicMock()
    local.is_ready.side_effect = [False, False, True]
    with patch("spotify_shared.go_librespot_manager.has_cached_credentials", return_value=True), \
         patch.object(cmd_mod.time, "sleep"):
        assert cmd._wait_for_ready(local) is True
    assert local.is_ready.call_count == 3


def test_play_on_an_unpaired_node_answers_fast(cmd: Any) -> None:
    local = MagicMock()
    local.is_ready.return_value = False
    cmd._make_local_client = MagicMock(return_value=local)  # type: ignore[method-assign]
    cmd._person_token = MagicMock(return_value=None)  # type: ignore[method-assign]
    with patch("spotify_shared.go_librespot_manager.use_zeroconf"), \
         patch("spotify_shared.go_librespot_manager.has_cached_credentials", return_value=False):
        t0 = time.monotonic()
        resp = cmd.run(SimpleNamespace(voice_command="play the red hot chili peppers"),
                       action="play", query="Red Hot Chili Peppers")
        elapsed = time.monotonic() - t0
    assert resp.success is False
    assert resp.context_data["error"] == "not_paired"
    assert elapsed < 1.0
