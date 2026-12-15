---
name: mhqx
description: 对已有漫画页面图片进行本地超分清晰化，并输出按页排序的图片和 PDF；适用于漫画线条、网点或文字模糊的处理。
---

# 漫画清晰化

用本 Skill 的 [处理脚本](scripts/manga_upscale.py) 对已有漫画图片执行本地超分，并生成 A4 竖版阅读 PDF。保持整页画幅和原始比例，保留输入文件；不裁切、不预缩小、不生成网页。

## 依赖环境

- Windows、Python 及包 `Pillow`、`PyMuPDF`、`numpy`。
- `realesrgan-ncnn-vulkan.exe` 及其同级 `models` 目录；默认模型为 `realesr-animevideov3` 配合 `-s 2`（使用 `realesr-animevideov3-x2.param` 与 `.bin`）。
- 支持 Vulkan 的显卡、驱动及运行库 DLL。
- 可执行程序查找顺序：`--exe` / `--程序` -> 环境变量 `REALESRGAN_EXE` -> 同目录 [config.json](config.json) -> 系统 `PATH` -> 本机参考路径 `D:\diy\try\pic\laptop\tools\realesrgan-ncnn-vulkan.exe`。

依赖缺失或程序报错时，报告缺项与错误输出，不下载、安装或升级外部程序。

## 工作方式

1. 确定输入图片目录与输出目录。支持 PNG、JPEG、WebP、BMP，按文件名自然排序；脚本不直接读取 PDF。
2. 将下例中的 `<Skill目录>` 替换为当前加载的 `SKILL.md` 所在目录（主参数采用英文，兼容中文别名 `--程序`、`--模型`、`--倍率`、`--分块`、`--名称`、`--仅PDF`、`--灰度`、`--灰度页`、`--续传`、`--覆盖`）：

   ```powershell
   python "<Skill目录>\scripts\manga_upscale.py" "<输入图片目录>" "<输出目录>" --name "漫画_日文清晰版"
   ```

3. **目录模式超分与缩放**：
   - 默认以 `realesr-animevideov3`、`--scale 2`（`x2` 模型）按目录模式批量推理，避免逐页重复初始化 Vulkan 与模型。
   - 输出 `清晰页面/001.png` 等无损 PNG（默认相对原图 `2.0x`，与 `x2` 推理结果 1:1 对齐免二次缩放），再以 Lanczos 缩至原图 `1.5x` 并按 JPEG 质量 90 嵌入 A4 竖版 PDF。PDF 采用临时文件原子落盘。
   - 需切换 `x4` 模型（如 `realesrgan-x4plus-anime`）时，传 `--model realesrgan-x4plus-anime --scale 4`。
4. **色彩判定与灰度参数**：
   - 默认 `--color-mode auto` 按像素 RGB 通道极差（`chroma >= 25` 与 `chroma >= 45` 占比）自动区分黑白漫画页与彩页，并在控制台打印每页判定数值；黑白页以 `"L"` 单通道保存 PNG 与灰度 JPEG，彩色页保留 RGB 与 `subsampling=0` JPEG。
   - 遇到扉页、灰底彩边页或需人工指定时，使用 `--gray`（全灰度）、`--color-mode color`（全彩色）、`--gray-pages "01.png" ...` 或 `--color-pages "01.png" ...` 覆盖自动判定。
5. **仅 PDF、续传与覆盖保护**：
   - 仅生成阅读版 PDF 时加 `--pdf-only`（`--仅PDF`），不写 `清晰页面/`。
   - 中途中断后可加 `--resume`（`--续传`）复用 `清晰页面/` 中已通过校验的 PNG，补跑剩余页面并重建 PDF。
   - 目标目录或 PDF 已存在时默认停止以防覆盖；确认覆盖时显式传 `--force`（`--覆盖`）。
6. **画质抽检**：
   - 面对新画风或切换 `x2`/`x4` 模型时，对照原图抽查小字、细线与网点，并核对 PDF 页数与页面显示。

本技能保持独立通用，不维护特定工程的进度表或目录清理策略；需要与抓取、汉化、进度管理联动时由上层流程技能调用。
