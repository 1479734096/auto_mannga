import argparse
from datetime import date
import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

import pymupdf as fitz

DEFAULT_OUTPUT_ROOT = Path(os.environ.get("YURIHIME_OUTPUT_ROOT", r"E:\mannga\ichi"))
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
A4_WIDTH_PT = 595.2756
A4_HEIGHT_PT = 841.8898
A4_TOLERANCE_PT = 2.5

TABLE_HEADER = "| 话数 | 原始图 | 清晰日语版 | 汉化版 | 问题与下一步 |"
TABLE_SEP = "| --- | --- | --- | --- | --- |"


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip()


def natural_ep_key(ep_name: str):
    m = re.match(r"^(\d+)(?:\.(\d+))?(.*)$", ep_name.strip())
    if m:
        major = int(m.group(1))
        minor = int(m.group(2)) if m.group(2) else -1
        tail = m.group(3)
        return (0, major, minor, tail)
    return (1, 0, 0, ep_name)


def list_images(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        (p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),
        key=lambda p: [int(x) if x.isdecimal() else x.casefold() for x in re.split(r"(\d+)", p.name)],
    )


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_pdf(pdf_path: Path, expected_pages: Optional[int] = None) -> Dict:
    issues: List[str] = []
    info: Dict = {
        "path": str(pdf_path),
        "exists": pdf_path.is_file(),
        "size_bytes": pdf_path.stat().st_size if pdf_path.is_file() else 0,
        "pages": 0,
        "is_a4_portrait": False,
        "all_single_dct_jpeg": False,
        "ok": False,
        "issues": issues,
    }
    if not pdf_path.is_file():
        issues.append("文件不存在")
        return info
    if info["size_bytes"] == 0:
        issues.append("文件为 0 字节")
        return info

    try:
        doc = fitz.open(str(pdf_path))
    except Exception as exc:
        issues.append(f"PDF 无法打开：{exc}")
        return info

    try:
        n_pages = len(doc)
        info["pages"] = n_pages
        if n_pages == 0:
            issues.append("PDF 页数为 0")
            return info
        if expected_pages is not None and n_pages != expected_pages:
            issues.append(f"页数不符：PDF={n_pages}, 原图={expected_pages}")

        a4_ok = True
        single_img_ok = True
        dct_ok = True
        bad_a4_pages: List[int] = []
        bad_img_count_pages: List[int] = []
        non_dct_pages: List[int] = []

        for idx, page in enumerate(doc, 1):
            rect = page.rect
            if abs(rect.width - A4_WIDTH_PT) > A4_TOLERANCE_PT or abs(rect.height - A4_HEIGHT_PT) > A4_TOLERANCE_PT:
                a4_ok = False
                bad_a4_pages.append(idx)
            imgs = page.get_images(full=True)
            if len(imgs) != 1:
                single_img_ok = False
                dct_ok = False
                bad_img_count_pages.append(idx)
            else:
                xref = imgs[0][0]
                xref_obj = doc.xref_object(xref, compressed=False)
                if "DCTDecode" not in xref_obj:
                    dct_ok = False
                    non_dct_pages.append(idx)

        info["is_a4_portrait"] = a4_ok
        info["all_single_image"] = single_img_ok
        info["all_single_dct_jpeg"] = dct_ok
        info["non_dct_pages"] = non_dct_pages
        if not a4_ok:
            issues.append(f"非 A4 竖版页码：{bad_a4_pages[:10]}")
        if not single_img_ok:
            issues.append(f"非单图页码：{bad_img_count_pages[:10]}")
        elif not dct_ok:
            issues.append(f"非 DCTDecode JPEG 页码：{non_dct_pages[:10]}")
        info["ok"] = len(issues) == 0
        info["legacy_ok"] = a4_ok and single_img_ok and (expected_pages is None or n_pages == expected_pages)
        return info
    finally:
        doc.close()


def extract_ep_key_from_cell(cell: str) -> str:
    text = cell.strip()
    m = re.match(r"^\[([^\]]+)\]\([^)]+\)$", text)
    if m:
        return m.group(1).strip()
    return text


def md_link(label: str, rel_path: str) -> str:
    encoded = "/".join(quote(part, safe="") for part in rel_path.replace("\\", "/").split("/"))
    return f"[{label}]({encoded})"


def parse_progress_md(md_path: Path) -> Tuple[List[str], Dict[str, Dict[str, str]], List[str]]:
    """解析工程进度.md，返回 (header_lines, rows_by_ep, footer_lines)。"""
    if not md_path.is_file():
        return [], {}, []
    lines = md_path.read_text(encoding="utf-8").splitlines()
    header_idx = None
    for idx, ln in enumerate(lines):
        if ln.strip().startswith("|") and "话数" in ln and "原始图" in ln:
            header_idx = idx
            break
    if header_idx is None:
        return lines, {}, []

    preamble = lines[:header_idx]
    row_start = header_idx + 1
    if row_start < len(lines) and re.match(r"^\|\s*---", lines[row_start].strip()):
        row_start += 1

    rows: Dict[str, Dict[str, str]] = {}
    cursor = row_start
    while cursor < len(lines):
        ln = lines[cursor].strip()
        if not ln.startswith("|"):
            break
        parts = [c.strip() for c in ln.strip("|").split("|")]
        while len(parts) < 5:
            parts.append("")
        ep_key = extract_ep_key_from_cell(parts[0])
        if ep_key:
            rows[ep_key] = {
                "ep_cell": parts[0],
                "raw": parts[1],
                "clear": parts[2],
                "zh": parts[3],
                "note": parts[4] if parts[4] else "—",
            }
        cursor += 1
    footer = lines[cursor:]
    return preamble, rows, footer


def format_status_counts(work_name: str, rows: Dict[str, Dict[str, str]]) -> str:
    total = len(rows)
    raw_done = sum(1 for r in rows.values() if r["raw"].startswith("完成") or r["raw"].startswith("[完成"))
    clear_done = sum(1 for r in rows.values() if r["clear"].startswith("完成") or r["clear"].startswith("[完成"))
    zh_done = sum(1 for r in rows.values() if r["zh"].startswith("完成") or r["zh"].startswith("[完成"))
    today = date.today().isoformat()
    return (
        f"最近盘点于 {today}，共 {total} 个登记话数，"
        f"原始图完成 {raw_done} 话，清晰日语版完成 {clear_done} 话，汉化版完成 {zh_done} 话。"
    )


def write_progress_md(
    md_path: Path,
    work_name: str,
    preamble: List[str],
    rows: Dict[str, Dict[str, str]],
    footer: List[str],
    update_summary_line: bool = True,
) -> None:
    if not preamble:
        preamble = [
            f"# 《{work_name}》工程进度",
            "",
            format_status_counts(work_name, rows),
            "",
        ]
    elif update_summary_line:
        summary_line = format_status_counts(work_name, rows)
        replaced = False
        new_preamble = []
        for ln in preamble:
            if not replaced and ("初次盘点于" in ln or "最近盘点于" in ln) and "原始图完成" in ln:
                new_preamble.append(summary_line)
                replaced = True
            else:
                new_preamble.append(ln)
        preamble = new_preamble

    out_lines = list(preamble)
    if out_lines and out_lines[-1].strip() != "":
        out_lines.append("")
    out_lines.append(TABLE_HEADER)
    out_lines.append(TABLE_SEP)

    for ep_key in sorted(rows.keys(), key=natural_ep_key):
        r = rows[ep_key]
        out_lines.append(f"| {r['ep_cell']} | {r['raw']} | {r['clear']} | {r['zh']} | {r['note'] or '—'} |")

    while footer and footer[-1].strip() == "":
        footer.pop()
    if footer:
        out_lines.extend(footer)

    tmp = md_path.with_suffix(".md.tmp")
    tmp.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    tmp.replace(md_path)


def is_numeric_episode_dir(name: str) -> bool:
    return bool(re.match(r"^\d+(?:\.\d+)?(?:_(?:前編|後編|前|後|上|下))?$", name))


def scan_work(work_dir: Path, write: bool = False) -> Dict:
    work_name = work_dir.name
    md_path = work_dir / "工程进度.md"
    preamble, rows, footer = parse_progress_md(md_path)

    anomalies: List[Dict] = []
    stats = {
        "work": work_name,
        "dirs_scanned": 0,
        "clear_verified_ok": 0,
        "clear_failed": 0,
        "zh_verified_ok": 0,
        "zh_failed": 0,
        "anomalies": anomalies,
    }

    ep_dirs = sorted(
        (p for p in work_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
        key=lambda p: natural_ep_key(p.name),
    )

    for ep_dir in ep_dirs:
        stats["dirs_scanned"] += 1
        ep_key = ep_dir.name
        base_name = f"{sanitize_filename(work_name)}{ep_key}"
        existing = rows.get(
            ep_key,
            {
                "ep_cell": md_link(ep_key, ep_key),
                "raw": "未完成",
                "clear": "未完成",
                "zh": "未完成",
                "note": "—",
            },
        )
        # 确保已有目录的话数栏带链接
        if "[" not in existing["ep_cell"]:
            existing["ep_cell"] = md_link(ep_key, ep_key)

        ep_issues: List[str] = []

        # 异常检查 1：非规范目录名（如 ログイン）
        if not is_numeric_episode_dir(ep_key):
            anomalies.append({"work": work_name, "episode": ep_key, "type": "non_numeric_dir", "detail": str(ep_dir)})

        # 异常检查 2：目录内 0 字节 PDF
        for pdf_file in ep_dir.rglob("*.pdf"):
            if pdf_file.stat().st_size == 0:
                anomalies.append(
                    {"work": work_name, "episode": ep_key, "type": "zero_byte_pdf", "detail": str(pdf_file)}
                )
                ep_issues.append(f"存在 0 字节 PDF：{pdf_file.name}")

        # 异常检查 3：_incomplete 隔离目录
        if (ep_dir / "_incomplete").is_dir():
            anomalies.append(
                {
                    "work": work_name,
                    "episode": ep_key,
                    "type": "incomplete_capture",
                    "detail": str(ep_dir / "_incomplete"),
                }
            )
            ep_issues.append("存在 _incomplete 缺页隔离目录")

        # 原始图检查
        yuan_imgs = list_images(ep_dir / "yuan")
        n_yuan = len(yuan_imgs)
        if n_yuan > 0:
            if not is_numeric_episode_dir(ep_key) or existing["raw"].startswith("待核对"):
                existing["raw"] = f"待核对（{n_yuan} 页）"
            else:
                existing["raw"] = f"完成（{n_yuan} 页）"
        else:
            if (ep_dir / "_incomplete").is_dir():
                existing["raw"] = "有问题"
            elif existing["raw"] != "未下载":
                existing["raw"] = "未完成"

        # 清晰日语版检查（兼容 清晰化_日文 与 清晰版 子目录）
        root_clear_pdf = ep_dir / f"{base_name}_日文清晰版.pdf"
        clear_sub_candidates = [ep_dir / "清晰化_日文", ep_dir / "清晰版"]

        target_clear_pdf: Optional[Path] = None
        rel_clear: Optional[str] = None
        if root_clear_pdf.is_file():
            target_clear_pdf = root_clear_pdf
            rel_clear = f"{ep_key}/{root_clear_pdf.name}"
        else:
            for sub_dir in clear_sub_candidates:
                cand_pdf = sub_dir / f"{base_name}_日文清晰版.pdf"
                if cand_pdf.is_file():
                    target_clear_pdf = cand_pdf
                    rel_clear = f"{ep_key}/{sub_dir.name}/{cand_pdf.name}"
                    break
            if target_clear_pdf is None:
                for sub_dir in clear_sub_candidates:
                    if sub_dir.is_dir():
                        alt_pdfs = sorted(sub_dir.glob("*.pdf"))
                        if alt_pdfs:
                            alt = alt_pdfs[0]
                            anomalies.append(
                                {
                                    "work": work_name,
                                    "episode": ep_key,
                                    "type": "nonstandard_clear_pdf_name",
                                    "detail": str(alt),
                                }
                            )
                            ver = verify_pdf(alt, expected_pages=n_yuan if n_yuan > 0 else None)
                            rel_alt = f"{ep_key}/{sub_dir.name}/{alt.name}"
                            if ver["ok"]:
                                existing["clear"] = md_link(f"待核对（{ver['pages']} 页）", rel_alt)
                            else:
                                existing["clear"] = "有问题"
                                ep_issues.append(f"清晰日语版校验失败：{'; '.join(ver['issues'])}")
                            break

        if target_clear_pdf is not None and rel_clear is not None:
            ver = verify_pdf(target_clear_pdf, expected_pages=n_yuan if n_yuan > 0 else None)
            if ver["ok"]:
                stats["clear_verified_ok"] += 1
                # 若原图尚待核对（如 240/140），保持待核对；否则标为完成
                if existing["raw"].startswith("待核对"):
                    existing["clear"] = md_link(f"待核对（{ver['pages']} 页）", rel_clear)
                else:
                    existing["clear"] = md_link(f"完成（{ver['pages']} 页）", rel_clear)
            else:
                stats["clear_failed"] += 1
                existing["clear"] = "有问题"
                detail = "; ".join(ver["issues"])
                anomalies.append(
                    {
                        "work": work_name,
                        "episode": ep_key,
                        "type": "clear_pdf_invalid",
                        "detail": f"{target_clear_pdf} ({detail})",
                    }
                )
                ep_issues.append(f"清晰日语版校验失败：{detail}")

        # 汉化版检查（技术校验；旧流程 FlateDecode 记入提示不误判为损坏；未经视觉复核不自动升为完成）
        root_zh_pdf = ep_dir / f"{base_name}_汉化.pdf"
        if root_zh_pdf.is_file():
            ver_zh = verify_pdf(root_zh_pdf, expected_pages=n_yuan if n_yuan > 0 else None)
            rel_zh = f"{ep_key}/{root_zh_pdf.name}"
            if ver_zh["ok"]:
                stats["zh_verified_ok"] += 1
                if existing["zh"].startswith("完成") or existing["zh"].startswith("[完成"):
                    existing["zh"] = md_link(f"完成（{ver_zh['pages']} 页）", rel_zh)
                else:
                    existing["zh"] = md_link(f"待核对（{ver_zh['pages']} 页）", rel_zh)
            elif ver_zh.get("legacy_ok"):
                stats["zh_verified_ok"] += 1
                anomalies.append(
                    {
                        "work": work_name,
                        "episode": ep_key,
                        "type": "legacy_non_dct_zh_pdf",
                        "detail": f"{root_zh_pdf}（旧流程非 DCTDecode 编码，页数与 A4 正常）",
                    }
                )
                if existing["zh"].startswith("完成") or existing["zh"].startswith("[完成"):
                    existing["zh"] = md_link(f"完成（{ver_zh['pages']} 页）", rel_zh)
                else:
                    existing["zh"] = md_link(f"待核对（{ver_zh['pages']} 页）", rel_zh)
            else:
                stats["zh_failed"] += 1
                existing["zh"] = "有问题"
                detail = "; ".join(ver_zh["issues"])
                anomalies.append(
                    {
                        "work": work_name,
                        "episode": ep_key,
                        "type": "zh_pdf_invalid",
                        "detail": f"{root_zh_pdf} ({detail})",
                    }
                )
                ep_issues.append(f"汉化版校验失败：{detail}")

        if ep_issues:
            note_add = "；".join(ep_issues)
            cur_note = existing["note"].strip()
            if cur_note in ("", "—", "-"):
                existing["note"] = note_add
            elif note_add not in cur_note:
                existing["note"] = f"{cur_note}；{note_add}"

        rows[ep_key] = existing

    if write:
        write_progress_md(md_path, work_name, preamble, rows, footer, update_summary_line=True)

    return stats


def cmd_verify_pdf(args: argparse.Namespace) -> None:
    expected = args.expected_pages
    if expected is None and args.yuan_dir is not None:
        expected = len(list_images(args.yuan_dir))
    res = verify_pdf(args.pdf, expected_pages=expected)
    print(json.dumps(res, ensure_ascii=False, indent=2), flush=True)
    if not res["ok"]:
        raise SystemExit(2)


def cmd_scan(args: argparse.Namespace) -> None:
    root = args.output_root
    if args.all_works:
        work_dirs = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    else:
        if not args.work:
            raise ValueError("请指定 --work <作品名> 或 --all-works。")
        work_dirs = [root / w for w in args.work]

    all_reports = []
    for wd in work_dirs:
        if not wd.is_dir():
            raise FileNotFoundError(f"作品目录不存在：{wd}")
        rep = scan_work(wd, write=(args.write and not args.dry_run))
        all_reports.append(rep)
        print(
            f"[SCAN] {rep['work']}: dirs={rep['dirs_scanned']}, "
            f"clear_ok={rep['clear_verified_ok']}, clear_fail={rep['clear_failed']}, "
            f"zh_ok={rep['zh_verified_ok']}, zh_fail={rep['zh_failed']}, anomalies={len(rep['anomalies'])}",
            flush=True,
        )
        for a in rep["anomalies"]:
            print(f"  [ANOMALY] {a['work']}/{a['episode']} [{a['type']}]: {a['detail']}", flush=True)

    if args.report_json:
        tmp = args.report_json.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(all_reports, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(args.report_json)
        print(f"[REPORT_JSON] {args.report_json}", flush=True)


def cmd_update(args: argparse.Namespace) -> None:
    work_dir = args.output_root / args.work
    if not work_dir.is_dir():
        raise FileNotFoundError(f"作品目录不存在：{work_dir}")
    md_path = work_dir / "工程进度.md"
    preamble, rows, footer = parse_progress_md(md_path)

    ep_key = str(args.episode)
    ep_dir = work_dir / ep_key
    ep_cell = md_link(ep_key, ep_key) if ep_dir.is_dir() else ep_key

    row = rows.get(
        ep_key,
        {
            "ep_cell": ep_cell,
            "raw": "未下载",
            "clear": "未完成",
            "zh": "未完成",
            "note": "—",
        },
    )
    if ep_dir.is_dir() and "[" not in row["ep_cell"]:
        row["ep_cell"] = ep_cell

    if args.raw is not None:
        row["raw"] = args.raw
    if args.clear is not None:
        row["clear"] = args.clear
    if args.zh is not None:
        row["zh"] = args.zh
    if args.clear_note:
        row["note"] = "—"
    elif args.note is not None:
        row["note"] = args.note
    elif args.append_note is not None:
        cur = row["note"].strip()
        if cur in ("", "—", "-"):
            row["note"] = args.append_note
        elif args.append_note not in cur:
            row["note"] = f"{cur}；{args.append_note}"

    rows[ep_key] = row
    write_progress_md(md_path, args.work, preamble, rows, footer, update_summary_line=True)
    print(f"[UPDATED] {md_path} -> {ep_key}: {row}", flush=True)


def dir_size_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if path.is_dir():
        return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return 0


def cmd_finalize(args: argparse.Namespace) -> None:
    work_dir = args.output_root / args.work
    ep_key = str(args.episode)
    ep_dir = work_dir / ep_key
    if not ep_dir.is_dir():
        raise FileNotFoundError(f"话数目录不存在：{ep_dir}")

    yuan_imgs = list_images(ep_dir / "yuan")
    if not yuan_imgs:
        raise RuntimeError(f"缺少 yuan/ 原图：{ep_dir / 'yuan'}")
    n_yuan = len(yuan_imgs)

    base_name = f"{sanitize_filename(args.work)}{ep_key}"
    dst_zh = ep_dir / f"{base_name}_汉化.pdf"
    dst_clear = ep_dir / f"{base_name}_日文清晰版.pdf"

    temp_dir = Path(args.temp_dir) if args.temp_dir else (ep_dir / "_汉化临时")
    if not temp_dir.is_absolute():
        temp_dir = ep_dir / temp_dir
    clear_dir = Path(args.clear_dir) if args.clear_dir else (ep_dir / "清晰化_日文")
    if not clear_dir.is_absolute():
        clear_dir = ep_dir / clear_dir

    src_zh = temp_dir / f"{base_name}_汉化.pdf"
    if not src_zh.is_file():
        src_zh = dst_zh if dst_zh.is_file() else None
    if src_zh is None:
        raise FileNotFoundError(f"未找到待归档汉化 PDF：{temp_dir / f'{base_name}_汉化.pdf'} 或 {dst_zh}")

    src_clear = clear_dir / f"{base_name}_日文清晰版.pdf"
    if not src_clear.is_file():
        alt_clear = ep_dir / "清晰版" / f"{base_name}_日文清晰版.pdf"
        if alt_clear.is_file():
            src_clear = alt_clear
        elif dst_clear.is_file():
            src_clear = dst_clear
        else:
            src_clear = None
    if src_clear is None:
        raise FileNotFoundError(f"未找到待归档日文清晰版 PDF：{clear_dir / f'{base_name}_日文清晰版.pdf'} 或 {dst_clear}")

    # 冲突检查：若目标根目录已存在同名 PDF 且内容与源不同，拒绝覆盖
    for label, src, dst in [("汉化 PDF", src_zh, dst_zh), ("日文清晰版 PDF", src_clear, dst_clear)]:
        if src.resolve() != dst.resolve() and dst.is_file():
            if file_sha256(src) != file_sha256(dst):
                raise RuntimeError(
                    f"[CONFLICT] 根目录已存在内容不同的 {label}：{dst} 与 {src}。已保留两者，请人工核对。"
                )

    # 归档前严格校验两份 PDF
    ver_zh = verify_pdf(src_zh, expected_pages=n_yuan)
    ver_clear = verify_pdf(src_clear, expected_pages=n_yuan)
    if not ver_zh["ok"]:
        raise RuntimeError(f"汉化 PDF 校验未通过（{src_zh}）：{ver_zh['issues']}")
    if not ver_clear["ok"]:
        raise RuntimeError(f"日文清晰版 PDF 校验未通过（{src_clear}）：{ver_clear['issues']}")

    # 规划保留项、明确可清理项、未知项
    keep_names = {"yuan", dst_zh.name, dst_clear.name, "meta.json"}
    known_cleanup_names = {
        temp_dir.name,
        clear_dir.name,
        "hh",
        "清晰化_日文",
        "清晰版",
        "清晰化_汉化",
        f"{base_name}.pdf",
        f"{base_name}.md",
    }

    cleanup_targets: List[Path] = []
    unknown_items: List[Path] = []
    for child in sorted(ep_dir.iterdir(), key=lambda p: p.name):
        if child.name in keep_names:
            continue
        if child.name in known_cleanup_names:
            cleanup_targets.append(child)
        else:
            unknown_items.append(child)

    reclaim_mb = sum(dir_size_bytes(p) for p in cleanup_targets) / (1024 * 1024)
    print(f"[FINALIZE_PLAN] {args.work}/{ep_key} (yuan={n_yuan} pages)", flush=True)
    print(f"  ARCHIVE zh    : {src_zh} -> {dst_zh}", flush=True)
    print(f"  ARCHIVE clear : {src_clear} -> {dst_clear}", flush=True)
    print(f"  CLEANUP ({len(cleanup_targets)} items, ~{reclaim_mb:.2f} MB):", flush=True)
    for item in cleanup_targets:
        print(f"    - {item}", flush=True)
    if unknown_items:
        print(f"  [UNKNOWN_ITEMS] 以下项来源不明，不会清理：", flush=True)
        for item in unknown_items:
            print(f"    ! {item}", flush=True)

    if args.dry_run or not args.yes:
        print("[DRY_RUN] 未执行移动或删除。确认无误后传入 --yes 执行归档与清理。", flush=True)
        return

    # 执行原子复制/移动至根目录
    for src, dst in [(src_zh, dst_zh), (src_clear, dst_clear)]:
        if src.resolve() != dst.resolve():
            tmp_dst = dst.with_suffix(".pdf.tmp")
            shutil.copy2(src, tmp_dst)
            tmp_dst.replace(dst)

    # 归档后再次打开根目录两份 PDF 复核
    recheck_zh = verify_pdf(dst_zh, expected_pages=n_yuan)
    recheck_clear = verify_pdf(dst_clear, expected_pages=n_yuan)
    if not recheck_zh["ok"] or not recheck_clear["ok"]:
        raise RuntimeError(
            f"归档后复核失败，已取消清理！zh={recheck_zh['issues']}, clear={recheck_clear['issues']}"
        )

    for item in cleanup_targets:
        if item.is_dir():
            shutil.rmtree(item)
        elif item.is_file():
            item.unlink()
        print(f"[CLEANED] {item}", flush=True)

    if args.update_progress:
        if unknown_items:
            print("[WARN] 存在来源不明项，进度表汉化版暂不记为完成，请先处理报告项。", flush=True)
        else:
            md_path = work_dir / "工程进度.md"
            preamble, rows, footer = parse_progress_md(md_path)
            rows[ep_key] = {
                "ep_cell": md_link(ep_key, ep_key),
                "raw": f"完成（{n_yuan} 页）",
                "clear": md_link(f"完成（{n_yuan} 页）", f"{ep_key}/{dst_clear.name}"),
                "zh": md_link(f"完成（{n_yuan} 页）", f"{ep_key}/{dst_zh.name}"),
                "note": "—",
            }
            write_progress_md(md_path, args.work, preamble, rows, footer, update_summary_line=True)
            print(f"[PROGRESS_UPDATED] {md_path} -> {ep_key} 已完成归档", flush=True)

    print(f"[FINALIZE_DONE] {args.work}/{ep_key} 释放约 {reclaim_mb:.2f} MB", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Yurihime 工程运维工具：PDF 校验、进度扫描、单行更新与单话归档清理。"
    )
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT, help="漫画工程根目录")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ver = sub.add_parser("verify-pdf", help="核验单份 PDF（可读、A4 竖版、单张 DCTDecode JPEG、页数）")
    p_ver.add_argument("--pdf", required=True, type=Path)
    p_ver.add_argument("--expected-pages", type=int, default=None)
    p_ver.add_argument("--yuan-dir", type=Path, default=None)

    p_scan = sub.add_parser("scan", help="盘点作品目录、核验 PDF 并按行更新工程进度.md")
    p_scan.add_argument("--work", nargs="+", default=None, help="目标作品名列表")
    p_scan.add_argument("--all-works", action="store_true", help="扫描根目录下所有作品")
    p_scan.add_argument("--write", action="store_true", help="将核验结果写回工程进度.md")
    p_scan.add_argument("--dry-run", action="store_true", help="仅输出盘点与异常清单，不写文件")
    p_scan.add_argument("--report-json", type=Path, default=None, help="导出完整核验报告 JSON")

    p_upd = sub.add_parser("update", help="单话行级原子更新工程进度.md（保留其他行与备注）")
    p_upd.add_argument("--work", required=True)
    p_upd.add_argument("--episode", required=True)
    p_upd.add_argument("--raw", default=None)
    p_upd.add_argument("--clear", default=None)
    p_upd.add_argument("--zh", default=None)
    p_upd.add_argument("--note", default=None)
    p_upd.add_argument("--append-note", default=None)
    p_upd.add_argument("--clear-note", action="store_true")

    p_fin = sub.add_parser("finalize", help="核验、归档两份 PDF 并安全清理本话过程文件")
    p_fin.add_argument("--work", required=True)
    p_fin.add_argument("--episode", required=True)
    p_fin.add_argument("--temp-dir", default="_汉化临时")
    p_fin.add_argument("--clear-dir", default="清晰化_日文")
    p_fin.add_argument("--dry-run", action="store_true")
    p_fin.add_argument("--yes", action="store_true", help="确认执行移动与删除")
    p_fin.add_argument("--update-progress", action="store_true", help="归档清理完成后更新工程进度.md")

    args = parser.parse_args()
    if args.cmd == "verify-pdf":
        cmd_verify_pdf(args)
    elif args.cmd == "scan":
        cmd_scan(args)
    elif args.cmd == "update":
        cmd_update(args)
    elif args.cmd == "finalize":
        cmd_finalize(args)


if __name__ == "__main__":
    main()
