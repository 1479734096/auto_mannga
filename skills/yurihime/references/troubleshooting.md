# 常见问题与处理参考（Troubleshooting）

以下问题均在 `ichicomi.com` 实测与工程运维过程中发现并验证解决，供脚本维护与 Agent 介入排障参考。

## 1. Playwright 无头浏览器启动失败

- **现象**：调用 `p.chromium.launch(headless=True)` 报错 `Executable doesn't exist at ... chromium_headless_shell.exe`。
- **原因**：本机 Playwright 安装了完整 `chromium-.../chrome-win64/chrome.exe`，未单独安装 `chromium_headless_shell`。
- **处理**：显式传入 `executable_path=p.chromium.executable_path` 启动无头 Chromium。

### Windows 受限环境中创建 Playwright 通信管道被拒绝

- **现象**：进入 `sync_playwright()` 时，traceback 指向 `asyncio.windows_utils.pipe` 中的 `_winapi.CreateFile`，并报 `PermissionError: [WinError 5]`。此时尚未调用 Chromium 的 `launch()`。
- **排查与处理**：先确认 traceback 的失败位置。若在受限沙箱中出现此错误，通过当前执行工具的权限机制请求沙箱外运行权限，获准后重试用户已授权的原抓取命令。权限请求被拒时报告实际结果，不修改系统权限，也不绕过审批。若沙箱外仍失败，依据新报错继续排查，勿将所有 `WinError 5` 一概归因于沙箱。

## 2. 页面导航 `networkidle` 超时

- **现象**：`page.goto(url, wait_until="networkidle")` 超过 60s 挂起。
- **原因**：`ichicomi.com` 存在持续统计/广告请求，页面长期无法满足 `networkidle`。
- **处理**：改为 `wait_until="domcontentloaded"`，并显式等待关键元素（如 `.js-viewer-content canvas.js-page-image` 或 `#series-contents`）。

## 3. 章节列表懒加载与默认未选中最新 Tab

- **现象**：打开作品卡片链接（默认指向第 1 话）后，`#series-contents` 容器初始高度为 `0px`，且默认激活第 1 话所在末尾区间 Tab，导致最新区间（Tab 0）被跳过。
- **处理**：
  - 在循环中执行 `el.scrollIntoView({block: 'center'})` 配合 `window.scrollBy` 微调，等待 `#series-contents li h4` 出现；
  - 遍历标签页时检查 `aria-selected != "true"`，默认扫描主动点击 Tab 0，全量扫描遍历全部 Tab 并点击「もっと見る」。

## 4. GigaViewer 画布懒渲染、假就绪漏页与 `_incomplete` 隔离

- **现象**：旧脚本以单点 `center[3] === 255` 判定就绪且超时后静默跳过，导致《大室家》130 话出现 18 话漏页；远离视口的 `<canvas>` 还会被卸载回收。
- **处理**：
  - 点击「拡大」（`[data-testid="controller-button-expand"]`）拉高视口，用一次 `ArrowLeft` + `ArrowRight` 消除首页浮层；
  - 改用 7×7 网格检测非白墨迹像素，纯白不透明画布须连续 10 轮且无 loading 指示器才放行；
  - 进入阅读器时采集画布节点列表与阅读器总页数，首轮漏页触发往返补扫重试（`--max-retries`）；
  - 仍存在缺页时拒绝覆盖 `yuan\`，将已截页面与 `report.json` 写入 `_incomplete\` 留待介入。

## 5. `--episode-url` 标题误命中 `ログイン` 与小数话截断

- **现象**：页面存在导航栏 `<h1>ログイン</h1>` 时，旧选择器 `h1, h2` 误建 `ログイン` 目录；`第12.5話` 被 `\d+` 截断成 `12`。
- **处理**：优先匹配 `.episode-header-title`、`[class*="episode-title"]`、`meta[property="og:title"]` 与 `document.title`，过滤 UI 黑名单词（`ログイン`/`会員登録` 等），正则支持 `\d+(?:\.\d+)?` 及前后篇后缀；兜底使用 URL 末段 ID（`ep_<id>`）。

## 6. 中断导致的 0 字节 PDF

- **现象**：写入 PDF 期间进程中断会在目录留下 0 字节 `.pdf`，旧逻辑仅查 `.exists()` 导致跳过。
- **处理**：`ichicomi_fetch.py`、`manga_upscale.py`、`manga_typeset.py` 与 `manga_ops.py` 写入 PDF/PNG/MD/JSON 均走 `.tmp` 原子替换；检查既有 PDF 时同时校验体积 > 0 与 PyMuPDF 页数。

## 7. Windows 下 OpenCV 不支持日文路径

- **现象**：`cv2.imread("E:\\mannga\\ichi\\ゆるゆり\\...")` 返回空或报断言错误。
- **处理**：统一使用 `np.fromfile(str(path), dtype=np.uint8)` + `cv2.imdecode(..., cv2.IMREAD_COLOR)` 读取，使用 `Pillow` 或 `cv2.imencode` + `.tofile()` 保存。

## 8. 2x 清晰页面探测漏检、竖排标点缺字与跨接残字

- **现象 1**：`manga_typeset.py detect` 旧阈值（`bw > 750, bh > 950`）按 `1632×2322` 写死，在 `3264×4644` 清晰页上丢弃大号气泡。
  - **处理**：按 `w / 1632.0` 比例缩放全部探测尺寸、网格步长与默认字号/膨胀半径，并输出气泡内部文字包围盒建议与草稿 `spec.json`。
- **现象 2**：部分 Windows 字体对竖排专形标点或 `⋮` 渲染为缺失方框 `□`。
  - **处理**：`…`、`—`、`～` 等走透明图块旋转 90°；其余竖排标点映射前通过 `fontTools` 检查字体 cmap，缺字形时自动回退旋转原符号；渲染前执行 `validate` 全量检查缺字与区域碰撞。
- **现象 3**：气泡边缘残字或误用 `clean_rects` 切断气泡边框。
  - **原因**：`erase` 框紧贴文字外缘时，文字连通域碰触 ROI 边线，`keep_border=True` 将其视为边框保留；若为此改用 `clean_rects`（`keep_border=False`）跨越描边，会切断气泡弧线或方框线。
  - **处理**：描边气泡与矩形方框坚持 `keep_border=True`，将 `erase` 框外扩至越过文字边缘 30–60 px（令边框线穿出 ROI 边界受保护，文字悬空在内部被擦除）；仅对无框白底区或气泡内部距边框 >= 15 px 区域使用 `clean_rects` / `clean_polygons`。渲染时留意 `[BORDER_CUT_WARN]` 切边告警并复核 `preview --crops`。

## 9. 褐底扉页灰度误判、黑底白字与渐变网点描边字

- **现象 1**：褐底或淡彩色调扉页（如 `chroma≈20`）低于 `chroma >= 25` 阈值，在超分或嵌字时被转为灰度 `L`。
  - **处理**：`manga_upscale.py` 与 `manga_typeset.py` 均已加入 `mean(chroma >= 12) >= 0.05` 判色条件，保留整页色调彩页的 RGB 通道。
- **现象 2**：黑底白字独白框或扉页标题采用常规暗字擦除无效。
  - **处理**：在 `clean_rects` 或 `bubbles` 中配置 `"invert": true`（配合 `dark_thresh` 与白字 `fill`）擦除亮色字形。若文字带黑描边且压在黑→灰渐变网点上，禁止强行擦换，保留原字并在邻近空白处加竖排反色旁注。
