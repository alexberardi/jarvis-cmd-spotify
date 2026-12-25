"""Voice playback plays as whoever asked (#137).

``get_access_token_info("spotify")`` gives the asking person's token and whose
account it is: ``"home"`` (the household's) or their user id. A person's own
account switches go-librespot to a ``spotify_token`` session; home and None keep
the zeroconf-paired daemon, and None also keeps today's integration secrets.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import jarvis_command_sdk
from commands.spotify.command import SpotifyCommand
from spotify_shared import go_librespot_manager as glm
from spotify_shared.web_client import SearchHit

TOKEN = "BQ-person-secret-token"
HIT = SearchHit(uri="spotify:track:1", kind="track", display="Song")


@pytest.fixture
def cmd() -> SpotifyCommand:
    with patch("commands.spotify.command.JarvisStorage"):
        c = SpotifyCommand()
    c._storage.get_secret.return_value = None  # no integration secrets
    c._make_local_client = MagicMock()  # type: ignore[method-assign]
    c._wait_for_ready = MagicMock(return_value=True)  # type: ignore[method-assign]
    return c


@pytest.fixture
def daemon() -> Any:
    with patch("spotify_shared.go_librespot_manager.use_token") as use_token, \
         patch("spotify_shared.go_librespot_manager.use_zeroconf") as use_zeroconf:
        yield use_token, use_zeroconf


def _info(monkeypatch: pytest.MonkeyPatch, info: dict[str, str] | None) -> MagicMock:
    fake = MagicMock(return_value=info)
    monkeypatch.setattr(jarvis_command_sdk, "get_access_token_info", fake)
    return fake


def _client(me: dict[str, str] | None = None) -> MagicMock:
    client = MagicMock()
    client.me.return_value = me or {"id": "spotty7"}
    client.search.return_value = HIT
    return client


def _play(cmd: SpotifyCommand) -> Any:
    return cmd.run(MagicMock(voice_command="play song", content_filter=None), action="play", query="song")


def test_no_person_token_keeps_todays_path(cmd: SpotifyCommand, daemon: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _info(monkeypatch, None)
    use_token, use_zeroconf = daemon
    resp = _play(cmd)
    assert resp.context_data["error"] == "not_authenticated"  # integration secrets still gate it
    use_token.assert_not_called()
    use_zeroconf.assert_called_once_with("Jarvis")


def test_home_account_plays_with_the_home_token_on_zeroconf(
    cmd: SpotifyCommand, daemon: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _info(monkeypatch, {"token": TOKEN, "account": "home"})
    use_token, use_zeroconf = daemon
    client = _client()
    with patch("spotify_shared.web_client.SpotifyClient", return_value=client) as make:
        resp = _play(cmd)
    assert resp.success, resp.error_details
    make.assert_called_with(access_token=TOKEN)
    use_token.assert_not_called()
    use_zeroconf.assert_called_once_with("Jarvis")
    client.me.assert_not_called()


def test_persons_account_switches_the_daemon_once(
    cmd: SpotifyCommand, daemon: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    _info(monkeypatch, {"token": TOKEN, "account": "7"})
    use_token, use_zeroconf = daemon
    client = _client()
    caplog.set_level(logging.DEBUG)
    with patch("spotify_shared.web_client.SpotifyClient", return_value=client) as make:
        assert _play(cmd).success
        assert _play(cmd).success
    make.assert_called_with(access_token=TOKEN)
    client.me.assert_called_once()  # the username is looked up once per person
    assert use_token.call_args_list[0].args == ("spotty7", TOKEN, "Jarvis")
    use_zeroconf.assert_not_called()
    assert TOKEN not in caplog.text


def test_bad_person_token_is_an_error_not_a_crash(
    cmd: SpotifyCommand, daemon: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from spotify_shared.web_client import SpotifyAuthError
    _info(monkeypatch, {"token": TOKEN, "account": "7"})
    client = _client()
    client.me.side_effect = SpotifyAuthError("401")
    with patch("spotify_shared.web_client.SpotifyClient", return_value=client):
        resp = _play(cmd)
    assert not resp.success
    assert resp.context_data["error"] == "person_auth_failed"
    daemon[0].assert_not_called()


def test_token_without_account_takes_the_household_path(
    cmd: SpotifyCommand, daemon: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _info(monkeypatch, {"token": TOKEN})
    use_token, use_zeroconf = daemon
    resp = _play(cmd)
    assert resp.context_data["error"] == "not_authenticated"
    use_token.assert_not_called()
    use_zeroconf.assert_called_once_with("Jarvis")


@pytest.mark.parametrize("action", ["pause", "stop", "skip", "previous", "now_playing"])
def test_other_actions_never_ask_for_a_token(
    cmd: SpotifyCommand, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    fake = _info(monkeypatch, {"token": TOKEN, "account": "7"})
    cmd.run(MagicMock(), action=action)
    fake.assert_not_called()


# ── go-librespot manager ────────────────────────────────────────────────


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(glm, "_config_root", lambda: tmp_path)
    monkeypatch.setattr(glm.installer, "ensure_installed", lambda: Path("/bin/go-librespot"))
    monkeypatch.setattr(glm, "_default_env", lambda: {})
    procs: list[MagicMock] = []
    alive: set[int] = set()

    def popen(argv: list[str], **_: Any) -> MagicMock:
        procs.append(MagicMock(pid=100 + len(procs), argv=argv))
        alive.add(procs[-1].pid)
        return procs[-1]

    monkeypatch.setattr(glm, "subprocess", SimpleNamespace(Popen=popen, DEVNULL=-3))
    monkeypatch.setattr(glm, "_process_alive", lambda pid: pid in alive)
    monkeypatch.setattr(glm.os, "kill", lambda pid, sig: alive.discard(pid))
    glm._test_procs = procs  # type: ignore[attr-defined]
    return tmp_path


def test_use_token_runs_in_its_own_dir_and_zeroconf_comes_back(home: Path) -> None:
    pairing = home / "go-librespot" / "state.json"
    glm.start("Jarvis")
    pairing.write_text(json.dumps({"credentials": {"username": "household", "data": "blob"}}))

    pid = glm.use_token("spotty7", TOKEN, "Jarvis")
    assert glm.current_account() == "spotty7"
    assert glm.use_token("spotty7", TOKEN, "Jarvis") == pid  # same person: no restart
    cfg = (home / "accounts" / "spotty7" / "config.yml").read_text()
    assert "  type: spotify_token\n  spotify_token:\n    username: spotty7\n" in cfg
    assert f"    access_token: {TOKEN}\n" in cfg
    assert "zeroconf_enabled: true\n" in cfg  # phones can still cast to it
    assert glm._test_procs[-1].argv[-1] == str(home / "accounts" / "spotty7")  # type: ignore[attr-defined]

    glm.use_zeroconf("Jarvis")
    assert glm.current_account() is None
    assert glm._test_procs[-1].argv[-1] == str(home / "go-librespot")  # type: ignore[attr-defined]
    assert "  type: zeroconf\n" in (home / "go-librespot" / "config.yml").read_text()
    assert json.loads(pairing.read_text())["credentials"]["username"] == "household"  # pairing kept
    n = len(glm._test_procs)  # type: ignore[attr-defined]
    glm.use_zeroconf("Jarvis")
    assert len(glm._test_procs) == n  # type: ignore[attr-defined]  # already zeroconf: no restart


@pytest.mark.parametrize("username", ["", "../x", "a/b", "a b"])
def test_use_token_refuses_odd_usernames(home: Path, username: str) -> None:
    with pytest.raises(ValueError):
        glm.use_token(username, TOKEN, "Jarvis")


@pytest.mark.parametrize("token", ["", "a\nserver:", "a: b", "a b", "a#b"])
def test_use_token_refuses_odd_tokens(home: Path, token: str) -> None:
    with pytest.raises(ValueError):
        glm.use_token("spotty7", token, "Jarvis")
    assert not (home / "accounts" / "spotty7" / "config.yml").exists()


def test_each_switch_logs_in_with_the_fresh_token(home: Path) -> None:
    saved = home / "accounts" / "spotty7" / "state.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps({"credentials": {"username": "spotty7", "data": "stale"}}))
    glm.use_token("spotty7", TOKEN, "Jarvis")
    assert not saved.exists()  # go-librespot would prefer it over the token
    saved.write_text("{}")  # the daemon saves it again
    glm.use_token("spotty7", TOKEN, "Jarvis")
    assert saved.exists()  # same person, no restart: kept
    assert (saved.parent / "config.yml").stat().st_mode & 0o077 == 0


def test_leaving_a_person_session_wipes_their_credentials(home: Path) -> None:
    pairing = home / "go-librespot" / "state.json"
    glm.start("Jarvis")
    pairing.write_text(json.dumps({"credentials": {"username": "household", "data": "blob"}}))
    glm.use_token("spotty7", TOKEN, "Jarvis")
    (home / "accounts" / "spotty7" / "state.json").write_text('{"credentials": {"data": "x"}}')
    glm.use_zeroconf("Jarvis")
    assert not (home / "accounts" / "spotty7").exists()
    assert json.loads(pairing.read_text())["credentials"]["data"] == "blob"


def test_keepalive_restores_zeroconf_only_when_idle(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from agents.spotify_keepalive.agent import SpotifyKeepaliveAgent
    with patch("agents.spotify_keepalive.agent.JarvisStorage") as storage:
        storage.return_value.get_secret.return_value = None
        agent = SpotifyKeepaliveAgent()
    monkeypatch.setattr(jarvis_command_sdk.BluetoothAudio, "target_sink", staticmethod(lambda: None))
    glm.use_token("spotty7", TOKEN, "Jarvis")

    monkeypatch.setattr(glm, "is_active", lambda: True)
    asyncio.run(agent._keepalive_daemon())
    assert glm.current_account() == "spotty7"

    monkeypatch.setattr(glm, "is_active", lambda: False)
    asyncio.run(agent._keepalive_daemon())
    assert glm.current_account() is None


def test_switching_people_wipes_the_previous_persons_dir(home: Path) -> None:
    glm.use_token("alice", TOKEN, "Jarvis")
    (home / "accounts" / "alice" / "state.json").write_text('{"credentials": {"data": "a"}}')
    glm.use_token("bob", TOKEN, "Jarvis")
    assert not (home / "accounts" / "alice").exists()
    assert (home / "accounts" / "bob" / "config.yml").exists()


def test_restart_during_a_person_session_wipes_their_dir(home: Path) -> None:
    pairing = home / "go-librespot" / "state.json"
    glm.start("Jarvis")
    pairing.write_text(json.dumps({"credentials": {"username": "household", "data": "blob"}}))
    glm.use_token("alice", TOKEN, "Jarvis")
    (home / "accounts" / "alice" / "state.json").write_text('{"credentials": {"data": "a"}}')
    glm.restart("Jarvis")  # the keepalive's sink-change branch
    assert list((home / "accounts").iterdir()) == []
    assert glm.current_account() is None
    assert json.loads(pairing.read_text())["credentials"]["data"] == "blob"
