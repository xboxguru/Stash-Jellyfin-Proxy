"""Live watched-state sync: Jellyfin ``UserDataChanged`` over the WebSocket.

When a scene is marked played/unplayed, favorited, or a playback stops (saving
a resume point or a play), every connected client is told, so Continue
Watching, watched checkmarks and resume bars update without a reload — and a
scene stopped on the TV shows its resume point on the phone straight away.

Clients refresh a whole list for every message they receive, so changes are
batched: entries collected over ``BATCH_DELAY_SECONDS`` go out together, one
entry per item, at most ``MAX_ENTRIES_PER_MESSAGE`` per message.
"""
import asyncio
import json
import logging
import uuid

logger = logging.getLogger(__name__)

# The proxy's single Jellyfin user, in the exact form /Users returns it:
# jellyfin-web drops a UserDataChanged whose UserId isn't string-equal to it.
USER_ID = "00000000-0000-0000-0000-000000000001"
BATCH_DELAY_SECONDS = 0.3
MAX_ENTRIES_PER_MESSAGE = 50

_sockets: set = set()
_pending: dict[str, dict] = {}
_flush_task: asyncio.Task | None = None


def register(websocket) -> None:
    _sockets.add(websocket)


def unregister(websocket) -> None:
    _sockets.discard(websocket)


def connected() -> int:
    return len(_sockets)


def reset() -> None:
    """Forget sockets and pending entries (tests)."""
    global _flush_task
    _sockets.clear()
    _pending.clear()
    if _flush_task and not _flush_task.done():
        _flush_task.cancel()
    _flush_task = None


def publish(entry: dict) -> None:
    """Queue one item's UserData; the latest entry per ItemId wins."""
    global _flush_task
    if not _sockets or not entry.get("ItemId"):
        return
    _pending[entry["ItemId"]] = entry
    if _flush_task is None or _flush_task.done():
        _flush_task = asyncio.ensure_future(_flush_later())


async def _flush_later() -> None:
    await asyncio.sleep(BATCH_DELAY_SECONDS)
    await flush()


async def flush() -> None:
    entries = list(_pending.values())
    _pending.clear()
    for i in range(0, len(entries), MAX_ENTRIES_PER_MESSAGE):
        message = json.dumps({
            "MessageType": "UserDataChanged",
            "MessageId": str(uuid.uuid4()),
            "Data": {"UserId": USER_ID, "UserDataList": entries[i:i + MAX_ENTRIES_PER_MESSAGE]},
        })
        for ws in list(_sockets):
            try:
                await ws.send_text(message)
            except Exception:
                _sockets.discard(ws)
    if entries:
        logger.debug(f"UserDataChanged: {len(entries)} item(s) -> {len(_sockets)} client(s)")


async def publish_scene(raw_id: str) -> None:
    """Re-read a scene from Stash (after a write) and publish its UserData.

    Run as a background task *after* the Stash mutation, so clients get the
    stored values, not a guess. A no-op when no client is connected.
    """
    if not _sockets:
        return
    try:
        from core import stash_client
        from core.jellyfin_mapper import build_user_data, encode_id
        scene = await stash_client.get_scene(str(raw_id))
        if scene:
            publish(build_user_data(scene, encode_id("scene", str(raw_id))))
    except Exception as e:
        logger.debug(f"UserDataChanged for scene {raw_id} skipped: {e}")
