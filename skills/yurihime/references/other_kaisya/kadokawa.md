# Kadokawa／ComicWalker 原图抓取

适用于 `comic-walker.com/detail/<作品编号>` 及其章节链接。项目根目录使用 `E:\mannga\kadokawa`，按日文作品名和话数归档。只抓取时，每话交付 `yuan\` 和 `meta.json`，并更新作品的 `工程进度.md`。

## 找齐公开入口

- 检查作品页的「話」与「コミックス」两个入口，展开完整列表。首屏可能只展示部分连载，同一个作品也可能只有单行本试读。
- 作品页的 `__NEXT_DATA__` 中，`firstEpisodes.result` 与 `latestEpisodes.result` 可用于盘点连载，`comics.result[].episodes` 可用于盘点单行本试读。合并时按站点章节编号 `code` 去重，以网页当前可读状态为准。
- 默认纳入当前网页可免费阅读的连载（`web`）和官方试读（`web_trial`），并在元数据和进度表标明试读；用户指定范围时按其要求执行。跳过付费、已下架以及仅 App 可读的内容。连载与试读若有不同站点章节编号，分别登记，例如 `1` 与 `1-试读`。
- 优先用可辨识的话号和分篇命名，重号或无稳定话号时可用 `ep_<章节编号>`。复用已有目录前先核对来源编号及页数。

## 按阅读器页序抓取

1. 用 Playwright 打开站点章节链接，在公开阅读器正常加载时获取本次章节的页清单。本次可从阅读器发起的 `/api/contents/viewer` 响应中读取 `manuscripts` 的页号、宽和高。将清单与作品目录的 `internal.pageCount` 交叉核对。阅读器界面显示的总数可能还包含额外画面，例如《安達としまむら》第 1 话界面计数为 40，正文清单为 38 页。
2. 按阅读器实际翻页方向逐屏加载。本次桌面横向阅读使用 `ArrowLeft`，每屏可能有一页或两页。按画布在正文中的位置编号，等待当前画布完成绘制且尺寸与清单一致，再用 `canvas.toDataURL("image/png")` 保存原尺寸 PNG。画布节点和预加载状态会先于绘制出现，遇到疑似空白页时应核对是占位画布、加载失败还是正文的真实空白页。
3. 每话先存临时目录，核对页号连续、PNG 可解码、像素尺寸及本地文件数与阅读器清单一致后再归档。缺页时保留已抓到的页面以便续抓，记录原因，继续处理其他可读入口。避免覆盖已有完整结果。
4. 在 `meta.json` 保留作品名、站点章节编号、原始标题、章节 URL、入口类型（`service_id`）、`page_count`、`official_main_pages` 和按页序排列的 `files`。用共用脚本逐话记账，`--output-root` 放在子命令前，原图状态用「完成」开头以计入进度汇总。

```powershell
python E:\mannga\.agents\skills\yurihime\scripts\manga_ops.py `
  --output-root 'E:\mannga\kadokawa' update `
  --work '<作品名>' --episode '<话目录>' `
  --raw '完成（<页数> 页）' --note '官方试读，<页数> 页。<站点原题>'
```

## 执行实例

2026-12-17 抓取并核对了 10 个入口、218 页。下次执行时重新检查站点的公开状态和页数。

| 作品 | 连载 | 官方试读 |
| --- | --- | --- |
| [安達としまむら](https://comic-walker.com/detail/KC_004197_S?episodeType=first) | 7 个入口，106 页 | 第 1、2 话，68 页 |
| [やがて君になる](https://comic-walker.com/detail/KC_002450_S?episodeType=comics) | 当时无可读入口 | 第 1 话，44 页 |
