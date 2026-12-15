import argparse
from io import BytesIO
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import numpy as np
import pymupdf as fitz
from PIL import Image

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
A4_WIDTH_PT = 595.2756
A4_HEIGHT_PT = 841.8898
FALLBACK_EXE = Path(r"D:\diy\try\pic\laptop\tools\realesrgan-ncnn-vulkan.exe")


def page_order(path: Path):
    parts = re.split(r"(\d+)", path.name.casefold())
    return [(1, int(part)) if part.isdecimal() else (0, part) for part in parts], path.name


def load_skill_config() -> Dict:
    cfg_path = Path(__file__).resolve().parent.parent / "config.json"
    if cfg_path.is_file():
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def resolve_executable(cli_exe: Optional[Path], cfg: Dict) -> Path:
    candidates: List[Path] = []
    if cli_exe is not None:
        candidates.append(cli_exe)
    env_exe = os.environ.get("REALESRGAN_EXE")
    if env_exe:
        candidates.append(Path(env_exe))
    cfg_exe = cfg.get("executable")
    if cfg_exe:
        candidates.append(Path(cfg_exe))
    which_exe = shutil.which("realesrgan-ncnn-vulkan") or shutil.which("realesrgan-ncnn-vulkan.exe")
    if which_exe:
        candidates.append(Path(which_exe))
    candidates.append(FALLBACK_EXE)

    for cand in candidates:
        resolved = cand.expanduser().resolve()
        if resolved.is_file():
            return resolved

    tried = ", ".join(str(c) for c in candidates)
    raise FileNotFoundError(
        f"未找到 realesrgan-ncnn-vulkan 可执行程序。已尝试路径：{tried}。"
        "请通过 --exe / --程序、环境变量 REALESRGAN_EXE 或 config.json 指定。"
    )


def validate_model_files(models_dir: Path, model_name: str, scale: int) -> None:
    if not models_dir.is_dir():
        raise FileNotFoundError(f"未找到模型目录：{models_dir}")
    # realesr-animevideov3 使用 <model>-x<scale>.param；其余模型使用 <model>.param
    candidates = [
        (models_dir / f"{model_name}-x{scale}.param", models_dir / f"{model_name}-x{scale}.bin"),
        (models_dir / f"{model_name}.param", models_dir / f"{model_name}.bin"),
    ]
    for p_param, p_bin in candidates:
        if p_param.is_file() and p_bin.is_file():
            return
    available = sorted(p.stem for p in models_dir.glob("*.param"))
    raise FileNotFoundError(
        f"模型目录 {models_dir} 中缺少 {model_name} (scale={scale}) 对应的 .param/.bin 文件。"
        f"可用模型：{', '.join(available)}"
    )


def detect_is_gray(
    rgb_image: Image.Image,
    chroma_threshold: int = 25,
    color_ratio_threshold: float = 0.002,
    vivid_chroma: int = 45,
    vivid_ratio_threshold: float = 0.0005,
    tint_chroma: int = 12,
    tint_ratio_threshold: float = 0.05,
) -> Tuple[bool, float, float, int]:
    """根据 RGB 通道极差判定页面是否属灰度漫画页（兼顾深色/低饱和色调扉页）。"""
    arr = np.asarray(rgb_image, dtype=np.uint8)
    chroma = arr.max(axis=2) - arr.min(axis=2)
    ratio_mid = float(np.mean(chroma >= chroma_threshold))
    ratio_vivid = float(np.mean(chroma >= vivid_chroma))
    ratio_tint = float(np.mean(chroma >= tint_chroma))
    p995 = int(np.percentile(chroma, 99.5))
    is_color = (
        (ratio_mid >= color_ratio_threshold)
        or (ratio_vivid >= vivid_ratio_threshold)
        or (ratio_tint >= tint_ratio_threshold)
    )
    return (not is_color), ratio_mid, ratio_vivid, p995


def is_valid_png(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    try:
        with Image.open(path) as im:
            im.verify()
        return True
    except Exception:
        return False


def flatten_to_rgb(image_path: Path) -> Tuple[Image.Image, Tuple[int, int]]:
    with Image.open(image_path) as image:
        orig_size = image.size
        if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            background = Image.new("RGBA", rgba.size, "white")
            background.alpha_composite(rgba)
            rgb = background.convert("RGB")
        else:
            rgb = image.convert("RGB")
    return rgb, orig_size


def run_realesrgan_batch(
    executable: Path,
    models_dir: Path,
    temp_root: Path,
    model: str,
    scale: int,
    tile: int,
    threads: Optional[str],
) -> None:
    cmd = [
        str(executable),
        "-i",
        "in_batch",
        "-o",
        "out_batch",
        "-n",
        model,
        "-s",
        str(scale),
        "-m",
        str(models_dir),
        "-t",
        str(tile),
        "-f",
        "png",
    ]
    if threads:
        cmd.extend(["-j", threads])
    log_path = temp_root / "realesrgan.log"
    with log_path.open("wb") as log:
        result = subprocess.run(cmd, cwd=temp_root, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode != 0:
        detail = log_path.read_text(encoding="utf-8", errors="replace")
        raise RuntimeError(f"Real-ESRGAN 批量超分失败（returncode={result.returncode}）：\n{detail}")


def main() -> None:
    cfg = load_skill_config()
    parser = argparse.ArgumentParser(
        description="使用本地 Real-ESRGAN 目录模式生成漫画清晰页面与 A4 竖版 PDF。"
    )
    parser.add_argument("input_dir", type=Path, help="按文件名自然排序的漫画页面目录")
    parser.add_argument("output_dir", type=Path, help="清晰版页面与 PDF 的输出目录")
    parser.add_argument(
        "--exe",
        "--程序",
        dest="exe",
        type=Path,
        default=None,
        help="realesrgan-ncnn-vulkan.exe 路径（缺省按环境变量/config.json/默认目录查找）",
    )
    parser.add_argument(
        "--model",
        "--模型",
        dest="model",
        default=cfg.get("model", "realesr-animevideov3"),
        help="Real-ESRGAN 模型名称（默认 realesr-animevideov3）",
    )
    parser.add_argument(
        "--scale",
        "--倍率",
        dest="scale",
        type=int,
        choices=[2, 3, 4],
        default=int(cfg.get("scale", 2)),
        help="Real-ESRGAN 推理倍率（2/3/4，默认 2）",
    )
    parser.add_argument(
        "--tile",
        "--分块",
        dest="tile",
        type=int,
        default=int(cfg.get("tile", 256)),
        help="超分分块尺寸（默认 256）",
    )
    parser.add_argument(
        "--name",
        "--名称",
        dest="name",
        default="漫画_清晰版",
        help="输出 PDF 文件名（不含扩展名）",
    )
    parser.add_argument(
        "--pdf-only",
        "--仅PDF",
        dest="pdf_only",
        action="store_true",
        help="仅保存阅读版 PDF，不保留清晰页面 PNG",
    )
    parser.add_argument(
        "--page-scale",
        type=float,
        default=2.0,
        help="输出清晰页面相对原图的缩放倍率（默认 2.0）",
    )
    parser.add_argument(
        "--pdf-scale",
        type=float,
        default=1.5,
        help="输出阅读版 PDF 相对原图的缩放倍率（默认 1.5）",
    )
    parser.add_argument(
        "--jpeg-quality",
        type=int,
        default=90,
        help="PDF 嵌入 JPEG 质量参数（默认 90）",
    )
    parser.add_argument(
        "--color-mode",
        choices=["auto", "gray", "color"],
        default="auto",
        help="色彩处理模式：auto（像素饱和度判定）/ gray（全部灰度）/ color（全部彩色）",
    )
    parser.add_argument(
        "--gray",
        "--灰度",
        dest="gray",
        action="store_true",
        help="等价于 --color-mode gray（全部页面转灰度）",
    )
    parser.add_argument(
        "--gray-pages",
        "--灰度页",
        dest="gray_pages",
        nargs="+",
        default=[],
        metavar="文件名",
        help="强制转灰度的输入文件名列表",
    )
    parser.add_argument(
        "--color-pages",
        "--彩色页",
        dest="color_pages",
        nargs="+",
        default=[],
        metavar="文件名",
        help="强制保留彩色的输入文件名列表",
    )
    parser.add_argument(
        "--chroma-threshold",
        type=int,
        default=25,
        help="auto 色彩判定的 RGB 通道极差阈值（默认 25）",
    )
    parser.add_argument(
        "--color-ratio",
        type=float,
        default=0.002,
        help="auto 色彩判定的超阈值像素占比下限（默认 0.002）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=0,
        help="目录批处理单批页数（0 表示整话一批执行）",
    )
    parser.add_argument(
        "--threads",
        default=None,
        help="透传给 realesrgan 的 -j load:proc:save 线程配置",
    )
    parser.add_argument(
        "--resume",
        "--续传",
        dest="resume",
        action="store_true",
        help="断点续传：复用清晰页面中已存在的合法 PNG，补跑缺失页并重建 PDF",
    )
    parser.add_argument(
        "--force",
        "--覆盖",
        dest="force",
        action="store_true",
        help="允许覆盖已存在的输出目录或 PDF",
    )
    args = parser.parse_args()

    t0 = time.perf_counter()
    input_dir = args.input_dir.resolve()
    output_dir = args.output_dir.resolve()
    if not input_dir.is_dir():
        raise FileNotFoundError(f"输入目录不存在：{input_dir}")

    executable = resolve_executable(args.exe, cfg)
    models_dir = executable.parent / "models"
    validate_model_files(models_dir, args.model, args.scale)

    images = sorted(
        (p for p in input_dir.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),
        key=page_order,
    )
    if not images:
        raise ValueError(f"输入目录中没有可处理的图片：{input_dir}")

    input_names = {p.name for p in images}
    gray_names: Set[str] = set(args.gray_pages)
    color_names: Set[str] = set(args.color_pages)
    if gray_names & color_names:
        raise ValueError(f"灰度页与彩色页存在重叠：{', '.join(sorted(gray_names & color_names))}")
    unknown_gray = gray_names - input_names
    unknown_color = color_names - input_names
    if unknown_gray:
        raise ValueError(f"灰度页不在输入目录中：{', '.join(sorted(unknown_gray))}")
    if unknown_color:
        raise ValueError(f"彩色页不在输入目录中：{', '.join(sorted(unknown_color))}")

    if args.tile < 0:
        raise ValueError("分块尺寸必须为非负整数（0 表示自动）。")
    if args.page_scale <= 0 or args.pdf_scale <= 0:
        raise ValueError("缩放倍率必须大于 0。")
    if Path(args.name).name != args.name or args.name in {"", ".", ".."}:
        raise ValueError("名称只能是文件名，不能包含目录。")

    color_mode = "gray" if args.gray else args.color_mode

    pages_dir = output_dir / "清晰页面"
    pdf_path = output_dir / f"{args.name}.pdf"

    if not args.force and not args.resume:
        if pages_dir.exists() or pdf_path.exists():
            raise FileExistsError(
                f"输出页面目录或 PDF 已存在：{output_dir}。"
                "可使用 --resume 续传、--force 覆盖，或指定新输出目录。"
            )
    if not args.force and args.resume and pdf_path.exists() and pdf_path.stat().st_size > 0:
        raise FileExistsError(f"目标 PDF 已存在且非空：{pdf_path}。如需重建请添加 --force。")

    output_dir.mkdir(parents=True, exist_ok=True)
    if not args.pdf_only:
        pages_dir.mkdir(parents=True, exist_ok=True)

    # 盘点每页原图尺寸与色彩判定，决定哪些页需要超分
    page_records: List[Dict] = []
    pending_indices: List[int] = []

    for idx, image_path in enumerate(images, 1):
        out_png = pages_dir / f"{idx:03d}.png"
        reused = (not args.pdf_only) and args.resume and is_valid_png(out_png)
        with Image.open(image_path) as im:
            orig_w, orig_h = im.size
        target_size = (max(1, round(orig_w * args.page_scale)), max(1, round(orig_h * args.page_scale)))
        pdf_size = (max(1, round(orig_w * args.pdf_scale)), max(1, round(orig_h * args.pdf_scale)))
        rec = {
            "index": idx,
            "src": image_path,
            "out_png": out_png,
            "orig_size": (orig_w, orig_h),
            "target_size": target_size,
            "pdf_size": pdf_size,
            "reused": reused,
            "is_gray": None,
        }
        page_records.append(rec)
        if not reused:
            pending_indices.append(idx - 1)

    print(
        f"[INIT] total={len(images)}, pending={len(pending_indices)}, reused={len(images) - len(pending_indices)}, "
        f"model={args.model}, scale={args.scale}, color_mode={color_mode}, exe={executable}",
        flush=True,
    )

    gray_count = 0
    color_count = 0
    pdf_jpeg_streams: Dict[int, Tuple[bytes, int, int]] = {}

    batch_size = args.batch_size if args.batch_size > 0 else max(1, len(pending_indices))

    with tempfile.TemporaryDirectory(prefix="sr_", dir=output_dir) as temporary:
        temp_root = Path(temporary)
        in_batch = temp_root / "in_batch"
        out_batch = temp_root / "out_batch"

        # 逐批目录模式超分 pending 页面
        for start in range(0, len(pending_indices), batch_size):
            chunk = pending_indices[start : start + batch_size]
            if in_batch.exists():
                shutil.rmtree(in_batch)
            if out_batch.exists():
                shutil.rmtree(out_batch)
            in_batch.mkdir(parents=True)
            out_batch.mkdir(parents=True)

            for rec_pos in chunk:
                rec = page_records[rec_pos]
                idx = rec["index"]
                rgb, _ = flatten_to_rgb(rec["src"])

                if rec["src"].name in gray_names:
                    is_gray = True
                    reason = "forced-gray"
                elif rec["src"].name in color_names:
                    is_gray = False
                    reason = "forced-color"
                elif color_mode == "gray":
                    is_gray = True
                    reason = "mode-gray"
                elif color_mode == "color":
                    is_gray = False
                    reason = "mode-color"
                else:
                    is_gray, r_mid, r_viv, p995 = detect_is_gray(
                        rgb,
                        chroma_threshold=args.chroma_threshold,
                        color_ratio_threshold=args.color_ratio,
                    )
                    reason = f"auto(c>={args.chroma_threshold}:{r_mid:.4f},c>=45:{r_viv:.4f},p99.5:{p995})"

                rec["is_gray"] = is_gray
                tag = "GRAY" if is_gray else "COLOR"
                print(f"[{idx}/{len(images)}] 准备 {rec['src'].name} -> {tag} ({reason})", flush=True)
                rgb.save(in_batch / f"{idx:04d}.png", format="PNG")
                rgb.close()

            print(
                f"[BATCH] 启动目录模式超分：{len(chunk)} 页 (model={args.model}, scale={args.scale}, tile={args.tile})",
                flush=True,
            )
            run_realesrgan_batch(
                executable=executable,
                models_dir=models_dir,
                temp_root=temp_root,
                model=args.model,
                scale=args.scale,
                tile=args.tile,
                threads=args.threads,
            )

            for rec_pos in chunk:
                rec = page_records[rec_pos]
                idx = rec["index"]
                sr_path = out_batch / f"{idx:04d}.png"
                if not sr_path.is_file():
                    raise RuntimeError(f"批量超分缺少输出文件：{sr_path}（对应 {rec['src'].name}）")

                with Image.open(sr_path) as sr_img:
                    if sr_img.size != rec["target_size"]:
                        page_img = sr_img.resize(rec["target_size"], Image.Resampling.LANCZOS)
                    else:
                        page_img = sr_img.copy()

                if rec["is_gray"]:
                    page_img = page_img.convert("L")
                    gray_count += 1
                else:
                    page_img = page_img.convert("RGB")
                    color_count += 1

                if not args.pdf_only:
                    tmp_png = rec["out_png"].with_suffix(".png.tmp")
                    page_img.save(tmp_png, format="PNG")
                    tmp_png.replace(rec["out_png"])

                with page_img.resize(rec["pdf_size"], Image.Resampling.LANCZOS) as pdf_img:
                    options: Dict = {"quality": args.jpeg_quality, "optimize": True}
                    if pdf_img.mode == "RGB":
                        options["subsampling"] = 0
                    with BytesIO() as buf:
                        pdf_img.save(buf, format="JPEG", **options)
                        pdf_jpeg_streams[idx] = (buf.getvalue(), pdf_img.width, pdf_img.height)
                page_img.close()
                sr_path.unlink()

    # 处理续传复用的页面，补齐 PDF 图像流
    for rec in page_records:
        idx = rec["index"]
        if idx in pdf_jpeg_streams:
            continue
        with Image.open(rec["out_png"]) as reused_img:
            if reused_img.mode == "L":
                gray_count += 1
            else:
                reused_img = reused_img.convert("RGB")
                color_count += 1
            with reused_img.resize(rec["pdf_size"], Image.Resampling.LANCZOS) as pdf_img:
                options = {"quality": args.jpeg_quality, "optimize": True}
                if pdf_img.mode == "RGB":
                    options["subsampling"] = 0
                with BytesIO() as buf:
                    pdf_img.save(buf, format="JPEG", **options)
                    pdf_jpeg_streams[idx] = (buf.getvalue(), pdf_img.width, pdf_img.height)

    # 原子写入 A4 竖版 PDF
    tmp_pdf = pdf_path.with_suffix(".pdf.tmp")
    doc = fitz.open()
    try:
        for rec in page_records:
            idx = rec["index"]
            jpeg_bytes, pw, ph = pdf_jpeg_streams[idx]
            scale = min(A4_WIDTH_PT / pw, A4_HEIGHT_PT / ph)
            draw_w, draw_h = pw * scale, ph * scale
            left = (A4_WIDTH_PT - draw_w) / 2.0
            top = (A4_HEIGHT_PT - draw_h) / 2.0
            page = doc.new_page(width=A4_WIDTH_PT, height=A4_HEIGHT_PT)
            page.insert_image(fitz.Rect(left, top, left + draw_w, top + draw_h), stream=jpeg_bytes)
        doc.save(str(tmp_pdf), deflate=True)
    finally:
        doc.close()

    tmp_pdf.replace(pdf_path)
    elapsed = time.perf_counter() - t0
    size_mb = pdf_path.stat().st_size / (1024 * 1024)
    print(
        f"[DONE] pdf={pdf_path} ({size_mb:.2f} MB), pages={len(page_records)}, "
        f"gray={gray_count}, color={color_count}, elapsed={elapsed:.1f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
