"""Spotify Web API client — search and user-metadata only.

All playback control (play/pause/next/prev/volume/shuffle/repeat) now goes
through the go-librespot localhost API in ``local_client.py``. Spotify's
Web API stays in the picture for two read-only jobs: searching the catalog
to resolve a voice query to a URI, and reading the authenticated user's own
playlists. Both of those endpoints are reliable; the playback-control
endpoints were the source of the 5xx pain.

All calls use the user's OAuth access token (Authorization: Bearer ...).
On 401 the caller should refresh the token via ``auth.refresh_access_token()``
and retry once.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any

try:
    import httpx
except ImportError:  # httpx is declared in jarvis_package.yaml; available at runtime
    httpx = None  # type: ignore[assignment]

try:
    from jarvis_log_client import JarvisLogger
except ImportError:
    import logging

    class JarvisLogger:  # type: ignore[no-redef]
        def __init__(self, **kw: str) -> None:
            self._log = logging.getLogger(kw.get("service", __name__))

        def info(self, msg: str, **kw: object) -> None:
            self._log.info(msg)

        def warning(self, msg: str, **kw: object) -> None:
            self._log.warning(msg)

        def error(self, msg: str, **kw: object) -> None:
            self._log.error(msg)


logger = JarvisLogger(service="cmd.spotify.web")


# Module-level httpx.Client singleton — reused across all Web API calls.
# Per-call httpx.request() was creating a new Client + connection pool on
# every search/playlist call, accumulating memory across the long-running
# keepalive-agent + per-voice-command paths. One pooled client is the
# canonical pattern.
_client: "httpx.Client | None" = None


def _get_client() -> "httpx.Client":
    global _client
    if _client is None:
        if httpx is None:
            raise RuntimeError("httpx not available")
        _client = httpx.Client(timeout=10.0)
    return _client


API_BASE: str = "https://api.spotify.com/v1"


class SpotifyAuthError(RuntimeError):
    """Raised on 401 — caller should refresh the access token and retry once."""


class SpotifyAPIError(RuntimeError):
    """Generic API error (non-2xx, non-401)."""


def _levenshtein(a: str, b: str) -> int:
    """Plain edit-distance — short Python loop, no extra dependency."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev: list[int] = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr: list[int] = [i]
        for j, cb in enumerate(b, 1):
            cost: int = 0 if ca == cb else 1
            curr.append(min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost))
        prev = curr
    return prev[-1]


def _token_close_enough(a: str, b: str) -> bool:
    """Are two single-word tokens close enough to count as the same word?

    Short tokens (≤ 4 chars) need exact match — otherwise common words like
    "play" / "pay" or "day" / "bay" become indistinguishable. Longer tokens
    allow 1 edit (5-7 chars) or 2 edits (8+) so STT slips (Night/Knight,
    Bangers/Bangerz) and minor alt-spellings still match.
    """
    if a == b:
        return True
    if len(a) <= 4 or len(b) <= 4:
        return False
    max_dist: int = 1 if max(len(a), len(b)) <= 7 else 2
    if abs(len(a) - len(b)) > max_dist:
        return False
    return _levenshtein(a, b) <= max_dist


_TOKEN_SPLIT_RE: re.Pattern[str] = re.compile(r"[^\w']+")


def _fuzzy_match_playlist(
    query: str, playlists: list[dict[str, str]],
) -> "SearchHit | None":
    """Best fuzzy match across all playlists, or None.

    Every query token must match some token in the playlist name (exact or
    close via `_token_close_enough`). The winning playlist maximises mean
    per-token similarity, with a small length penalty so a tight 2-of-2
    match beats a 2-of-5 sprawl.
    """
    q_tokens: list[str] = [t for t in _TOKEN_SPLIT_RE.split(query.lower()) if t]
    if not q_tokens:
        return None

    best_score: float = 0.0
    best: dict[str, str] | None = None

    for p in playlists:
        n_tokens: list[str] = [t for t in _TOKEN_SPLIT_RE.split(p["name"].lower()) if t]
        if not n_tokens:
            continue

        matched: int = 0
        sim_sum: float = 0.0
        for qt in q_tokens:
            best_pair: float = 0.0
            for nt in n_tokens:
                if not _token_close_enough(qt, nt):
                    continue
                pair: float = (
                    1.0 if qt == nt
                    else difflib.SequenceMatcher(None, qt, nt).ratio()
                )
                if pair > best_pair:
                    best_pair = pair
            if best_pair > 0.0:
                matched += 1
                sim_sum += best_pair

        if matched < len(q_tokens):
            continue

        avg: float = sim_sum / len(q_tokens)
        # Penalise playlists that bury the match in extra tokens — prefer
        # tight matches. 0.05 per extra token is enough to break ties but
        # not enough to drop a strong match.
        score: float = avg - 0.05 * max(0, len(n_tokens) - len(q_tokens))
        if score > best_score:
            best_score = score
            best = p

    if best is None:
        return None
    return SearchHit(uri=best["uri"], kind="playlist", display=best["name"])


@dataclass
class SearchHit:
    """A search result that can be turned into a play request.

    ``uri`` is the track/album/playlist/artist Spotify URI. ``kind`` says
    which. ``display`` is a human-readable label for the response message.
    """
    uri: str
    kind: str  # "track" | "album" | "playlist" | "artist"
    display: str


# Split on the LAST " by " so titles that themselves contain "by"
# (e.g. "Stand By Me by Ben E. King") resolve to song="Stand By Me",
# artist="Ben E. King" rather than over-splitting on the first "by".
_SONG_BY_ARTIST_RE = re.compile(r"\s+by\s+", re.IGNORECASE)


def _drop_explicit(tracks: list[dict[str, Any]], no_explicit: bool) -> list[dict[str, Any]]:
    return [t for t in tracks if not t.get("explicit")] if no_explicit else tracks


def _split_song_by_artist(query: str) -> tuple[str, str]:
    """Split a ``"{song} by {artist}"`` phrase into ``(song, artist)``.

    Returns ``("", "")`` when there's no " by " qualifier, so a plain
    "play X" keeps its normal artist-first resolution.
    """
    parts = _SONG_BY_ARTIST_RE.split(query.strip())
    if len(parts) < 2:
        return "", ""
    artist = parts[-1].strip()
    song = " by ".join(parts[:-1]).strip()
    if not song or not artist:
        return "", ""
    return song, artist


class SpotifyClient:
    def __init__(self, access_token: str) -> None:
        if httpx is None:
            raise RuntimeError("httpx is required — declared in jarvis_package.yaml")
        self._token: str = access_token

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
        }

    # 5xx retry policy. Search endpoints rarely hiccup in practice but 502/503
    # do happen occasionally. 504 = gateway already gave up, retrying just
    # stacks latency — treat as a hard fail. 2 attempts caps worst-case wait
    # under ~25s when fully broken.
    _RETRIABLE_STATUSES: frozenset[int] = frozenset({500, 502, 503})
    _MAX_ATTEMPTS: int = 2
    _RETRY_BACKOFF_BASE: float = 0.4
    _REQUEST_TIMEOUT_SECONDS: float = 8.0

    def _request(
        self, method: str, path: str, *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        import time as _time

        url: str = f"{API_BASE}{path}"
        last_5xx_status: int | None = None
        last_5xx_text: str = ""

        for attempt in range(1, self._MAX_ATTEMPTS + 1):
            try:
                resp = _get_client().request(
                    method, url,
                    headers=self._headers(),
                    params=params,
                    json=json_body,
                    timeout=self._REQUEST_TIMEOUT_SECONDS,
                )
            except Exception as e:
                if attempt < self._MAX_ATTEMPTS:
                    _time.sleep(self._RETRY_BACKOFF_BASE * attempt)
                    continue
                raise SpotifyAPIError(f"network error: {e}") from e

            if resp.status_code == 401:
                raise SpotifyAuthError("access token rejected (401)")
            if resp.status_code == 204:
                return None
            if resp.status_code in self._RETRIABLE_STATUSES:
                last_5xx_status = resp.status_code
                last_5xx_text = resp.text[:200]
                if attempt < self._MAX_ATTEMPTS:
                    logger.warning(
                        "Spotify API transient 5xx; retrying",
                        method=method, path=path, attempt=attempt,
                        status=resp.status_code,
                    )
                    _time.sleep(self._RETRY_BACKOFF_BASE * attempt)
                    continue
            if not (200 <= resp.status_code < 300):
                raise SpotifyAPIError(
                    f"Spotify API {resp.status_code}: {resp.text[:200]}"
                )
            body: str = (resp.text or "").strip()
            if not body:
                return None
            try:
                return resp.json()
            except ValueError:
                logger.warning(
                    "Spotify 2xx with non-JSON body — treating as success",
                    method=method, path=path, status=resp.status_code,
                    body_preview=body[:80],
                )
                return None

        raise SpotifyAPIError(
            f"Spotify API {last_5xx_status} after {self._MAX_ATTEMPTS} attempts: {last_5xx_text}"
        )

    # -- User --

    def me(self) -> dict[str, Any]:
        result = self._request("GET", "/me")
        return result if isinstance(result, dict) else {}

    # -- User playlists --

    # Class-level cache so each per-call `SpotifyClient` instance still
    # benefits — we make a new client on every voice command, but the user's
    # playlist list rarely changes mid-session. Keyed by bearer token so a
    # token refresh invalidates the entry naturally.
    _playlists_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}
    _PLAYLISTS_CACHE_TTL_SECONDS: float = 60.0
    _PLAYLISTS_CACHE_MAX_TOKENS: int = 4

    def list_user_playlists(self, *, max_pages: int = 4, page_size: int = 50) -> list[dict[str, str]]:
        """Return the authenticated user's playlists.

        Pagination: ``page_size`` items per request, capped at ``max_pages``
        (default 4 → up to 200 playlists). Spotify returns the user's own
        playlists plus playlists they follow.
        """
        out: list[dict[str, str]] = []
        path: str | None = f"/me/playlists?limit={page_size}"
        for _ in range(max_pages):
            if not path:
                break
            data = self._request("GET", path)
            if not isinstance(data, dict):
                break
            for item in data.get("items") or []:
                out.append({
                    "name": item.get("name", ""),
                    "uri": item.get("uri", ""),
                    "id": item.get("id", ""),
                })
            next_url: str | None = data.get("next")
            if next_url and next_url.startswith(API_BASE):
                path = next_url[len(API_BASE):]
            else:
                path = None
        return out

    def _cached_user_playlists(self) -> list[dict[str, str]]:
        import time as _time
        now: float = _time.monotonic()
        entry = self._playlists_cache.get(self._token)
        if entry and entry[0] + self._PLAYLISTS_CACHE_TTL_SECONDS > now:
            return entry[1]
        playlists: list[dict[str, str]] = self.list_user_playlists()
        self._playlists_cache[self._token] = (now, playlists)
        # Cap the cache so rotated tokens don't accumulate. Drop the oldest
        # non-current entry if we're over the limit.
        if len(self._playlists_cache) > self._PLAYLISTS_CACHE_MAX_TOKENS:
            oldest: str = min(
                (k for k in self._playlists_cache if k != self._token),
                key=lambda k: self._playlists_cache[k][0],
                default="",
            )
            if oldest:
                del self._playlists_cache[oldest]
        return playlists

    def find_user_playlist(
        self, query: str, *, allow_substring: bool = False,
        no_explicit: bool = False,
    ) -> SearchHit | None:
        """Match a query against the user's playlists; with ``no_explicit``,
        drop the match when any of its tracks is explicit."""
        hit = self._match_user_playlist(query, allow_substring=allow_substring)
        if hit is not None and no_explicit and not self._context_is_clean(hit.uri):
            return None
        return hit

    # Pages checked per album/playlist before giving up as "not clean".
    _CLEAN_CHECK_MAX_PAGES = 5

    def _context_is_clean(self, uri: str) -> bool:
        """True when no track of an album/playlist URI is explicit.

        Fails closed: an API error, an unknown kind, or a context longer
        than the page cap counts as not clean.
        """
        kind, cid = uri.split(":")[-2:]
        path, page = {
            "album": (f"/albums/{cid}/tracks", 50),
            "playlist": (f"/playlists/{cid}/items", 100),
        }.get(kind, ("", 0))
        if not path:
            return False
        for n in range(self._CLEAN_CHECK_MAX_PAGES):
            try:
                data = self._request(
                    "GET", path, params={"limit": page, "offset": n * page},
                )
            except SpotifyAPIError as e:
                logger.info("Explicit check failed; treating as not clean", uri=uri, error=str(e))
                return False
            if not isinstance(data, dict):
                return False
            for it in data.get("items") or []:
                # Playlist entries wrap the track ("item", formerly "track");
                # album entries are the track itself.
                track = (it or {}).get("item") or (it or {}).get("track") or it or {}
                if track.get("explicit"):
                    return False
            if not data.get("next"):
                return True
        # shortcut: contexts over 250/500 tracks are refused, page further if kids miss big playlists
        return False

    def _match_user_playlist(
        self, query: str, *, allow_substring: bool = False,
    ) -> SearchHit | None:
        """Match a query against the user's own playlists by name.

        Resolution order: exact (case-insensitive) → prefix → substring.
        Substring matching runs only when ``allow_substring=True``; the
        caller signals this when voice phrasing makes playlist intent
        explicit (e.g. "play my X playlist"). Without that signal we stop
        at prefix to avoid playlists like "Coffee Shop Vibes" hijacking
        the song "Coffee".
        """
        q: str = query.lower().strip()
        if not q:
            return None
        playlists: list[dict[str, str]] = self._cached_user_playlists()

        for p in playlists:
            if p["name"].lower() == q:
                return SearchHit(uri=p["uri"], kind="playlist", display=p["name"])

        for p in playlists:
            if p["name"].lower().startswith(q):
                return SearchHit(uri=p["uri"], kind="playlist", display=p["name"])

        if allow_substring:
            for p in playlists:
                if q in p["name"].lower():
                    return SearchHit(uri=p["uri"], kind="playlist", display=p["name"])

            # Last resort: fuzzy match on tokens. Catches STT homophones
            # ("Knight" vs "Night") and alt-spellings ("Bangers" vs
            # "Bangerz") that exact/prefix/substring all miss.
            return _fuzzy_match_playlist(query, playlists)

        return None

    # -- Catalog search --

    def _search_track_by_artist(
        self, song: str, artist: str, *, limit: int = 5,
        no_explicit: bool = False,
    ) -> SearchHit | None:
        """Resolve a specific track via Spotify ``track:``/``artist:`` filters.

        Used for "{song} by {artist}" phrasing. The general ``search()``
        ranks artist hits first, so without this "play X by Y" plays
        artist Y's top track instead of the song X. Returns the top
        matching track, or ``None`` when nothing matched (the caller then
        falls back to normal resolution).
        """
        data = self._request(
            "GET", "/search",
            params={
                "q": f"track:{song} artist:{artist}",
                "type": "track",
                "limit": limit,
            },
        )
        if not isinstance(data, dict):
            return None
        tracks = _drop_explicit((data.get("tracks") or {}).get("items") or [], no_explicit)
        if not tracks:
            return None
        top = tracks[0]
        artist_name: str = ""
        top_artists = top.get("artists") or []
        if top_artists:
            artist_name = top_artists[0].get("name", "")
        label: str = top.get("name", "track")
        if artist_name:
            label = f"{label} by {artist_name}"
        return SearchHit(uri=top["uri"], kind="track", display=label)

    def search(
        self, query: str, *, limit: int = 5, no_explicit: bool = False,
    ) -> SearchHit | None:
        """Search the Spotify catalog and return the best hit.

        Resolution order:
          0. "{song} by {artist}" phrasing: targeted track search, so
             "play X by Y" plays the song X — not artist Y's top track.
          1. For multi-word queries (≥ 2 tokens): user's own playlist by
             exact → prefix → fuzzy match. Voice queries like "play feel
             good acoustic" are almost always the user naming their own
             playlist — Spotify's catalog match for the same phrase
             (e.g. artist "Acoustic Heartstrings") is rarely what they
             meant. Single-word queries skip this step because "play
             coffee" should find the song, not a "Coffee Shop Vibes"
             playlist.
          2. Artist (catalog)
          3. Track (catalog)
          4. Album (catalog)
          5. User's own playlist by prefix match (last-resort fallback)

        ``no_explicit`` (child content filter) skips explicit tracks, skips
        artists (an artist play can't be filtered), and skips albums and
        playlists holding any explicit track. Spotify's search has no
        server-side explicit filter.

        Public/editorial playlists are intentionally not searched — they
        were noisy and rarely what the user wanted.
        """
        q_low: str = query.lower().strip()

        # Step 0: "{song} by {artist}" → targeted track search. The catalog
        # search below ranks artist hits first, so "play X by Y" would
        # otherwise play artist Y's top track instead of the song X. Only
        # reached for non-playlist intent (see _handle_play), so "by" here
        # is overwhelmingly song-by-artist; fall through on a miss.
        song, artist = _split_song_by_artist(query)
        if song and artist:
            track_hit: SearchHit | None = self._search_track_by_artist(
                song, artist, limit=limit, no_explicit=no_explicit,
            )
            if track_hit is not None:
                return track_hit

        # Step 1: multi-word playlist promotion (exact / prefix / fuzzy).
        if len(q_low.split()) >= 2:
            playlist_hit: SearchHit | None = self.find_user_playlist(
                query, allow_substring=True, no_explicit=no_explicit,
            )
            if playlist_hit is not None:
                return playlist_hit

        # Steps 2-4: catalog.
        data = self._request(
            "GET", "/search",
            params={
                "q": query,
                "type": "artist,track,album",
                "limit": limit,
            },
        )
        if not isinstance(data, dict):
            return self.find_user_playlist(query, no_explicit=no_explicit)

        artists = (data.get("artists") or {}).get("items") or []
        if artists and not no_explicit:
            top = artists[0]
            return SearchHit(
                uri=top["uri"], kind="artist",
                display=top.get("name", "artist"),
            )

        tracks = _drop_explicit((data.get("tracks") or {}).get("items") or [], no_explicit)
        if tracks:
            top = tracks[0]
            artist_name: str = ""
            top_artists = top.get("artists") or []
            if top_artists:
                artist_name = top_artists[0].get("name", "")
            label: str = top.get("name", "track")
            if artist_name:
                label = f"{label} by {artist_name}"
            return SearchHit(uri=top["uri"], kind="track", display=label)

        albums = (data.get("albums") or {}).get("items") or []
        if no_explicit:
            clean = next((a for a in albums if self._context_is_clean(a["uri"])), None)
            albums = [clean] if clean else []
        if albums:
            top = albums[0]
            artist_name = ""
            top_artists = top.get("artists") or []
            if top_artists:
                artist_name = top_artists[0].get("name", "")
            label = top.get("name", "album")
            if artist_name:
                label = f"{label} by {artist_name}"
            return SearchHit(uri=top["uri"], kind="album", display=label)

        # Step 5: prefix fallback.
        return self.find_user_playlist(query, no_explicit=no_explicit)
