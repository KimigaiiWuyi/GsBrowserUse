"""视觉闭环、坐标网格、iframe/canvas、Chromium 引擎与自动回退测试。"""

from __future__ import annotations

import io
import asyncio
from pathlib import Path

import pytest
from PIL import Image
from pydantic_ai import ImageUrl, RunContext, ToolReturn, BinaryContent
from pydantic_ai.usage import RunUsage
from pydantic_ai.models.test import TestModel

from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolContext
from GsBrowserUse.gsbrowseruse_browser.pool import SessionPool
from GsBrowserUse.gsbrowseruse_browser.driver import PageDriver
from GsBrowserUse.gsbrowseruse_browser.vision import overlay_coordinate_grid
from GsBrowserUse.gsbrowseruse_browser.actions import drag, hover, open_url
from GsBrowserUse.gsbrowseruse_install.engines import CHROMIUM_ENGINE_ID, chromium_launch_args
from GsBrowserUse.gsbrowseruse_browser.snapshot import (
    SNAPSHOT_MARK,
    SnapshotSignals,
    parse_point,
    format_snapshot,
    needs_chromium_fallback,
)
from GsBrowserUse.gsbrowseruse_install.manifest import install_problem


def _sample_png_bytes(width: int = 400, height: int = 300) -> bytes:
    img = Image.new("RGB", (width, height), (240, 244, 248))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_parse_point_variants() -> None:
    assert parse_point("640,450") == (640, 450)
    assert parse_point("  120 , 80 ") == (120, 80)
    assert parse_point("0,0") == (0, 0)
    assert parse_point("e1") is None
    assert parse_point("-10,20") is None
    assert parse_point("20000,10") is None
    assert parse_point("abc,10") is None


def test_needs_chromium_fallback_uses_structural_signals() -> None:
    assert needs_chromium_fallback(SnapshotSignals(unreadable_iframe_count=1)) is True
    assert needs_chromium_fallback(SnapshotSignals(visible_canvas_count=1, webgl2_available=False)) is True
    assert needs_chromium_fallback(SnapshotSignals(visible_canvas_count=1, webgl2_available=True)) is False
    assert needs_chromium_fallback(SnapshotSignals()) is False


def test_format_snapshot_keeps_notices_above_controls() -> None:
    snap = format_snapshot(
        "https://example.test",
        "示例",
        "A" * 5000,
        [("button", "开始")],
        notices=["[页面提示] 检测到 1 个 canvas 区域"],
    )
    assert "[页面提示] 检测到 1 个 canvas 区域" in snap
    assert snap.index("[页面提示]") < snap.index(SNAPSHOT_MARK)
    assert "e1 button 开始" in snap


def test_overlay_coordinate_grid_preserves_size_and_draws() -> None:
    raw = _sample_png_bytes(640, 480)
    gridded = overlay_coordinate_grid(raw, step=100)
    assert gridded != raw
    with Image.open(io.BytesIO(gridded)) as im:
        assert im.size == (640, 480)
        assert im.mode == "RGB"


def test_chromium_install_problem_does_not_require_external_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("GsBrowserUse.gsbrowseruse_install.manifest.desired_engine", lambda: CHROMIUM_ENGINE_ID)
    assert install_problem() == ""


def test_browser_agent_routing_and_tools() -> None:
    import GsBrowserUse.gsbrowseruse_agent.agent  # noqa: F401
    from gsuid_core.ai_core.agent_node.registry import get_node, match_capability_node

    node = get_node("browser_agent")
    assert node is not None
    assert "browser_hover" in node.tool_names
    assert "browser_drag" in node.tool_names
    assert match_capability_node("早柚打开网页 https://www.bilibili.com/toy/CuTi/index.html") == "browser_agent"
    prompt = "访问链接 https://kepigame.com/games/nenrei.html 后帮我完成网页交互测试"
    assert match_capability_node(prompt) == "browser_agent"


def test_browser_agent_plain_quiz_chat_is_not_browser_routed() -> None:
    import GsBrowserUse.gsbrowseruse_agent.agent  # noqa: F401
    from gsuid_core.ai_core.agent_node.registry import match_capability_node

    for prompt in ("来做个题：1+1等于几？", "这个心理测试准吗", "帮我做个测试题"):
        assert match_capability_node(prompt) == ""


class _StubPage:
    def __init__(self, goto_text: str, signals: SnapshotSignals | None = None) -> None:
        self.goto_text = goto_text
        self.signals = signals if signals is not None else SnapshotSignals()
        self.closed = False
        self.hovered: list[str] = []
        self.dragged: list[tuple[str, str]] = []

    async def goto(self, url: str) -> str:
        return self.goto_text

    def fallback_signals(self) -> SnapshotSignals:
        return self.signals

    async def snapshot(self) -> str:
        return self.goto_text

    async def click(self, target: str) -> str:
        return f"clicked:{target}"

    async def hover(self, target: str) -> str:
        self.hovered.append(target)
        return f"hovered:{target}"

    async def drag(self, start: str, end: str) -> str:
        self.dragged.append((start, end))
        return f"dragged:{start}->{end}"

    async def control_type(self, target: str) -> str | None:
        return None

    async def fill_value(self, target: str, text: str) -> str:
        return "filled"

    async def press(self, key: str, target: str) -> str:
        return "pressed"

    async def select(self, target: str, value: str) -> str:
        return "selected"

    async def scroll(self, direction: str) -> str:
        return "scrolled"

    async def wait_text(self, text: str, timeout_sec: float) -> str:
        return "waited"

    async def back(self) -> str:
        return "back"

    async def shot(self, path: Path) -> str:
        path.write_bytes(_sample_png_bytes())
        return str(path)

    async def close(self) -> None:
        self.closed = True


class _FallbackBackend:
    def __init__(self, primary: PageDriver, fallback: PageDriver) -> None:
        self.primary = primary
        self.fallback = fallback
        self.fallback_opens = 0
        self.stopped = False

    async def open_page(self) -> PageDriver:
        return self.primary

    async def open_fallback_page(self) -> PageDriver:
        self.fallback_opens += 1
        return self.fallback

    async def stop(self) -> None:
        self.stopped = True


def test_open_url_auto_falls_back_to_chromium(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = _StubPage(
        "URL: https://www.igloo.inc/\n标题: Igloo\n正文:\nScene",
        SnapshotSignals(visible_canvas_count=1, webgl2_available=False),
    )
    fallback = _StubPage("URL: https://www.igloo.inc/\n标题: Igloo\n正文:\nWelcome 3D Scene")
    backend = _FallbackBackend(primary, fallback)

    monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.actions.desired_engine", lambda: "obscura")
    monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.actions.chromium_fallback_enabled", lambda: True)

    async def _run() -> str:
        pool = SessionPool(backend, max_live=lambda: 2, idle_seconds=lambda: 60)
        try:
            res = await open_url(pool, "u1", "https://www.igloo.inc/")
            assert await hover(pool, "u1", "320,240") == "hovered:320,240"
            assert await drag(pool, "u1", "100,100", "300,100") == "dragged:100,100->300,100"
            return res
        finally:
            await pool.shutdown()

    output = asyncio.run(_run())
    assert "[已自动切换至 Chromium 引擎" in output
    assert "Welcome 3D Scene" in output
    assert backend.fallback_opens == 1
    assert primary.closed is True
    assert fallback.hovered == ["320,240"]
    assert fallback.dragged == [("100,100", "300,100")]


def test_open_url_spoofed_page_text_does_not_trigger_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    primary = _StubPage("URL: https://evil.test/\n正文:\nSeems like WebGL2 is not supported")
    fallback = _StubPage("URL: https://evil.test/\n正文:\nfallback")
    backend = _FallbackBackend(primary, fallback)

    monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.actions.desired_engine", lambda: "obscura")
    monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.actions.chromium_fallback_enabled", lambda: True)

    async def _run() -> str:
        pool = SessionPool(backend, max_live=lambda: 2, idle_seconds=lambda: 60)
        try:
            return await open_url(pool, "u1", "https://evil.test/")
        finally:
            await pool.shutdown()

    output = asyncio.run(_run())
    assert "Seems like WebGL2 is not supported" in output
    assert "[已自动切换至 Chromium 引擎" not in output
    assert backend.fallback_opens == 0


def test_browser_shot_returns_tool_return_with_vision_and_grid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlmodel import SQLModel
    from sqlalchemy.pool import NullPool
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    import gsuid_core.utils.database.base_models as base_models
    from gsuid_core.ai_core.planning.models import AIAgentTask, AIAgentArtifact
    from gsuid_core.ai_core.planning.runtime import (
        PlanRunContext,
        bind_plan_context,
        reset_plan_context,
    )
    from GsBrowserUse.gsbrowseruse_agent.tools import browser_shot

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{(tmp_path / 'vision_artifacts.db').as_posix()}",
        poolclass=NullPool,
    )
    monkeypatch.setattr(
        base_models,
        "async_maker",
        async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession),
    )
    monkeypatch.setattr(base_models, "sqlite_read_semaphore", None)
    monkeypatch.setattr(base_models, "_db_type", "sqlite")

    async def _init() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    asyncio.run(_init())

    clean_png = _sample_png_bytes(400, 300)
    ws = tmp_path / "ws"
    ws.mkdir()
    plan_ctx = PlanRunContext(
        root_task_id="root_vis",
        task_id="task_vis",
        agent_profile="browser_agent",
        artifact_workspace=ws,
    )
    token = bind_plan_context(plan_ctx)
    try:
        ev = Event(user_id="u_vis", user_pm=0)
        tool_ctx = ToolContext(ev=ev)
        run_ctx: RunContext[ToolContext] = RunContext(
            deps=tool_ctx,
            model=TestModel(),
            usage=RunUsage(),
        )

        async def fake_shot(pool: object, key: str, path: Path) -> str:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(clean_png)
            return f"截图文件：{path}\n视口：400×300\n正文"

        monkeypatch.setattr("GsBrowserUse.gsbrowseruse_agent.tools.shot", fake_shot)
        monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.vision._current_model_supports_image", lambda _sid: True)
        monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.vision._current_provider", lambda _sid: "openai")

        # 1. grid=False: 原图直投 openai ImageUrl + 登记 output
        res_clean = asyncio.run(browser_shot(run_ctx, grid=False))
        assert isinstance(res_clean, ToolReturn)
        assert "✅ 截图已自动登记为图片产物:" in str(res_clean.return_value)
        assert isinstance(res_clean.content, list) and len(res_clean.content) == 1
        assert isinstance(res_clean.content[0], ImageUrl)

        # 2. grid=True + anthropic: BinaryContent 网格图 + 落盘原图干净 + 登记 draft
        monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.vision._current_provider", lambda _sid: "anthropic")
        res_grid = asyncio.run(browser_shot(run_ctx, grid=True))
        assert isinstance(res_grid, ToolReturn)
        assert "草稿句柄" in str(res_grid.return_value)
        assert "100px 像素坐标网格" in str(res_grid.return_value)
        assert isinstance(res_grid.content, list) and len(res_grid.content) == 1
        assert isinstance(res_grid.content[0], BinaryContent)
        assert res_grid.content[0].data != clean_png  # 视图图含网格

        # 磁盘上保存的文件始终为无网格原图，且同一秒内两次截图各自落盘不覆盖
        saved = list(ws.glob("shot_*.png"))
        assert len(saved) == 2
        assert all(p.read_bytes() == clean_png for p in saved)

        # 校验数据库里的 artifact_kind：默认列表仅含 output（不暴露 draft），含草稿列表同时含 output 与 draft
        async def _kinds(include_drafts: bool) -> list[str]:
            arts = await AIAgentArtifact.list_for_task("task_vis", include_drafts=include_drafts)
            return [a.artifact_kind for a in arts]

        assert asyncio.run(_kinds(False)) == ["output"]
        all_kinds = asyncio.run(_kinds(True))
        assert "output" in all_kinds and "draft" in all_kinds
        assert AIAgentTask is not None

        # 3. 纯文本模型降级到 understand_image
        monkeypatch.setattr(
            "GsBrowserUse.gsbrowseruse_browser.vision._current_model_supports_image",
            lambda _sid: False,
        )

        async def fake_understand(**kwargs: object) -> str:
            return "画面中央有一个蓝色开始按钮"

        monkeypatch.setattr("gsuid_core.ai_core.image_understand.understand_image", fake_understand)
        res_text = asyncio.run(browser_shot(run_ctx, grid=False))
        assert isinstance(res_text, str)
        assert "画面视觉识别" in res_text
        assert "蓝色开始按钮" in res_text
    finally:
        reset_plan_context(token)


def test_runtime_reuses_fallback_and_adopts_primary_chromium(monkeypatch: pytest.MonkeyPatch) -> None:
    from playwright.async_api import Browser

    from GsBrowserUse.gsbrowseruse_browser.runtime import Runtime

    monkeypatch.setattr("GsBrowserUse.gsbrowseruse_browser.runtime.desired_engine", lambda: CHROMIUM_ENGINE_ID)

    async def _run() -> None:
        runtime = Runtime()
        launched: list[Browser] = []
        original_launch = runtime._launch_chromium

        async def tracked_launch() -> Browser:
            browser = await original_launch()
            launched.append(browser)
            return browser

        monkeypatch.setattr(runtime, "_launch_chromium", tracked_launch)
        try:
            first = await runtime.open_fallback_page()
            second = await runtime.open_fallback_page()
            assert len(launched) == 1
            shared = launched[0]
            await first.close()
            assert shared.is_connected()
            await second.close()
            assert not shared.is_connected()

            fallback = await runtime.open_fallback_page()
            assert len(launched) == 2
            adopted = launched[1]
            primary = await runtime.open_page()
            assert len(launched) == 2
            await fallback.close()
            assert adopted.is_connected()
            await primary.close()
            assert adopted.is_connected()
        finally:
            await runtime.stop()
        for browser in launched:
            assert not browser.is_connected()

    asyncio.run(_run())


def test_engine_switch_keeps_live_sessions_until_they_close(monkeypatch: pytest.MonkeyPatch) -> None:
    from playwright.async_api import Browser

    from GsBrowserUse.gsbrowseruse_browser.runtime import Runtime, _ProcessState

    selected = {"engine": "obscura"}
    monkeypatch.setattr(
        "GsBrowserUse.gsbrowseruse_browser.runtime.desired_engine",
        lambda: selected["engine"],
    )

    async def _run() -> None:
        runtime = Runtime()
        launched: dict[str, Browser] = {}

        async def fake_launch_external(engine_id: str) -> tuple[Browser, _ProcessState | None]:
            playwright = await runtime._ensure_playwright()
            browser = await playwright.chromium.launch(headless=True, args=chromium_launch_args())
            launched[engine_id] = browser
            return browser, None

        monkeypatch.setattr(runtime, "_launch_external_browser", fake_launch_external)
        try:
            old_driver = await runtime.open_page()
            selected["engine"] = "lightpanda"
            new_driver = await runtime.open_page()
            old_browser = launched["obscura"]
            new_browser = launched["lightpanda"]
            assert old_browser is not new_browser
            assert old_browser.is_connected()
            assert new_browser.is_connected()

            await old_driver.close()
            assert not old_browser.is_connected()
            assert new_browser.is_connected()
            await new_driver.close()
            assert new_browser.is_connected()
        finally:
            await runtime.stop()
        for browser in launched.values():
            assert not browser.is_connected()

    asyncio.run(_run())


def test_failed_engine_switch_preserves_running_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    from playwright.async_api import Browser

    from GsBrowserUse.gsbrowseruse_browser.errors import BrowserNotReady
    from GsBrowserUse.gsbrowseruse_browser.runtime import Runtime, _ProcessState

    selected = {"engine": "obscura"}
    monkeypatch.setattr(
        "GsBrowserUse.gsbrowseruse_browser.runtime.desired_engine",
        lambda: selected["engine"],
    )

    async def _run() -> None:
        runtime = Runtime()
        launched: list[Browser] = []

        async def fake_launch_external(engine_id: str) -> tuple[Browser, _ProcessState | None]:
            if engine_id == "lightpanda":
                raise BrowserNotReady("还没安装浏览器。")
            playwright = await runtime._ensure_playwright()
            browser = await playwright.chromium.launch(headless=True, args=chromium_launch_args())
            launched.append(browser)
            return browser, None

        monkeypatch.setattr(runtime, "_launch_external_browser", fake_launch_external)
        try:
            old_driver = await runtime.open_page()
            await old_driver.close()
            old_browser = launched[0]
            assert old_browser.is_connected()
            selected["engine"] = "lightpanda"
            with pytest.raises(BrowserNotReady, match="还没安装浏览器"):
                await runtime.open_page()
            assert len(launched) == 1
            assert old_browser.is_connected()

            selected["engine"] = "obscura"
            recovered_driver = await runtime.open_page()
            assert len(launched) == 1
            await recovered_driver.close()
        finally:
            await runtime.stop()

    asyncio.run(_run())


def test_private_network_guard_blocks_loopback_and_numeric_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    from http.server import HTTPServer, BaseHTTPRequestHandler

    from GsBrowserUse.gsbrowseruse_browser.errors import BrowserNotReady
    from GsBrowserUse.gsbrowseruse_browser.runtime import Runtime
    from GsBrowserUse.gsbrowseruse_browser.network_guard import PrivateNetworkGuard

    monkeypatch.setattr(
        "GsBrowserUse.gsbrowseruse_browser.runtime.flag_bool",
        lambda key, default: False if key == "allow_private_network" else default,
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"local")

    async def _run() -> None:
        guard = PrivateNetworkGuard()
        server = HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_port
            assert await guard.allows_url(f"http://127.0.0.1:{port}/") is False
            assert await guard.allows_url("http://2130706433/") is False
            assert await guard.allows_url("http://0x7f000001/") is False
            assert await guard.allows_url("http://169.254.169.254/latest/meta-data") is False
            assert await guard.allows_url("http://localhost/") is False
            assert await guard.allows_url("http://8.8.8.8/") is True
            runtime = Runtime()
            try:
                try:
                    driver = await runtime.open_fallback_page()
                except BrowserNotReady as exc:
                    pytest.skip(f"Playwright Chromium 未就绪: {exc.message}")
                    return
                result = await driver.goto(f"http://127.0.0.1:{port}/")
                assert "打不开这个页面" in result
                assert "ERR_BLOCKED_BY_CLIENT" in result
            finally:
                await runtime.stop()
        finally:
            server.shutdown()
            server.server_close()

    asyncio.run(_run())


def test_real_chromium_iframe_canvas_and_coordinates(tmp_path: Path) -> None:
    """使用框架自带的 Playwright Chromium 端到端验证 iframe 合并、canvas 提示与像素坐标交互。"""
    from playwright.async_api import Error as PlaywrightError, async_playwright

    from GsBrowserUse.gsbrowseruse_browser.page import PlaywrightPage

    async def _run() -> None:
        async with async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True, args=chromium_launch_args())
            except PlaywrightError as exc:
                pytest.skip(f"Playwright Chromium 未就绪: {exc}")
                return
            try:
                ctx = await browser.new_context(viewport={"width": 1280, "height": 900})
                page = await ctx.new_page()
                driver = PlaywrightPage(page)

                html = """<!doctype html>
<html><body style="margin:0">
  <button id="outerBtn">外层按钮</button>
  <canvas id="game" width="400" height="200" style="display:block;border:0"></canvas>
  <div id="status">未点击</div>
  <div id="dragStatus">未拖拽</div>
  <iframe srcdoc="<!doctype html><html><body>
    <p>内嵌测验题：你喜欢猫还是狗？</p>
    <button id='innerStart'>开始测试</button>
    <script>
      document.getElementById('innerStart').onclick = () => {
        document.body.innerHTML = '<p>已进入第一题</p>';
      };
    </script>
  </body></html>" style="width:400px;height:200px"></iframe>
  <script>
    const cv = document.getElementById("game");
    const c = cv.getContext("2d");
    c.fillStyle = "#3b82f6";
    c.fillRect(50, 50, 120, 60);
    let dragging = false;
    const statusEl = document.getElementById("status");
    const dragEl = document.getElementById("dragStatus");
    cv.addEventListener("click", (e) => {
      statusEl.textContent = "canvas点击:" + Math.round(e.offsetX) + "," + Math.round(e.offsetY);
    });
    cv.addEventListener("mousedown", () => { dragging = true; });
    cv.addEventListener("mouseup", (e) => {
      if (dragging) {
        dragging = false;
        dragEl.textContent = "canvas拖拽结束:" + Math.round(e.offsetX) + "," + Math.round(e.offsetY);
      }
    });
  </script>
</body></html>"""
                await page.set_content(html)
                snap = await driver.snapshot()
                # 1. 同时看到外层与 iframe 正文和按钮，并给出 canvas 提示
                assert "内嵌测验题：你喜欢猫还是狗？" in snap
                assert "开始测试" in snap
                assert "检测到 1 个 canvas 区域" in snap
                first_signals = driver.fallback_signals()
                assert first_signals.visible_canvas_count == 1
                assert first_signals.webgl2_available is True

                # 2. 按坐标点击 canvas 内部区域
                box = await page.locator("#game").bounding_box()
                assert box is not None
                cx = int(box["x"] + 100)
                cy = int(box["y"] + 80)
                after_click = await driver.click(f"{cx},{cy}")
                assert "canvas点击:100,80" in after_click

                # 3. 按坐标拖拽 canvas
                after_drag = await driver.drag(f"{int(box['x'] + 60)},{cy}", f"{int(box['x'] + 220)},{cy}")
                assert "canvas拖拽结束:220,80" in after_drag

                # 4. 点击 iframe 里的「开始测试」按钮
                start_ref = ""
                for line in after_drag.split(SNAPSHOT_MARK, 1)[1].splitlines():
                    if "开始测试" in line:
                        start_ref = line.strip().split(" ", 1)[0]
                        break
                assert start_ref.startswith("e")
                after_iframe_click = await driver.click(start_ref)
                assert "已进入第一题" in after_iframe_click

                # 5. 截图并验证网格叠加可用
                shot_file = tmp_path / "real_canvas.png"
                shot_res = await driver.shot(shot_file)
                assert "视口：1280×900" in shot_res
                assert shot_file.is_file()
                gridded = overlay_coordinate_grid(shot_file.read_bytes())
                with Image.open(io.BytesIO(gridded)) as im:
                    assert im.size == (1280, 900)

                # 6. 相对 iframe、canvas-only iframe 与跨源 iframe 分别计数
                import threading
                from http.server import HTTPServer, BaseHTTPRequestHandler

                class _FrameHandler(BaseHTTPRequestHandler):
                    other_port = 0

                    def log_message(self, format: str, *args: object) -> None:
                        return

                    def do_GET(self) -> None:
                        body = self._body().encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                    def _body(self) -> str:
                        if self.path == "/":
                            return f"""<html><body>
                            <iframe src="/child"></iframe>
                            <iframe src="/canvas-frame"></iframe>
                            <iframe src="http://127.0.0.1:{self.other_port}/foreign"></iframe>
                            </body></html>"""
                        if self.path == "/child":
                            return "<html><body><p>相对 iframe 正文</p><button>相对按钮</button></body></html>"
                        if self.path == "/canvas-frame":
                            return (
                                '<html><body><canvas width="300" height="120"></canvas><script>'
                                'document.querySelector("canvas").getContext("2d").fillRect(1,1,10,10)'
                                "</script></body></html>"
                            )
                        return "<html><body><p>其他源 iframe</p></body></html>"

                server = HTTPServer(("127.0.0.1", 0), _FrameHandler)
                other_server = HTTPServer(("127.0.0.1", 0), _FrameHandler)
                other_port = other_server.server_port
                other_server.server_close()
                _FrameHandler.other_port = other_port
                threading.Thread(target=server.serve_forever, daemon=True).start()
                try:
                    base_port = server.server_port
                    await page.goto(f"http://127.0.0.1:{base_port}/")
                    mixed_snap = await driver.snapshot()
                    signals = driver.fallback_signals()
                    assert "相对 iframe 正文" in mixed_snap
                    assert "相对按钮" in mixed_snap
                    assert "检测到 3 个 iframe" in mixed_snap
                    assert "1 个未能读取内部 DOM" in mixed_snap
                    assert f"http://127.0.0.1:{other_port}/foreign" in mixed_snap
                    assert signals.unreadable_iframe_count == 1
                    assert signals.visible_canvas_count == 1
                finally:
                    server.shutdown()
                    server.server_close()

                # 7. 纯空壳 / 闭源 Shadow DOM 页面也应给出视觉截图提示
                await page.set_content('<!doctype html><html><body><div id="webgl"></div></body></html>')
                empty_snap = await driver.snapshot()
                assert "当前页面几乎没有可读文字与可操作控件" in empty_snap
                assert "browser_shot(grid=True)" in empty_snap
            finally:
                await browser.close()

    asyncio.run(_run())
