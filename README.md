# Spotify for Jarvis

Stream Spotify on a Jarvis node with voice control. Search and play tracks,
artists, albums, or playlists; pause, skip, control volume, shuffle, and
repeat.

Audio plays locally on the node via [`go-librespot`](https://github.com/devgianlu/go-librespot) —
the binary auto-installs from upstream releases on first use, so there's
nothing to install manually. If a Bluetooth speaker is paired with the
node, playback automatically routes to it (via PulseAudio's `PULSE_SINK`).

## Voice examples

| Phrase | Action |
|--------|--------|
| "Play Radiohead on Spotify" | Searches and plays the artist Radiohead |
| "Play my Discover Weekly playlist" | Plays the playlist |
| "Play my running playlist" | Finds a user playlist named "Running" (substring match allowed when phrasing is explicit) |
| "Play favorite songs 2026" | Multi-word query that exactly matches a user playlist wins over coincidental catalog matches |
| "Pause" / "Stop the music" | Pauses playback |
| "Skip" / "Next song" | Next track |
| "Previous" / "Go back" | Previous track |
| "Set volume to 60" | Volume = 60% |
| "Turn on shuffle" / "Shuffle off" | Toggles shuffle |
| "Repeat this song" / "Turn off repeat" | Repeat one / off |
| "What's playing?" | Reads the current track |

### Child content filter

When the request comes from a user whose content filter is `no_explicit`, play skips explicit tracks, skips artists (an artist plays every track, so it can't be filtered), and plays an album or playlist only when none of its tracks is explicit (if Spotify won't list them, or there are more than 250 album / 500 playlist tracks, it is skipped). Spotify's search has no server-side explicit filter, so this is done in the package. A bare "play" (resume) asks what to play instead, since the last context may be an adult's.

## Setup

**As a speaker, nothing to set up.** Install the package and the node shows
up as a Spotify Connect speaker: open Spotify on your phone, tap the Devices
icon and select **Jarvis** (or whatever you set in `SPOTIFY_DEVICE_NAME`).
Voice can pause, skip, change the volume, shuffle, repeat and say what's
playing. You need Spotify Premium.

**To ask Jarvis to play something by name**, add a Client ID once:

1. **Spotify Premium account** — playback APIs require Premium.
2. **Create a Spotify Developer App** at
   [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard)
   - Redirect URI: the one shown beside the Client ID on the computer's
     add-on page in Jarvis (your Jarvis address + `/addon-sign-in`)
   - Tick "Web API"
3. **Paste the Client ID** on the computer's add-on page (`SPOTIFY_CLIENT_ID`,
   an admin sets it once for the home). Then each person clicks **Sign in**
   for Spotify on that page; their tokens stay on that computer, in their
   own scope, and they play by name as themselves. Someone who hasn't signed
   in is told to.
4. **Pair the node**: open Spotify on your phone, tap the Devices icon, and
   select **Jarvis** (or whatever you set in `SPOTIFY_DEVICE_NAME`). Pairing
   only happens once.

## Architecture

```
                       ┌───────────────────────────────────────┐
                       │ Spotify Web API (api.spotify.com)     │
                       └─────────────────────▲─────────────────┘
                                             │ search / metadata only
                                             │ (read-only, reliable)
                                             │
voice ──► command.py ─────────────────────────┤
                                             │ play / pause / skip /
                                             │ prev / volume / shuffle /
                                             │ repeat / now_playing
                                             ▼
                       ┌───────────────────────────────────────┐
                       │ go-librespot (this node, port 3678)   │
                       │ POST /player/play uri=spotify:track:… │
                       │ POST /player/pause                    │
                       │ GET  /status                          │
                       └─────────────────────┬─────────────────┘
                                             │ Spotify Connect
                                             │ (decoded PCM)
                                             ▼
                                          PulseAudio → speaker / BT
```

| File | Purpose |
|------|---------|
| `commands/spotify/command.py` | Voice command entry point — dispatches actions |
| `spotify_shared/installer.py` | Downloads the right `go-librespot` binary for the platform |
| `spotify_shared/go_librespot_manager.py` | Owns the daemon's process lifecycle (PID, start/stop/restart) |
| `spotify_shared/local_client.py` | HTTP client for go-librespot's localhost API (the control path) |
| `spotify_shared/web_client.py` | Spotify Web API client (search + user playlists) |
| `spotify_shared/auth.py` | OAuth refresh-token exchange |
| `agents/spotify_keepalive/agent.py` | Keeps the daemon alive (the host refreshes each person's tokens) |

### Now playing on the display and in the app

`SpotifyCommand` is an `IJarvisMusicCommand` (SDK 0.16+). The node reads what
go-librespot is playing (`GET /status`) and shows it on a touch display, with
cover art from Spotify's image CDN (`i.scdn.co`); its transport controls and
the built-in "pause the music" commands go to the same local daemon. On an
older SDK the package loads as a plain command and nothing is reported.

### Why two clients?

Every previous version of this package drove playback through Spotify's
Web API, which 5xx'd constantly when the target Connect device was our
own librespot. Cutting Spotify's cloud out of the control path — and only
hitting it for search/metadata — removed the entire class of "play
succeeded, audio didn't" failures. Music Assistant does the same thing
internally; this package borrows that architecture so a self-hosted node
gets the same reliability without needing MA in the loop.

`go-librespot` is launched in Zeroconf discovery mode, so the user pairs
once from their phone's Spotify app. Credentials are then cached in
`~/.jarvis/spotify/go-librespot/` and re-used on every restart.

## Development

```bash
jdt test .              # validation
jdt test . -v           # verbose
jdt deploy local .      # install on the local node
```
