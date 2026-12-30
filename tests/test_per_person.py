"""Voice playback plays as whoever asked (#137), with that person's node-local sign-in (#269).

Each person signs in to Spotify on this computer's add-on page; the tokens are kept on the
node in their own (``user``) scope, and the host's token refresh keeps them fresh. A person
with a sign-in switches go-librespot to a ``spotify_token`` session as them; a person without
one keeps the zeroconf-paired speaker and is told where to sign in to play by name.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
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


class FakeStorage:
    """JarvisStorage's secrets: ``user`` scope is per asking person, as the SDK resolves it."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, int | None], str] = {}

    def _at(self, key: str, scope: str) -> tuple[str, str, int | None]:
        return key, scope, jarvis_command_sdk.get_current_user_id() if scope == "user" else None

    def get_secret(self, key: str, scope: str = "integration") -> str | None:
        return self.rows.get(self._at(key, scope))

    def set_secret(self, key: str, value: str, scope: str = "integration", value_type: str = "string") -> None:
        self.rows[self._at(key, scope)] = value


@pytest.fixture
def cmd() -> Any:
    with patch("commands.spotify.command.JarvisStorage"):
        c = SpotifyCommand()
    c._storage = FakeStorage()
    c._storage.rows[("SPOTIFY_CLIENT_ID", "integration", None)] = "cid"
    c._make_local_client = MagicMock()  # type: ignore[method-assign]
    c._wait_for_ready = MagicMock(return_value=True)  # type: ignore[method-assign]
    yield c
    jarvis_command_sdk.set_current_user_id(None)


@pytest.fixture
def daemon() -> Any:
    with patch("spotify_shared.go_librespot_manager.use_token") as use_token, \
         patch("spotify_shared.go_librespot_manager.use_zeroconf") as use_zeroconf:
        yield use_token, use_zeroconf


def _sign_in(cmd: Any, user_id: int, access: str, refresh: str = "R", expires_in: str = "3600") -> None:
    jarvis_command_sdk.set_current_user_id(user_id)
    cmd.store_auth_values({"access_token": access, "refresh_token": refresh, "expires_in": expires_in})


def _client(me: dict[str, str] | None = None) -> MagicMock:
    client = MagicMock()
    client.me.return_value = me or {"id": "spotty7"}
    client.search.return_value = HIT
    return client


def _play(cmd: SpotifyCommand) -> Any:
    return cmd.run(MagicMock(voice_command="play song", content_filter=None), action="play", query="song")


def test_token_secrets_are_declared_per_user(cmd: Any) -> None:
    # the host's token refresh and the add-on page's "signed in" read the refresh token's declared scope
    scopes = {s.key: s.scope for s in cmd.all_possible_secrets}
    assert scopes["SPOTIFY_ACCESS_TOKEN"] == "user"
    assert scopes["SPOTIFY_REFRESH_TOKEN"] == "user"
    assert scopes["SPOTIFY_CLIENT_ID"] == "integration"  # household, set by an admin
    assert scopes["SPOTIFY_DEVICE_NAME"] == "integration"


def test_setup_page_never_asks_for_the_tokens(cmd: Any) -> None:
    # the sign-in fills them in; the page shows only what a person types or picks
    assert {s.key for s in cmd.required_secrets} == {"SPOTIFY_CLIENT_ID", "SPOTIFY_DEVICE_NAME"}


def test_sign_in_is_stored_in_the_persons_scope(cmd: Any) -> None:
    _sign_in(cmd, 7, TOKEN)
    rows = cmd._storage.rows
    assert rows[("SPOTIFY_ACCESS_TOKEN", "user", 7)] == TOKEN
    assert rows[("SPOTIFY_REFRESH_TOKEN", "user", 7)] == "R"
    exp = datetime.fromisoformat(rows[("TOKEN_EXPIRES_AT_SPOTIFY", "user", 7)])  # the host's refresh reads it
    assert timedelta(minutes=59) < exp - datetime.now(timezone.utc) <= timedelta(hours=1)
    assert all(scope == "user" for key, scope, _ in rows if key != "SPOTIFY_CLIENT_ID")


def test_no_sign_in_says_where_to_sign_in(cmd: Any, daemon: Any) -> None:
    jarvis_command_sdk.set_current_user_id(8)
    use_token, use_zeroconf = daemon
    resp = _play(cmd)
    assert not resp.success
    assert resp.context_data["error"] == "not_authenticated"
    assert "sign in to Spotify on this computer's add-on page" in resp.error_details
    use_token.assert_not_called()
    use_zeroconf.assert_called_once_with("Jarvis")  # still a speaker with no setup


def test_household_token_does_not_serve_someone_without_a_sign_in(cmd: Any, daemon: Any) -> None:
    cmd._storage.rows[("SPOTIFY_ACCESS_TOKEN", "integration", None)] = "old-household"
    cmd._storage.rows[("SPOTIFY_REFRESH_TOKEN", "integration", None)] = "old-refresh"
    jarvis_command_sdk.set_current_user_id(8)
    with patch("spotify_shared.web_client.SpotifyClient") as make:
        resp = _play(cmd)
    assert resp.context_data["error"] == "not_authenticated"
    make.assert_not_called()


def test_no_asking_user_has_no_token(cmd: Any, daemon: Any) -> None:
    _sign_in(cmd, 7, TOKEN)
    jarvis_command_sdk.set_current_user_id(None)
    assert _play(cmd).context_data["error"] == "not_authenticated"


def test_resume_without_a_sign_in_still_plays(cmd: Any, daemon: Any) -> None:
    jarvis_command_sdk.set_current_user_id(8)
    resp = cmd.run(MagicMock(voice_command="play spotify", content_filter=None), action="play")
    assert resp.success
    daemon[1].assert_called_once_with("Jarvis")


def test_each_person_searches_as_themselves_on_the_pairing(cmd: Any, daemon: Any, caplog: pytest.LogCaptureFixture) -> None:
    # use_token is off (login5 refuses developer-app tokens): the speaker stays on its zeroconf pairing
    _sign_in(cmd, 7, TOKEN)
    _sign_in(cmd, 8, "BQ-other")
    use_token, use_zeroconf = daemon
    caplog.set_level(logging.DEBUG)
    clients = {TOKEN: _client({"id": "spotty7"}), "BQ-other": _client({"id": "spotty8"})}
    with patch("spotify_shared.web_client.SpotifyClient", side_effect=lambda access_token: clients[access_token]):
        jarvis_command_sdk.set_current_user_id(7)
        assert _play(cmd).success
        assert _play(cmd).success
        jarvis_command_sdk.set_current_user_id(8)
        assert _play(cmd).success
    use_token.assert_not_called()
    assert [c.args for c in use_zeroconf.call_args_list] == [("Jarvis",)] * 3
    clients[TOKEN].search.assert_called()
    clients["BQ-other"].search.assert_called_once()
    assert TOKEN not in caplog.text


def test_expired_token_is_refreshed_before_playing(cmd: Any, daemon: Any) -> None:
    _sign_in(cmd, 7, "BQ-stale", expires_in="30")
    fresh = {"access_token": TOKEN, "refresh_token": "R2", "expires_in": 3600}
    with patch("spotify_shared.auth.refresh_access_token", return_value=fresh) as refresh, \
         patch("spotify_shared.web_client.SpotifyClient", return_value=_client()):
        assert _play(cmd).success
    refresh.assert_called_once_with(client_id="cid", refresh_token="R")
    daemon[1].assert_called_with("Jarvis")  # on the pairing; the refreshed token searches
    rows = cmd._storage.rows
    assert rows[("SPOTIFY_ACCESS_TOKEN", "user", 7)] == TOKEN
    assert rows[("SPOTIFY_REFRESH_TOKEN", "user", 7)] == "R2"
    assert datetime.fromisoformat(rows[("TOKEN_EXPIRES_AT_SPOTIFY", "user", 7)]) > datetime.now(timezone.utc) + timedelta(minutes=59)


def test_401_on_search_refreshes_in_the_persons_scope(cmd: Any, daemon: Any) -> None:
    from spotify_shared.web_client import SpotifyAuthError
    _sign_in(cmd, 7, "BQ-revoked")
    old, new = _client(), _client()
    old.search.side_effect = SpotifyAuthError("401")
    fresh = {"access_token": TOKEN, "expires_in": 3600}
    with patch("spotify_shared.auth.refresh_access_token", return_value=fresh), \
         patch("spotify_shared.web_client.SpotifyClient", side_effect=lambda access_token: old if access_token == "BQ-revoked" else new):
        assert _play(cmd).success
    new.search.assert_called_once()
    assert cmd._storage.rows[("SPOTIFY_ACCESS_TOKEN", "user", 7)] == TOKEN
    assert ("SPOTIFY_ACCESS_TOKEN", "integration", None) not in cmd._storage.rows


def test_bad_person_token_is_an_error_not_a_crash(cmd: Any, daemon: Any) -> None:
    from spotify_shared.web_client import SpotifyAuthError
    _sign_in(cmd, 7, TOKEN)
    client = _client()
    client.search.side_effect = SpotifyAuthError("401")  # revoked, and the refresh fails too
    with patch("spotify_shared.web_client.SpotifyClient", return_value=client), \
         patch("spotify_shared.auth.refresh_access_token", return_value=None):
        resp = _play(cmd)
    assert not resp.success
    assert resp.context_data["error"] == "person_auth_failed"
    assert "add-on page" in resp.error_details
    daemon[0].assert_not_called()


@pytest.mark.parametrize("action", ["pause", "stop", "skip", "previous", "now_playing"])
def test_other_actions_never_ask_for_a_token(cmd: Any, action: str) -> None:
    cmd._person_token = MagicMock()  # type: ignore[method-assign]
    cmd.run(MagicMock(), action=action)
    cmd._person_token.assert_not_called()



# ── go-librespot manager ────────────────────────────────────────────────


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(glm, "_config_root", lambda: tmp_path)
    monkeypatch.setattr(glm.installer, "ensure_installed", lambda: Path("/bin/go-librespot"))
    monkeypatch.setattr(glm, "_default_env", lambda: {})
    monkeypatch.setattr(glm, "_lan_interface", lambda: "eth0")
    monkeypatch.setattr(glm, "is_active", lambda: False)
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


def test_the_speaker_is_advertised_on_the_lan_interface_only(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    glm.start("Jarvis")
    assert "zeroconf_interfaces_to_advertise: [eth0]\n" in (home / "go-librespot" / "config.yml").read_text()
    glm.stop()
    monkeypatch.setattr(glm, "_lan_interface", lambda: None)  # unknown: every interface, as before
    glm.start("Jarvis")
    assert "zeroconf_interfaces_to_advertise" not in (home / "go-librespot" / "config.yml").read_text()


def test_a_speaker_advertising_everywhere_restarts_once_when_idle(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(glm, "_lan_interface", lambda: None)
    glm.start("Jarvis")  # an older speaker: no advertise line
    monkeypatch.setattr(glm, "_lan_interface", lambda: "eth0")
    monkeypatch.setattr(glm, "is_active", lambda: True)
    n = len(glm._test_procs)  # type: ignore[attr-defined]
    glm.use_zeroconf("Jarvis")
    assert len(glm._test_procs) == n  # type: ignore[attr-defined]  # never mid-song
    monkeypatch.setattr(glm, "is_active", lambda: False)
    glm.use_zeroconf("Jarvis")
    assert len(glm._test_procs) == n + 1  # type: ignore[attr-defined]
    assert "zeroconf_interfaces_to_advertise: [eth0]\n" in (home / "go-librespot" / "config.yml").read_text()
    glm.use_zeroconf("Jarvis")
    assert len(glm._test_procs) == n + 1  # type: ignore[attr-defined]  # once


def test_lan_interface_is_the_default_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    table = ("Iface\tDestination\tGateway\n"
             "docker0\t000011AC\t00000000\n"
             "enp4s0\t00000000\t0100000A\n")
    monkeypatch.setattr(glm, "open", lambda *a, **k: io.StringIO(table), raising=False)
    assert glm._lan_interface() == "enp4s0"
    monkeypatch.setattr(glm, "open", lambda *a, **k: io.StringIO("Iface\tDestination\n"), raising=False)
    assert glm._lan_interface() is None


def test_a_speaker_from_another_go_librespot_restarts_once_when_idle(home: Path) -> None:
    glm.start("Jarvis")
    cfg = home / "go-librespot" / "config.yml"
    cfg.write_text(cfg.read_text().replace(f"# go-librespot {glm.installer.GO_LIBRESPOT_VERSION}\n", ""))  # an older speaker
    n = len(glm._test_procs)  # type: ignore[attr-defined]
    glm.use_zeroconf("Jarvis")
    assert len(glm._test_procs) == n + 1  # type: ignore[attr-defined]
    glm.use_zeroconf("Jarvis")
    assert len(glm._test_procs) == n + 1  # type: ignore[attr-defined]  # once
