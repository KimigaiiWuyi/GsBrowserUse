"""本机浏览器进程管理。支持 Obscura / Lightpanda（CDP）与框架自带 Chromium，及按需 Chromium 回退。"""

from __future__ import annotations

import os
import sys
import signal
import socket
import asyncio
import platform
from pathlib import Path
from dataclasses import field, dataclass

import httpx
from playwright.async_api import Error as PlaywrightError, Browser, Playwright, ProxySettings, async_playwright

from gsuid_core.logger import logger

from .page import PlaywrightPage
from .driver import PageDriver
from .errors import BrowserNotReady
from .network_guard import apply_private_network_guard
from ..gsbrowseruse_config.proxy import resolve_proxy
from ..gsbrowseruse_config.config import font_dir, flag_bool, desired_engine
from ..gsbrowseruse_install.engines import (
    CHROMIUM_ENGINE_ID,
    Asset,
    BrowserEngine,
    get_engine,
    chromium_launch_args,
)
from ..gsbrowseruse_install.manifest import read_manifest, install_problem

_VIEWPORT_WIDTH = 1280
_VIEWPORT_HEIGHT = 900


@dataclass
class _ProcessState:
    proc: asyncio.subprocess.Process
    drains: list[asyncio.Task[None]] = field(default_factory=list)
    tail: bytearray = field(default_factory=bytearray)


@dataclass
class _BrowserInstance:
    engine_id: str
    browser: Browser
    process: _ProcessState | None
    persistent: bool
    users: int = 0
    closing: bool = False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        allocated = sock.getsockname()[1]
    if not isinstance(allocated, int):
        raise BrowserNotReady("没有拿到空闲端口。")
    return allocated


def _proxy_option(proxy: str) -> ProxySettings | None:
    if not proxy:
        return None
    return {"server": proxy}


class Runtime:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._playwright: Playwright | None = None
        self._instances: dict[str, _BrowserInstance] = {}

    async def open_page(self) -> PageDriver:
        instance = await self._ensure_instance(desired_engine(), persistent=True)
        return await self._new_driver(instance)

    async def open_fallback_page(self) -> PageDriver:
        """按需拉起框架自带的 Chromium 实例，供 WebGL2 / 跨域 iframe 回退使用。"""
        instance = await self._ensure_instance(CHROMIUM_ENGINE_ID, persistent=False)
        return await self._new_driver(instance)

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_locked()

    async def _new_driver(self, instance: _BrowserInstance) -> PageDriver:
        try:
            if instance.engine_id == CHROMIUM_ENGINE_ID and not flag_bool("allow_private_network", False):
                context = await instance.browser.new_context(
                    viewport={"width": _VIEWPORT_WIDTH, "height": _VIEWPORT_HEIGHT},
                    service_workers="block",
                )
                await apply_private_network_guard(context)
            else:
                context = await instance.browser.new_context(
                    viewport={"width": _VIEWPORT_WIDTH, "height": _VIEWPORT_HEIGHT}
                )
            page = await context.new_page()
        except PlaywrightError as exc:
            await self._release_instance(instance)
            raise BrowserNotReady(f"没能打开新的浏览器页面：{exc}") from exc
        return PlaywrightPage(page, on_close=lambda: self._release_instance(instance))

    async def _ensure_playwright(self) -> Playwright:
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        return self._playwright

    async def _launch_chromium(self) -> Browser:
        playwright = await self._ensure_playwright()
        proxy = resolve_proxy()
        try:
            browser = await playwright.chromium.launch(
                headless=True,
                args=chromium_launch_args(),
                proxy=_proxy_option(proxy),
            )
        except PlaywrightError as exc:
            raise BrowserNotReady(
                f"无法启动框架自带的 Chromium：{exc}。"
                "可在插件配置里点击「下载并安装」或在环境执行 playwright install chromium。"
            ) from exc
        proxy_hint = f"，代理 {proxy}" if proxy else ""
        logger.info(f"[GsBrowserUse] 已启动框架自带 Chromium（WebGL2 启用）{proxy_hint}")
        return browser

    async def _ensure_instance(self, engine_id: str, persistent: bool) -> _BrowserInstance:
        async with self._lock:
            current = self._instances[engine_id] if engine_id in self._instances else None
            if current is not None:
                if self._alive_instance(current):
                    if persistent:
                        current.persistent = True
                        await self._retire_others_locked(engine_id)
                    current.users += 1
                    return current
                await self._close_instance_locked(current)
            if engine_id == CHROMIUM_ENGINE_ID:
                browser = await self._launch_chromium()
                process = None
            else:
                browser, process = await self._launch_external_browser(engine_id)
            instance = _BrowserInstance(
                engine_id=engine_id,
                browser=browser,
                process=process,
                persistent=persistent,
                users=1,
            )
            self._instances[engine_id] = instance
            if persistent:
                await self._retire_others_locked(engine_id)
            return instance

    async def _retire_others_locked(self, engine_id: str) -> None:
        idle_retired: list[_BrowserInstance] = []
        for key, existing in self._instances.items():
            if key == engine_id:
                continue
            existing.persistent = False
            if existing.users == 0:
                idle_retired.append(existing)
        for existing in idle_retired:
            await self._close_instance_locked(existing)

    async def _launch_external_browser(self, engine_id: str) -> tuple[Browser, _ProcessState | None]:
        del engine_id
        problem = install_problem()
        if problem:
            raise BrowserNotReady(problem)
        info = read_manifest()
        if info is None:
            raise BrowserNotReady("还没安装浏览器。请主人在插件配置里点「下载并安装」。")
        binary = Path(info["path"])
        port = _free_port()
        engine = get_engine(info["engine"])
        stealth = info["variant"] == "stealth"
        try:
            asset = engine.resolve(sys.platform, platform.machine(), stealth)
        except RuntimeError as exc:
            raise BrowserNotReady(str(exc)) from exc
        proxy = resolve_proxy()
        proc = await _spawn(binary, port, engine, asset, stealth, proxy=proxy)
        state = _ProcessState(proc=proc)
        self._remember_streams(state)
        try:
            await self._wait_ready(state, port)
            playwright = await self._ensure_playwright()
            browser = await playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        except (BrowserNotReady, PlaywrightError, OSError):
            await self._stop_process_state(state)
            raise
        proxy_hint = f"，代理 {proxy}" if proxy else ""
        logger.info(f"[GsBrowserUse] 已在 127.0.0.1:{port} 启动，引擎 {engine.engine_id}{proxy_hint}")
        return browser, state

    def _alive_instance(self, instance: _BrowserInstance) -> bool:
        if instance.closing or not instance.browser.is_connected():
            return False
        if instance.process is not None and instance.process.proc.returncode is not None:
            return False
        return True

    async def _release_instance(self, instance: _BrowserInstance) -> None:
        async with self._lock:
            if instance.users > 0:
                instance.users -= 1
            if instance.users == 0 and not instance.persistent and not instance.closing:
                await self._close_instance_locked(instance)

    def _remember_streams(self, state: _ProcessState) -> None:
        if state.proc.stdout is not None:
            state.drains.append(asyncio.create_task(self._drain(state, state.proc.stdout)))
        if state.proc.stderr is not None:
            state.drains.append(asyncio.create_task(self._drain(state, state.proc.stderr)))

    async def _drain(self, state: _ProcessState, stream: asyncio.StreamReader) -> None:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                return
            state.tail.extend(chunk)
            if len(state.tail) > 4000:
                del state.tail[:-4000]

    async def _wait_ready(self, state: _ProcessState, port: int) -> None:
        url = f"http://127.0.0.1:{port}/json/version"
        deadline = asyncio.get_running_loop().time() + 20
        async with httpx.AsyncClient(trust_env=False) as client:
            while asyncio.get_running_loop().time() < deadline:
                if state.proc.returncode is not None:
                    raise BrowserNotReady(self._exit_message(state, state.proc.returncode))
                try:
                    resp = await client.get(url, timeout=1.0)
                except httpx.HTTPError:
                    await asyncio.sleep(0.2)
                    continue
                if resp.status_code == 200:
                    return
                await asyncio.sleep(0.2)
        raise BrowserNotReady(self._exit_message(state, None))

    def _exit_message(self, state: _ProcessState, code: int | None) -> str:
        tail = state.tail.decode("utf-8", errors="replace").strip()
        if code is None:
            head = "浏览器没有在时限内打开调试端口。"
        else:
            head = f"浏览器进程已退出（{code}）。"
        if not tail:
            return head
        return f"{head}\n{tail[-800:]}"

    async def _close_instance_locked(self, instance: _BrowserInstance) -> None:
        if instance.engine_id in self._instances and self._instances[instance.engine_id] is instance:
            self._instances.pop(instance.engine_id)
        instance.closing = True
        if instance.browser.is_connected():
            try:
                await instance.browser.close()
            except PlaywrightError as exc:
                logger.debug(f"[GsBrowserUse] 关闭浏览器连接时忽略已断开的状态：{exc}")
        if instance.process is not None:
            await self._stop_process_state(instance.process)

    async def _stop_locked(self) -> None:
        instances = list(self._instances.values())
        for instance in instances:
            await self._close_instance_locked(instance)
        playwright = self._playwright
        self._playwright = None
        if playwright is not None:
            await playwright.stop()

    async def _stop_process_state(self, state: _ProcessState) -> None:
        proc = state.proc
        if proc.returncode is None:
            try:
                if sys.platform == "win32":
                    proc.terminate()
                else:
                    os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        drains = list(state.drains)
        state.drains.clear()
        for task in drains:
            task.cancel()
        if drains:
            await asyncio.wait(drains)
        state.tail.clear()


async def _spawn(
    binary: Path,
    port: int,
    engine: BrowserEngine,
    asset: Asset,
    stealth: bool,
    proxy: str = "",
) -> asyncio.subprocess.Process:
    worker_ready = asset.worker is None or (binary.parent / asset.worker).is_file()
    if binary.name != asset.program or not worker_ready:
        raise BrowserNotReady("安装目录里缺少浏览器程序，请重新下载。")
    cmd = engine.serve_args(
        binary,
        port,
        stealth=stealth,
        private_network=flag_bool("allow_private_network", False),
        fonts=font_dir(),
        proxy=proxy,
    )
    if sys.platform == "win32":
        # 0x08000000 = CREATE_NO_WINDOW，避免弹出黑色控制台。
        return await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(binary.parent),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=0x08000000,
        )
    return await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(binary.parent),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
