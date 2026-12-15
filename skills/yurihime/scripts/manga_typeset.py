import argparse
from functools import lru_cache
from io import BytesIO
import json
import math
import re
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import quote

import cv2
from fontTools.ttLib import TTCollection, TTFont
import numpy as np
import pymupdf as fitz
from PIL import Image, ImageDraw, ImageFont

FONT_MAP = {
    "regular": r"C:\Windows\Fonts\msyh.ttc",
    "bold": r"C:\Windows\Fonts\msyhbd.ttc",
    "kai": r"C:\Windows\Fonts\STKAITI.TTF",
    "serif": r"C:\Windows\Fonts\NotoSerifSC-VF.ttf",
    "sans": r"C:\Windows\Fonts\NotoSansSC-VF.ttf",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
REF_WIDTH = 1632.0
A4_WIDTH_PT = 595.2756
A4_HEIGHT_PT = 841.8898

# 竖排专用标点映射（若字体缺目标码位则回退为旋转原符号）
PUNCT_REPLACE = {
    "「": "﹁",
    "」": "﹂",
    "『": "﹃",
    "』": "﹄",
    "（": "︵",
    "）": "︶",
    "《": "︽",
    "》": "︾",
    "〈": "︿",
    "〉": "﹀",
    "【": "︻",
    "】": "︼",
    "〔": "︹",
    "〕": "︺",
    "“": "﹁",
    "”": "﹂",
    "‘": "﹃",
    "’": "﹄",
}

ROTATE_CHARS = {"～", "~", "…", "—", "―", "─", "＝", "="}
TOP_RIGHT_PUNCTS = {"，", "。", "、", "；", "："}
TCY_PAIRS = {"！？", "？！", "!!", "??", "！！", "？？"}


def page_order(path: Path):
    parts = re.split(r"(\d+)", path.name.casefold())
    return [(1, int(part)) if part.isdecimal() else (0, part) for part in parts], path.name


def list_images(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        (p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),
        key=page_order,
    )


def resolve_font(font_spec: Optional[str], default_key: str = "regular") -> str:
    if not font_spec:
        return FONT_MAP[default_key]
    if font_spec in FONT_MAP:
        return FONT_MAP[font_spec]
    return font_spec


@lru_cache(maxsize=32)
def get_font_codepoints(font_path: str) -> Set[int]:
    p = Path(font_path)
    if not p.is_file():
        return set()
    try:
        if p.suffix.lower() == ".ttc":
            ttc = TTCollection(str(p))
            cmap = ttc.fonts[0].getBestCmap() or {}
            return set(cmap.keys())
        with TTFont(str(p)) as tt:
            cmap = tt.getBestCmap() or {}
            return set(cmap.keys())
    except Exception:
        return set()


def font_has_char(font_path: str, ch: str) -> bool:
    if not ch or ch.isspace():
        return True
    cps = get_font_codepoints(font_path)
    if not cps:
        return True
    return ord(ch) in cps


def load_img_cv(path: Path) -> np.ndarray:
    data = np.fromfile(str(path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise RuntimeError(f"Failed to decode image: {path}")
    return img


def save_img_cv(path: Path, img: np.ndarray) -> None:
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise RuntimeError(f"Failed to encode PNG: {path}")
    tmp = path.with_suffix(".png.tmp")
    buf.tofile(str(tmp))
    tmp.replace(path)


def is_gray_image(img: Image.Image, chroma_threshold: int = 25) -> bool:
    if img.mode == "L":
        return True
    arr = np.asarray(img.convert("RGB"), dtype=np.uint8)
    chroma = arr.max(axis=2) - arr.min(axis=2)
    return (
        float(np.mean(chroma >= chroma_threshold)) < 0.002
        and float(np.mean(chroma >= 45)) < 0.0005
        and float(np.mean(chroma >= 12)) < 0.05
    )


def erase_bubble_text(
    img: np.ndarray,
    roi: Tuple[int, int, int, int],
    keep_border: bool = True,
    dark_thresh: int = 205,
    dilate_px: int = 3,
    mode: str = "fill",
    invert: bool = False,
) -> np.ndarray:
    """Erase text strokes inside roi while preserving components touching ROI edges.
    When invert=True, erases bright text (gray > dark_thresh) on dark background.
    """
    h, w = img.shape[:2]
    x1, y1, x2, y2 = max(0, int(roi[0])), max(0, int(roi[1])), min(w, int(roi[2])), min(h, int(roi[3]))
    if x2 <= x1 or y2 <= y1:
        return img

    sub = img[y1:y2, x1:x2]
    gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
    rh, rw = gray.shape

    fg = (gray > dark_thresh).astype(np.uint8) if invert else (gray < dark_thresh).astype(np.uint8)
    num, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)

    erase_mask = np.zeros((rh, rw), dtype=np.uint8)
    border_mask = np.zeros((rh, rw), dtype=np.uint8)
    for cid in range(1, num):
        cx, cy, cw, ch, _ = stats[cid]
        touches_edge = cx == 0 or cy == 0 or (cx + cw) >= rw or (cy + ch) >= rh
        is_border_like = touches_edge or (cw > rw * 0.85 or ch > rh * 0.85)
        if keep_border and is_border_like:
            border_mask[labels == cid] = 255
            continue
        erase_mask[labels == cid] = 255

    if dilate_px > 0 and np.any(erase_mask):
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * dilate_px + 1, 2 * dilate_px + 1))
        erase_mask = cv2.dilate(erase_mask, k, iterations=1)
        if keep_border and np.any(border_mask):
            bk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
            erase_mask[cv2.dilate(border_mask, bk, iterations=1) > 0] = 0

    if np.any(erase_mask):
        if mode == "inpaint":
            radius = max(3, dilate_px + 2)
            sub = cv2.inpaint(sub, erase_mask, inpaintRadius=radius, flags=cv2.INPAINT_TELEA)
        else:
            bg_pixels = sub[erase_mask == 0]
            bg_color = (
                np.median(bg_pixels, axis=0).astype(np.uint8)
                if len(bg_pixels) > 0
                else np.array([255, 255, 255], dtype=np.uint8)
            )
            sub[erase_mask > 0] = bg_color
        img[y1:y2, x1:x2] = sub

    return img


def erase_polygon_text(
    img: np.ndarray,
    points: List[List[int]],
    dark_thresh: int = 215,
    dilate_px: int = 3,
    mode: str = "fill",
) -> np.ndarray:
    if len(points) < 3:
        return img
    h, w = img.shape[:2]
    pts = np.array(points, dtype=np.int32)
    x1 = max(0, int(pts[:, 0].min()))
    y1 = max(0, int(pts[:, 1].min()))
    x2 = min(w, int(pts[:, 0].max()) + 1)
    y2 = min(h, int(pts[:, 1].max()) + 1)
    if x2 <= x1 or y2 <= y1:
        return img

    sub = img[y1:y2, x1:x2]
    poly_mask = np.zeros((y2 - y1, x2 - x1), dtype=np.uint8)
    shifted = pts - np.array([[x1, y1]], dtype=np.int32)
    cv2.fillPoly(poly_mask, [shifted], 255)

    gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
    erase_mask = ((gray < dark_thresh) & (poly_mask > 0)).astype(np.uint8) * 255
    if dilate_px > 0 and np.any(erase_mask):
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * dilate_px + 1, 2 * dilate_px + 1))
        erase_mask = cv2.dilate(erase_mask, k, iterations=1)
        erase_mask[poly_mask == 0] = 0

    if np.any(erase_mask):
        if mode == "inpaint":
            sub = cv2.inpaint(sub, erase_mask, inpaintRadius=max(3, dilate_px + 2), flags=cv2.INPAINT_TELEA)
        else:
            bg_pixels = sub[(poly_mask > 0) & (erase_mask == 0)]
            bg_color = (
                np.median(bg_pixels, axis=0).astype(np.uint8)
                if len(bg_pixels) > 0
                else np.array([255, 255, 255], dtype=np.uint8)
            )
            sub[erase_mask > 0] = bg_color
        img[y1:y2, x1:x2] = sub
    return img


def tokenize_vertical_line(line: str, enable_tcy: bool = True) -> List[str]:
    tokens: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        if enable_tcy and i + 1 < n and line[i : i + 2] in TCY_PAIRS:
            tokens.append(line[i : i + 2])
            i += 2
            continue
        tokens.append(line[i])
        i += 1
    return tokens


@lru_cache(maxsize=256)
def get_font_ink_y_offset(font_path: str, font_size: int) -> float:
    """计算字体在 Pillow anchor='mm' 下的垂直墨迹中心偏差（正值代表下沉），用于校准归零。"""
    try:
        font = ImageFont.truetype(font_path, font_size)
    except Exception:
        return 0.0
    dys: List[float] = []
    for sample in ("国", "中", "你", "我", "希"):
        try:
            bb = font.getbbox(sample, anchor="mm")
            if bb is not None and bb[3] > bb[1]:
                dys.append((bb[1] + bb[3]) / 2.0)
        except Exception:
            continue
    return float(np.median(dys)) if dys else 0.0


def draw_char_with_stroke(
    canvas: Image.Image,
    ch: str,
    cx: float,
    cy: float,
    font: ImageFont.FreeTypeFont,
    fill: Tuple[int, int, int, int],
    stroke_fill: Optional[Tuple[int, int, int, int]],
    stroke_width: int,
    rotate_90: bool = False,
    y_ink_offset: float = 0.0,
) -> None:
    if rotate_90:
        box = int(font.size * 1.9 + stroke_width * 2)
        tile = Image.new("RGBA", (box, box), (0, 0, 0, 0))
        tdraw = ImageDraw.Draw(tile)
        if stroke_fill and stroke_width > 0:
            tdraw.text(
                (box / 2, box / 2 - y_ink_offset),
                ch,
                font=font,
                fill=fill,
                anchor="mm",
                stroke_width=stroke_width,
                stroke_fill=stroke_fill,
            )
        else:
            tdraw.text((box / 2, box / 2 - y_ink_offset), ch, font=font, fill=fill, anchor="mm")
        rot = tile.rotate(-90, resample=Image.BICUBIC)
        canvas.alpha_composite(rot, (int(round(cx - box / 2)), int(round(cy - box / 2))))
    else:
        draw = ImageDraw.Draw(canvas)
        adj_y = cy - y_ink_offset
        if stroke_fill and stroke_width > 0:
            draw.text(
                (cx, adj_y),
                ch,
                font=font,
                fill=fill,
                anchor="mm",
                stroke_width=stroke_width,
                stroke_fill=stroke_fill,
            )
        else:
            draw.text((cx, adj_y), ch, font=font, fill=fill, anchor="mm")


DEFAULT_COL_SPACING = 1.24
DEFAULT_CHAR_STEP = 1.08
DEFAULT_VALIGN = "top"
DEFAULT_Y_UP_BIAS = 0.015
CAVITY_SAFE_PAD_1632 = 6.0
COLLISION_TOL_1632 = 3.0
INTER_BUBBLE_GAP_RATIO = 0.45
FALLBACK_MIN_FONT_1632 = 30
FALLBACK_MAX_FONT_1632 = 48
FALLBACK_FLOOR_FONT_1632 = 20

NO_LINE_START_PUNCTS = set("，。、；：！？…」』）】〉》〕～~—―─")
NO_LINE_END_PUNCTS = set("「『（【〈《〔“‘")
BREAK_AFTER_PUNCTS = set("，。、；：！？…」』）】〉》〕～~—")


def merge_1d_runs(mask_1d: np.ndarray, max_gap: int) -> List[Tuple[int, int]]:
    idx = np.where(mask_1d)[0]
    if len(idx) == 0:
        return []
    runs: List[Tuple[int, int]] = []
    start = int(idx[0])
    end = int(idx[0])
    for val in idx[1:]:
        v = int(val)
        if v - end - 1 <= max_gap:
            end = v
        else:
            runs.append((start, end + 1))
            start = end = v
    runs.append((start, end + 1))
    return runs


def measure_vertical_block(
    tokenized_lines: List[List[str]],
    font_size: int,
    col_spacing_ratio: float = DEFAULT_COL_SPACING,
    char_step_ratio: float = DEFAULT_CHAR_STEP,
) -> Tuple[float, float]:
    num_cols = max(1, len(tokenized_lines))
    max_tokens = max((len(tks) for tks in tokenized_lines), default=1)
    total_w = (num_cols - 1) * font_size * col_spacing_ratio + font_size
    total_h = (max_tokens - 1) * font_size * char_step_ratio + font_size
    return total_w, total_h


def analyze_jp_text_in_roi(
    gray: np.ndarray,
    roi: Tuple[int, int, int, int],
    scale: float,
    invert: bool = False,
    dark_thresh: int = 195,
) -> Tuple[Optional[List[int]], Optional[int], int]:
    """提取 ROI 内日文文字紧致外接框并估算等效单字 TTF 字号（分离正文列与振假名列）。"""
    h, w = gray.shape[:2]
    x1, y1, x2, y2 = max(0, int(roi[0])), max(0, int(roi[1])), min(w, int(roi[2])), min(h, int(roi[3]))
    if x2 <= x1 or y2 <= y1:
        return None, None, 0

    sub = gray[y1:y2, x1:x2]
    rh, rw = sub.shape
    fg = (sub > dark_thresh).astype(np.uint8) if invert else (sub < dark_thresh).astype(np.uint8)
    num, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)

    mask = np.zeros((rh, rw), dtype=np.uint8)
    min_cc_area = max(6, int(6 * scale * scale))
    inner_cc = 0
    for cid in range(1, num):
        cx, cy, cw, ch, area = stats[cid]
        if area < min_cc_area:
            continue
        touches_edge = cx == 0 or cy == 0 or (cx + cw) >= rw or (cy + ch) >= rh
        if touches_edge:
            continue
        if cw > rw * 0.88 or ch > rh * 0.88:
            continue
        inner_cc += 1
        mask[labels == cid] = 1

    ys, xs = np.where(mask > 0)
    if inner_cc == 0 or len(xs) == 0:
        return None, None, 0

    tx1, ty1, tx2, ty2 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
    text_bbox = [x1 + tx1, y1 + ty1, x1 + tx2, y1 + ty2]
    crop = mask[ty1:ty2, tx1:tx2]

    col_runs = merge_1d_runs(crop.sum(axis=0) > 0, max_gap=max(2, int(round(3 * scale))))
    min_col_w = max(5, int(round(8 * scale)))
    cols: List[Tuple[int, int, int]] = []
    for c1, c2 in col_runs:
        cw = c2 - c1
        if cw < min_col_w:
            continue
        cols.append((c1, c2, cw))

    if not cols:
        return text_bbox, None, inner_cc

    widths = sorted(c[2] for c in cols)
    ref_w = widths[int(len(widths) * 0.75)] if len(widths) >= 2 else widths[0]
    # 过滤列宽不足主列 58% 的振假名细列
    body_cols = [c for c in cols if c[2] >= ref_w * 0.58]
    if not body_cols:
        body_cols = cols

    body_widths = [c[2] for c in body_cols]
    med_col_w = float(np.median(body_widths))
    # 防止相邻两列轻微粘连把双倍宽度误算为单字宽
    clean_widths = [cw for cw in body_widths if cw <= max(med_col_w * 1.65, 75 * scale)] or body_widths
    est_w = float(np.percentile(clean_widths, 65))

    # 统计内部独立连通域高度分布，用于识别并修正多列水平粘连（如振假名与正文粘连）
    cc_heights: List[int] = []
    for cid in range(1, num):
        cx, cy, cw, ch, area = stats[cid]
        if area < min_cc_area:
            continue
        if cx == 0 or cy == 0 or (cx + cw) >= rw or (cy + ch) >= rh:
            continue
        if cw > rw * 0.88 or ch > rh * 0.88:
            continue
        if ch >= max(6, int(round(8 * scale))) and cw <= max(90 * scale, ch * 2.2):
            cc_heights.append(int(ch))

    char_hs: List[int] = []
    for c1, c2, cw in body_cols:
        if cw > max(med_col_w * 1.65, 75 * scale):
            continue
        col_slice = crop[:, c1:c2]
        row_runs = merge_1d_runs(col_slice.sum(axis=1) > 0, max_gap=max(1, int(round(2 * scale))))
        for r1, r2 in row_runs:
            rh_blk = r2 - r1
            if cw * 0.55 <= rh_blk <= cw * 1.45:
                char_hs.append(rh_blk)

    cc_ref_h = float(np.percentile(cc_heights, 80)) if len(cc_heights) >= 4 else None
    if char_hs:
        est_h = float(np.percentile(char_hs, 65))
        if est_w > est_h * 1.65:
            est_ink = est_h
        else:
            est_ink = 0.55 * est_w + 0.45 * est_h
    elif cc_ref_h is not None and est_w > max(55 * scale, cc_ref_h * 1.85) and inner_cc >= 8:
        # 多列水平粘连导致 est_w 跨越多列时，改用连通域上分位高度（汉字整字高度）
        est_ink = cc_ref_h * 1.12
    else:
        est_ink = est_w

    est_font = int(round(est_ink / 0.88))
    est_font = max(int(round(18 * scale)), min(int(round(140 * scale)), est_font))
    return text_bbox, est_font, inner_cc


def parse_text_with_soft_breaks(raw_text: str, enable_tcy: bool = True) -> Tuple[List[str], Set[int]]:
    """将 text 转为 token 列表并记录单空格语义软断点（双空格保留为停顿空白）。"""
    tokens: List[str] = []
    soft_breaks: Set[int] = set()
    # 用占位符保留双空格停顿，单空格转为软断行位置
    parts = re.split(r"(?<! ) (?! )", raw_text.strip())
    for idx, part in enumerate(parts):
        if not part:
            continue
        seg_tokens = tokenize_vertical_line(part, enable_tcy=enable_tcy)
        tokens.extend(seg_tokens)
        if idx < len(parts) - 1 and tokens:
            soft_breaks.add(len(tokens))
    return tokens, soft_breaks


def split_tokens_into_cols(
    tokens: List[str],
    num_cols: int,
    soft_breaks: Optional[Set[int]] = None,
) -> Tuple[List[List[str]], float]:
    """将单段 token 序列切分为 num_cols 列，尽量均衡并在标点/空格软断点处断行、遵守避头尾规则。"""
    n = len(tokens)
    if num_cols <= 1 or n <= 1:
        return [tokens], 0.0
    num_cols = min(num_cols, n)
    target = n / float(num_cols)
    sbreaks = soft_breaks or set()

    # 动态规划：dp[c][i] = (cost, prev_i) 表示前 i 个 token 分成 c 列的最小代价
    inf = 1e18
    dp: List[List[Tuple[float, int]]] = [[(inf, -1)] * (n + 1) for _ in range(num_cols + 1)]
    dp[0][0] = (0.0, -1)

    for c in range(1, num_cols + 1):
        for i in range(c, n - (num_cols - c) + 1):
            best_cost = inf
            best_prev = -1
            for prev in range(c - 1, i):
                prev_cost = dp[c - 1][prev][0]
                if prev_cost >= inf:
                    continue
                seg_len = i - prev
                # 列长均衡代价
                cost = prev_cost + ((seg_len - target) ** 2) * 1.4
                first_tok = tokens[prev]
                last_tok = tokens[i - 1]
                # 避头尾规则
                if prev > 0 and first_tok[0] in NO_LINE_START_PUNCTS:
                    cost += 25.0
                if i < n and last_tok[-1] in NO_LINE_END_PUNCTS:
                    cost += 20.0
                # 在标点后或空格软断点处断行给予奖励
                if i < n:
                    if i in sbreaks:
                        cost -= 8.5
                    elif last_tok[-1] in BREAK_AFTER_PUNCTS:
                        cost -= 4.0
                if cost < best_cost:
                    best_cost = cost
                    best_prev = prev
            dp[c][i] = (best_cost, best_prev)

    cols: List[List[str]] = []
    cur = n
    for c in range(num_cols, 0, -1):
        prev = dp[c][cur][1]
        if prev < 0:
            break
        cols.append(tokens[prev:cur])
        cur = prev
    cols.reverse()
    return cols, dp[num_cols][n][0]


def fit_vertical_font_size(
    tokenized_lines: List[List[str]],
    box: Tuple[int, int, int, int],
    max_font_size: int,
    min_font_size: int,
    col_spacing_ratio: float = DEFAULT_COL_SPACING,
    char_step_ratio: float = DEFAULT_CHAR_STEP,
) -> Tuple[int, bool]:
    x1, y1, x2, y2 = box
    bw = max(1, x2 - x1)
    bh = max(1, y2 - y1)
    lo = min(min_font_size, max_font_size)
    hi = max(min_font_size, max_font_size)
    chosen_size = lo
    fits = False
    step = 2 if hi - lo >= 4 else 1
    for sz in range(hi, lo - 1, -step):
        total_w, total_h = measure_vertical_block(tokenized_lines, sz, col_spacing_ratio, char_step_ratio)
        if total_w <= bw * 0.94 and total_h <= bh * 0.94:
            chosen_size = sz
            fits = True
            break
    if not fits and step == 2 and hi - 1 >= lo:
        for sz in range(hi - 1, lo - 1, -2):
            total_w, total_h = measure_vertical_block(tokenized_lines, sz, col_spacing_ratio, char_step_ratio)
            if total_w <= bw * 0.94 and total_h <= bh * 0.94:
                chosen_size = sz
                fits = True
                break
    return chosen_size, fits


def resolve_bubble_font_bounds(
    bubble: Dict,
    scale: float,
    jp_char_px: Optional[int],
    page_med_jp: Optional[float],
) -> Tuple[int, int, Optional[float]]:
    """返回 (max_sz, min_sz, preferred_sz)。显式填写的 max_sz/min_sz 优先保留。"""
    has_explicit_max = "max_sz" in bubble and bubble["max_sz"] is not None
    has_explicit_min = "min_sz" in bubble and bubble["min_sz"] is not None

    if jp_char_px is not None:
        is_shout = (page_med_jp is not None and jp_char_px >= page_med_jp * 1.45) or (
            bubble.get("font") == "bold" and jp_char_px >= round(40 * scale)
        )
        auto_max = int(round(jp_char_px * 1.25))
        if not is_shout and page_med_jp is not None:
            page_cap = int(round(page_med_jp * 1.35))
            auto_max = min(auto_max, max(int(round(jp_char_px * 1.15)), page_cap))
        auto_min = int(round(FALLBACK_FLOOR_FONT_1632 * scale))
        preferred = float(jp_char_px) * 1.08
    else:
        auto_max = int(round(FALLBACK_MAX_FONT_1632 * scale))
        auto_min = int(round(FALLBACK_FLOOR_FONT_1632 * scale))
        preferred = float(FALLBACK_MIN_FONT_1632 * scale) * 1.15

    max_sz = int(bubble["max_sz"]) if has_explicit_max else auto_max
    min_sz = int(bubble["min_sz"]) if has_explicit_min else min(auto_min, max_sz)
    if min_sz > max_sz:
        min_sz = max_sz
    return max_sz, min_sz, preferred


def extract_bubble_cavity(
    erased_gray: np.ndarray,
    box: Tuple[int, int, int, int],
    erase: Tuple[int, int, int, int],
    scale: float,
    invert: bool = False,
    occupied_text_mask: Optional[np.ndarray] = None,
    text_obstacle_pad: int = 0,
) -> Optional[Dict]:
    """在擦除后的灰度图上提取气泡闭合内腔掩码、欧氏距离场与距离平方加权视觉重心。
    严格将 clip_bbox 锁定在当前气泡 box 内，并将同页已渲染文字纳入距离场障碍。
    无边框开放气泡或反色黑底气泡返回 None（回退至 box 模式）。
    """
    if invert:
        return None
    h, w = erased_gray.shape[:2]
    bx1, by1, bx2, by2 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    ex1, ey1, ex2, ey2 = int(erase[0]), int(erase[1]), int(erase[2]), int(erase[3])
    pad_win = max(28, int(round(48 * scale)))
    wx1 = max(0, min(bx1, ex1) - pad_win)
    wy1 = max(0, min(by1, ey1) - pad_win)
    wx2 = min(w, max(bx2, ex2) + pad_win)
    wy2 = min(h, max(by2, ey2) + pad_win)
    if wx2 <= wx1 + 8 or wy2 <= wy1 + 8:
        return None

    sub = erased_gray[wy1:wy2, wx1:wx2]
    sh, sw = sub.shape
    white = (sub >= 205).astype(np.uint8)

    # 寻找落在 box 中心（或 box 内离中心最近）的白腔种子点
    seed_x = max(0, min(sw - 1, int(round((bx1 + bx2) / 2.0)) - wx1))
    seed_y = max(0, min(sh - 1, int(round((by1 + by2) / 2.0)) - wy1))
    num, labels, stats, _ = cv2.connectedComponentsWithStats(white, connectivity=4)
    lab = int(labels[seed_y, seed_x])
    if lab == 0:
        lx1 = max(0, bx1 - wx1)
        ly1 = max(0, by1 - wy1)
        lx2 = min(sw, bx2 - wx1)
        ly2 = min(sh, by2 - wy1)
        if lx2 <= lx1 or ly2 <= ly1:
            return None
        sub_labs = labels[ly1:ly2, lx1:lx2]
        nz = sub_labs[sub_labs > 0]
        if nz.size == 0:
            return None
        vals, counts = np.unique(nz, return_counts=True)
        lab = int(vals[int(np.argmax(counts))])

    cavity = (labels == lab).astype(np.uint8)
    # 检查是否为无边框开放白背景：若 3 条及以上窗口边缘有超过 45% 连通白腔，视为开放背景回退
    edge_open = 0
    if float(cavity[0, :].mean()) > 0.45:
        edge_open += 1
    if float(cavity[-1, :].mean()) > 0.45:
        edge_open += 1
    if float(cavity[:, 0].mean()) > 0.45:
        edge_open += 1
    if float(cavity[:, -1].mean()) > 0.45:
        edge_open += 1
    if edge_open >= 3:
        return None

    # 将同页已渲染文字掩码膨胀后扣除，令后续连体气泡在连通口主动避让已画文字
    obstacle_cavity = cavity.copy()
    if occupied_text_mask is not None:
        occ_sub = occupied_text_mask[wy1:wy2, wx1:wx2]
        if np.any(occ_sub):
            if text_obstacle_pad > 0:
                k_occ = cv2.getStructuringElement(
                    cv2.MORPH_ELLIPSE, (2 * text_obstacle_pad + 1, 2 * text_obstacle_pad + 1)
                )
                occ_zone = cv2.dilate(occ_sub, k_occ, iterations=1)
            else:
                occ_zone = occ_sub
            obstacle_cavity[occ_zone > 0] = 0

    # 计算内腔内点到最近边框线与已画文字障碍的欧氏距离场
    dist_map = cv2.distanceTransform(obstacle_cavity, cv2.DIST_L2, 5)

    # 严格遵守当前气泡 box 边界（取消越界外扩），保持相邻气泡的隔离区
    cx1 = max(0, bx1 - wx1)
    cy1 = max(0, by1 - wy1)
    cx2 = min(sw, bx2 - wx1)
    cy2 = min(sh, by2 - wy1)
    local_mask = np.zeros_like(obstacle_cavity)
    if cx2 > cx1 and cy2 > cy1:
        local_mask[cy1:cy2, cx1:cx2] = obstacle_cavity[cy1:cy2, cx1:cx2]
    else:
        local_mask = obstacle_cavity

    box_area = max(1, (bx2 - bx1) * (by2 - by1))
    in_box_cov = float(cavity[max(0, by1 - wy1) : min(sh, by2 - wy1), max(0, bx1 - wx1) : min(sw, bx2 - wx1)].sum()) / box_area
    if in_box_cov < 0.25:
        return None

    ys, xs = np.where(local_mask > 0)
    if xs.size == 0:
        return None
    weights = dist_map[ys, xs].astype(np.float64) ** 2
    w_sum = float(weights.sum())
    if w_sum <= 1e-6:
        cent_x = float(xs.mean()) + wx1
        cent_y = float(ys.mean()) + wy1
    else:
        cent_x = float((xs * weights).sum() / w_sum) + wx1
        cent_y = float((ys * weights).sum() / w_sum) + wy1

    cav_x1 = int(xs.min()) + wx1
    cav_y1 = int(ys.min()) + wy1
    cav_x2 = int(xs.max()) + 1 + wx1
    cav_y2 = int(ys.max()) + 1 + wy1
    return {
        "origin": (wx1, wy1),
        "dist_map": dist_map,
        "cavity": obstacle_cavity,
        "center": (cent_x, cent_y),
        "bbox": (cav_x1, cav_y1, cav_x2, cav_y2),
        "clip_bbox": (bx1, by1, bx2, by2),
    }


def compute_target_center(
    box: Tuple[int, int, int, int],
    cavity: Optional[Dict],
    page_size: Optional[Tuple[int, int]] = None,
    anchor_bias: Optional[object] = None,
) -> Tuple[float, float]:
    """计算文字块期望重心：默认内腔重心（或 box 中心）偏上 4% 高度，并应用 anchor_bias。"""
    bx1, by1, bx2, by2 = box
    bw = max(1.0, float(bx2 - bx1))
    bh = max(1.0, float(by2 - by1))
    if cavity is not None:
        base_cx, base_cy = cavity["center"]
        cb = cavity["bbox"]
        ref_w = max(bw, float(cb[2] - cb[0]))
        ref_h = max(bh, float(cb[3] - cb[1]))
    else:
        base_cx = (bx1 + bx2) / 2.0
        base_cy = (by1 + by2) / 2.0
        ref_w, ref_h = bw, bh

    # 默认视觉重心略偏上 4% 气泡高度
    cx = base_cx
    cy = base_cy - DEFAULT_Y_UP_BIAS * ref_h

    if isinstance(anchor_bias, str) and anchor_bias == "page_center" and page_size is not None:
        pw, ph = page_size
        dir_x = 1.0 if base_cx < pw * 0.5 else -1.0
        dir_y = 1.0 if base_cy < ph * 0.5 else -1.0
        cx += dir_x * 0.06 * ref_w
        cy += dir_y * 0.05 * ref_h
    elif isinstance(anchor_bias, (list, tuple)) and len(anchor_bias) == 2:
        try:
            cx += float(anchor_bias[0]) * ref_w
            cy += float(anchor_bias[1]) * ref_h
        except Exception:
            pass
    return cx, cy


def iter_vertical_char_centers(
    tokenized_lines: List[List[str]],
    font_size: int,
    center_x: float,
    center_y: float,
    col_spacing_ratio: float = DEFAULT_COL_SPACING,
    char_step_ratio: float = DEFAULT_CHAR_STEP,
    valign: str = DEFAULT_VALIGN,
) -> List[Tuple[str, float, float]]:
    """返回每个竖排 token 的绘制中心 (token, px, py)。2 列及以上在 valign='top' 时列顶对齐。"""
    num_cols = max(1, len(tokenized_lines))
    max_tokens = max((len(tks) for tks in tokenized_lines), default=1)
    col_step = font_size * col_spacing_ratio
    char_step = font_size * char_step_ratio
    total_w = (num_cols - 1) * col_step
    right_col_x = center_x + total_w / 2.0
    block_top_y = center_y - ((max_tokens - 1) * char_step) / 2.0
    use_top_align = (valign == "top") and (num_cols >= 2)

    out: List[Tuple[str, float, float]] = []
    for col_idx, tokens in enumerate(tokenized_lines):
        col_x = right_col_x - col_idx * col_step
        n_tk = len(tokens)
        if n_tk == 0:
            continue
        if use_top_align:
            top_y = block_top_y
        else:
            top_y = center_y - ((n_tk - 1) * char_step) / 2.0
        for row_idx, tok in enumerate(tokens):
            out.append((tok, col_x, top_y + row_idx * char_step))
    return out


def check_layout_clearance(
    tokenized_lines: List[List[str]],
    font_size: int,
    cx: float,
    cy: float,
    cavity: Dict,
    safe_pad: float,
    col_spacing_ratio: float = DEFAULT_COL_SPACING,
    char_step_ratio: float = DEFAULT_CHAR_STEP,
    valign: str = DEFAULT_VALIGN,
) -> Tuple[bool, float]:
    """检查给定字号与重心下全部字符包围盒是否满足内腔距离场留白 >= safe_pad。"""
    wx1, wy1 = cavity["origin"]
    dist_map: np.ndarray = cavity["dist_map"]
    sh, sw = dist_map.shape
    clip_x1, clip_y1, clip_x2, clip_y2 = cavity["clip_bbox"]

    min_d = 1e9
    chars = iter_vertical_char_centers(
        tokenized_lines, font_size, cx, cy, col_spacing_ratio, char_step_ratio, valign
    )
    if not chars:
        return True, 999.0

    for tok, px, py in chars:
        if not tok.strip():
            continue
        r = font_size * (0.36 if (len(tok) == 1 and tok in TOP_RIGHT_PUNCTS) else 0.45)
        # 边界限制在所属半腔 clip_bbox 内，防止跨进连体另一侧
        if (px - r) < clip_x1 or (px + r) > clip_x2 or (py - r) < clip_y1 or (py + r) > clip_y2:
            return False, -1.0
        for ox, oy in ((-r, -r), (r, -r), (-r, r), (r, r), (0.0, -r), (0.0, r), (-r, 0.0), (r, 0.0), (0.0, 0.0)):
            lx = int(round(px + ox)) - wx1
            ly = int(round(py + oy)) - wy1
            if lx < 0 or ly < 0 or lx >= sw or ly >= sh:
                return False, -1.0
            d = float(dist_map[ly, lx])
            if d < min_d:
                min_d = d
                if min_d < safe_pad:
                    return False, min_d
    return True, min_d


def find_cavity_placement(
    tokenized_lines: List[List[str]],
    font_size: int,
    target_cx: float,
    target_cy: float,
    box: Tuple[int, int, int, int],
    cavity: Dict,
    safe_pad: float,
    scale: float,
    col_spacing_ratio: float = DEFAULT_COL_SPACING,
    char_step_ratio: float = DEFAULT_CHAR_STEP,
    valign: str = DEFAULT_VALIGN,
) -> Tuple[bool, float, float, float]:
    """在 target_cx, target_cy 附近按由近到远网格搜索满足内腔留白的最小位移中心，返回 (ok, cx, cy, shift_px)。"""
    ok0, _ = check_layout_clearance(
        tokenized_lines, font_size, target_cx, target_cy, cavity, safe_pad, col_spacing_ratio, char_step_ratio, valign
    )
    if ok0:
        return True, target_cx, target_cy, 0.0

    bw = max(1.0, float(box[2] - box[0]))
    bh = max(1.0, float(box[3] - box[1]))
    step = max(4.0, round(6.0 * scale))
    max_rx = min(bw * 0.32, 48.0 * scale)
    max_ry = min(bh * 0.32, 56.0 * scale)
    nx = max(1, int(math.ceil(max_rx / step)))
    ny = max(1, int(math.ceil(max_ry / step)))

    offsets: List[Tuple[float, float, float]] = []
    for ix in range(-nx, nx + 1):
        dx = ix * step
        if abs(dx) > max_rx + 1e-6:
            continue
        for iy in range(-ny, ny + 1):
            if ix == 0 and iy == 0:
                continue
            dy = iy * step
            if abs(dy) > max_ry + 1e-6:
                continue
            # 略微倾向向上或微移，不偏向大幅下移
            dist_pen = math.hypot(dx, dy) + (max(0.0, dy) * 0.15)
            offsets.append((dist_pen, dx, dy))
    offsets.sort(key=lambda t: t[0])

    for _, dx, dy in offsets:
        cx = target_cx + dx
        cy = target_cy + dy
        ok, _ = check_layout_clearance(
            tokenized_lines, font_size, cx, cy, cavity, safe_pad, col_spacing_ratio, char_step_ratio, valign
        )
        if ok:
            return True, cx, cy, math.hypot(dx, dy)

    return False, target_cx, target_cy, 1e9


def fit_vertical_in_cavity(
    tokenized_lines: List[List[str]],
    box: Tuple[int, int, int, int],
    max_font_size: int,
    min_font_size: int,
    target_cx: float,
    target_cy: float,
    cavity: Optional[Dict],
    scale: float,
    col_spacing_ratio: float = DEFAULT_COL_SPACING,
    char_step_ratio: float = DEFAULT_CHAR_STEP,
    valign: str = DEFAULT_VALIGN,
) -> Tuple[int, bool, float, float, float]:
    """返回 (chosen_size, fits, cx, cy, shift_px)。存在内腔时按平移重心 -> 缩字号避障。"""
    if cavity is None:
        sz, fits = fit_vertical_font_size(
            tokenized_lines, box, max_font_size, min_font_size, col_spacing_ratio, char_step_ratio
        )
        return sz, fits, target_cx, target_cy, 0.0

    safe_pad = max(4.0, round(CAVITY_SAFE_PAD_1632 * scale))
    lo = min(min_font_size, max_font_size)
    hi = max(min_font_size, max_font_size)
    step = 2 if hi - lo >= 4 else 1

    for sz in range(hi, lo - 1, -step):
        ok, cx, cy, shift_px = find_cavity_placement(
            tokenized_lines, sz, target_cx, target_cy, box, cavity, safe_pad, scale, col_spacing_ratio, char_step_ratio, valign
        )
        if ok:
            return sz, True, cx, cy, shift_px

    # 若降到 min_font_size 仍无法满足 safe_pad，再尝试贴近 min_sz 宽松留白（>= 3*scale）找最安全位置
    relaxed_pad = max(2.0, round(COLLISION_TOL_1632 * scale))
    ok, cx, cy, shift_px = find_cavity_placement(
        tokenized_lines, lo, target_cx, target_cy, box, cavity, relaxed_pad, scale, col_spacing_ratio, char_step_ratio, valign
    )
    return lo, ok, cx, cy, shift_px if ok else 0.0


def solve_bubble_layout(
    bubble: Dict,
    scale: float,
    jp_char_px: Optional[int],
    jp_text_bbox: Optional[List[int]],
    page_med_jp: Optional[float],
    cavity: Optional[Dict] = None,
    page_size: Optional[Tuple[int, int]] = None,
) -> Tuple[List[str], int, bool, Tuple[float, float], Tuple[float, float]]:
    """根据 lines（锁列）或 text（按目标框宽高比自动分列）结合内腔避障求解最终分行、字号、文字块尺寸与中心坐标。"""
    box = tuple(bubble["box"])
    col_spacing = float(bubble.get("col_spacing", DEFAULT_COL_SPACING))
    char_step = float(bubble.get("char_step", DEFAULT_CHAR_STEP))
    tate_chu_yoko = bool(bubble.get("tate_chu_yoko", True))
    valign = str(bubble.get("valign", DEFAULT_VALIGN))
    anchor_bias = bubble.get("anchor_bias")
    max_sz, min_sz, preferred_sz = resolve_bubble_font_bounds(bubble, scale, jp_char_px, page_med_jp)
    target_cx, target_cy = compute_target_center(box, cavity, page_size=page_size, anchor_bias=anchor_bias)

    explicit_lines = bubble.get("lines")
    if explicit_lines:
        lines = [str(ln) for ln in explicit_lines]
        t_lines = [tokenize_vertical_line(ln, enable_tcy=tate_chu_yoko) for ln in lines]
        chosen_sz, fits, cx, cy, _ = fit_vertical_in_cavity(
            t_lines, box, max_sz, min_sz, target_cx, target_cy, cavity, scale, col_spacing, char_step, valign
        )
        zh_w, zh_h = measure_vertical_block(t_lines, chosen_sz, col_spacing, char_step)
        return lines, chosen_sz, (not fits), (zh_w, zh_h), (cx, cy)

    raw_text = str(bubble.get("text", "")).strip()
    if not raw_text:
        return [""], min_sz, False, (float(min_sz), float(min_sz)), (target_cx, target_cy)

    # 若 text 中含显式换行符，视为多段固定分列
    if "\n" in raw_text:
        lines = [seg.strip() for seg in raw_text.splitlines() if seg.strip()]
        t_lines = [tokenize_vertical_line(ln, enable_tcy=tate_chu_yoko) for ln in lines]
        chosen_sz, fits, cx, cy, _ = fit_vertical_in_cavity(
            t_lines, box, max_sz, min_sz, target_cx, target_cy, cavity, scale, col_spacing, char_step, valign
        )
        zh_w, zh_h = measure_vertical_block(t_lines, chosen_sz, col_spacing, char_step)
        return lines, chosen_sz, (not fits), (zh_w, zh_h), (cx, cy)

    tokens, soft_breaks = parse_text_with_soft_breaks(raw_text, enable_tcy=tate_chu_yoko)
    n_tok = len(tokens)
    bw = max(1.0, float(box[2] - box[0]))
    bh = max(1.0, float(box[3] - box[1]))
    if jp_text_bbox is not None and jp_text_bbox[2] > jp_text_bbox[0] and jp_text_bbox[3] > jp_text_bbox[1]:
        ref_w = float(jp_text_bbox[2] - jp_text_bbox[0])
        ref_h = float(jp_text_bbox[3] - jp_text_bbox[1])
    else:
        ref_w, ref_h = bw * 0.78, bh * 0.78
    ref_area = max(1.0, ref_w * ref_h)
    ref_aspect = ref_w / max(1.0, ref_h)

    max_cols = min(n_tok, max(1, min(6, int(math.ceil(bw / max(1.0, min_sz * col_spacing))))))
    best_score = -1e18
    best_result: Optional[Tuple[List[str], int, bool, Tuple[float, float], Tuple[float, float]]] = None

    for k in range(1, max_cols + 1):
        cand_cols, split_cost = split_tokens_into_cols(tokens, k, soft_breaks=soft_breaks)
        chosen_sz, fits, cx, cy, shift_px = fit_vertical_in_cavity(
            cand_cols, box, max_sz, min_sz, target_cx, target_cy, cavity, scale, col_spacing, char_step, valign
        )
        zh_w, zh_h = measure_vertical_block(cand_cols, chosen_sz, col_spacing, char_step)
        zh_area = zh_w * zh_h
        zh_aspect = zh_w / max(1.0, zh_h)

        # 评分：1) 满足内腔安全避障；2) 字号贴近 jp_char_px [0.95, 1.25]；3) 面积与宽高比；4) 断句与小位移
        fit_bonus = 100.0 if fits else -100.0
        target_sz = preferred_sz if preferred_sz else float(max_sz)
        if jp_char_px is not None:
            lo_pref = jp_char_px * 0.95
            hi_pref = jp_char_px * 1.25
            if lo_pref <= chosen_sz <= hi_pref:
                size_score = 35.0 - abs(chosen_sz - target_sz) / max(1.0, target_sz) * 12.0
            elif chosen_sz < lo_pref:
                size_score = 20.0 - (lo_pref - chosen_sz) / max(1.0, jp_char_px) * 65.0
            else:
                size_score = 25.0 - (chosen_sz - hi_pref) / max(1.0, jp_char_px) * 30.0
        else:
            size_score = 30.0 * (chosen_sz / max(1.0, float(max_sz)))

        area_ratio = min(1.35, zh_area / ref_area)
        area_score = 24.0 * (1.0 - abs(min(1.1, area_ratio) - 0.85))
        aspect_diff = abs(math.log(max(0.05, zh_aspect) / max(0.05, ref_aspect)))
        aspect_score = -12.0 * aspect_diff
        split_score = -0.35 * split_cost
        shift_score = -0.12 * (shift_px / max(1.0, scale))

        score = fit_bonus + size_score + area_score + aspect_score + split_score + shift_score
        if score > best_score:
            best_score = score
            best_lines = ["".join(col) for col in cand_cols]
            best_result = (best_lines, chosen_sz, (not fits), (zh_w, zh_h), (cx, cy))

    assert best_result is not None
    return best_result


def detect_text_border_collision(
    pre_draw_gray: np.ndarray,
    text_alpha_roi: np.ndarray,
    roi_origin: Tuple[int, int],
    scale: float,
    invert: bool = False,
) -> int:
    """检测渲染后的中文文字墨迹像素是否与擦除后的气泡边框线重叠或距离 < 3*scale。"""
    if invert:
        return 0
    rx1, ry1 = roi_origin
    rh, rw = text_alpha_roi.shape[:2]
    sub_bg = pre_draw_gray[ry1 : ry1 + rh, rx1 : rx1 + rw]
    border_ink = (sub_bg < 155).astype(np.uint8)
    if not np.any(border_ink):
        return 0
    tol = max(2, int(round(COLLISION_TOL_1632 * scale)))
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * tol + 1, 2 * tol + 1))
    border_zone = cv2.dilate(border_ink, k, iterations=1) > 0
    text_ink = text_alpha_roi > 80
    return int((text_ink & border_zone).sum())


def detect_inter_bubble_text_gap(
    bbox_a: Tuple[int, int, int, int],
    mask_a: np.ndarray,
    origin_a: Tuple[int, int],
    bbox_b: Tuple[int, int, int, int],
    mask_b: np.ndarray,
    origin_b: Tuple[int, int],
    search_limit: float,
) -> Optional[float]:
    """计算两个气泡渲染文字墨迹掩码间的最小欧氏像素间距；外接框相距超过 search_limit 时返回 None。"""
    gx = max(0, max(bbox_a[0] - bbox_b[2], bbox_b[0] - bbox_a[2]))
    gy = max(0, max(bbox_a[1] - bbox_b[3], bbox_b[1] - bbox_a[3]))
    if math.hypot(gx, gy) > search_limit:
        return None
    ux1 = min(bbox_a[0], bbox_b[0]) - 2
    uy1 = min(bbox_a[1], bbox_b[1]) - 2
    ux2 = max(bbox_a[2], bbox_b[2]) + 2
    uy2 = max(bbox_a[3], bbox_b[3]) + 2
    uw, uh = max(1, ux2 - ux1), max(1, uy2 - uy1)
    canv_a = np.zeros((uh, uw), dtype=np.uint8)
    canv_b = np.zeros((uh, uw), dtype=np.uint8)

    def blit(dst: np.ndarray, src: np.ndarray, ox: int, oy: int) -> None:
        sh, sw = src.shape[:2]
        x1 = max(ux1, ox)
        y1 = max(uy1, oy)
        x2 = min(ux2, ox + sw)
        y2 = min(uy2, oy + sh)
        if x2 > x1 and y2 > y1:
            dst[y1 - uy1 : y2 - uy1, x1 - ux1 : x2 - ux1] = src[y1 - oy : y2 - oy, x1 - ox : x2 - ox]

    blit(canv_a, mask_a, origin_a[0], origin_a[1])
    blit(canv_b, mask_b, origin_b[0], origin_b[1])
    if not np.any(canv_a) or not np.any(canv_b):
        return None
    if np.any((canv_a > 0) & (canv_b > 0)):
        return 0.0
    dt = cv2.distanceTransform((canv_a == 0).astype(np.uint8), cv2.DIST_L2, 5)
    return float(dt[canv_b > 0].min())


def check_size_ratio_warnings(
    page_name: str,
    bid: str,
    chosen_sz: int,
    zh_size: Tuple[float, float],
    jp_char_px: Optional[int],
    jp_text_bbox: Optional[List[int]],
) -> List[str]:
    warns: List[str] = []
    zh_w, zh_h = zh_size
    if jp_char_px is not None and chosen_sz < jp_char_px * 0.80:
        warns.append(
            f"[SIZE_RATIO_WARN] {page_name} {bid}: 字号偏小 chosen_sz={chosen_sz} < 0.80*jp_char_px({jp_char_px})"
        )
    if jp_text_bbox is not None and jp_text_bbox[2] > jp_text_bbox[0] and jp_text_bbox[3] > jp_text_bbox[1]:
        jp_w = float(jp_text_bbox[2] - jp_text_bbox[0])
        jp_h = float(jp_text_bbox[3] - jp_text_bbox[1])
        jp_area = jp_w * jp_h
        zh_area = zh_w * zh_h
        if jp_area > 0 and (zh_area / jp_area) < 0.45:
            warns.append(
                f"[SIZE_RATIO_WARN] {page_name} {bid}: 面积占比偏低 ratio={zh_area / jp_area:.2f} < 0.45 "
                f"(zh={int(round(zh_w))}x{int(round(zh_h))} vs jp={int(round(jp_w))}x{int(round(jp_h))}, sz={chosen_sz})"
            )
    return warns


def draw_vertical_text_in_box(
    canvas: Image.Image,
    box: Tuple[int, int, int, int],
    lines: List[str],
    font_path: str,
    max_font_size: int = 48,
    min_font_size: int = 20,
    fill: Tuple[int, int, int, int] = (20, 20, 20, 255),
    stroke_fill: Optional[Tuple[int, int, int, int]] = None,
    stroke_width: int = 0,
    col_spacing_ratio: float = DEFAULT_COL_SPACING,
    char_step_ratio: float = DEFAULT_CHAR_STEP,
    tate_chu_yoko: bool = True,
    valign: str = DEFAULT_VALIGN,
    center_override: Optional[Tuple[float, float]] = None,
) -> Tuple[int, bool]:
    """Return (chosen_size, overflowed)."""
    x1, y1, x2, y2 = box
    tokenized_lines = [tokenize_vertical_line(ln, enable_tcy=tate_chu_yoko) for ln in lines]

    chosen_size, fits = fit_vertical_font_size(
        tokenized_lines,
        box,
        max_font_size=max_font_size,
        min_font_size=min_font_size,
        col_spacing_ratio=col_spacing_ratio,
        char_step_ratio=char_step_ratio,
    )

    font = ImageFont.truetype(font_path, chosen_size)
    tcy_sz = max(8, int(round(chosen_size * 0.78)))
    tcy_font = ImageFont.truetype(font_path, tcy_sz)
    y_off = get_font_ink_y_offset(font_path, chosen_size)
    tcy_y_off = get_font_ink_y_offset(font_path, tcy_sz)

    if center_override is not None:
        center_x, center_y = center_override
    else:
        center_x = (x1 + x2) / 2.0
        center_y = (y1 + y2) / 2.0

    for token, col_x, cy in iter_vertical_char_centers(
        tokenized_lines, chosen_size, center_x, center_y, col_spacing_ratio, char_step_ratio, valign
    ):
        if len(token) == 2:
            # 纵中横：将两个符号并排绘制在单格中
            half = chosen_size * 0.24
            draw_char_with_stroke(
                canvas, token[0], col_x - half, cy, tcy_font, fill, stroke_fill, stroke_width, rotate_90=False, y_ink_offset=tcy_y_off
            )
            draw_char_with_stroke(
                canvas, token[1], col_x + half, cy, tcy_font, fill, stroke_fill, stroke_width, rotate_90=False, y_ink_offset=tcy_y_off
            )
            continue

        raw_ch = token
        if raw_ch in ROTATE_CHARS:
            ch = "～" if raw_ch == "~" else ("—" if raw_ch in ("―", "─") else raw_ch)
            draw_char_with_stroke(canvas, ch, col_x, cy, font, fill, stroke_fill, stroke_width, rotate_90=True, y_ink_offset=y_off)
        elif raw_ch in PUNCT_REPLACE:
            mapped = PUNCT_REPLACE[raw_ch]
            if font_has_char(font_path, mapped):
                draw_char_with_stroke(
                    canvas, mapped, col_x, cy, font, fill, stroke_fill, stroke_width, rotate_90=False, y_ink_offset=y_off
                )
            else:
                draw_char_with_stroke(
                    canvas, raw_ch, col_x, cy, font, fill, stroke_fill, stroke_width, rotate_90=True, y_ink_offset=y_off
                )
        elif raw_ch in TOP_RIGHT_PUNCTS:
            dx = chosen_size * 0.24
            dy = -chosen_size * 0.20
            draw_char_with_stroke(
                canvas, raw_ch, col_x + dx, cy + dy, font, fill, stroke_fill, stroke_width, rotate_90=False, y_ink_offset=y_off
            )
        else:
            draw_char_with_stroke(
                canvas, raw_ch, col_x, cy, font, fill, stroke_fill, stroke_width, rotate_90=False, y_ink_offset=y_off
            )

    return chosen_size, (not fits)


def draw_horizontal_text_in_box(
    canvas: Image.Image,
    box: Tuple[int, int, int, int],
    lines: List[str],
    font_path: str,
    max_font_size: int = 32,
    min_font_size: int = 16,
    fill: Tuple[int, int, int, int] = (20, 20, 20, 255),
    stroke_fill: Optional[Tuple[int, int, int, int]] = None,
    stroke_width: int = 0,
    line_spacing_ratio: float = 1.25,
) -> Tuple[int, bool]:
    x1, y1, x2, y2 = box
    bw = max(1, x2 - x1)
    bh = max(1, y2 - y1)
    cx = (x1 + x2) / 2.0
    cy = (y1 + y2) / 2.0
    draw = ImageDraw.Draw(canvas)

    chosen_size = min_font_size
    fits = False
    step = 2 if max_font_size - min_font_size >= 4 else 1
    for sz in range(max_font_size, min_font_size - 1, -step):
        font = ImageFont.truetype(font_path, sz)
        max_w = max((draw.textlength(ln, font=font) for ln in lines), default=0.0)
        tot_h = (len(lines) - 1) * sz * line_spacing_ratio + sz
        if max_w <= bw * 0.96 and tot_h <= bh * 0.96:
            chosen_size = sz
            fits = True
            break

    font = ImageFont.truetype(font_path, chosen_size)
    line_step = chosen_size * line_spacing_ratio
    top_y = cy - (len(lines) - 1) * line_step / 2.0
    for idx, ln in enumerate(lines):
        ly = top_y + idx * line_step
        if stroke_fill and stroke_width > 0:
            draw.text(
                (cx, ly),
                ln,
                font=font,
                fill=fill,
                anchor="mm",
                stroke_width=stroke_width,
                stroke_fill=stroke_fill,
            )
        else:
            draw.text((cx, ly), ln, font=font, fill=fill, anchor="mm")
    return chosen_size, (not fits)


def compute_note_box(pos: Tuple[int, int], lines: List[str], font_size: int) -> Tuple[int, int, int, int]:
    px, py = pos
    total_w = max(1, len(lines)) * font_size * 1.35
    max_h = max((len(tokenize_vertical_line(l)) for l in lines), default=1) * font_size * 1.18
    return (
        int(round(px - total_w / 2)),
        int(round(py - max_h / 2)),
        int(round(px + total_w / 2)),
        int(round(py + max_h / 2)),
    )


def draw_vertical_note(
    canvas: Image.Image,
    pos: Tuple[int, int],
    lines: List[str],
    font_path: str,
    font_size: int = 28,
    fill: Tuple[int, int, int, int] = (38, 38, 38, 235),
    stroke_fill: Optional[Tuple[int, int, int, int]] = (255, 255, 255, 225),
    stroke_width: int = 5,
    tate_chu_yoko: bool = True,
) -> Tuple[int, int, int, int]:
    box = compute_note_box(pos, lines, font_size)
    draw_vertical_text_in_box(
        canvas,
        box,
        lines,
        font_path=font_path,
        max_font_size=font_size,
        min_font_size=font_size,
        fill=fill,
        stroke_fill=stroke_fill,
        stroke_width=stroke_width,
        col_spacing_ratio=1.22,
        char_step_ratio=1.08,
        tate_chu_yoko=tate_chu_yoko,
    )
    return box


def estimate_inner_text_boxes(
    gray: np.ndarray,
    bbox: Tuple[int, int, int, int],
    scale: float,
) -> Tuple[List[int], List[int], Optional[List[int]], Optional[int], int]:
    """在气泡外接框内提取文字连通域紧致框并估算日文单字像素高度，返回 (erase_box, type_box, text_bbox, jp_char_px, inner_cc_count)。"""
    x1, y1, x2, y2 = bbox
    bw, bh = x2 - x1, y2 - y1
    text_bbox, jp_char_px, inner_cc = analyze_jp_text_in_roi(gray, bbox, scale, invert=False, dark_thresh=200)

    pad_x = max(6, int(round(bw * 0.12)))
    pad_y = max(6, int(round(bh * 0.10)))
    default_box = [x1 + pad_x, y1 + pad_y, max(x1 + pad_x + 10, x2 - pad_x), max(y1 + pad_y + 10, y2 - pad_y)]

    if inner_cc == 0 or text_bbox is None:
        return [x1, y1, x2, y2], default_box, None, None, 0

    ep = max(6, int(round(10 * scale)))
    erase_box = [
        max(x1, text_bbox[0] - ep),
        max(y1, text_bbox[1] - ep),
        min(x2, text_bbox[2] + ep),
        min(y2, text_bbox[3] + ep),
    ]
    bp = max(8, int(round(14 * scale)))
    type_box = [
        max(x1 + int(bw * 0.06), text_bbox[0] - bp),
        max(y1 + int(bh * 0.06), text_bbox[1] - bp),
        min(x2 - int(bw * 0.06), text_bbox[2] + bp),
        min(y2 - int(bh * 0.06), text_bbox[3] + bp),
    ]
    if type_box[2] - type_box[0] < 20 or type_box[3] - type_box[1] < 20:
        type_box = default_box
    return erase_box, type_box, text_bbox, jp_char_px, inner_cc


def draw_coord_grid(vis: np.ndarray, step: int) -> None:
    h, w = vis.shape[:2]
    grid_color = (180, 210, 180)
    label_color = (40, 120, 40)
    font_scale = max(0.55, w / 2600.0)
    thickness = max(1, int(round(w / 1600.0)))
    for x in range(step, w, step):
        cv2.line(vis, (x, 0), (x, h), grid_color, 1)
        cv2.putText(vis, str(x), (x + 4, int(28 * font_scale + 10)), cv2.FONT_HERSHEY_SIMPLEX, font_scale, label_color, thickness)
    for y in range(step, h, step):
        cv2.line(vis, (0, y), (w, y), grid_color, 1)
        cv2.putText(vis, str(y), (6, y - 6), cv2.FONT_HERSHEY_SIMPLEX, font_scale, label_color, thickness)


def cmd_detect(
    yuan_dir: Path,
    preview_dir: Optional[Path],
    draft_spec_path: Optional[Path],
    no_grid: bool,
) -> None:
    pages = list_images(yuan_dir)
    if not pages:
        raise FileNotFoundError(f"输入目录中没有可识别页面：{yuan_dir}")
    if preview_dir:
        preview_dir.mkdir(parents=True, exist_ok=True)

    result: Dict[str, List[Dict]] = {}
    draft_spec: Dict[str, Dict] = {}

    for p in pages:
        img = load_img_cv(p)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape
        scale = w / REF_WIDTH

        margin = max(4, int(round(5 * scale)))
        min_area = int(round(4000 * scale * scale))
        min_side = int(round(55 * scale))
        max_bw = int(round(min(w * 0.56, 780 * scale)))
        max_bh = int(round(min(h * 0.52, 980 * scale)))
        row_band = max(1, int(round(250 * scale)))

        white = (gray > 242).astype(np.uint8) * 255
        num, _, stats, _ = cv2.connectedComponentsWithStats(white)
        vis = img.copy() if preview_dir else None
        if vis is not None and not no_grid:
            grid_step = 400 if w >= 2400 else 200
            draw_coord_grid(vis, grid_step)

        bubbles = []
        for i in range(1, num):
            x, y, bw, bh, area = stats[i]
            if x <= margin or y <= margin or x + bw >= w - margin or y + bh >= h - margin:
                continue
            if area < min_area or bw < min_side or bh < min_side or bw > max_bw or bh > max_bh:
                continue
            # 过滤非气泡的细长白边或大背景空洞
            white_fill_ratio = float(area) / float(bw * bh)
            if white_fill_ratio < 0.42:
                continue
            roi = gray[y : y + bh, x : x + bw]
            dark_ratio = float(np.mean(roi < 130))
            if not (0.005 < dark_ratio < 0.36):
                continue
            erase_box, type_box, text_bbox, jp_char_px, inner_cc = estimate_inner_text_boxes(
                gray, (int(x), int(y), int(x + bw), int(y + bh)), scale
            )
            if inner_cc < 2 or text_bbox is None:
                continue
            bubbles.append((int(x), int(y), int(x + bw), int(y + bh), erase_box, type_box, text_bbox, jp_char_px))

        bubbles.sort(key=lambda b: (b[1] // row_band, -b[0]))
        entries = []
        draft_bubbles = []
        box_thick = max(2, int(round(2.5 * scale)))
        font_scale = max(0.75, 0.9 * scale)
        font_thick = max(2, int(round(2.2 * scale)))

        for idx, (x1, y1, x2, y2, erase_box, type_box, text_bbox, jp_char_px) in enumerate(bubbles, 1):
            entry = {
                "id": f"B{idx}",
                "bbox": [x1, y1, x2, y2],
                "erase": erase_box,
                "box": type_box,
                "jp_text_bbox": text_bbox,
                "jp_char_px": jp_char_px,
                "size": [x2 - x1, y2 - y1],
            }
            entries.append(entry)
            draft_item: Dict = {
                "id": f"B{idx}",
                "erase": erase_box,
                "box": type_box,
                "jp_text_bbox": text_bbox,
                "text": "TODO",
            }
            if jp_char_px is not None:
                draft_item["jp_char_px"] = jp_char_px
            draft_bubbles.append(draft_item)
            if vis is not None:
                cv2.rectangle(vis, (x1, y1), (x2, y2), (0, 0, 255), box_thick)
                cv2.rectangle(vis, (type_box[0], type_box[1]), (type_box[2], type_box[3]), (0, 170, 0), max(1, box_thick - 1))
                cv2.putText(
                    vis,
                    f"B{idx}",
                    (x1 + int(8 * scale), y1 + int(34 * scale)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    font_scale,
                    (220, 40, 20),
                    font_thick,
                )

        result[p.name] = entries
        draft_spec[p.name] = {
            "_meta": {"width": w, "height": h, "scale_vs_1632": round(scale, 3)},
            "clean_rects": [],
            "bubbles": draft_bubbles,
            "h_texts": [],
            "notes": [],
        }
        if vis is not None and preview_dir is not None:
            save_img_cv(preview_dir / f"{p.stem}.png", vis)

    if draft_spec_path is not None:
        draft_spec_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = draft_spec_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(draft_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(draft_spec_path)
        print(f"[DRAFT_SPEC] {draft_spec_path}", flush=True)

    print(json.dumps(result, ensure_ascii=False, indent=2))


def boxes_overlap(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def validate_spec(
    specs: Dict,
    pages: List[Path],
    allow_jp: bool = False,
) -> Tuple[List[str], List[str]]:
    errors: List[str] = []
    warnings: List[str] = []
    page_map = {p.name: p for p in pages}

    for key in specs:
        if key.startswith("_"):
            continue
        if key not in page_map:
            errors.append(f"[NAME_MISMATCH] spec 键名 {key!r} 不在输入目录中（目录含：{[p.name for p in pages[:5]]}...）")

    for p in pages:
        spec = specs.get(p.name)
        if spec is None:
            continue
        with Image.open(p) as im:
            w, h = im.size
        scale = w / REF_WIDTH

        def check_rect(rect: Iterable[int], tag: str) -> Optional[Tuple[int, int, int, int]]:
            vals = list(rect)
            if len(vals) != 4:
                errors.append(f"[BAD_RECT] {p.name} {tag}: 坐标数量非 4 -> {vals}")
                return None
            x1, y1, x2, y2 = vals
            if x2 <= x1 or y2 <= y1:
                errors.append(f"[BAD_RECT] {p.name} {tag}: 坐标倒置或空区域 -> {vals}")
                return None
            if x1 < 0 or y1 < 0 or x2 > w or y2 > h:
                warnings.append(f"[OUT_OF_BOUNDS] {p.name} {tag}: 越出画布 ({w}x{h}) -> {vals}")
            return (int(x1), int(y1), int(x2), int(y2))

        def check_glyphs_and_text(text_lines: List[str], font_path: str, tag: str) -> None:
            if not Path(font_path).is_file():
                errors.append(f"[FONT_NOT_FOUND] {p.name} {tag}: {font_path}")
                return
            missing_chars: List[str] = []
            joined = "".join(text_lines)
            if "TODO" in joined:
                warnings.append(f"[TODO_LEFT] {p.name} {tag}: 含未替换占位文本 TODO")
            if not allow_jp and re.search(r"[\u3040-\u309f\u30a0-\u30ff]{3,}", joined):
                warnings.append(f"[JP_TEXT_WARN] {p.name} {tag}: 含连续日文假名 {joined!r}")
            for ch in joined:
                if ch.isspace() or ch in ROTATE_CHARS:
                    continue
                target_ch = PUNCT_REPLACE.get(ch, ch)
                if not font_has_char(font_path, target_ch):
                    if target_ch != ch and font_has_char(font_path, ch):
                        continue
                    missing_chars.append(ch)
            if missing_chars:
                uniq = "".join(dict.fromkeys(missing_chars))
                errors.append(f"[MISSING_GLYPH] {p.name} {tag}: 字体 {Path(font_path).name} 缺字 {uniq!r}")

        placed_boxes: List[Tuple[str, Tuple[int, int, int, int]]] = []
        bubble_erases: List[Tuple[str, Tuple[int, int, int, int]]] = []
        page_gray: Optional[np.ndarray] = None
        bubble_metrics: List[Tuple[str, Dict, Optional[List[int]], Optional[int]]] = []

        for idx, b in enumerate(spec.get("bubbles", []), 1):
            bid = b.get("id", f"bubble#{idx}")
            ebox = check_rect(b["erase"], f"{bid}.erase")
            if ebox and not b.get("invert", False):
                bubble_erases.append((bid, ebox))
            bbox = check_rect(b["box"], f"{bid}.box")
            if bbox:
                placed_boxes.append((bid, bbox))
            font_path = resolve_font(b.get("font"), "regular")
            b_lines = b.get("lines")
            if b_lines:
                check_glyphs_and_text([str(x) for x in b_lines], font_path, bid)
            elif "text" in b and str(b.get("text", "")).strip():
                check_glyphs_and_text(str(b["text"]).splitlines(), font_path, bid)
            else:
                warnings.append(f"[EMPTY_TEXT] {p.name} {bid}: 缺少 lines 或 text 内容")

            jp_tb = b.get("jp_text_bbox")
            jp_cpx = b.get("jp_char_px")
            if (jp_tb is None or jp_cpx is None) and ebox is not None:
                if page_gray is None:
                    page_gray = cv2.cvtColor(load_img_cv(p), cv2.COLOR_BGR2GRAY)
                inv = bool(b.get("invert", False))
                est_tb, est_cpx, _ = analyze_jp_text_in_roi(
                    page_gray,
                    ebox,
                    scale,
                    invert=inv,
                    dark_thresh=int(b.get("dark_thresh", 90 if inv else 195)),
                )
                if jp_tb is None:
                    jp_tb = est_tb
                if jp_cpx is None:
                    jp_cpx = est_cpx
            if bbox is not None:
                bubble_metrics.append((bid, b, jp_tb, int(jp_cpx) if jp_cpx is not None else None))

        valid_jp_cpx = [m[3] for m in bubble_metrics if m[3] is not None]
        page_med_jp = float(np.median(valid_jp_cpx)) if valid_jp_cpx else None
        for bid, b, jp_tb, jp_cpx in bubble_metrics:
            if not (b.get("lines") or str(b.get("text", "")).strip()):
                continue
            _, chosen_sz, _, zh_size, _ = solve_bubble_layout(b, scale, jp_cpx, jp_tb, page_med_jp, page_size=(w, h))
            warnings.extend(check_size_ratio_warnings(p.name, bid, chosen_sz, zh_size, jp_cpx, jp_tb))

        for idx, cr in enumerate(spec.get("clean_rects", []), 1):
            is_dict = isinstance(cr, dict)
            rect_vals = cr["rect"] if is_dict else cr
            cbox = check_rect(rect_vals, f"clean_rect#{idx}")
            if cbox is None:
                continue
            inv = bool(cr.get("invert", False)) if is_dict else False
            kb = bool(cr.get("keep_border", False)) if is_dict else False
            if not inv and not kb:
                for bid, ebox in bubble_erases:
                    if boxes_overlap(cbox, ebox):
                        warnings.append(
                            f"[CLEAN_RECT_WARN] {p.name} clean_rect#{idx} 与气泡 {bid} 重叠且 keep_border=False，"
                            f"描边气泡请移除 clean_rects 并改用 keep_border=True 外扩 erase"
                        )
                        break

        for idx, h_item in enumerate(spec.get("h_texts", []), 1):
            hid = h_item.get("id", f"h_text#{idx}")
            hbox = check_rect(h_item["box"], f"{hid}.box")
            if hbox:
                placed_boxes.append((hid, hbox))
            font_path = resolve_font(h_item.get("font"), "regular")
            lines = h_item["lines"] if "lines" in h_item else str(h_item.get("text", "")).splitlines()
            check_glyphs_and_text(lines, font_path, hid)

        for idx, n_item in enumerate(spec.get("notes", []), 1):
            nid = n_item.get("id", f"note#{idx}")
            font_path = resolve_font(n_item.get("font"), "kai")
            lines = n_item.get("lines", [])
            check_glyphs_and_text(lines, font_path, nid)
            n_size = int(n_item.get("size", round(28 * scale)))
            nbox = compute_note_box(tuple(n_item["pos"]), lines, n_size)
            if nbox[0] < 0 or nbox[1] < 0 or nbox[2] > w or nbox[3] > h:
                warnings.append(f"[OUT_OF_BOUNDS] {p.name} {nid}: 补注估算框越界 {nbox}")
            placed_boxes.append((nid, nbox))

        # 同页碰撞检测
        for i in range(len(placed_boxes)):
            for j in range(i + 1, len(placed_boxes)):
                tag_a, box_a = placed_boxes[i]
                tag_b, box_b = placed_boxes[j]
                if boxes_overlap(box_a, box_b):
                    warnings.append(f"[OVERLAP_WARN] {p.name}: {tag_a} 与 {tag_b} 区域重叠 {box_a} <-> {box_b}")

    return errors, warnings


def parse_page_filter(page_args: Optional[List[str]], pages: List[Path]) -> Optional[Set[str]]:
    if not page_args:
        return None
    selected: Set[str] = set()
    by_name = {p.name: p.name for p in pages}
    by_stem = {p.stem: p.name for p in pages}
    for token in page_args:
        for item in re.split(r"[,;\s]+", token.strip()):
            if not item:
                continue
            if item in by_name:
                selected.add(by_name[item])
            elif item in by_stem:
                selected.add(by_stem[item])
            elif item.isdigit():
                idx = int(item)
                if 1 <= idx <= len(pages):
                    selected.add(pages[idx - 1].name)
                else:
                    raise ValueError(f"--pages 页码越界：{item}（总页数 {len(pages)}）")
            else:
                raise ValueError(f"--pages 无法匹配输入页面：{item}")
    return selected


def resolve_pdf_target_size(
    rendered_size: Tuple[int, int],
    page_idx: int,
    ref_yuan_pages: List[Path],
    pdf_scale: Optional[float],
) -> Tuple[int, int]:
    rw, rh = rendered_size
    if pdf_scale is not None:
        return (max(1, round(rw * pdf_scale)), max(1, round(rh * pdf_scale)))
    # 若提供原图目录且页数匹配，对齐原图 1.5x（不放大超过渲染图本身）
    if ref_yuan_pages and page_idx < len(ref_yuan_pages):
        with Image.open(ref_yuan_pages[page_idx]) as orig_im:
            ow, oh = orig_im.size
        tw, th = round(ow * 1.5), round(oh * 1.5)
        if tw < rw and th < rh:
            return (max(1, tw), max(1, th))
        return (rw, rh)
    # 无原图目录参考时：宽度 >= 2600 视为 2x 清晰页，按 0.75 缩至 1.5x；否则保持 1.0x
    if rw >= 2600:
        return (max(1, round(rw * 0.75)), max(1, round(rh * 0.75)))
    return (rw, rh)


def cmd_validate(spec_path: Path, yuan_dir: Path, allow_jp: bool) -> None:
    specs = json.loads(spec_path.read_text(encoding="utf-8"))
    pages = list_images(yuan_dir)
    if not pages:
        raise FileNotFoundError(f"输入目录中没有可识别页面：{yuan_dir}")
    errors, warnings = validate_spec(specs, pages, allow_jp=allow_jp)
    for w in warnings:
        print(w, flush=True)
    for e in errors:
        print(e, flush=True)
    print(f"[VALIDATE] errors={len(errors)}, warnings={len(warnings)}", flush=True)
    if errors:
        raise SystemExit(2)


def cmd_render(
    spec_path: Path,
    ep_dir: Path,
    base_name: str,
    yuan_dir: Optional[Path] = None,
    ref_yuan_dir: Optional[Path] = None,
    only_pages: Optional[List[str]] = None,
    no_pdf: bool = False,
    export_hh_copy: bool = False,
    pdf_scale: Optional[float] = None,
    jpeg_quality: int = 90,
    skip_validate: bool = False,
    allow_jp: bool = False,
) -> None:
    specs = json.loads(spec_path.read_text(encoding="utf-8"))
    yuan_dir = yuan_dir if yuan_dir is not None else ep_dir / "yuan"
    pages = list_images(yuan_dir)
    if not pages:
        raise FileNotFoundError(f"输入目录中没有图片页面：{yuan_dir}")

    if not skip_validate:
        errors, warnings = validate_spec(specs, pages, allow_jp=allow_jp)
        for w in warnings:
            print(w, flush=True)
        for e in errors:
            print(e, flush=True)
        if errors:
            raise RuntimeError(f"spec 预检失败（errors={len(errors)}），请修复后重试或传 --skip-validate。")

    selected = parse_page_filter(only_pages, pages)

    hh_dir = ep_dir / "hh"
    out_img_dir = hh_dir / "汉化页面_精确覆盖"
    out_img_dir.mkdir(parents=True, exist_ok=True)

    rendered_paths: List[Path] = []
    border_cut_warnings = 0
    border_cut_pages: List[str] = []
    size_ratio_warnings = 0
    text_border_collisions = 0
    text_text_collisions = 0
    collision_pages: List[str] = []
    for png_path in pages:
        name = png_path.name
        out_path = out_img_dir / f"{png_path.stem}.png"
        rendered_paths.append(out_path)

        if selected is not None and name not in selected:
            if not no_pdf and not out_path.is_file():
                raise FileNotFoundError(f"使用 --pages 局部重渲导出 PDF 时缺少已有渲染页：{out_path}")
            continue

        spec = specs.get(name, {})
        img_cv = load_img_cv(png_path)
        orig_gray = cv2.cvtColor(img_cv, cv2.COLOR_BGR2GRAY)
        ih, iw = img_cv.shape[:2]
        scale = iw / REF_WIDTH
        default_dilate = max(2, int(round(3 * scale)))

        # 擦除前为气泡补齐日文字块外接框与日文单字像素高度基准
        bubble_jp_info: List[Tuple[Optional[List[int]], Optional[int]]] = []
        for b in spec.get("bubbles", []):
            jp_tb = b.get("jp_text_bbox")
            jp_cpx = b.get("jp_char_px")
            if jp_tb is None or jp_cpx is None:
                inv = bool(b.get("invert", False))
                est_tb, est_cpx, _ = analyze_jp_text_in_roi(
                    orig_gray,
                    tuple(b["erase"]),
                    scale,
                    invert=inv,
                    dark_thresh=int(b.get("dark_thresh", 90 if inv else 195)),
                )
                if jp_tb is None:
                    jp_tb = est_tb
                if jp_cpx is None:
                    jp_cpx = est_cpx
            bubble_jp_info.append((jp_tb, int(jp_cpx) if jp_cpx is not None else None))
        valid_jp_vals = [cpx for _, cpx in bubble_jp_info if cpx is not None]
        page_med_jp = float(np.median(valid_jp_vals)) if valid_jp_vals else None

        for rect_item in spec.get("clean_rects", []):
            if isinstance(rect_item, dict):
                inv = bool(rect_item.get("invert", False))
                erase_bubble_text(
                    img_cv,
                    tuple(rect_item["rect"]),
                    keep_border=rect_item.get("keep_border", False),
                    dark_thresh=rect_item.get("dark_thresh", 90 if inv else 215),
                    dilate_px=rect_item.get("dilate_px", default_dilate),
                    mode=rect_item.get("mode", "fill"),
                    invert=inv,
                )
            else:
                erase_bubble_text(
                    img_cv,
                    tuple(rect_item),
                    keep_border=False,
                    dark_thresh=215,
                    dilate_px=default_dilate,
                )

        for poly_item in spec.get("clean_polygons", []):
            if isinstance(poly_item, dict):
                erase_polygon_text(
                    img_cv,
                    poly_item["points"],
                    dark_thresh=poly_item.get("dark_thresh", 215),
                    dilate_px=poly_item.get("dilate_px", default_dilate),
                    mode=poly_item.get("mode", "fill"),
                )
            else:
                erase_polygon_text(img_cv, poly_item, dark_thresh=215, dilate_px=default_dilate)

        for b in spec.get("bubbles", []):
            inv = bool(b.get("invert", False))
            erase_bubble_text(
                img_cv,
                tuple(b["erase"]),
                keep_border=b.get("keep_border", True),
                dark_thresh=b.get("dark_thresh", 90 if inv else 210),
                dilate_px=b.get("dilate_px", default_dilate),
                mode=b.get("erase_mode", "fill"),
                invert=inv,
            )

        # 边框切边自检：检查非反色区域是否误擦原图长连通暗线
        check_rects: List[Tuple[str, Tuple[int, int, int, int]]] = []
        for c_idx, cr in enumerate(spec.get("clean_rects", [])):
            if isinstance(cr, dict):
                if not cr.get("invert", False):
                    check_rects.append((f"clean_rect#{c_idx}", tuple(cr["rect"])))
            else:
                check_rects.append((f"clean_rect#{c_idx}", tuple(cr)))
        for b in spec.get("bubbles", []):
            if not b.get("invert", False):
                check_rects.append((str(b.get("id", "bubble")), tuple(b["erase"])))
        if check_rects:
            after_gray = cv2.cvtColor(img_cv, cv2.COLOR_BGR2GRAY)
            dark_orig = (orig_gray < 140).astype(np.uint8)
            n_cc, cc_labels, cc_stats, _ = cv2.connectedComponentsWithStats(dark_orig, connectivity=8)
            long_len = max(120, int(round(120 * scale)))
            long_area = max(180, int(round(180 * scale)))
            thin_limit = max(18, int(round(18 * scale)))
            long_mask = np.zeros_like(dark_orig)
            for cid in range(1, n_cc):
                _, _, cw, ch, carea = cc_stats[cid]
                if (cw >= long_len or ch >= long_len) and carea >= long_area:
                    fill_ratio = carea / max(1, cw * ch)
                    if min(cw, ch) <= thin_limit or fill_ratio < 0.45:
                        long_mask[cc_labels == cid] = 1
            cut_mask = (long_mask == 1) & (after_gray >= 230)
            warn_thresh = max(40, int(round(40 * scale)))
            seen_rects: Set[Tuple[int, int, int, int]] = set()
            page_had_cut = False
            for tag, (rx1, ry1, rx2, ry2) in check_rects:
                rkey = (int(rx1), int(ry1), int(rx2), int(ry2))
                if rkey in seen_rects:
                    continue
                seen_rects.add(rkey)
                cut_px = int(cut_mask[max(0, rkey[1]) : rkey[3], max(0, rkey[0]) : rkey[2]].sum())
                if cut_px >= warn_thresh:
                    border_cut_warnings += 1
                    page_had_cut = True
                    print(
                        f"[BORDER_CUT_WARN] {name} {tag}: erased_border_px={cut_px}, rect={list(rkey)}",
                        flush=True,
                    )
            if page_had_cut:
                border_cut_pages.append(name)

        pre_draw_gray = cv2.cvtColor(img_cv, cv2.COLOR_BGR2GRAY)
        rgb = cv2.cvtColor(img_cv, cv2.COLOR_BGR2RGB)
        canvas = Image.fromarray(rgb).convert("RGBA")
        page_had_collision = False
        collision_px_thresh = max(6, int(round(6 * scale)))
        page_text_mask = np.zeros((ih, iw), dtype=np.uint8)
        rendered_bubbles: List[Tuple[str, int, Tuple[int, int, int, int], np.ndarray, Tuple[int, int]]] = []

        for idx, b in enumerate(spec.get("bubbles", []), 1):
            bid = b.get("id", f"B{idx}")
            inv = bool(b.get("invert", False))
            sf = tuple(b["stroke_fill"]) if b.get("stroke_fill") else None
            sw = int(b.get("stroke_width", 0))
            jp_tb, jp_cpx = bubble_jp_info[idx - 1]
            col_spacing = float(b.get("col_spacing", DEFAULT_COL_SPACING))
            char_step = float(b.get("char_step", DEFAULT_CHAR_STEP))
            tcy = bool(b.get("tate_chu_yoko", True))
            valign = str(b.get("valign", DEFAULT_VALIGN))
            est_ref_sz = float(jp_cpx) if jp_cpx is not None else float(page_med_jp or (36.0 * scale))
            obs_pad = max(10, int(round(est_ref_sz * 0.42)))
            cavity = extract_bubble_cavity(
                pre_draw_gray,
                tuple(b["box"]),
                tuple(b["erase"]),
                scale,
                invert=inv,
                occupied_text_mask=page_text_mask,
                text_obstacle_pad=obs_pad,
            )
            final_lines, chosen_sz, overflow, zh_size, (cx, cy) = solve_bubble_layout(
                b, scale, jp_cpx, jp_tb, page_med_jp, cavity=cavity, page_size=(iw, ih)
            )
            # 在局部透明层绘制当前气泡文字，合并至主画布并执行像素级边框碰撞与跨气泡字间距检测
            zh_w, zh_h = zh_size
            roi_pad = int(round(chosen_sz * 1.1 + sw + 24 * scale))
            rx1 = max(0, int(math.floor(cx - zh_w / 2.0)) - roi_pad)
            ry1 = max(0, int(math.floor(cy - zh_h / 2.0)) - roi_pad)
            rx2 = min(iw, int(math.ceil(cx + zh_w / 2.0)) + roi_pad)
            ry2 = min(ih, int(math.ceil(cy + zh_h / 2.0)) + roi_pad)
            if rx2 > rx1 and ry2 > ry1:
                local_layer = Image.new("RGBA", (rx2 - rx1, ry2 - ry1), (0, 0, 0, 0))
                local_box = (b["box"][0] - rx1, b["box"][1] - ry1, b["box"][2] - rx1, b["box"][3] - ry1)
                draw_vertical_text_in_box(
                    local_layer,
                    local_box,
                    final_lines,
                    font_path=resolve_font(b.get("font"), "regular"),
                    max_font_size=chosen_sz,
                    min_font_size=chosen_sz,
                    fill=tuple(b.get("fill", [18, 18, 18, 255])),
                    stroke_fill=sf,
                    stroke_width=sw,
                    col_spacing_ratio=col_spacing,
                    char_step_ratio=char_step,
                    tate_chu_yoko=tcy,
                    valign=valign,
                    center_override=(cx - rx1, cy - ry1),
                )
                canvas.alpha_composite(local_layer, (rx1, ry1))
                alpha_arr = np.asarray(local_layer.getchannel("A"), dtype=np.uint8)
                overlap_px = detect_text_border_collision(pre_draw_gray, alpha_arr, (rx1, ry1), scale, invert=inv)
                if overlap_px >= collision_px_thresh:
                    text_border_collisions += 1
                    page_had_collision = True
                    print(
                        f"[TEXT_BORDER_COLLISION] {name} {bid}: overlap_px={overlap_px}, sz={chosen_sz}, "
                        f"center=({int(round(cx))},{int(round(cy))}), lines={final_lines}",
                        flush=True,
                    )
                cur_ink = (alpha_arr > 80).astype(np.uint8)
                ys_i, xs_i = np.where(cur_ink > 0)
                if xs_i.size > 0:
                    cur_bb = (int(xs_i.min()) + rx1, int(ys_i.min()) + ry1, int(xs_i.max()) + 1 + rx1, int(ys_i.max()) + 1 + ry1)
                    for prev_bid, prev_sz, prev_bb, prev_ink, prev_org in rendered_bubbles:
                        req_gap = max(10.0, max(chosen_sz, prev_sz) * INTER_BUBBLE_GAP_RATIO)
                        gap_px = detect_inter_bubble_text_gap(cur_bb, cur_ink, (rx1, ry1), prev_bb, prev_ink, prev_org, req_gap + 6.0)
                        if gap_px is not None and gap_px < req_gap:
                            text_text_collisions += 1
                            page_had_collision = True
                            print(
                                f"[TEXT_TEXT_COLLISION] {name} {bid}<->{prev_bid}: min_ink_gap={gap_px:.1f}px < {req_gap:.1f}px "
                                f"(0.45x sz, sz={chosen_sz}/{prev_sz})",
                                flush=True,
                            )
                    page_text_mask[ry1:ry2, rx1:rx2] |= cur_ink
                    rendered_bubbles.append((bid, chosen_sz, cur_bb, cur_ink, (rx1, ry1)))
            else:
                draw_vertical_text_in_box(
                    canvas,
                    tuple(b["box"]),
                    final_lines,
                    font_path=resolve_font(b.get("font"), "regular"),
                    max_font_size=chosen_sz,
                    min_font_size=chosen_sz,
                    fill=tuple(b.get("fill", [18, 18, 18, 255])),
                    stroke_fill=sf,
                    stroke_width=sw,
                    col_spacing_ratio=col_spacing,
                    char_step_ratio=char_step,
                    tate_chu_yoko=tcy,
                    valign=valign,
                    center_override=(cx, cy),
                )
            if overflow:
                print(
                    f"[OVERFLOW_WARN] {name} {bid}: min_sz={chosen_sz} 仍超出内腔/box={b['box']}",
                    flush=True,
                )
            for swarn in check_size_ratio_warnings(name, bid, chosen_sz, zh_size, jp_cpx, jp_tb):
                size_ratio_warnings += 1
                print(swarn, flush=True)
        if page_had_collision:
            collision_pages.append(name)

        for idx, h_item in enumerate(spec.get("h_texts", []), 1):
            sf = tuple(h_item["stroke_fill"]) if h_item.get("stroke_fill") else None
            sw = int(h_item.get("stroke_width", 0))
            lines = h_item["lines"] if "lines" in h_item else str(h_item.get("text", "")).splitlines()
            if "size" in h_item:
                max_sz = min_sz = int(h_item["size"])
            else:
                max_sz = int(h_item.get("max_sz", round(32 * scale)))
                min_sz = int(h_item.get("min_sz", round(16 * scale)))
            _, overflow = draw_horizontal_text_in_box(
                canvas,
                tuple(h_item["box"]),
                lines,
                font_path=resolve_font(h_item.get("font"), "regular"),
                max_font_size=max_sz,
                min_font_size=min_sz,
                fill=tuple(h_item.get("fill", [20, 20, 20, 255])),
                stroke_fill=sf,
                stroke_width=sw,
            )
            if overflow:
                print(f"[OVERFLOW_WARN] {name} h_text#{idx}: 文字超出 box={h_item['box']}", flush=True)

        for n in spec.get("notes", []):
            draw_vertical_note(
                canvas,
                tuple(n["pos"]),
                n["lines"],
                font_path=resolve_font(n.get("font"), "kai"),
                font_size=int(n.get("size", round(28 * scale))),
                fill=tuple(n.get("fill", [38, 38, 38, 235])),
                stroke_fill=tuple(n["stroke_fill"]) if n.get("stroke_fill") is not None else (255, 255, 255, 225),
                stroke_width=int(n.get("stroke_width", round(5 * scale))),
                tate_chu_yoko=bool(n.get("tate_chu_yoko", True)),
            )

        out_img = canvas.convert("RGB")
        if is_gray_image(out_img):
            out_img = out_img.convert("L")
        tmp_png = out_path.with_suffix(".png.tmp")
        out_img.save(str(tmp_png), format="PNG")
        tmp_png.replace(out_path)
        print(f"[RENDERED] {out_path} ({out_img.mode}, {out_img.size[0]}x{out_img.size[1]})", flush=True)

    if border_cut_warnings:
        print(
            f"[BORDER_CHECK] border_cut_warnings={border_cut_warnings}, pages={border_cut_pages} "
            f"(请复核对应 crops_pXX.png 并改用 keep_border=True 外扩 erase)",
            flush=True,
        )
    else:
        print("[BORDER_CHECK] border_cut_warnings=0", flush=True)
    total_collisions = text_border_collisions + text_text_collisions
    if total_collisions:
        print(
            f"[COLLISION_CHECK] text_border_collisions={text_border_collisions}, "
            f"text_text_collisions={text_text_collisions}, total_collisions={total_collisions}, pages={collision_pages} "
            f"(请复核对应 crops_pXX.png，调整连体气泡 box 间距或 anchor_bias/max_sz 清零)",
            flush=True,
        )
    else:
        print("[COLLISION_CHECK] text_border_collisions=0, text_text_collisions=0, total_collisions=0", flush=True)
    print(f"[SIZE_CHECK] size_ratio_warnings={size_ratio_warnings}", flush=True)

    if no_pdf:
        print("[SKIP_PDF] --no-pdf 已指定，仅输出汉化页面 PNG。", flush=True)
        return

    ref_yuan_pages = list_images(ref_yuan_dir) if ref_yuan_dir is not None else []
    pdf_root = ep_dir / f"{base_name}_汉化.pdf"
    tmp_pdf = pdf_root.with_suffix(".pdf.tmp")

    doc = fitz.open()
    try:
        for idx, p in enumerate(rendered_paths):
            with Image.open(p) as im:
                target_sz = resolve_pdf_target_size(im.size, idx, ref_yuan_pages, pdf_scale)
                work_im = im.resize(target_sz, Image.Resampling.LANCZOS) if target_sz != im.size else im
                if work_im.mode != "L" and is_gray_image(work_im):
                    work_im = work_im.convert("L")
                elif work_im.mode not in ("L", "RGB"):
                    work_im = work_im.convert("RGB")
                pw, ph = work_im.size
                opts: Dict = {"quality": jpeg_quality, "optimize": True}
                if work_im.mode == "RGB":
                    opts["subsampling"] = 0
                with BytesIO() as jpeg:
                    work_im.save(jpeg, format="JPEG", **opts)
                    page = doc.new_page(width=A4_WIDTH_PT, height=A4_HEIGHT_PT)
                    sc = min(A4_WIDTH_PT / pw, A4_HEIGHT_PT / ph)
                    dw, dh = pw * sc, ph * sc
                    x0 = (A4_WIDTH_PT - dw) / 2.0
                    y0 = (A4_HEIGHT_PT - dh) / 2.0
                    page.insert_image(fitz.Rect(x0, y0, x0 + dw, y0 + dh), stream=jpeg.getvalue())
                if work_im is not im:
                    work_im.close()
        doc.save(str(tmp_pdf), deflate=True)
    finally:
        doc.close()

    tmp_pdf.replace(pdf_root)
    size_mb = pdf_root.stat().st_size / (1024 * 1024)
    print(f"[PDF] {pdf_root} ({size_mb:.2f} MB, pages={len(rendered_paths)})", flush=True)

    if export_hh_copy:
        md_path = hh_dir / f"{base_name}_汉化_精确覆盖.md"
        md_lines = [
            f"![第{i}页]({quote('汉化页面_精确覆盖')}/{quote(p.name)})"
            for i, p in enumerate(rendered_paths, start=1)
        ]
        md_path.write_text("\n\n".join(md_lines) + "\n", encoding="utf-8")
        pdf_hh = hh_dir / f"{base_name}_汉化_精确覆盖.pdf"
        pdf_hh.write_bytes(pdf_root.read_bytes())
        print(f"[MD] {md_path}", flush=True)
        print(f"[PDF_COPY] {pdf_hh}", flush=True)


def build_crop_sheet(
    page_img_path: Path,
    page_spec: Dict,
    out_path: Path,
    pad: int = 40,
    cols: int = 3,
) -> Optional[Path]:
    img = Image.open(page_img_path).convert("RGB")
    w, h = img.size
    scale = w / REF_WIDTH
    regions: List[Tuple[str, Tuple[int, int, int, int]]] = []

    for idx, b in enumerate(page_spec.get("bubbles", []), 1):
        bid = b.get("id", f"B{idx}")
        ex1, ey1, ex2, ey2 = b["erase"]
        bx1, by1, bx2, by2 = b["box"]
        regions.append((bid, (min(ex1, bx1), min(ey1, by1), max(ex2, bx2), max(ey2, by2))))

    for idx, h_item in enumerate(page_spec.get("h_texts", []), 1):
        regions.append((h_item.get("id", f"H{idx}"), tuple(h_item["box"])))

    for idx, n_item in enumerate(page_spec.get("notes", []), 1):
        n_sz = int(n_item.get("size", round(28 * scale)))
        regions.append((n_item.get("id", f"N{idx}"), compute_note_box(tuple(n_item["pos"]), n_item["lines"], n_sz)))

    if not regions:
        img.close()
        return None

    crops: List[Tuple[str, Image.Image]] = []
    max_cw, max_ch = 0, 0
    for label, (x1, y1, x2, y2) in regions:
        cx1 = max(0, int(x1) - pad)
        cy1 = max(0, int(y1) - pad)
        cx2 = min(w, int(x2) + pad)
        cy2 = min(h, int(y2) + pad)
        if cx2 <= cx1 or cy2 <= cy1:
            continue
        crop = img.crop((cx1, cy1, cx2, cy2))
        max_cw = max(max_cw, crop.width)
        max_ch = max(max_ch, crop.height)
        crops.append((label, crop))
    img.close()

    if not crops:
        return None

    cell_w = min(max_cw, 900)
    cell_h = min(max_ch, 900)
    header_h = 36
    gap = 16
    rows = math.ceil(len(crops) / cols)
    sheet_w = cols * cell_w + (cols + 1) * gap
    sheet_h = rows * (cell_h + header_h) + (rows + 1) * gap

    sheet = Image.new("RGB", (sheet_w, sheet_h), (235, 235, 235))
    draw = ImageDraw.Draw(sheet)
    try:
        label_font = ImageFont.truetype(FONT_MAP["bold"], 24)
    except Exception:
        label_font = ImageFont.load_default()

    for idx, (label, crop) in enumerate(crops):
        r, c = divmod(idx, cols)
        ox = gap + c * (cell_w + gap)
        oy = gap + r * (cell_h + header_h + gap)
        draw.rectangle([ox, oy, ox + cell_w, oy + header_h], fill=(50, 50, 50))
        draw.text((ox + 10, oy + 6), label, fill=(255, 255, 255), font=label_font)
        if crop.width > cell_w or crop.height > cell_h:
            sc = min(cell_w / crop.width, cell_h / crop.height)
            crop = crop.resize((max(1, round(crop.width * sc)), max(1, round(crop.height * sc))), Image.Resampling.LANCZOS)
        sheet.paste(crop, (ox + (cell_w - crop.width) // 2, oy + header_h + (cell_h - crop.height) // 2))
        draw.rectangle([ox, oy + header_h, ox + cell_w, oy + header_h + cell_h], outline=(160, 160, 160), width=2)

    tmp = out_path.with_suffix(".png.tmp")
    sheet.save(str(tmp), format="PNG")
    tmp.replace(out_path)
    sheet.close()
    return out_path


def cmd_preview(
    pdf_path: Path,
    out_dir: Path,
    dpi: int,
    only_pages: Optional[List[str]] = None,
    spec_path: Optional[Path] = None,
    rendered_dir: Optional[Path] = None,
    crops: bool = False,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = fitz.open(str(pdf_path))
    try:
        total = len(doc)
        print(f"[PREVIEW] pages={total}, page1_rect={doc[0].rect}", flush=True)
        selected_indices: Optional[Set[int]] = None
        if only_pages:
            selected_indices = set()
            for tok in only_pages:
                for item in re.split(r"[,;\s]+", tok.strip()):
                    if not item:
                        continue
                    m = re.search(r"(\d+)", item)
                    if not m:
                        raise ValueError(f"无法解析页码：{item}")
                    idx = int(m.group(1))
                    if 1 <= idx <= total:
                        selected_indices.add(idx)
                    else:
                        raise ValueError(f"页码越界：{idx}（总页数 {total}）")

        for i, page in enumerate(doc, 1):
            if selected_indices is not None and i not in selected_indices:
                continue
            out_png = out_dir / f"p{i:02d}.png"
            page.get_pixmap(dpi=dpi).save(str(out_png))
            print(f"[PREVIEW_PAGE] {out_png}", flush=True)
    finally:
        doc.close()

    if crops:
        if spec_path is None or rendered_dir is None:
            raise ValueError("启用 --crops 时必须同时提供 --spec 与 --rendered-dir。")
        specs = json.loads(spec_path.read_text(encoding="utf-8"))
        rendered_pages = list_images(rendered_dir)
        for idx, p in enumerate(rendered_pages, 1):
            if selected_indices is not None and idx not in selected_indices:
                continue
            page_spec = specs.get(p.name) or specs.get(f"{idx:02d}.png") or specs.get(f"{idx:03d}.png")
            if not page_spec:
                continue
            crop_out = build_crop_sheet(p, page_spec, out_dir / f"crops_p{idx:02d}.png")
            if crop_out:
                print(f"[CROP_SHEET] {crop_out}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Manga bubble detection, spec validation, vertical typesetting, and PDF preview."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_det = sub.add_parser("detect", help="Detect speech bubbles with resolution-adaptive thresholds")
    p_det.add_argument("--yuan-dir", required=True, type=Path)
    p_det.add_argument("--preview-dir", type=Path, default=None)
    p_det.add_argument("--draft-spec", type=Path, default=None, help="输出带候选坐标的草稿 spec.json")
    p_det.add_argument("--no-grid", action="store_true", help="探测预览图不绘制坐标网格")

    p_val = sub.add_parser("validate", help="Validate spec JSON (filenames, bounds, glyphs, overlaps)")
    p_val.add_argument("--spec", required=True, type=Path)
    p_val.add_argument("--yuan-dir", required=True, type=Path)
    p_val.add_argument("--allow-jp", action="store_true")

    p_ren = sub.add_parser("render", help="Render translated pages and 1.5x A4 PDF from spec JSON")
    p_ren.add_argument("--spec", required=True, type=Path)
    p_ren.add_argument("--ep-dir", required=True, type=Path)
    p_ren.add_argument("--base-name", required=True)
    p_ren.add_argument("--yuan-dir", type=Path, default=None, help="嵌字输入页面目录（通常为清晰页面目录）")
    p_ren.add_argument("--ref-yuan-dir", type=Path, default=None, help="原图 yuan/ 目录，用于对齐 1.5x 阅读版 PDF 尺寸")
    p_ren.add_argument("--pages", nargs="+", default=None, help="仅重渲指定页面（文件名或 1-based 页码）")
    p_ren.add_argument("--no-pdf", action="store_true", help="跳过 PDF 导出（局部微调返工加速）")
    p_ren.add_argument("--export-hh-copy", action="store_true", help="额外输出 hh/ 目录下的冗余 MD 与 PDF 副本")
    p_ren.add_argument("--pdf-scale", type=float, default=None, help="手动指定 PDF 相对输入页面的缩放倍率")
    p_ren.add_argument("--jpeg-quality", type=int, default=90)
    p_ren.add_argument("--skip-validate", action="store_true")
    p_ren.add_argument("--allow-jp", action="store_true")

    p_pre = sub.add_parser("preview", help="Render PDF pages and optional bubble crop sheets for inspection")
    p_pre.add_argument("--pdf", required=True, type=Path)
    p_pre.add_argument("--out-dir", required=True, type=Path)
    p_pre.add_argument("--dpi", type=int, default=150)
    p_pre.add_argument("--pages", nargs="+", default=None, help="仅导出指定页码（如 3 7）")
    p_pre.add_argument("--spec", type=Path, default=None, help="配合 --crops 使用的 spec.json")
    p_pre.add_argument("--rendered-dir", type=Path, default=None, help="配合 --crops 使用的汉化页面 PNG 目录")
    p_pre.add_argument("--crops", action="store_true", help="额外生成每页气泡/补注裁剪拼板图")

    args = parser.parse_args()
    if args.cmd == "detect":
        cmd_detect(args.yuan_dir, args.preview_dir, args.draft_spec, args.no_grid)
    elif args.cmd == "validate":
        cmd_validate(args.spec, args.yuan_dir, args.allow_jp)
    elif args.cmd == "render":
        cmd_render(
            spec_path=args.spec,
            ep_dir=args.ep_dir,
            base_name=args.base_name,
            yuan_dir=args.yuan_dir,
            ref_yuan_dir=args.ref_yuan_dir,
            only_pages=args.pages,
            no_pdf=args.no_pdf,
            export_hh_copy=args.export_hh_copy,
            pdf_scale=args.pdf_scale,
            jpeg_quality=args.jpeg_quality,
            skip_validate=args.skip_validate,
            allow_jp=args.allow_jp,
        )
    elif args.cmd == "preview":
        cmd_preview(
            pdf_path=args.pdf,
            out_dir=args.out_dir,
            dpi=args.dpi,
            only_pages=args.pages,
            spec_path=args.spec,
            rendered_dir=args.rendered_dir,
            crops=args.crops,
        )


if __name__ == "__main__":
    main()
