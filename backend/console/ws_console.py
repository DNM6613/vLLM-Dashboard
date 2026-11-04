"""Console WebSocket endpoint (``/ws/console``).

Split out of ``console/session_manager.py`` (file-size gate). The endpoint
reads ``ws_api_key_valid`` / ``config_manager`` / ``console_session_manager``
through the ``session_manager`` facade's globals (lazy import inside the
endpoint) — tests rebind those attributes on the facade module and call the
endpoint through it, so facade-qualified access keeps the patches visible.
The facade re-exports ``websocket_console`` and the frame/poll constants.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging

from fastapi import WebSocket, WebSocketDisconnect

from ..middleware import ws_connections_total

logger = logging.getLogger(__name__)

WS_CHUNK_SIZE = 8192
CONSOLE_POLL_INTERVAL = 0.05
CONSOLE_MAX_INPUT_CHARS = 64 * 1024


async def websocket_console(websocket: WebSocket):
    # Lazy facade import (file-size split): the facade re-exports this
    # function, and the test-suite rebinds the three facade globals below —
    # resolving them through the facade keeps those patches visible. At
    # request time every module is fully loaded, so the import is a plain
    # dict lookup.
    from . import session_manager as _sm

    if not _sm.ws_api_key_valid(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    ws_connections_total.labels(ws="console").inc()

    config = _sm.config_manager.get_config()
    if not config.is_remote():
        await websocket.send_text(json.dumps({"type": "error", "data": "Console only available in remote mode"}))
        await websocket.close()
        return

    session, is_new = await asyncio.to_thread(_sm.console_session_manager.get_or_create, config)
    if not session:
        await websocket.send_text(json.dumps({"type": "error", "data": "Failed to connect to SSH"}))
        await websocket.close()
        return

    mode = websocket.query_params.get("mode", "reconnect")

    if not is_new and mode != "start":
        history, read_position = session.get_history_with_position()
        if history:
            try:
                for i in range(0, len(history), WS_CHUNK_SIZE):
                    chunk = history[i:i + WS_CHUNK_SIZE]
                    await websocket.send_text(json.dumps({"type": "output", "data": chunk}))
            except (WebSocketDisconnect, Exception):
                with contextlib.suppress(Exception):
                    await websocket.close()
                return
    else:
        read_position = session.total_written()

    await websocket.send_text(json.dumps({"type": "connected", "data": f"Connected to {config.host}"}))

    async def read_output():
        nonlocal read_position
        while True:
            try:
                new_data, read_position, needs_replace = session.get_output_since(read_position)
                if new_data:
                    if needs_replace:
                        await websocket.send_text(json.dumps({"type": "buffer_truncated", "data": ""}))
                    await websocket.send_text(json.dumps({"type": "output", "data": new_data}))
                if not session.is_alive():
                    break
                await asyncio.sleep(CONSOLE_POLL_INTERVAL)
            except Exception as e:
                logger.error(f"[Console] Read error: {e}")
                break

    read_task = asyncio.create_task(read_output())

    send_fail_announced = False

    # Track this WebSocket so capacity eviction never closes a live
    # console (all return paths below are covered by the final finally).
    _sm.console_session_manager.attach(session)
    try:
        while True:
            try:
                # Audit 2026-10-23 C-5: read the RAW frame and bound it
                # BEFORE json.loads — receive_text() buffers the whole frame
                # into memory, so a hostile/buggy client could allocate
                # unbounded memory past the 64KB cap that was only checked
                # after parsing.
                raw = await asyncio.wait_for(websocket.receive(), timeout=1.0)
            except TimeoutError:
                if not session.is_alive():
                    await websocket.send_text(json.dumps({"type": "error", "data": "Remote session closed"}))
                    break
                continue
            if raw.get("type") == "websocket.disconnect":
                break
            msg = raw.get("text")
            if msg is None:
                # Binary frames are not console protocol — reject like any
                # other malformed message.
                await websocket.send_text(json.dumps({
                    "type": "error", "data": "Invalid JSON format"
                }))
                continue
            if len(msg) > CONSOLE_MAX_INPUT_CHARS:
                await websocket.send_text(json.dumps({
                    "type": "error", "data": "Input too large (max 64KB)"
                }))
                continue
            try:
                message = json.loads(msg)
            except (json.JSONDecodeError, TypeError):
                await websocket.send_text(json.dumps({
                    "type": "error", "data": "Invalid JSON format"
                }))
                continue
            if not isinstance(message, dict):
                await websocket.send_text(json.dumps({
                    "type": "error", "data": "Invalid message format"
                }))
                continue
            mtype = message.get("type")
            if mtype == "input":
                data = message.get("data", "")
                if isinstance(data, str) and data:
                    if len(data) > CONSOLE_MAX_INPUT_CHARS:
                        await websocket.send_text(json.dumps({
                            "type": "error", "data": "Input too large (max 64KB)"
                        }))
                        continue
                    if session.send_command(data):
                        send_fail_announced = False
                    elif not send_fail_announced:
                        send_fail_announced = True
                        await websocket.send_text(json.dumps({
                            "type": "error",
                            "data": "Input not delivered (PTY send window exhausted). Re-type your input."
                        }))
                continue
            if mtype == "resize":
                try:
                    cols = int(message.get("cols", 0))
                    rows = int(message.get("rows", 0))
                except (TypeError, ValueError):
                    continue
                if 2 <= cols <= 500 and 2 <= rows <= 200:
                    session.resize(cols, rows)
                continue
            cmd = message.get("command", "")
            if not isinstance(cmd, str) or not cmd:
                continue
            if len(cmd) > CONSOLE_MAX_INPUT_CHARS:
                await websocket.send_text(json.dumps({
                    "type": "error", "data": "Command too large (max 64KB)"
                }))
                continue
            if not cmd.endswith("\n"):
                cmd += "\n"
            if session.send_command(cmd):
                send_fail_announced = False
            elif not send_fail_announced:
                send_fail_announced = True
                await websocket.send_text(json.dumps({
                    "type": "error",
                    "data": "Input not delivered (PTY send window exhausted). Re-type your input."
                }))
    except WebSocketDisconnect:
        pass
    finally:
        if not session.is_alive():
            with contextlib.suppress(Exception):
                await websocket.close(code=1011, reason="remote session closed")
        read_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await read_task
        _sm.console_session_manager.detach(session)
