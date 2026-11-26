"""浏览器截图视觉闭环：可选坐标网格标尺叠加 + 原生多模态 ToolReturn 投喂。"""

from __future__ import annotations

import io
import asyncio
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError
from pydantic_ai import RunContext, ToolReturn

from gsuid_core.logger import logger
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.utils.fonts.fonts import FONT_ORIGIN_PATH
from gsuid_core.utils.image.image_io import (
    sniff_image_mime,
    bytes_to_data_uri,
    to_provider_image_content,
)
from gsuid_core.ai_core.buildin_tools.image_reader import (
    _current_provider,
    _current_model_supports_image,
)

_UNDERSTAND_TIMEOUT = 45.0
_GRID_LINE_MINOR = (0, 180, 255, 85)
_GRID_LINE_MAJOR = (0, 140, 255, 135)
_BADGE_BG = (15, 23, 42, 195)
_BADGE_TEXT = (255, 255, 255, 245)
_INTERSECT_BG = (15, 23, 42, 145)
_INTERSECT_TEXT = (224, 242, 254, 235)


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        if FONT_ORIGIN_PATH.is_file():
            return ImageFont.truetype(str(FONT_ORIGIN_PATH), size=size)
    except OSError:
        pass
    return ImageFont.load_default()


def overlay_coordinate_grid(image_bytes: bytes, *, step: int = 100) -> bytes:
    """在截图副本上叠加像素坐标网格标尺（默认每 100px 一格），不修改磁盘原图。"""
    step = max(50, step)
    with Image.open(io.BytesIO(image_bytes)) as opened:
        base = opened.convert("RGBA")
    w, h = base.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    axis_font = _load_font(12)
    point_font = _load_font(11)

    for x in range(step, w, step):
        major = (x % (step * 2)) == 0
        draw.line([(x, 0), (x, h)], fill=_GRID_LINE_MAJOR if major else _GRID_LINE_MINOR, width=1)
        label = str(x)
        bbox = draw.textbbox((0, 0), label, font=axis_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        bx0 = max(0, x - tw // 2 - 3)
        bx1 = min(w, bx0 + tw + 6)
        draw.rectangle([(bx0, 2), (bx1, th + 6)], fill=_BADGE_BG)
        draw.text((bx0 + 3, 3), label, fill=_BADGE_TEXT, font=axis_font)

    for y in range(step, h, step):
        major = (y % (step * 2)) == 0
        draw.line([(0, y), (w, y)], fill=_GRID_LINE_MAJOR if major else _GRID_LINE_MINOR, width=1)
        label = str(y)
        bbox = draw.textbbox((0, 0), label, font=axis_font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        by0 = max(0, y - th // 2 - 2)
        by1 = min(h, by0 + th + 4)
        draw.rectangle([(2, by0), (tw + 8, by1)], fill=_BADGE_BG)
        draw.text((5, by0 + 1), label, fill=_BADGE_TEXT, font=axis_font)

    major_step = step * 2
    for y in range(major_step, h - 20, major_step):
        for x in range(major_step, w - 40, major_step):
            tag = f"{x},{y}"
            bbox = draw.textbbox((0, 0), tag, font=point_font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            draw.ellipse([(x - 2, y - 2), (x + 2, y + 2)], fill=_GRID_LINE_MAJOR)
            draw.rectangle([(x + 4, y + 2), (x + 4 + tw + 6, y + 2 + th + 4)], fill=_INTERSECT_BG)
            draw.text((x + 7, y + 3), tag, fill=_INTERSECT_TEXT, font=point_font)

    merged = Image.alpha_composite(base, overlay).convert("RGB")
    buf = io.BytesIO()
    merged.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


async def build_shot_vision_return(
    ctx: RunContext[ToolContext],
    path: Path,
    text_reply: str,
    *,
    grid: bool = False,
) -> str | ToolReturn:
    """将浏览器截图以原生多模态 ToolReturn 喂给当前模型；纯文本模型降级为视觉转述。"""
    if not path.is_file():
        return text_reply
    try:
        raw_bytes = await asyncio.to_thread(path.read_bytes)
    except OSError:
        return text_reply
    if sniff_image_mime(raw_bytes) is None:
        return text_reply

    view_bytes = raw_bytes
    if grid:
        try:
            view_bytes = await asyncio.to_thread(overlay_coordinate_grid, raw_bytes)
        except (OSError, UnidentifiedImageError) as exc:
            logger.debug(f"[GsBrowserUse] 坐标网格叠加失败，回退原图: {exc}")
            view_bytes = raw_bytes

    extra = ctx.deps.extra
    disable_direct = (
        bool(extra["disable_direct_image_injection"]) if "disable_direct_image_injection" in extra else False
    )
    parent_sid = ctx.deps.parent_session_id

    if not disable_direct and _current_model_supports_image(parent_sid):
        provider = _current_provider(parent_sid)
        injected, inject_err = to_provider_image_content(
            view_bytes,
            provider_or_model=provider,
            flatten_animation=True,
        )
        if injected and not inject_err:
            grid_note = (
                "🖼️ 当前浏览器画面已直接呈现给你（视图叠加了 100px 像素坐标网格，保存/发给用户的原图保持干净）。"
                "请直接读取画面内容，需要操作 canvas/图形元素时按图上坐标 x,y 调用 "
                "browser_click / browser_hover / browser_drag。"
                if grid
                else "🖼️ 当前浏览器截图已直接呈现给你，请直接查看画面内容后继续操作或作答。"
            )
            return ToolReturn(
                return_value=f"{grid_note}\n{text_reply}",
                content=injected,
            )

    # 非视觉模型降级：借框架 image_understand 转述画面
    uri, _, _ = bytes_to_data_uri(view_bytes, flatten_animation=True)
    if uri is None:
        return text_reply
    try:
        from gsuid_core.ai_core.image_understand import understand_image

        prompt = (
            "这是一张网页浏览器截图，请客观转录画面里显示的所有可读文字、按钮/选项名称、"
            "主要界面区域及大致位置；若画面大片空白或仅有报错提示请如实说明。"
        )
        desc = await asyncio.wait_for(
            understand_image(
                image_url=uri,
                prompt=prompt,
                parent_session_id=parent_sid,
            ),
            timeout=_UNDERSTAND_TIMEOUT,
        )
        desc = (desc or "").strip()
        if desc:
            return f"{text_reply}\n--- 画面视觉识别 ---\n{desc}"
    except (RuntimeError, TimeoutError) as exc:
        logger.debug(f"[GsBrowserUse] 截图文字转述跳过: {exc}")
    return text_reply
