"""Playwright 页面封装。支持主框架 + iframe 采集、Canvas/iframe 提示与坐标交互。"""

from __future__ import annotations

import time
import asyncio
from pathlib import Path
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit
from collections.abc import Callable, Awaitable

from playwright.async_api import Page, Error as PlaywrightError, Frame, Locator, TimeoutError as PlaywrightTimeout

from .snapshot import (
    IFRAME_UNREADABLE_MARK,
    Control,
    SnapshotSignals,
    clip_name,
    parse_point,
    format_snapshot,
    resolve_control_index,
)

_KINDS: tuple[tuple[str, str], ...] = (
    ("button", "button, [role=button]"),
    ("link", "a[href]"),
    ("textbox", "input, textarea"),
    ("select", "select"),
)
_KEYS = frozenset(
    {
        "Enter",
        "Tab",
        "Escape",
        "Backspace",
        "Space",
        "Delete",
        "Home",
        "End",
        "PageUp",
        "PageDown",
        "ArrowUp",
        "ArrowDown",
        "ArrowLeft",
        "ArrowRight",
    }
)
_CONTROL_CAP = 60
_CANVAS_MIN_EDGE = 100
_IFRAME_LIST_CAP = 5
_DEFAULT_VIEWPORT = (1280, 900)


@dataclass(frozen=True)
class _ControlEntry:
    kind: str
    name: str
    frame: Frame
    ordinal: int


@dataclass(frozen=True)
class _NoticeScan:
    notices: list[str]
    visible_canvas_count: int
    unreadable_iframe_count: int


class PlaywrightPage:
    def __init__(self, page: Page, on_close: Callable[[], Awaitable[None]] | None = None) -> None:
        self._page = page
        self._entries: list[_ControlEntry] = []
        self._controls: list[Control] = []
        self._signals = SnapshotSignals()
        self._on_close = on_close
        self._close_notified = False

    async def close(self) -> None:
        if self._close_notified:
            return
        context = self._page.context
        try:
            await self._page.close()
            await context.close()
        finally:
            await self._notify_close()

    def fallback_signals(self) -> SnapshotSignals:
        return self._signals

    async def goto(self, url: str) -> str:
        try:
            await self._page.goto(url, wait_until="domcontentloaded", timeout=45000)
            await self._wait_initial_ready()
        except PlaywrightTimeout:
            pass
        except PlaywrightError as exc:
            self._signals = SnapshotSignals()
            return f"打不开这个页面：{exc}"
        return await self.snapshot()

    async def snapshot(self) -> str:
        entries, frame_counts = await self._collect()
        self._entries = entries
        self._controls = [(item.kind, item.name) for item in entries]
        body, frame_bodies, frame_accessible = await self._body_with_frames()
        scan = await self._collect_notices(frame_counts, frame_bodies, frame_accessible)
        webgl2_available = await self._webgl2_available() if scan.visible_canvas_count else None
        self._signals = SnapshotSignals(
            unreadable_iframe_count=scan.unreadable_iframe_count,
            visible_canvas_count=scan.visible_canvas_count,
            webgl2_available=webgl2_available,
        )
        return format_snapshot(
            self._page.url,
            await self._title(),
            body,
            self._controls,
            notices=scan.notices,
        )

    async def _notify_close(self) -> None:
        if self._close_notified:
            return
        self._close_notified = True
        if self._on_close is not None:
            await self._on_close()

    async def click(self, target: str) -> str:
        point = parse_point(target)
        if point is not None:
            return await self._click_point(point[0], point[1])
        loc = await self._locate(target)
        if loc is None:
            return f"页面上没有「{target}」。先看快照里的 e 编号，或传像素坐标 x,y。"
        before = await self._body()
        try:
            await loc.scroll_into_view_if_needed(timeout=3000)
            await loc.click(timeout=8000)
        except PlaywrightTimeout:
            return "点击超时。"
        except PlaywrightError as exc:
            return f"点击失败：{exc}"
        await self._wait_change(before, timeout=4.0)
        return await self.snapshot()

    async def hover(self, target: str) -> str:
        point = parse_point(target)
        if point is not None:
            err = self._check_point_bounds(point[0], point[1])
            if err:
                return err
            try:
                await self._page.mouse.move(float(point[0]), float(point[1]))
            except PlaywrightError as exc:
                return f"悬停失败：{exc}"
            await asyncio.sleep(0.3)
            snap = await self.snapshot()
            return f"已将指针移到坐标 ({point[0]}, {point[1]})。\n{snap}"
        loc = await self._locate(target)
        if loc is None:
            return f"页面上没有「{target}」。请填 e 编号或像素坐标 x,y。"
        try:
            await loc.scroll_into_view_if_needed(timeout=3000)
            await loc.hover(timeout=8000)
        except PlaywrightTimeout:
            return "悬停超时。"
        except PlaywrightError as exc:
            return f"悬停失败：{exc}"
        await asyncio.sleep(0.3)
        return await self.snapshot()

    async def drag(self, start: str, end: str) -> str:
        p1 = await self._resolve_point_or_center(start)
        if isinstance(p1, str):
            return p1
        p2 = await self._resolve_point_or_center(end)
        if isinstance(p2, str):
            return p2
        try:
            await self._page.mouse.move(float(p1[0]), float(p1[1]))
            await self._page.mouse.down()
            await self._page.mouse.move(float(p2[0]), float(p2[1]), steps=12)
            await self._page.mouse.up()
        except PlaywrightError as exc:
            return f"拖拽失败：{exc}"
        await asyncio.sleep(0.4)
        snap = await self.snapshot()
        return f"已从 ({p1[0]}, {p1[1]}) 拖拽到 ({p2[0]}, {p2[1]})。\n{snap}"

    async def control_type(self, target: str) -> str | None:
        loc = await self._locate(target)
        if loc is None:
            return None
        return await loc.get_attribute("type")

    async def fill_value(self, target: str, text: str) -> str:
        loc = await self._locate(target)
        if loc is None:
            return f"页面上没有「{target}」。先看快照里的 e 编号。"
        try:
            await loc.fill(text, timeout=8000)
        except PlaywrightError as exc:
            return f"填写失败：{exc}"
        return await self.snapshot()

    async def press(self, key: str, target: str) -> str:
        if key not in _KEYS and len(key) != 1:
            return "这个按键不支持。"
        if target:
            loc = await self._locate(target)
            if loc is None:
                return f"页面上没有「{target}」。"
            try:
                await loc.focus(timeout=3000)
            except PlaywrightError as exc:
                return f"无法聚焦：{exc}"
        try:
            await self._page.keyboard.press(key)
        except PlaywrightError as exc:
            return f"按键失败：{exc}"
        return await self.snapshot()

    async def select(self, target: str, value: str) -> str:
        loc = await self._locate(target)
        if loc is None:
            return f"页面上没有「{target}」。"
        try:
            await loc.select_option(label=value, timeout=8000)
        except PlaywrightError:
            try:
                await loc.select_option(value=value, timeout=8000)
            except PlaywrightError as exc:
                return f"选择失败：{exc}"
        return await self.snapshot()

    async def scroll(self, direction: str) -> str:
        if direction == "down":
            delta = 480
        elif direction == "up":
            delta = -480
        else:
            return "方向只接受 up 或 down。"
        try:
            await self._page.mouse.wheel(0, delta)
        except PlaywrightError as exc:
            return f"滚动失败：{exc}"
        await asyncio.sleep(0.25)
        return await self.snapshot()

    async def wait_text(self, text: str, timeout_sec: float) -> str:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if text and text in await self._body():
                return await self.snapshot()
            await asyncio.sleep(0.2)
        return "等待超时，页面上还没有这段文字。"

    async def back(self) -> str:
        try:
            await self._page.go_back(wait_until="domcontentloaded", timeout=15000)
        except PlaywrightError as exc:
            return f"无法返回：{exc}"
        return await self.snapshot()

    async def shot(self, path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            await self._page.screenshot(path=str(path), full_page=False)
        except PlaywrightError as exc:
            return f"截图失败：{exc}"
        vw, vh = self._viewport_size()
        body = await self._body()
        if len(body) > 500:
            body = body[:500] + "…"
        return f"截图文件：{path}\n视口：{vw}×{vh}\n{body}"

    def _viewport_size(self) -> tuple[int, int]:
        vp = self._page.viewport_size
        if vp is not None:
            return int(vp["width"]), int(vp["height"])
        return _DEFAULT_VIEWPORT

    def _check_point_bounds(self, x: int, y: int) -> str:
        vw, vh = self._viewport_size()
        if x < 0 or y < 0 or x > vw or y > vh:
            return f"坐标 ({x}, {y}) 超出当前视口范围（0..{vw}, 0..{vh}）。"
        return ""

    async def _click_point(self, x: int, y: int) -> str:
        err = self._check_point_bounds(x, y)
        if err:
            return err
        before = await self._body()
        try:
            await self._page.mouse.click(float(x), float(y))
        except PlaywrightError as exc:
            return f"坐标点击失败：{exc}"
        changed = await self._wait_change(before, timeout=0.8)
        snap = await self.snapshot()
        if changed:
            return f"已点击坐标 ({x}, {y})。\n{snap}"
        return f"已点击坐标 ({x}, {y})（正文未变化，若为 canvas/图形界面请调用 browser_shot 确认画面）。\n{snap}"

    async def _resolve_point_or_center(self, target: str) -> tuple[int, int] | str:
        point = parse_point(target)
        if point is not None:
            err = self._check_point_bounds(point[0], point[1])
            if err:
                return err
            return point
        loc = await self._locate(target)
        if loc is None:
            return f"页面上没有「{target}」。请填 e 编号或像素坐标 x,y。"
        try:
            box = await loc.bounding_box(timeout=3000)
        except PlaywrightError as exc:
            return f"获取位置失败：{exc}"
        if box is None:
            return f"无法获取「{target}」的屏幕位置。"
        cx = int(round(box["x"] + box["width"] / 2))
        cy = int(round(box["y"] + box["height"] / 2))
        return cx, cy

    async def _wait_initial_ready(self) -> None:
        try:
            await self._page.locator("button").first.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeout:
            pass
        except PlaywrightError:
            return
        # 若页面包含 iframe（如外层壳+内嵌游戏页），多等片刻让子框架完成加载。
        try:
            has_iframe = await self._page.locator("iframe").count() > 0
        except PlaywrightError:
            has_iframe = False
        if not has_iframe:
            return
        try:
            await self._page.wait_for_load_state("load", timeout=5000)
        except (PlaywrightTimeout, PlaywrightError):
            pass
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            for frame in self._active_frames()[1:]:
                if await self._frame_body(frame):
                    return
            await asyncio.sleep(0.25)

    def _active_frames(self) -> list[Frame]:
        frames: list[Frame] = []
        for frame in self._page.frames:
            if not frame.is_detached():
                frames.append(frame)
        if not frames:
            frames.append(self._page.main_frame)
        return frames

    async def _locate(self, target: str) -> Locator | None:
        if not self._entries:
            entries, _ = await self._collect()
            self._entries = entries
            self._controls = [(item.kind, item.name) for item in entries]
        index = resolve_control_index(target, self._controls)
        if index is None:
            return None
        entry = self._entries[index]
        if entry.frame.is_detached():
            return None
        selector = ""
        for item_kind, item_selector in _KINDS:
            if item_kind == entry.kind:
                selector = item_selector
                break
        if not selector:
            return None
        loc = entry.frame.locator(selector)
        try:
            count = await loc.count()
        except PlaywrightError:
            return None
        seen_same = 0
        for idx in range(count):
            item = loc.nth(idx)
            try:
                if not await item.is_visible():
                    continue
                label = await self._label(item)
            except PlaywrightError:
                continue
            if label == entry.name:
                if seen_same == entry.ordinal:
                    return item
                seen_same += 1
        return None

    async def _collect(self) -> tuple[list[_ControlEntry], dict[Frame, int]]:
        found: list[_ControlEntry] = []
        frame_counts: dict[Frame, int] = {}
        frames = self._active_frames()
        for frame in frames:
            frame_counts[frame] = 0
        for frame in frames:
            if len(found) >= _CONTROL_CAP:
                break
            per_frame = 0
            ordinals: dict[tuple[str, str], int] = {}
            for kind, selector in _KINDS:
                if len(found) >= _CONTROL_CAP:
                    break
                loc = frame.locator(selector)
                try:
                    count = await loc.count()
                except PlaywrightError:
                    continue
                for idx in range(count):
                    item = loc.nth(idx)
                    try:
                        if not await item.is_visible():
                            continue
                        name = await self._label(item)
                    except PlaywrightError:
                        continue
                    if not name:
                        continue
                    key = (kind, name)
                    ordinal = ordinals[key] if key in ordinals else 0
                    ordinals[key] = ordinal + 1
                    found.append(_ControlEntry(kind=kind, name=name, frame=frame, ordinal=ordinal))
                    per_frame += 1
                    if len(found) >= _CONTROL_CAP:
                        break
            frame_counts[frame] = per_frame
        return found, frame_counts

    async def _label(self, loc: Locator) -> str:
        text = clip_name(await loc.inner_text(timeout=1500))
        if text:
            return text
        for attr in ("aria-label", "placeholder", "name", "value"):
            raw = await loc.get_attribute(attr, timeout=1500)
            if raw:
                text = clip_name(raw)
                if text:
                    return text
        return ""

    async def _frame_body(self, frame: Frame) -> str:
        text, _ = await self._frame_body_status(frame)
        return text

    async def _frame_body_status(self, frame: Frame) -> tuple[str, bool]:
        try:
            return (await frame.locator("body").inner_text(timeout=1500)).strip(), True
        except PlaywrightError:
            return "", False

    async def _body_with_frames(self) -> tuple[str, dict[Frame, str], dict[Frame, bool]]:
        frames = self._active_frames()
        frame_bodies: dict[Frame, str] = {}
        frame_accessible: dict[Frame, bool] = {}
        sections: list[str] = []
        main_frame = self._page.main_frame
        main_text, main_accessible = await self._frame_body_status(main_frame)
        frame_bodies[main_frame] = main_text
        frame_accessible[main_frame] = main_accessible
        if main_text:
            sections.append(main_text)
        for frame in frames:
            if frame == main_frame:
                continue
            text, accessible = await self._frame_body_status(frame)
            frame_bodies[frame] = text
            frame_accessible[frame] = accessible
            if text:
                label = frame.url or "embedded"
                sections.append(f"[iframe: {label}]\n{text}")
        return "\n\n".join(sections), frame_bodies, frame_accessible

    async def _body(self) -> str:
        body, _, _ = await self._body_with_frames()
        return body

    async def _collect_notices(
        self,
        frame_counts: dict[Frame, int],
        frame_bodies: dict[Frame, str],
        frame_accessible: dict[Frame, bool],
    ) -> _NoticeScan:
        notices: list[str] = []
        # 1. 检测大尺寸可见 canvas（游戏/图表/画布交互提示）
        canvas_boxes: list[tuple[int, int, int, int]] = []
        canvas_counts: dict[Frame, int] = {}
        visible_canvas_count = 0
        for frame in frame_bodies:
            canvas_counts[frame] = 0
            loc = frame.locator("canvas")
            try:
                count = await loc.count()
            except PlaywrightError:
                continue
            for idx in range(min(count, 6)):
                item = loc.nth(idx)
                try:
                    if not await item.is_visible():
                        continue
                    box = await item.bounding_box(timeout=1000)
                except PlaywrightError:
                    continue
                if box is None:
                    continue
                w = int(round(box["width"]))
                h = int(round(box["height"]))
                if w <= 0 or h <= 0:
                    continue
                visible_canvas_count += 1
                if w >= _CANVAS_MIN_EDGE and h >= _CANVAS_MIN_EDGE:
                    x = int(round(box["x"]))
                    y = int(round(box["y"]))
                    canvas_boxes.append((x, y, w, h))
                    canvas_counts[frame] += 1
        if canvas_boxes:
            x, y, w, h = max(canvas_boxes, key=lambda item: item[2] * item[3])
            notices.append(
                f"[页面提示] 检测到 {len(canvas_boxes)} 个 canvas 区域"
                f"（主画布 {w}×{h}，位置 x={x}..{x + w}, y={y}..{y + h}）。"
                "若正文或可操作列表缺少画面里的内容/按钮，请调用 browser_shot(grid=True) 查看带坐标网格的画面，"
                "再按像素坐标 x,y 调用 browser_click / browser_hover / browser_drag。"
            )

        # 2. 按 iframe 逐个判断可读性；一个可读 iframe 不能掩盖其他失败 iframe。
        iframe_total, iframe_srcs = await self._declared_iframe_sources()
        main_frame = self._page.main_frame
        child_frames = [frame for frame in frame_bodies if frame != main_frame]
        direct_child_frames = [frame for frame in child_frames if frame.parent_frame == main_frame]
        merged_frames: list[Frame] = []
        unreadable_frames: list[Frame] = []
        for frame in child_frames:
            if not frame_accessible[frame] or frame.url.startswith("chrome-error:"):
                unreadable_frames.append(frame)
                continue
            has_content = bool(frame_bodies[frame]) or frame_counts[frame] > 0 or canvas_counts[frame] > 0
            if has_content:
                merged_frames.append(frame)
        missing_count = max(iframe_total - len(direct_child_frames), 0)
        unreadable_count = len(unreadable_frames) + missing_count

        if iframe_total and merged_frames:
            total_ctrl = sum(frame_counts[frame] for frame in merged_frames)
            notices.append(f"[页面提示] 已合并 {len(merged_frames)} 个 iframe 内容（含 {total_ctrl} 个可操作控件）。")
        if iframe_total and unreadable_count:
            listed = "、".join(iframe_srcs[:3])
            target = f"（{listed}）" if listed else ""
            notices.append(
                f"[页面提示] 检测到 {iframe_total} 个 iframe{target}，"
                f"其中 {unreadable_count} 个{IFRAME_UNREADABLE_MARK}。"
                "可直接 browser_open 该 iframe 链接，或调用 browser_shot(grid=True) 查看画面。"
            )

        # 3. 闭源 Shadow DOM / WebGL 3D / 纯图形加载页可能几乎没有可读正文和控件，主动提醒截图查看
        total_text = sum(len(text.strip()) for text in frame_bodies.values())
        total_controls = sum(frame_counts.values())
        if not canvas_boxes and not iframe_total and total_text < 20 and total_controls == 0:
            notices.append(
                "[页面提示] 当前页面几乎没有可读文字与可操作控件"
                "（可能是 Canvas / WebGL / Shadow DOM 图形页或仍在加载）。"
                "请调用 browser_shot(grid=True) 查看实际画面；若仍为空白可稍候再截一次。"
            )
        return _NoticeScan(
            notices=notices,
            visible_canvas_count=visible_canvas_count,
            unreadable_iframe_count=unreadable_count,
        )

    async def _declared_iframe_sources(self) -> tuple[int, list[str]]:
        iframe_loc = self._page.main_frame.locator("iframe")
        try:
            total = await iframe_loc.count()
        except PlaywrightError:
            return 0, []
        sources: list[str] = []
        for idx in range(min(total, _IFRAME_LIST_CAP)):
            try:
                raw_src = await iframe_loc.nth(idx).get_attribute("src", timeout=1000)
            except PlaywrightError:
                continue
            if not raw_src or not raw_src.strip():
                continue
            resolved = urljoin(self._page.url, raw_src.strip())
            if urlsplit(resolved).scheme.lower() not in {"http", "https"}:
                continue
            if resolved not in sources:
                sources.append(resolved)
        return total, sources

    async def _webgl2_available(self) -> bool | None:
        try:
            value = await self._page.evaluate(
                "() => { const canvas = document.createElement('canvas');"
                " return canvas.getContext('webgl2') !== null; }"
            )
        except PlaywrightError:
            return None
        if isinstance(value, bool):
            return value
        return None

    async def _title(self) -> str:
        try:
            return await self._page.title()
        except PlaywrightError:
            return ""

    async def _wait_change(self, before: str, *, timeout: float = 4.0) -> bool:
        # 题目按钮有过渡动画，点完立刻读正文还会停在上一题。
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            await asyncio.sleep(0.2)
            if await self._body() != before:
                return True
        return False
