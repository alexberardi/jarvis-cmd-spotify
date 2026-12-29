"""Child content filter: ``content_filter == "no_explicit"`` drops explicit music.

Spotify's ``/search`` has no explicit-content parameter, so the filter is
client-side: tracks carry ``explicit``; artists can't be checked (an artist
play is a whole context) so they are skipped; albums and playlists are
played only when none of their tracks is explicit.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from commands.spotify.command import SpotifyCommand
from spotify_shared.web_client import SearchHit, SpotifyAPIError, SpotifyClient


@pytest.fixture(autouse=True)
def _reset_playlist_cache() -> Any:
    SpotifyClient._playlists_cache.clear()
    yield
    SpotifyClient._playlists_cache.clear()


@pytest.fixture
def client() -> SpotifyClient:
    return SpotifyClient(access_token="fake-token")


# Fixture: an explicit track ranked first, a clean one second.
EXPLICIT_TRACK = {"uri": "spotify:track:dirty", "name": "Dirty", "explicit": True,
                  "artists": [{"name": "Band"}]}
CLEAN_TRACK = {"uri": "spotify:track:clean", "name": "Clean", "explicit": False,
               "artists": [{"name": "Band"}]}
SEARCH_RESPONSE = {
    "artists": {"items": [{"uri": "spotify:artist:band", "name": "Band"}]},
    "tracks": {"items": [EXPLICIT_TRACK, CLEAN_TRACK]},
    "albums": {"items": []},
}


def _api(routes: dict[str, Any]) -> Any:
    def fake(method: str, path: str, *, params: dict[str, Any] | None = None, **_: Any) -> Any:
        if path.startswith("/me/playlists"):
            return {"items": [], "next": None}
        value = routes[path]
        if isinstance(value, Exception):
            raise value
        return value
    return fake


# ── tracks / artists ─────────────────────────────────────────────────────


def test_without_filter_artist_wins_as_today(client: SpotifyClient) -> None:
    with patch.object(client, "_request", side_effect=_api({"/search": SEARCH_RESPONSE})):
        hit = client.search("band")
    assert hit is not None and hit.kind == "artist"


def test_filter_skips_artist_and_explicit_track(client: SpotifyClient) -> None:
    with patch.object(client, "_request", side_effect=_api({"/search": SEARCH_RESPONSE})):
        hit = client.search("band", no_explicit=True)
    assert hit is not None
    assert hit.uri == "spotify:track:clean"


def test_filter_returns_none_when_only_explicit(client: SpotifyClient) -> None:
    only_dirty = {"tracks": {"items": [EXPLICIT_TRACK]}}
    with patch.object(client, "_request", side_effect=_api({"/search": only_dirty})):
        assert client.search("dirty", no_explicit=True) is None


def test_filter_song_by_artist_picks_clean_track(client: SpotifyClient) -> None:
    with patch.object(client, "_request", side_effect=_api({"/search": SEARCH_RESPONSE})):
        hit = client.search("Clean by Band", no_explicit=True)
    assert hit is not None and hit.uri == "spotify:track:clean"


# ── albums ───────────────────────────────────────────────────────────────


ALBUM_SEARCH = {"albums": {"items": [
    {"uri": "spotify:album:dirtyalbum", "name": "Dirty Album", "artists": []},
    {"uri": "spotify:album:cleanalbum", "name": "Clean Album", "artists": []},
]}}


def test_filter_skips_album_with_an_explicit_track(client: SpotifyClient) -> None:
    routes = {
        "/search": ALBUM_SEARCH,
        "/albums/dirtyalbum/tracks": {"items": [CLEAN_TRACK, EXPLICIT_TRACK], "next": None},
        "/albums/cleanalbum/tracks": {"items": [CLEAN_TRACK], "next": None},
    }
    with patch.object(client, "_request", side_effect=_api(routes)):
        hit = client.search("album", no_explicit=True)
    assert hit is not None and hit.uri == "spotify:album:cleanalbum"


def test_album_check_fails_closed_on_api_error(client: SpotifyClient) -> None:
    routes = {
        "/search": {"albums": {"items": [ALBUM_SEARCH["albums"]["items"][1]]}},
        "/albums/cleanalbum/tracks": SpotifyAPIError("Spotify API 403"),
    }
    with patch.object(client, "_request", side_effect=_api(routes)):
        assert client.search("album", no_explicit=True) is None


# ── playlists ────────────────────────────────────────────────────────────


def _with_playlist(client: SpotifyClient, items: Any) -> Any:
    client._cached_user_playlists = MagicMock(  # type: ignore[method-assign]
        return_value=[{"name": "Road Trip", "uri": "spotify:playlist:pl1"}],
    )
    return patch.object(client, "_request", side_effect=_api({"/playlists/pl1/items": items}))


def test_filter_drops_playlist_with_explicit_track(client: SpotifyClient) -> None:
    items = {"items": [{"item": CLEAN_TRACK}, {"item": EXPLICIT_TRACK}], "next": None}
    with _with_playlist(client, items):
        assert client.find_user_playlist("road trip") is not None
        assert client.find_user_playlist("road trip", no_explicit=True) is None


def test_filter_keeps_clean_playlist(client: SpotifyClient) -> None:
    items = {"items": [{"track": CLEAN_TRACK}, {"track": None}], "next": None}
    with _with_playlist(client, items):
        hit = client.find_user_playlist("road trip", no_explicit=True)
    assert hit is not None and hit.uri == "spotify:playlist:pl1"


def test_playlist_check_fails_closed_on_api_error(client: SpotifyClient) -> None:
    with _with_playlist(client, SpotifyAPIError("Spotify API 403")):
        assert client.find_user_playlist("road trip", no_explicit=True) is None


# ── command wiring ───────────────────────────────────────────────────────


@pytest.fixture
def cmd() -> SpotifyCommand:
    with patch("commands.spotify.command.JarvisStorage"):
        c = SpotifyCommand()
    c._person_token = MagicMock(return_value={"token": "tok", "account": "7"})  # type: ignore[method-assign]
    c._ensure_daemon_running = MagicMock()  # type: ignore[method-assign]
    c._make_local_client = MagicMock()  # type: ignore[method-assign]
    c._wait_for_ready = MagicMock(return_value=True)  # type: ignore[method-assign]
    return c


def _request_info(content_filter: str | None) -> Any:
    return MagicMock(voice_command="play band", content_filter=content_filter)


@pytest.mark.parametrize("content_filter,expected", [("no_explicit", True), (None, False)])
def test_play_passes_filter_to_search(cmd: SpotifyCommand, content_filter: str | None, expected: bool) -> None:
    web = MagicMock()
    web.search.return_value = SearchHit(uri="spotify:track:clean", kind="track", display="Clean")
    cmd._make_client = MagicMock(return_value=web)  # type: ignore[method-assign]

    result = cmd.run(_request_info(content_filter), action="play", query="band")

    assert result.success is True
    web.search.assert_called_once_with("band", no_explicit=expected)


def test_play_with_filter_and_nothing_clean(cmd: SpotifyCommand) -> None:
    web = MagicMock()
    web.search.return_value = None
    cmd._make_client = MagicMock(return_value=web)  # type: ignore[method-assign]

    result = cmd.run(_request_info("no_explicit"), action="play", query="band")

    assert result.success is False
    assert result.context_data["error"] == "no_clean_results"


def test_resume_refused_with_filter(cmd: SpotifyCommand) -> None:
    result = cmd.run(_request_info("no_explicit"), action="play")
    assert result.success is False
    assert result.context_data["error"] == "query_required"


def test_resume_unchanged_without_filter(cmd: SpotifyCommand) -> None:
    result = cmd.run(_request_info(None), action="play")
    assert result.success is True
