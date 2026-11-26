# GsBrowserUse

给 GsCore 的 Agent 提供浏览器操作。支持三种引擎：[Obscura](https://github.com/h4ckf0r0day/obscura)、[Lightpanda](https://github.com/lightpanda-io/browser) 以及复用框架自带的 **Playwright Chromium**。

- **Obscura / Lightpanda**：在网页控制台的插件配置里点「下载并安装」。按钮会先显示当前环境（如 `windows-x86_64`、`linux-aarch64`、`macos-aarch64`），再下载对应安装包。Lightpanda 没有 Windows 安装包。
- **Chromium**：直接复用 GsCore 启动时自动维护的 Playwright Chromium，完整支持 Canvas、WebGL2 与跨域 `<iframe>`。保持默认引擎为 Obscura 时，开启「自动回退 Chromium」后遇到 WebGL2 不支持或跨域 iframe 无法读取也会自动切过去重试。

每个 `bot_id + user_id` 单独一个浏览器上下文。同时最多开配置里写的页数，默认 3。空闲超过配置的秒数后关掉页面；一个都不剩时退出浏览器进程。

### 页面感知与交互能力

- **DOM + iframe 合并**：快照自动遍历主框架与可读子 `<iframe>`，同时标注页面内大尺寸 `<canvas>` 区域与无法读取的 iframe 链接。
- **原生视觉闭环 + 像素坐标网格**：`browser_shot` 在模型支持识图时直接以 `ToolReturn` 呈现画面（纯文本模型自动走框架视觉转述）。传入 `grid=True` 会在给模型查看的副本上叠加 100px 像素坐标网格，落盘原图保持干净。
- **坐标交互**：`browser_click`、`browser_hover`、`browser_drag` 均支持 DOM `e编号` 与视口像素坐标 `x,y`（默认视口 `1280×900`），可直接操作 Canvas / WebGL / 图形按钮。

Obscura 的 Linux 安装包需要 glibc 2.35+（Ubuntu 22.04 及以上）。Obscura 的 Windows 只有 x86_64。macOS 两种引擎都支持 Intel 和 Apple 芯片。

以后加功能，在内层包里新建 `gsbrowseruse_<功能>/`，目录中放 `__init__.py`。核心启动时会导入这个目录。

- `gsbrowseruse_config`：配置、代理和环境探测
- `gsbrowseruse_install`：按引擎下载和安装
- `gsbrowseruse_browser`：进程、页面、视觉网格和会话
- `gsbrowseruse_agent`：代理工具和启动钩子
