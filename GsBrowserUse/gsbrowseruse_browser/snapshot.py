"""快照文本。Agent 可按 e 编号或视口像素坐标 x,y 操作。"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit
from collections.abc import Sequence

SNAPSHOT_MARK = "--- 可操作 ---"
IFRAME_UNREADABLE_MARK = "未能读取内部 DOM"
_BODY_LIMIT = 4000
_NAME_LIMIT = 200
_COORD_MAX = 16384


@dataclass(frozen=True)
class SnapshotSignals:
    """快照采集得到的结构化能力信号，不扫描页面可控文本。"""

    unreadable_iframe_count: int = 0
    visible_canvas_count: int = 0
    webgl2_available: bool | None = None


Control = tuple[str, str]


def clip_name(name: str) -> str:
    text = " ".join(name.split())
    if len(text) <= _NAME_LIMIT:
        return text
    return text[:_NAME_LIMIT] + "…"


def format_snapshot(
    url: str,
    title: str,
    body: str,
    controls: list[Control],
    *,
    notices: Sequence[str] = (),
) -> str:
    clipped = body.strip()
    if len(clipped) > _BODY_LIMIT:
        clipped = clipped[:_BODY_LIMIT] + "…"
    lines = [f"URL: {url}", f"标题: {title}", "正文:", clipped]
    for note in notices:
        text = note.strip()
        if text:
            lines.append(text)
    lines.append(SNAPSHOT_MARK)
    for index, (kind, name) in enumerate(controls, start=1):
        lines.append(f"e{index} {kind} {name}")
    return "\n".join(lines)


def parse_point(target: str) -> tuple[int, int] | None:
    """解析视口像素坐标 ``x,y``（例如 ``640,450``）。非法返回 None。"""
    text = target.strip()
    if "," not in text:
        return None
    left, right = text.split(",", 1)
    lx = left.strip()
    ry = right.strip()
    if not lx.isdigit() or not ry.isdigit():
        return None
    x = int(lx)
    y = int(ry)
    if x > _COORD_MAX or y > _COORD_MAX:
        return None
    return x, y


def resolve_control_index(target: str, controls: list[Control]) -> int | None:
    """将 e 编号或控件名解析为控件列表下标。"""
    text = target.strip()
    if len(text) >= 2 and text[0] == "e" and text[1:].isdigit():
        index = int(text[1:]) - 1
        if 0 <= index < len(controls):
            return index
        return None
    for index, control in enumerate(controls):
        if control[1] == text:
            return index
    for index, control in enumerate(controls):
        if control[1].startswith(text):
            return index
    return None


def resolve_control(target: str, controls: list[Control]) -> Control | None:
    index = resolve_control_index(target, controls)
    if index is None:
        return None
    return controls[index]


def needs_chromium_fallback(signals: SnapshotSignals) -> bool:
    """根据 iframe 可读性和真实 WebGL2 能力判断是否适合回退 Chromium。"""
    if signals.unreadable_iframe_count > 0:
        return True
    return signals.visible_canvas_count > 0 and signals.webgl2_available is False


def blocked_secret(input_type: str | None, user_type: str) -> str:
    if input_type == "password" and user_type != "direct":
        return "群聊里不能填写密码，请改走私聊。"
    return ""


def reject_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "只打开 http 或 https 链接。"
    return ""
