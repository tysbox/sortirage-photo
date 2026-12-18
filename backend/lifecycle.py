"""
SORTRIAGE server lifecycle management.

The lifecycle WebSocket is counted only for loopback clients.  Automatic
shutdown is intentionally opt-in and is enabled by run.py for loopback starts.
"""

from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel


class LifecycleManager:
    def __init__(self, scanner, cache_mgr, auto_shutdown: bool = False):
        self.scanner = scanner
        self.cache_mgr = cache_mgr
        self.auto_shutdown = auto_shutdown
        self.active_clients = 0
        self.has_seen_client = False
        self.shutdown_timer: Optional[asyncio.Task] = None
        self.initial_timer: Optional[asyncio.Task] = None
        self.shutdown_requested = False
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        if not self.auto_shutdown:
            return
        loop = asyncio.get_running_loop()
        self.initial_timer = loop.create_task(self._initial_wait())

    async def _initial_wait(self) -> None:
        await asyncio.sleep(60)
        async with self._lock:
            if not self.has_seen_client and not self.shutdown_requested:
                self.shutdown_requested = True
        if self.shutdown_requested:
            await self._request_sigterm("initial client wait timeout")

    async def client_connected(self, websocket: WebSocket) -> bool:
        host = websocket.client.host if websocket.client else ""
        if host not in ("127.0.0.1", "::1", "localhost"):
            return False
        async with self._lock:
            self.active_clients += 1
            self.has_seen_client = True
            if self.shutdown_timer is not None:
                self.shutdown_timer.cancel()
                self.shutdown_timer = None
        return True

    async def client_disconnected(self) -> None:
        async with self._lock:
            self.active_clients = max(0, self.active_clients - 1)
            if self.active_clients == 0 and self.auto_shutdown and not self.shutdown_requested:
                if self.shutdown_timer is not None:
                    self.shutdown_timer.cancel()
                self.shutdown_timer = asyncio.create_task(self._grace_period())

    async def _grace_period(self) -> None:
        await asyncio.sleep(15)
        await self._safe_shutdown_check()

    async def _safe_shutdown_check(self) -> None:
        while True:
            async with self._lock:
                if self.active_clients > 0:
                    self.shutdown_timer = None
                    return
            if self.scanner.get_status().get("scanning"):
                await asyncio.sleep(5)
                continue
            if self.cache_mgr.is_migrating():
                await asyncio.sleep(5)
                continue
            async with self._lock:
                if not self.shutdown_requested:
                    self.shutdown_requested = True
            await self._request_sigterm("lifecycle grace period elapsed")
            return

    async def _request_sigterm(self, reason: str) -> None:
        print(f"[SORTRIAGE LIFECYCLE] shutdown: {reason}")

        def terminate() -> None:
            time.sleep(0.2)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=terminate, daemon=True).start()

    def manual_shutdown_allowed(self, force: bool) -> tuple[bool, str]:
        if not force and self.scanner.get_status().get("scanning"):
            return False, "スキャン中です。中断を確認するか force=true を指定してください。"
        if not force and self.cache_mgr.is_migrating():
            return False, "キャッシュ移行中です。中断を確認するか force=true を指定してください。"
        return True, ""


lifecycle_manager: Optional[LifecycleManager] = None


def init_lifecycle_manager(scanner, cache_mgr, auto_shutdown: bool) -> LifecycleManager:
    global lifecycle_manager
    lifecycle_manager = LifecycleManager(scanner, cache_mgr, auto_shutdown)
    return lifecycle_manager


def get_lifecycle_manager() -> LifecycleManager:
    if lifecycle_manager is None:
        raise RuntimeError("LifecycleManager is not initialized")
    return lifecycle_manager


router = APIRouter()


@router.websocket("/ws/lifecycle")
async def lifecycle_websocket(websocket: WebSocket) -> None:
    manager = get_lifecycle_manager()
    if not await manager.client_connected(websocket):
        await websocket.accept()
        await websocket.close(code=4003)
        return
    await websocket.accept()
    try:
        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        await manager.client_disconnected()


class ShutdownRequest(BaseModel):
    force: bool = False


@router.post("/api/shutdown")
async def shutdown_api(req: ShutdownRequest):
    manager = get_lifecycle_manager()
    allowed, message = manager.manual_shutdown_allowed(req.force)
    if not allowed:
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=409,
            content={"detail": "スキャンまたはキャッシュ移行中です。", "message": message},
        )

    async def terminate_later() -> None:
        await asyncio.sleep(0.2)
        await manager._request_sigterm("manual shutdown")

    asyncio.create_task(terminate_later())
    return {"ok": True, "message": "シャットダウンを開始します"}
