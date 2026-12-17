---
name: yurihime
description: 编排 ichicomi.com「無料」漫画抓取、超分清晰化、简体中文汉化嵌字、视觉核验与定稿归档全流程，默认处理 ゆるゆり 与 大室家；引用 mhqx 与 mghh，通过脚本维护工程进度与作品术语表。
---

# Yurihime 漫画抓取与汉化工作流

本技能作为流程编排入口，串联 `ichicomi.com` 原图抓取、本地超分清晰化与简体中文汉化归档。超分环节引用 [mhqx 漫画清晰化技能](../mhqx/SKILL.md)，翻译与嵌字规范遵循 `mghh` 技能（以含气泡边框尾巴与文字碰撞约束的版本为准：`C:\Users\lenovo\.agents\skills\mghh\SKILL.md` / `C:\Users\lenovo\.gemini\config\skills\mghh\SKILL.md`）。

如遇抓取渲染、路径、标点或校验异常，先查阅 [troubleshooting.md](references/troubleshooting.md)。

遇到一迅社以外的网站，先在 `references/other_kaisya/` 查找对应站点的方案（如 [Kadokawa／ComicWalker](references/other_kaisya/kadokawa.md)）；没有现成方案时，参照现有工作流，按该站公开网页的实际阅读方式完成章节筛选、抓取、页数核对和本地归档。

## 1. 启动交互与阶段入口

本流程按计算与认知负载拆分为两个可独立运行的阶段（参考工作区 `模型选择.txt`）：

- **准备阶段（抓取 / 超分 / 多话盘点核验，适配 `terra low`）**：执行确定性脚本完成原图下载、按话超分与 PDF 技术校验，并更新 `工程进度.md`。
- **汉化阶段（翻译 / 嵌字 / 视觉复核 / 定稿归档，适配 `sol high`）**：基于已备好的清晰页面与作品 `glossary.md`，逐话完成翻译、嵌字、气泡裁剪复核与归档清理。

每次调用本技能时，向用户确认以下参数（用户已在指令中写明的直接采用）：

1. **执行阶段与输出版本**：
   - **全流程（准备 + 汉化，交付日文清晰版 PDF + 汉化 PDF）**（默认）；
   - **仅准备阶段（抓取 + 清晰化 + 盘点核验）**；
   - **仅汉化阶段（处理已有清晰页面或待汉化话数）**；
   - **仅日语原版（加 `--export-raw` 输出 `yuan\`、`<作品名><话数>.md` 与 `<作品名><话数>.pdf`）**。
2. **目标范围**：
   - **按默认规则**：扫描 `https://ichicomi.com/series/yurihime` 下的 `ゆるゆり` 与 `大室家`，处理缺少的「無料」章节；
   - **指定范围**：指定作品、话数、系列页链接或章节链接（`--series-url` / `--works` / `--episode` / `--episode-url`）。

### 工程进度管理（单源行级脚本）

- 每个作品根目录维护一份 `工程进度.md`（如 `E:\mannga\ichi\ゆるゆり\工程进度.md`），表头为「话数｜原始图｜清晰日语版｜汉化版｜问题与下一步」。
- **禁止 Agent 手工通读并重写大体积进度表**；统一通过 `scripts/manga_ops.py` 执行盘点、单行更新与定稿更新，保留其他行记录与用户备注：
  - 盘点并核验 PDF（解码、页数、A4、`DCTDecode`）：
    ```powershell
    python E:\mannga\.agents\skills\yurihime\scripts\manga_ops.py scan --work "<作品名>" --write
    ```
  - 单话阶段变化或遇阻记账：
    ```powershell
    python E:\mannga\.agents\skills\yurihime\scripts\manga_ops.py update --work "<作品名>" --episode "<话数>" --zh "有问题" --note "第7页气泡压线，待调 box"
    ```
- 阶段完成判定依据：
  - **原始图**：`yuan\` 页面完整且页数校验通过（无 `_incomplete` 目录）。
  - **清晰日语版**：日文清晰版 PDF 通过 `manga_ops.py verify-pdf`（解码、A4 竖版、每页单张 `DCTDecode` JPEG、页数与 `yuan\` 一致）。
  - **汉化版**：汉化 PDF 通过逐页视觉核验并经 `manga_ops.py finalize` 完成归档与清理。

## 2. 准备阶段：抓取与清晰化（适配 `terra low`）

### 2.1 原图抓取（`scripts/ichicomi_fetch.py`）

- 目标作品列于系列页首屏时直接运行脚本；不在首屏时先在站内找到章节 URL，通过 `--episode-url` 与 `--works "<作品名>"` 传入；无「無料」标记的付费章节跳过并提示用户。
- 若 Windows 受限环境在 `sync_playwright()` 创建通信管道报 `WinError 5`，按 [troubleshooting.md](references/troubleshooting.md) 请求沙箱外执行权限后重试。
- 脚本基础模式仅输出 `yuan\` 与 `meta.json`（含来源 URL、标题、页数与文件列表），不再默认生成随后会被删除的原版 PDF/MD；选择「仅日语原版」时加 `--export-raw`（原子落盘 `.md` 与 `.pdf`）。
- 脚本内置画布网格墨迹判定、阅读器页数与画布节点双校验、往返补扫重试及目录名过滤（防 `ログイン` 误命中、保留小数话如 `12.5`）。单话校验仍缺页时落入 `_incomplete\` 留待介入，不覆盖既有 `yuan\`，其余话继续执行。
- 系列页按章节 ID 去重。`--episode` 精确匹配话号（含小数和前后篇）或完整话名。匹配话号时忽略标题开头的方括号标签，支持连字符分篇，例如 `1-前編`。自动选目录时优先复用来源 ID 一致的旧目录，重号或无话号章节可按 `ep_<章节ID>` 分别保存。
- 批量清单的 `episode_dir_name` 如有填写，必须是作品目录下的合法单级目录名。`--batch-json` 默认跳过已归档章节，通过 `meta.json` 中可用的 `page_count` 和 `official_main_pages` 核对其他章节的原图页数。缺原图或页数与记录不符时补抓。已就绪的原图只在显式加 `--force` 时重抓，单独加 `--export-raw` 时复用原图补导出。`--batch-json` 与 `--dry-run` 同用时只读取清单及现有产物，按 `SKIP_ARCHIVED` / `SKIP_EXISTS` / `NEED_EXPORT_RAW` / `NEED_CAPTURE` 输出计划动作。直链缺页或单话处理异常与 `--fail-on-incomplete` 同用时退出码为 `2`。
- 常用命令：
  ```powershell
  # 全量检查缺失免费章节（仅输出 yuan/ 与 meta.json）
  python -u E:\mannga\.agents\skills\yurihime\scripts\ichicomi_fetch.py --scan-all-tabs

  # 指定作品与话数
  python -u E:\mannga\.agents\skills\yurihime\scripts\ichicomi_fetch.py --works ゆるゆり --episode 240

  # 仅日语原版交付（额外导出原版 MD 与 A4 PDF）
  python -u E:\mannga\.agents\skills\yurihime\scripts\ichicomi_fetch.py --works "<作品名>" --episode-url "<章节URL>" --export-raw
  ```

### 2.2 清晰化与输入准备（调用 `mhqx`）

- 先检查该话是否已有通过核验的 `清晰化_日文\清晰页面\` 与 `<作品名><话数>_日文清晰版.pdf`；完整产物直接复用。
- 为控制磁盘占用，新话按话或随当前待汉化批次调用 [mhqx](../mhqx/SKILL.md) 生成 `清晰化_日文\`（`清晰页面\` 随本话汉化归档后清理）：
  ```powershell
  python E:\mannga\.agents\skills\mhqx\scripts\manga_upscale.py `
    "E:\mannga\ichi\<作品名>\<话数>\yuan" `
    "E:\mannga\ichi\<作品名>\<话数>\清晰化_日文" `
    --name "<作品名><话数>_日文清晰版"
  ```
- 默认使用 `realesr-animevideov3` + `--scale 2` 目录模式推理（2x 无损 `清晰页面\`，1.5x JPEG Q90 日文清晰版 PDF）及 `--color-mode auto` 像素饱和度灰度判定；如遇灰底彩边或扉页误判，按控制台饱和度指标补传 `--gray-pages` / `--color-pages`。中途中断可加 `--resume` 续传。
- 运行 `manga_ops.py scan --work "<作品名>" --write` 自动校验新产出的日文清晰版 PDF 并更新进度表。

## 3. 汉化阶段：翻译、嵌字与视觉核验（适配 `sol high`）

严格遵循 `mghh` 技能规范，配合 `scripts/manga_typeset.py` 逐话执行。开始当话前：
1. 读取作品根目录 `glossary.md`（人名、称呼、口癖、专有名词表）；新建术语表或译出新常驻名词需要补充时，先上网搜索主流译法再写入。
2. 在当话目录建立 `<本话临时工作目录>`（默认 `_汉化临时\`），将探测图、草稿规格、`spec.json`、预览与暂存渲染全部置于其中；若该话已存在临时工作目录，先检查其来源与产物状态，可续做的阶段直接复用，避免从头重跑。
3. 清晰页面分辨率为原图 2x（如 `3264×4644`），文件名可能为 `001.png`；探测、规格编写与渲染必须基于同一 `<本话输入页面目录>`。

### 3.1 探测与草稿规格生成

```powershell
python E:\mannga\.agents\skills\yurihime\scripts\manga_typeset.py detect `
  --yuan-dir "<本话输入页面目录>" `
  --preview-dir "<本话临时工作目录>\探测" `
  --draft-spec "<本话临时工作目录>\spec.json"
```

- `detect` 按画幅宽度比例自动缩放探测阈值，输出带坐标网格与红/绿框标注的探测图，并在 `spec.json` 草稿中给出各气泡文字紧致 `erase`、排版 `box`、日文字块外接框 `jp_text_bbox` 与估算的日文单字像素高度 `jp_char_px`。
- Agent 必须直接审读选定的输入页面与探测图，结合上下文与 `glossary.md` 完成全部对白、旁白、拟声词与画内说明的简体中文翻译；保留作者署名；编辑 `spec.json` 调整坐标、字体、描边与补注位置。
- **字号、对齐与分工约定**：
  - 常规气泡优先填写 `"text"` 字段（可用单空格标识语义软断点，省略 `max_sz`/`min_sz`），由脚本依据 `jp_char_px`（锚定 `0.95–1.25x`，缺失时回退至 `1632px` 宽基准 `30–48px`）、`jp_text_bbox` 宽高比与标点/软断点自动求解分列与字号；需要保留特定停顿节奏或分行对白时改用 `"lines"` 锁定分列；仅在自动测算偏差或特殊强调时显式覆写 `max_sz`/`min_sz`，切勿习惯性压低普通对白 `max_sz`。
  - **脚本与 Agent 混合分工**：脚本在擦除日文后提取气泡闭合内腔轮廓与距离场（严格遵守气泡 `box` 边界隔离，并将同页已渲染文字纳入障碍场防止连体气泡连通口撞字），自动校准字体垂直墨迹偏移（`getbbox`），对 2 列及以上默认采用日漫列顶对齐（`valign="top"`）、将文字块重心锚定在内腔重心偏上 `1.5%` 高度，并按「平移重心 -> 换列数 -> 缩字号」顺序保证文字距边框留白 `>= 6 * scale`；Agent 在审图编写 `spec.json` 时负责将 8 字形连体双气泡拆分为 2 个独立气泡项并保留各自 `box` 间距，按分镜需要通过 `valign`（`"top"`/`"center"`）与 `anchor_bias`（`"page_center"` 或 `[dx_ratio, dy_ratio]`）微调视觉偏置。

### 3.2 预检与渲染

```powershell
# 预检：文件名匹配、坐标边界、fontTools 缺字检测、气泡/补注碰撞与 TODO 告警
python E:\mannga\.agents\skills\yurihime\scripts\manga_typeset.py validate `
  --spec "<本话临时工作目录>\spec.json" `
  --yuan-dir "<本话输入页面目录>"

# 渲染全话并导出与日文清晰版对齐的 1.5x JPEG Q90 汉化 PDF
python E:\mannga\.agents\skills\yurihime\scripts\manga_typeset.py render `
  --spec "<本话临时工作目录>\spec.json" `
  --ep-dir "<本话临时工作目录>" `
  --base-name "<作品名><话数>" `
  --yuan-dir "<本话输入页面目录>" `
  --ref-yuan-dir "E:\mannga\ichi\<作品名>\<话数>\yuan"
```

- `render` 默认只产出 `<本话临时工作目录>\<作品名><话数>_汉化.pdf` 与 `hh\汉化页面_精确覆盖\*.png`，按 `ref-yuan-dir` 对齐原图 `1.5x` 像素尺寸与 JPEG Q90（黑白页自动灰度编码，原子落盘），预设竖排列距比 `1.24`、字步比 `1.08`，并在末尾输出 `[BORDER_CHECK] border_cut_warnings=<N>`、`[COLLISION_CHECK] text_border_collisions=<N>, text_text_collisions=<M>, total_collisions=<K>` 与 `[SIZE_CHECK] size_ratio_warnings=<N>` 统计。
- `validate` 与 `render` 会对缺失 `jp_char_px`/`jp_text_bbox` 的气泡自动实时补测，若渲染字号低于 `jp_char_px * 0.80` 或译文字块面积低于日文字块 `45%`，输出 `[SIZE_RATIO_WARN]` 提示（不阻断渲染，供视觉复核调整）；渲染后若检测到中文字形与气泡边框线重叠/间距 `< 3 * scale` 输出 `[TEXT_BORDER_COLLISION]`，检测到跨气泡中文字形间距 `< 0.45` 倍字号输出 `[TEXT_TEXT_COLLISION]`。
- 描边气泡与矩形方框使用 `keep_border=True` 并将 `erase` 框外扩越过文字外缘 30–60 px（令边框线穿出 ROI 受保护、字形悬空被清除）；避免用 `clean_rects`（`keep_border=False`）跨越气泡描边（`validate` 会发出 `[CLEAN_RECT_WARN]`）。
- 单页局部返工时使用 `--pages` 与 `--no-pdf` 跳过其余页面与 PDF 打包，核验确认后再导出完整 PDF：
  ```powershell
  python E:\mannga\.agents\skills\yurihime\scripts\manga_typeset.py render `
    --spec "<本话临时工作目录>\spec.json" `
    --ep-dir "<本话临时工作目录>" `
    --base-name "<作品名><话数>" `
    --yuan-dir "<本话输入页面目录>" `
    --pages 3 7 --no-pdf
  ```

### 3.3 逐页视觉核验与气泡裁剪拼板

```powershell
python E:\mannga\.agents\skills\yurihime\scripts\manga_typeset.py preview `
  --pdf "<本话临时工作目录>\<作品名><话数>_汉化.pdf" `
  --out-dir "<本话临时工作目录>\预览" `
  --spec "<本话临时工作目录>\spec.json" `
  --rendered-dir "<本话临时工作目录>\hh\汉化页面_精确覆盖" `
  --crops
```

- Agent 逐页检查整页预览 `p01.png`... **及气泡/补注 1:1 裁剪拼板 `crops_p01.png`...**，依据 `mghh` 检查气泡边框闭合度、日文残留、缺字、文字压线、中文重叠、补注压气泡边框/尾巴、旁注对比度、排版居中及汉字大小/占比是否贴近日文原文（结合 `[SIZE_RATIO_WARN]` 复核）。
- **进入第 3.4 节定稿归档前必须满足三项门禁**：
  1. `manga_typeset.py render` 输出 `[BORDER_CHECK] border_cut_warnings=0`（若大于 0，必须修复切边气泡并重渲清零）；
  2. `manga_typeset.py render` 输出 `[COLLISION_CHECK] text_border_collisions=0, text_text_collisions=0, total_collisions=0`（若大于 0，必须拆分连体气泡或调整 `box` 间距/`anchor_bias`/`max_sz` 并重渲清零）；
  3. 凡经过返工重渲的页面，不得仅凭整页缩图 `pXX.png` 放行，必须对照对应 `crops_pXX.png` 1:1 拼板绕边复核气泡弧线、方框线与字迹残留。

### 3.4 定稿归档、安全清理与进度销项

汉化 PDF 通过全部视觉核验后，调用 `manga_ops.py finalize` 完成归档与清理（先 `--dry-run` 检查清单，再 `--yes --update-progress` 执行）：

```powershell
# 1. 预演归档与清理清单（只读）
python E:\mannga\.agents\skills\yurihime\scripts\manga_ops.py finalize `
  --work "<作品名>" --episode "<话数>" --temp-dir "_汉化临时" --dry-run

# 2. 确认无冲突与来源不明项后执行归档、二次核验、清理与进度表更新
python E:\mannga\.agents\skills\yurihime\scripts\manga_ops.py finalize `
  --work "<作品名>" --episode "<话数>" --temp-dir "_汉化临时" --yes --update-progress
```

- `finalize` 会检查根目录同名冲突，归档前与归档后均验证两份 PDF（解码、A4 竖版、单张 `DCTDecode` JPEG、页数与 `yuan\` 一致）；校验通过后清理 `_汉化临时\`、`清晰化_日文\`、`hh\` 及原版中间 `.pdf`/`.md`，保留 `yuan\`、`<作品名><话数>_汉化.pdf`、`<作品名><话数>_日文清晰版.pdf` 与 `meta.json`。
- 目录内若发现来源不明文件或目录，`finalize` 拒绝删除并单独报告，且暂不将该话记为完成。
- 导出、复核或归档失败时，保留当话返工目录，用 `manga_ops.py update` 记录阶段、页码与原因，再继续下一话。

## 4. 特殊交付说明

- 仅生成日语原版时，抓取命令加 `--export-raw`，按第 2.1 节交付。
- 若用户要求额外保留清晰页面 PNG、原版 PDF 或对汉化页面单独超分，在运行 `finalize` 之前处理并按用户指定的保留范围跳过对应清理。
