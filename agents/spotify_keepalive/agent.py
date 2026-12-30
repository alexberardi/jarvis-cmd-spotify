"""Background agent that keeps the Spotify integration healthy on the node.

Runs on startup and every few minutes.

**Daemon keepalive**: start ``go-librespot`` if it isn't running, and
     restart it when the audio sink target changes (BT speaker connect /
     disconnect) so the new ``PULSE_SINK`` env takes effect. The binary
     itself auto-installs on first start (see ``spotify_shared/installer.py``).

Token refresh is not here: each person's tokens are kept in their own scope
on the node, and the host's token refresh renews them as each person (#269).
An agent runs with no person, so it could only reach the old household row.

If go-librespot can't be downloaded (offline first-boot, unsupported arch),
the keepalive step is skipped and logged.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

# Same belt-and-suspenders as command.py — make sure the package's lib dir
# is importable regardless of when discovery last refreshed. Matches the
# Pantry install convention of ~/.jarvis/packages/<name>/<name>_lib/.
_LIB_DIR: str = str(Path.home() / ".jarvis" / "packages" / "spotify" / "spotify_lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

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


from jarvis_command_sdk import (
    AgentSchedule,
    IJarvisAgent,
    IJarvisSecret,
    JarvisSecret,
    JarvisStorage,
)


logger = JarvisLogger(service="cmd.spotify.keepalive")


class SpotifyKeepaliveAgent(IJarvisAgent):
    """Keep go-librespot alive."""

    def __init__(self) -> None:
        self._storage = JarvisStorage("spotify")
        self._last_status: dict[str, Any] = {}

    @property
    def name(self) -> str:
        return "spotify_keepalive"

    @property
    def description(self) -> str:
        return (
            "Keeps the Spotify Connect daemon running on the node."
        )

    @property
    def schedule(self) -> AgentSchedule:
        # Run on startup, then check every 5 minutes. go-librespot is robust
        # and rarely dies.
        return AgentSchedule(interval_seconds=300, run_on_startup=True)

    @property
    def required_secrets(self) -> list[IJarvisSecret]:
        return [
            JarvisSecret(
                "SPOTIFY_DEVICE_NAME",
                "Name shown for this node in your Spotify app's Devices list (default: Jarvis)",
                "integration", "string",
                is_sensitive=False, required=False,
                friendly_name="Device Name",
            ),
        ]

    async def run(self) -> None:
        """One tick: keepalive go-librespot."""
        await self._keepalive_daemon()

    # -- Daemon keepalive ----------------------------------------------------

    async def _keepalive_daemon(self) -> None:
        """Ensure go-librespot is running with current BT routing.

        Idempotent in the steady state, but if the audio sink target
        changed since last tick (BT speaker connected/disconnected),
        restart go-librespot so the new ``PULSE_SINK`` env takes effect —
        the env is captured at process start, and the daemon doesn't
        re-read it during its lifetime.

        If the binary can't be downloaded (offline first-boot, unsupported
        arch), logs once per tick and returns cleanly.
        """
        from spotify_shared import go_librespot_manager
        from spotify_shared.go_librespot_manager import GoLibrespotMissingError

        try:
            from jarvis_command_sdk import BluetoothAudio
            current_sink = BluetoothAudio.target_sink()
        except ImportError:
            current_sink = None

        device_name: str = (
            self._storage.get_secret("SPOTIFY_DEVICE_NAME", scope="integration") or "Jarvis"
        )
        last_sink = self._last_status.get("audio_sink")
        was_running: bool = bool(self._last_status.get("running"))
        sink_changed: bool = current_sink != last_sink

        try:
            if go_librespot_manager.current_account() and not go_librespot_manager.is_active():
                # A person's voice session (#137) that has gone quiet: back to the home's
                # zeroconf pairing so phones can pair again. Never while it plays.
                logger.info("Spotify voice session idle; back to the zeroconf pairing")
                pid: int = go_librespot_manager.use_zeroconf(device_name)
            elif sink_changed and was_running:
                # ends a person's voice session too: their token isn't kept, so it comes back on zeroconf
                logger.info(
                    "Audio sink changed; restarting go-librespot to pick up new routing",
                    from_sink=last_sink, to_sink=current_sink,
                )
                pid = go_librespot_manager.restart(device_name=device_name)
            elif go_librespot_manager.current_account():
                pid = go_librespot_manager.start(device_name=device_name)  # a person's session, playing
            else:
                pid = go_librespot_manager.use_zeroconf(device_name)  # re-advertises an older speaker once
        except GoLibrespotMissingError as e:
            logger.warning(
                "go-librespot binary not available; pairing will fail until "
                "the binary can be downloaded.",
                error=str(e),
            )
            self._last_status = {
                "running": False,
                "error": "go_librespot_not_installed",
                "audio_sink": current_sink,
            }
            return
        except Exception as e:
            logger.error("go-librespot keepalive: start/restart failed", error=str(e))
            self._last_status = {"running": False, "error": str(e)}
            return

        st = go_librespot_manager.status(device_name)
        self._last_status = {
            "running": st.running,
            "paired": st.paired,
            "device_name": st.device_name,
            "pid": pid,
            "audio_sink": current_sink,
        }
        logger.info("go-librespot keepalive tick", **self._last_status)

    def get_context_data(self) -> dict[str, Any]:
        # No need to inject Spotify state into voice prompt — the command
        # checks live state on each call.
        return {}
