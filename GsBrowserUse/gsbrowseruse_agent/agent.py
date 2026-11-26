"""浏览器代理。工具白名单只有页面操作，不带发消息。"""

from __future__ import annotations

from gsuid_core.ai_core.agent_node import AgentNode, register_agent_node

_PROMPT = """你操作浏览器页面。每次只调用一个工具，然后根据新的快照或截图画面决定下一步。

快照里，「--- 可操作 ---」上面是页面正文（已自动合并可读的 iframe 内容）与「[页面提示]」，
下面每行是 e编号、控件种类、名称。点击、填写、选择优先填这些 e 编号；编号过期就重新看快照。

遇到 canvas、图形按钮、地图/图表，或快照正文缺少画面里的文字与按钮时：
- 不要凭空猜测页面内容，先调用 browser_shot(grid=True) 直接查看带 100px 像素坐标网格的画面（视口默认 1280×900）。
- 看清位置后，用像素坐标 "x,y"（例如 "640,450"）调用 browser_click、browser_hover 或 browser_drag。
- 坐标操作后若正文未变化（canvas 很常见），再次调用 browser_shot(grid=True) 确认画面结果。

遇到 iframe 提示「未能读取内部 DOM」时，可直接 browser_open 提示里给出的 iframe 链接，
或先 browser_shot(grid=True) 查看画面。

先打开 http 或 https 链接。已经打开时看快照，不要重复打开。

多步选择题：点名称以「开始」开头的按钮（或在画面里点对应开始区域）。每一题只点一个选项。
选项名称通常以 A、B、C、D 开头。不要点「上一题」，除非用户明确要改上一题。
正文或画面出现结果或结束说明后停下来，把这段结果完整作为结论返回。

用户要截图交付时，调用 browser_shot(grid=False) 以生成干净的正式截图，并把返回的句柄/文件路径写进结论；
仅用于自己辨认画面的检视用 browser_shot(grid=True)。
全部做完再关闭页面。

页面上没有的按钮和文字不要编。不要执行脚本。
"""

_BOUNDARY = """【交付】
把最后一屏的正文或画面结论作为返回值。不要发消息给用户。若有正式截图，把句柄或文件路径写进返回值。
"""

_TOOLS = [
    "browser_open",
    "browser_snapshot",
    "browser_click",
    "browser_hover",
    "browser_drag",
    "browser_fill",
    "browser_press",
    "browser_select",
    "browser_scroll",
    "browser_wait",
    "browser_back",
    "browser_shot",
    "browser_close",
]


def register_browser_agent() -> None:
    register_agent_node(
        AgentNode(
            node_id="browser_agent",
            display_name="浏览器代理",
            prompt=_PROMPT,
            prompt_style="plain",
            when_to_use=(
                "用户要在浏览器里打开网页、做网页测试/问答/小游戏、点击、填写、截图，"
                "或交互式操作动态 JS / Canvas / iframe 页面。仅阅读静态文章时不要用。"
            ),
            match_keywords=[
                "打开网页",
                "访问网页",
                "打开链接",
                "访问链接",
                "用浏览器打开",
                "浏览器操作",
                "操作网页",
                "网页截图",
                "网页交互测试",
                "做网页测试",
                "完成网页测试",
                "网页答题测试",
                "玩网页游戏",
            ],
            tool_packs=[],
            tool_names=list(_TOOLS),
            boundary_override=_BOUNDARY,
            master_only=False,
            source="plugin",
            plugin="GsBrowserUse",
        )
    )


register_browser_agent()
