import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
import re
import shutil
from pathlib import Path, PureWindowsPath
from typing import Dict, List, Optional, Tuple
from unicodedata import normalize
from urllib.parse import quote, urlparse

import numpy as np
import pymupdf as fitz
from PIL import Image
from playwright.sync_api import Page, sync_playwright

DEFAULT_SERIES_URL = "https://ichicomi.com/series/yurihime"
DEFAULT_WORKS = ["ゆるゆり", "大室家"]
DEFAULT_OUTPUT_ROOT = Path(os.environ.get("YURIHIME_OUTPUT_ROOT", r"E:\mannga\ichi"))

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}

# A4 portrait in PDF points (72 dpi)
A4_WIDTH_PT = 595.2756
A4_HEIGHT_PT = 841.8898

UI_TITLE_BLACKLIST = {
    "ログイン",
    "会員登録",
    "新規登録",
    "メニュー",
    "マイページ",
    "お知らせ",
    "検索",
    "ホーム",
    "トップ",
    "一迅プラス",
    "ichicomi",
    "login",
}
EPISODE_PART = (
    r"(?:[\s_\-‐‑–—−]*(?:\(\s*(前編|後編|前|後|上|下)\s*\)"
    r"|(前編|後編|前|後|上|下)(?=$|[\s(:、・「])))?"
)


def page_order(path: Path):
    parts = re.split(r"(\d+)", path.name.casefold())
    return [(1, int(part)) if part.isdecimal() else (0, part) for part in parts], path.name


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", name).strip()


def validate_batch_directory_name(name: str, field: str) -> None:
    if (
        not isinstance(name, str)
        or not name
        or name.endswith((" ", "."))
        or re.search(r'[\x00-\x1f\\/:*?"<>|]', name)
        or PureWindowsPath(name).is_reserved()
    ):
        raise ValueError(f"{field} 必须是合法的单级目录名，收到 {name!r}")


def extract_episode_dir_name(title: str, episode_url: Optional[str] = None) -> str:
    cleaned = re.sub(r"\s+", " ", (title or "")).strip()
    if cleaned.lower() in {t.lower() for t in UI_TITLE_BLACKLIST}:
        cleaned = ""

    if cleaned:
        # 支持小数话与前后篇，如「第12.5話」「第12話（前編）」「第12話 後編」
        m = re.search(r"第\s*(\d+(?:\.\d+)?)\s*話(?:\s*[（(]?(前編|後編|前|後|上|下)[）)]?)?", cleaned)
        if m:
            num = m.group(1)
            part = m.group(2)
            return f"{num}_{part}" if part else num

        m_ex = re.search(r"(番外編|特別編|おまけ|ep\.?\s*\d+(?:\.\d+)?)", cleaned, flags=re.IGNORECASE)
        if m_ex and len(cleaned) <= 24:
            return sanitize_filename(cleaned)

        m2 = re.search(r"(\d+(?:\.\d+)?)", cleaned)
        if m2 and len(cleaned) <= 14:
            return m2.group(1)

        if len(cleaned) <= 32:
            return sanitize_filename(cleaned)

    if episode_url:
        tail = urlparse(episode_url).path.rstrip("/").split("/")[-1]
        if tail:
            return f"ep_{sanitize_filename(tail)}"

    raise ValueError(f"无法从标题或 URL 提取有效话数目录名：title={title!r}, url={episode_url!r}")


def episode_id_from_url(url: str) -> Optional[str]:
    match = re.fullmatch(r"/episode/([A-Za-z0-9_-]+)/?", urlparse(url).path)
    return match.group(1) if match else None


def normalize_episode_title(title: str) -> str:
    return " ".join(normalize("NFKC", title).split())


def episode_number(title: str, *, exact: bool = False) -> Optional[str]:
    title = normalize_episode_title(title)
    title = re.sub(r"^(?:(?:【[^】]+】|\[[^\]]+\])\s*)+", "", title)
    match = re.fullmatch(r"(?:第\s*)?(\d+(?:\.\d+)?)(?:\s*話)?" + EPISODE_PART, title)
    if not match and not exact:
        match = re.match(r"(?:第\s*)?(\d+(?:\.\d+)?)\s*話" + EPISODE_PART, title)
    if not match:
        return None
    number, parenthesized_part, part = match.groups()
    suffix = parenthesized_part or part
    return f"{number}_{suffix}" if suffix else number


def resolve_episode_directory(work_dir: Path, title: str, url: str, *, prefer_id: bool = False) -> Path:
    legacy_name = extract_episode_dir_name(title, episode_url=url)
    episode_id = episode_id_from_url(url)
    if not episode_id:
        return work_dir / legacy_name

    id_dir = work_dir / f"ep_{episode_id}"
    if id_dir.is_dir():
        return id_dir

    number = episode_number(title)
    # 旧版可能把有分篇的章节存进不带分篇的数字目录，按来源 ID 认回旧目录。
    base_number = number.partition("_")[0] if number else None
    occupied = set()
    for name in dict.fromkeys(n for n in (legacy_name, number, base_number) if n):
        directory = work_dir / name
        for manifest in (directory / "meta.json", directory / "_incomplete" / "report.json"):
            if not manifest.is_file():
                continue
            try:
                metadata = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                occupied.add(name)
                break
            owner_url = metadata.get("episode_url") if isinstance(metadata, dict) else None
            owner = episode_id_from_url(owner_url) if isinstance(owner_url, str) else None
            if owner == episode_id:
                return directory
            if owner:
                occupied.add(name)
                break

    # 数字目录可能是早期无来源元数据的归档。同名或无话号章节使用独立 ID。
    if number and not prefer_id and number not in occupied:
        return work_dir / number
    return id_dir


def list_images(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    return sorted(
        (p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),
        key=page_order,
    )


def is_valid_image_file(img_path: Path) -> bool:
    if not img_path.is_file() or img_path.stat().st_size == 0:
        return False
    try:
        with Image.open(img_path) as im:
            im.verify()
        return True
    except Exception:
        return False


def has_viewer_ui_chrome(img_path: Path) -> Optional[str]:
    try:
        with Image.open(img_path) as im:
            a = np.asarray(im.convert("L").resize((200, 280), Image.Resampling.BILINEAR), dtype=np.float32)
    except Exception as exc:
        return f"open_err:{exc}"
    # 底部 35% 留白 + 中段阅读器深灰工具栏
    b35 = a[185:, :]
    if float(b35.min()) >= 250.0 and float(b35.mean()) >= 254.0:
        mid = a[110:185, :]
        rm = mid.mean(axis=1)
        rs = mid.std(axis=1)
        if int(np.sum((rm > 25) & (rm < 85) & (rs < 38))) >= 2:
            return "ui_bar_scroll"
    return None


def find_duplicate_frame_pairs(ordered_items: List[Tuple[int, Path]]) -> List[Tuple[int, int, int, float]]:
    sigs = []
    for idx, p in ordered_items:
        try:
            with Image.open(p) as im:
                g = im.convert("L")
                a64 = np.asarray(g.resize((64, 64), Image.Resampling.BILINEAR), dtype=np.float32)
                if float(a64.std()) < 5.0:
                    continue
                h16 = np.asarray(g.resize((16, 16), Image.Resampling.BILINEAR), dtype=np.float32)
                bits = (h16 > h16.mean()).flatten()
                sigs.append((idx, bits, a64))
        except Exception:
            continue
    dups = []
    for i in range(len(sigs)):
        for j in range(i + 1, len(sigs)):
            dist = int(np.sum(sigs[i][1] != sigs[j][1]))
            if dist <= 4:
                mae = float(np.mean(np.abs(sigs[i][2] - sigs[j][2])))
                if mae < 4.5:
                    dups.append((sigs[i][0], sigs[j][0], dist, round(mae, 2)))
    return dups


def is_valid_pdf(pdf_path: Path, expected_pages: Optional[int] = None) -> bool:
    if not pdf_path.is_file() or pdf_path.stat().st_size == 0:
        return False
    try:
        with fitz.open(str(pdf_path)) as doc:
            if len(doc) == 0:
                return False
            if expected_pages is not None and len(doc) != expected_pages:
                return False
        return True
    except Exception:
        return False


def has_archived_localization(episode_dir: Path, base_name: str) -> bool:
    yuan_imgs = list_images(episode_dir / "yuan")
    if not yuan_imgs:
        return False
    n = len(yuan_imgs)
    return is_valid_pdf(episode_dir / f"{base_name}_汉化.pdf", expected_pages=n) and is_valid_pdf(
        episode_dir / f"{base_name}_日文清晰版.pdf", expected_pages=n
    )


def generate_markdown_and_pdf(
    episode_dir: Path,
    work_name: str,
    ep_dir_name: str,
    force: bool = False,
) -> Tuple[Path, Path]:
    yuan_dir = episode_dir / "yuan"
    images = list_images(yuan_dir)
    if not images:
        raise RuntimeError(f"No images found in {yuan_dir}")

    base_name = f"{sanitize_filename(work_name)}{ep_dir_name}"
    md_path = episode_dir / f"{base_name}.md"
    pdf_path = episode_dir / f"{base_name}.pdf"

    if force or not md_path.is_file() or md_path.stat().st_size == 0:
        lines = [
            f"![第{idx}页](yuan/{quote(img_path.name)})"
            for idx, img_path in enumerate(images, start=1)
        ]
        tmp_md = md_path.with_suffix(".md.tmp")
        tmp_md.write_text("\n\n".join(lines) + "\n", encoding="utf-8")
        tmp_md.replace(md_path)

    if force or not is_valid_pdf(pdf_path, expected_pages=len(images)):
        tmp_pdf = pdf_path.with_suffix(".pdf.tmp")
        doc = fitz.open()
        try:
            for img_path in images:
                with Image.open(img_path) as im:
                    iw, ih = im.size
                page = doc.new_page(width=A4_WIDTH_PT, height=A4_HEIGHT_PT)
                scale = min(A4_WIDTH_PT / iw, A4_HEIGHT_PT / ih)
                draw_w = iw * scale
                draw_h = ih * scale
                x0 = (A4_WIDTH_PT - draw_w) / 2.0
                y0 = (A4_HEIGHT_PT - draw_h) / 2.0
                rect = fitz.Rect(x0, y0, x0 + draw_w, y0 + draw_h)
                page.insert_image(rect, filename=str(img_path))
            doc.save(str(tmp_pdf), deflate=True)
        finally:
            doc.close()
        tmp_pdf.replace(pdf_path)

    return md_path, pdf_path


def find_series_entry_urls(page: Page, series_url: str, target_works: List[str]) -> Dict[str, str]:
    page.goto(series_url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(2000)

    for _ in range(3):
        page.mouse.wheel(0, 800)
        page.wait_for_timeout(400)

    links = page.evaluate(
        """() => {
        return Array.from(document.querySelectorAll('a[href*="/episode/"]')).map(a => ({
            text: (a.innerText || '').trim().replace(/\\s+/g, ' '),
            href: a.href
        }));
    }"""
    )

    found: Dict[str, str] = {}
    for work in target_works:
        for item in links:
            if work in item["text"]:
                found[work] = item["href"]
                break
    return found


def extract_page_episode_title(page: Page, work_name: str) -> str:
    candidates = page.evaluate(
        """() => {
        const selectors = [
            '.episode-header-title',
            '[class*="episode-header"] [class*="title"]',
            '[class*="episode-title"]',
            '[data-testid*="episode-title"]',
            'header .title',
            'main h1',
            'article h1',
        ];
        const out = [];
        for (const sel of selectors) {
            for (const el of document.querySelectorAll(sel)) {
                const txt = (el.innerText || el.textContent || '').trim().replace(/\\s+/g, ' ');
                if (txt) out.push(txt);
            }
        }
        const og = document.querySelector('meta[property="og:title"]');
        if (og && og.content) out.push(og.content.trim());
        if (document.title) out.push(document.title.trim());
        return out;
    }"""
    )
    blacklist_lower = {t.lower() for t in UI_TITLE_BLACKLIST}
    for raw in candidates:
        text = raw.strip()
        if not text or text.lower() in blacklist_lower:
            continue
        # 优先取包含「第...話」或番外信息的候选
        if re.search(r"第\s*\d+(?:\.\d+)?\s*話", text):
            return text
    for raw in candidates:
        text = raw.strip()
        if not text or text.lower() in blacklist_lower:
            continue
        cleaned = text.replace(work_name, "").strip(" -|｜/・『』「」")
        if cleaned and cleaned.lower() not in blacklist_lower:
            return cleaned
    return ""


def collect_episodes_from_work_page(
    page: Page,
    entry_url: str,
    scan_all_tabs: bool = False,
) -> List[Dict]:
    page.goto(entry_url, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_selector("#series-contents", timeout=30000)
    page.wait_for_timeout(1500)
    loaded = False
    for step in range(20):
        page.evaluate(
            """(step) => {
            const el = document.querySelector('#series-contents') || document.querySelector('.series-information');
            if (el) el.scrollIntoView({behavior: 'instant', block: 'center'});
            window.scrollBy(0, step % 2 === 0 ? 300 : -200);
        }""",
            step,
        )
        page.wait_for_timeout(800)
        if page.locator("#series-contents li h4").count() > 0:
            loaded = True
            break
    if not loaded:
        raise RuntimeError(f"Episode list did not render on {entry_url}")
    page.wait_for_timeout(800)

    episodes: List[Dict] = []
    seen_ids = set()

    def extract_current_tab():
        for _ in range(30):
            more_btn = page.locator("#series-contents button", has_text="もっと見る")
            if more_btn.count() > 0 and more_btn.first.is_visible():
                prev_cnt = page.locator("#series-contents li h4").count()
                try:
                    more_btn.first.click()
                    page.wait_for_timeout(500)
                    if page.locator("#series-contents li h4").count() == prev_cnt:
                        page.wait_for_timeout(400)
                except Exception:
                    break
            else:
                break

        items = page.evaluate(
            """(currentUrl) => {
            const root = document.querySelector('#series-contents');
            if (!root) return [];
            const lis = Array.from(root.querySelectorAll('li'));
            const out = [];
            for (const li of lis) {
                const h4 = li.querySelector('h4');
                if (!h4) continue;
                const title = (h4.innerText || '').trim();
                const dateEl = li.querySelector('time');
                const dateText = dateEl ? (dateEl.innerText || '').trim() : '';
                const a = li.closest('a[href*="/episode/"]') || li.querySelector('a[href*="/episode/"]');
                const href = (a && a.href) || (li.className.includes('current-readable-product') ? currentUrl : '');
                const isFree = !!li.querySelector('[class*="is-free"]') || /無料/.test(li.innerText || '');
                const priceEl = li.querySelector('[class*="price"]');
                const priceText = priceEl ? (priceEl.innerText || '').trim() : '';
                out.push({title, dateText, href, isFree, priceText});
            }
            return out;
        }""",
            page.url,
        )
        for it in items:
            episode_id = episode_id_from_url(it["href"])
            if not episode_id or episode_id in seen_ids:
                continue
            seen_ids.add(episode_id)
            episodes.append(it)

    extract_current_tab()

    tabs = page.locator('#series-contents [role="tab"]')
    tab_count = tabs.count()
    target_indices = range(tab_count) if scan_all_tabs else ([0] if tab_count > 0 else [])
    for i in target_indices:
        try:
            if tabs.nth(i).get_attribute("aria-selected") == "true":
                continue
            tabs.nth(i).click()
            page.wait_for_timeout(1200)
            extract_current_tab()
        except Exception:
            continue

    return episodes


def inspect_viewer_expected_pages(page: Page) -> Dict:
    return page.evaluate(
        """() => {
        const viewer = document.querySelector('.js-viewer-content');
        if (!viewer) {
            return {
                totalChildren: 0,
                pageIndices: [],
                readerTotal: null,
                officialMainCount: null,
                epPagesTotal: 0,
            };
        }
        const children = Array.from(viewer.children);
        let officialMainIndices = [];
        let officialMainCount = null;
        let epPagesTotal = 0;

        const epScript = document.querySelector('#episode-json');
        if (epScript && epScript.dataset && epScript.dataset.value) {
            try {
                const parsed = JSON.parse(epScript.dataset.value);
                const pages = parsed?.readableProduct?.pageStructure?.pages || [];
                epPagesTotal = pages.length;
                if (pages.length > 0) {
                    pages.forEach((p, idx) => {
                        if (p && p.type === 'main') {
                            officialMainIndices.push(idx);
                        }
                    });
                    if (officialMainIndices.length > 0) {
                        officialMainCount = officialMainIndices.length;
                    }
                }
            } catch (e) {}
        }

        let pageIndices = [];
        if (officialMainCount !== null && epPagesTotal === children.length) {
            pageIndices = officialMainIndices.filter(idx => {
                const el = children[idx];
                if (!el) return false;
                const cls = el.className || '';
                if (cls.includes('hide') || cls.includes('back-matter-area')) return false;
                if (el.querySelector('img[src*="link-slot-series"]')) return false;
                return true;
            });
        } else {
            children.forEach((el, idx) => {
                const cls = el.className || '';
                if (cls.includes('hide') || cls.includes('back-matter-area')) return;
                if (el.querySelector('img[src*="link-slot-series"]')) return;
                if (el.tagName === 'P' || el.querySelector('canvas.js-page-image')) {
                    pageIndices.push(idx);
                }
            });
        }

        // 尝试从阅读器页码指示器或滑块读取总页数
        let readerTotal = null;
        const rangeInput = document.querySelector('input[type="range"][max]');
        if (rangeInput) {
            const maxVal = parseInt(rangeInput.getAttribute('max') || '', 10);
            if (!Number.isNaN(maxVal) && maxVal > 0) readerTotal = maxVal;
        }
        if (readerTotal === null) {
            const pageTextEls = document.querySelectorAll(
                '[class*="page-number"], [class*="page-count"], [data-testid*="page"]'
            );
            for (const el of pageTextEls) {
                const txt = (el.innerText || el.textContent || '').trim();
                const m = txt.match(/(\\d+)\\s*\\/\\s*(\\d+)/);
                if (m) {
                    const tot = parseInt(m[2], 10);
                    if (!Number.isNaN(tot) && tot > 0) {
                        readerTotal = tot;
                        break;
                    }
                }
            }
        }
        return {
            totalChildren: children.length,
            pageIndices,
            readerTotal,
            officialMainCount,
            epPagesTotal,
        };
    }"""
    )


def canvas_paint_state(page: Page, idx: int) -> str:
    """
    返回画布状态：
    - 'ink'：网格采样检测到非纯白墨迹像素，确认为已绘制漫画页
    - 'white_opaque'：画布非空且已填满不透明白底但采样点全白（可能仍在解码或确为空白页）
    - 'tainted'：跨域无法 readPixels，但尺寸有效
    - 'not_ready'：画布缺失、尺寸为 0 或未绘制
    """
    return page.evaluate(
        """(idx) => {
        const viewer = document.querySelector('.js-viewer-content');
        if (!viewer) return 'not_ready';
        const el = viewer.children[idx];
        if (!el) return 'not_ready';
        const loading = el.querySelector('[class*="loading"], [class*="spinner"]');
        if (loading && loading.offsetParent !== null) return 'not_ready';
        const canvas = el.querySelector('canvas.js-page-image');
        if (!canvas || canvas.width < 100 || canvas.height < 100) return 'not_ready';
        try {
            const ctx = canvas.getContext('2d');
            if (!ctx) return 'tainted';
            const w = canvas.width;
            const h = canvas.height;
            let opaqueCount = 0;
            const grid = 7;
            for (let gx = 1; gx <= grid; gx++) {
                for (let gy = 1; gy <= grid; gy++) {
                    const x = Math.floor((w * gx) / (grid + 1));
                    const y = Math.floor((h * gy) / (grid + 1));
                    const d = ctx.getImageData(x, y, 1, 1).data;
                    if (d[3] > 0) {
                        opaqueCount++;
                        if (d[0] < 248 || d[1] < 248 || d[2] < 248) {
                            return 'ink';
                        }
                    }
                }
            }
            if (opaqueCount >= grid * grid) {
                return 'white_opaque';
            }
            return 'not_ready';
        } catch (e) {
            const r = canvas.getBoundingClientRect();
            return (r.width > 100 && r.height > 100) ? 'tainted' : 'not_ready';
        }
    }""",
        idx,
    )


def wait_canvas_ready(page: Page, idx: int, max_polls: int = 50, poll_ms: int = 200) -> bool:
    white_streak = 0
    for _ in range(max_polls):
        state = canvas_paint_state(page, idx)
        if state in ("ink", "tainted"):
            return True
        if state == "white_opaque":
            white_streak += 1
            # 连续 10 次（约 2 秒）全白不透明且无 loading 才作为有效白页放行，避免刚初始化白底误判
            if white_streak >= 10:
                return True
        else:
            white_streak = 0
        page.wait_for_timeout(poll_ms)
    return False


def capture_episode_pages(
    page: Page,
    episode_url: str,
    ep_dir: Path,
    work_name: str,
    ep_dir_name: str,
    ep_title: str,
    max_retry_passes: int = 3,
) -> Dict:
    ep_dir.mkdir(parents=True, exist_ok=True)
    staging_dir = ep_dir / "_yuan_staging"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    page.goto(episode_url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_selector(".js-viewer-content canvas.js-page-image", timeout=45000)
    page.wait_for_timeout(1500)

    expand_btn = page.locator('[data-testid="controller-button-expand"]')
    if expand_btn.count() > 0 and expand_btn.first.is_visible():
        expand_btn.first.click()
        page.wait_for_timeout(1000)

    # 消除首页导航提示浮层
    page.keyboard.press("ArrowLeft")
    page.wait_for_timeout(600)
    page.keyboard.press("ArrowRight")
    page.wait_for_timeout(800)

    viewer_info = inspect_viewer_expected_pages(page)
    expected_indices: List[int] = list(viewer_info["pageIndices"])
    reader_total: Optional[int] = viewer_info["readerTotal"]
    official_main_pages: Optional[int] = viewer_info.get("officialMainCount")
    total_children = viewer_info["totalChildren"]
    strict_indices = official_main_pages is not None and len(expected_indices) == official_main_pages

    captured_indices: Dict[int, Path] = {}
    max_steps = max(
        total_children + 15,
        len(expected_indices) + 15,
        (official_main_pages or 0) + 15,
        60,
    )

    def get_stable_canvas_clip(idx: int, max_checks: int = 10) -> Optional[Dict[str, float]]:
        prev = None
        for _ in range(max_checks):
            rect = page.evaluate(
                """(idx) => {
                const viewer = document.querySelector('.js-viewer-content');
                if (!viewer) return null;
                const el = viewer.children[idx];
                if (!el) return null;
                const c = el.querySelector('canvas.js-page-image');
                if (!c || c.width < 100 || c.height < 100) return null;
                const r = c.getBoundingClientRect();
                return {
                    left: r.left, top: r.top, right: r.right, bottom: r.bottom,
                    width: r.width, height: r.height,
                    vw: window.innerWidth, vh: window.innerHeight,
                };
            }""",
                idx,
            )
            if not rect:
                page.wait_for_timeout(150)
                prev = None
                continue
            in_view = (
                rect["width"] > 100
                and rect["height"] > 100
                and rect["left"] >= -4
                and rect["right"] <= rect["vw"] + 4
                and rect["top"] >= -4
                and rect["bottom"] <= rect["vh"] + 4
            )
            if not in_view:
                return None
            if (
                prev is not None
                and abs(rect["left"] - prev["left"]) < 1.5
                and abs(rect["top"] - prev["top"]) < 1.5
                and abs(rect["width"] - prev["width"]) < 1.5
                and abs(rect["height"] - prev["height"]) < 1.5
            ):
                x = max(0.0, float(rect["left"]))
                y = max(0.0, float(rect["top"]))
                w = min(float(rect["vw"]) - x, float(rect["right"]) - x)
                h = min(float(rect["vh"]) - y, float(rect["bottom"]) - y)
                if w > 100 and h > 100:
                    return {"x": x, "y": y, "width": w, "height": h}
                return None
            prev = rect
            page.wait_for_timeout(150)
        return None

    def scan_visible(only_missing: bool = False) -> None:
        if strict_indices:
            candidates = page.evaluate(
                """(targetIndices) => {
                const viewer = document.querySelector('.js-viewer-content');
                if (!viewer) return [];
                const vw = window.innerWidth;
                const out = [];
                for (const idx of targetIndices) {
                    const el = viewer.children[idx];
                    if (!el) continue;
                    const cls = el.className || '';
                    if (cls.includes('hide') || cls.includes('back-matter-area')) continue;
                    const r = el.getBoundingClientRect();
                    const cx = (r.left + r.right) / 2.0;
                    if (r.width > 50 && r.height > 50 && cx >= 0 && cx <= vw) {
                        out.push(idx);
                    }
                }
                return out;
            }""",
                expected_indices,
            )
        else:
            candidates = page.evaluate(
                """() => {
                const viewer = document.querySelector('.js-viewer-content');
                if (!viewer) return [];
                const vw = window.innerWidth;
                const out = [];
                Array.from(viewer.children).forEach((el, idx) => {
                    const cls = el.className || '';
                    if (cls.includes('hide') || cls.includes('back-matter-area')) return;
                    if (el.querySelector('img[src*="link-slot-series"]')) return;
                    const target = el.querySelector('canvas.js-page-image') || (el.tagName === 'P' ? el : null);
                    if (!target) return;
                    const r = target.getBoundingClientRect();
                    const cx = (r.left + r.right) / 2.0;
                    if (r.width > 50 && r.height > 50 && cx >= 0 && cx <= vw) {
                        out.push(idx);
                    }
                });
                return out;
            }"""
            )
        for idx in sorted(candidates):
            if not strict_indices and idx not in expected_indices:
                expected_indices.append(idx)
                expected_indices.sort()
            if idx in captured_indices:
                continue
            if not wait_canvas_ready(page, idx):
                print(f"[WARN] canvas idx={idx} 未就绪，记入待重试", flush=True)
                continue
            clip = get_stable_canvas_clip(idx)
            if not clip:
                continue
            tmp_path = staging_dir / f"_tmp_{idx:04d}.png"
            try:
                page.screenshot(path=str(tmp_path), clip=clip, timeout=15000)
            except Exception as exc:
                print(f"[WARN] screenshot idx={idx} failed: {exc}", flush=True)
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                continue
            if not is_valid_image_file(tmp_path):
                print(f"[WARN] invalid PNG idx={idx}, removing for retry", flush=True)
                tmp_path.unlink(missing_ok=True)
                continue
            ui_err = has_viewer_ui_chrome(tmp_path)
            if ui_err:
                print(f"[WARN] viewer UI chrome ({ui_err}) idx={idx}, removing for retry", flush=True)
                tmp_path.unlink(missing_ok=True)
                continue
            captured_indices[idx] = tmp_path

    def at_back_matter() -> bool:
        return page.evaluate(
            """() => {
            const bm = document.querySelector('.js-viewer-content .back-matter-area');
            if (!bm) return false;
            const r = bm.getBoundingClientRect();
            return r.width > 0 && r.right > 0 && r.left < window.innerWidth;
        }"""
        )

    def get_range_pos() -> Tuple[Optional[int], Optional[int]]:
        res = page.evaluate(
            """() => {
            const r = document.querySelector('input[type="range"][max]');
            if (!r) return [null, null];
            return [parseInt(r.value || '', 10), parseInt(r.getAttribute('max') || '', 10)];
        }"""
        )
        return res[0], res[1]

    # 第一轮从前向后翻页截取
    stuck_end = 0
    for _ in range(max_steps):
        scan_visible()
        if strict_indices and len(captured_indices) == official_main_pages:
            break
        if at_back_matter():
            page.wait_for_timeout(500)
            scan_visible()
            break
        rv, rmax = get_range_pos()
        if rv is not None and rmax is not None and rv >= rmax:
            stuck_end += 1
            if stuck_end >= 2:
                scan_visible()
                break
        else:
            stuck_end = 0
        page.keyboard.press("ArrowLeft")
        page.wait_for_timeout(550)
    scan_visible()

    # 若存在遗漏画布索引，执行往返补抓重试
    for retry_pass in range(1, max_retry_passes + 1):
        missing = [i for i in expected_indices if i not in captured_indices]
        if not missing:
            break
        direction = "ArrowRight" if retry_pass % 2 == 1 else "ArrowLeft"
        print(
            f"[RETRY {retry_pass}/{max_retry_passes}] 缺失画布索引 {missing}，按 {direction} 补扫",
            flush=True,
        )
        for _ in range(max_steps):
            scan_visible(only_missing=True)
            if all(i in captured_indices for i in expected_indices):
                break
            page.keyboard.press(direction)
            page.wait_for_timeout(600)
        scan_visible(only_missing=True)

    # 二次核验已捕获图片完整性与像素门禁
    ui_chrome_errors: List[Tuple[int, str]] = []
    for idx in list(captured_indices.keys()):
        if not is_valid_image_file(captured_indices[idx]):
            captured_indices[idx].unlink(missing_ok=True)
            del captured_indices[idx]
            continue
        ui_err = has_viewer_ui_chrome(captured_indices[idx])
        if ui_err:
            ui_chrome_errors.append((idx, ui_err))
            captured_indices[idx].unlink(missing_ok=True)
            del captured_indices[idx]

    missing_final = [i for i in expected_indices if i not in captured_indices]
    ordered_idx = sorted(captured_indices.keys())
    dup_pairs = find_duplicate_frame_pairs([(idx, captured_indices[idx]) for idx in ordered_idx])
    captured_count = len(ordered_idx)
    expected_canvas_count = len(expected_indices)

    official_mismatch = (
        official_main_pages is not None
        and official_main_pages > 0
        and captured_count != official_main_pages
    )
    reader_mismatch = (
        official_main_pages is None
        and reader_total is not None
        and reader_total > 0
        and expected_canvas_count > 0
        and abs(reader_total - expected_canvas_count) <= 4
        and captured_count < reader_total
    )
    is_complete = (
        captured_count > 0
        and not missing_final
        and not official_mismatch
        and not reader_mismatch
        and not ui_chrome_errors
        and not dup_pairs
    )

    if not is_complete:
        incomplete_dir = ep_dir / "_incomplete"
        if incomplete_dir.exists():
            shutil.rmtree(incomplete_dir)
        incomplete_dir.mkdir(parents=True, exist_ok=True)
        pad = max(2, len(str(max(captured_count, expected_canvas_count, official_main_pages or 1, 1))))
        for num, idx in enumerate(ordered_idx, start=1):
            captured_indices[idx].replace(incomplete_dir / f"{num:0{pad}d}.png")
        shutil.rmtree(staging_dir, ignore_errors=True)
        report = {
            "work_name": work_name,
            "episode_dir_name": ep_dir_name,
            "episode_title": ep_title,
            "episode_url": episode_url,
            "captured_pages": captured_count,
            "expected_canvas_count": expected_canvas_count,
            "official_main_pages": official_main_pages,
            "reader_total_pages": reader_total,
            "missing_indices": missing_final,
            "official_mismatch": official_mismatch,
            "reader_mismatch": reader_mismatch,
            "ui_chrome_errors": ui_chrome_errors,
            "dup_pairs": dup_pairs,
            "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        }
        (incomplete_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        return {"status": "incomplete", **report}

    # 校验通过：整理至 staging 最终文件名再原子替换 yuan/
    pad = max(2, len(str(captured_count)))
    final_names: List[str] = []
    for num, idx in enumerate(ordered_idx, start=1):
        fname = f"{num:0{pad}d}.png"
        captured_indices[idx].replace(staging_dir / fname)
        final_names.append(fname)

    yuan_dir = ep_dir / "yuan"
    backup_dir = ep_dir / "_yuan_old_backup"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    if yuan_dir.exists():
        yuan_dir.replace(backup_dir)
    try:
        staging_dir.replace(yuan_dir)
    except Exception:
        if backup_dir.exists() and not yuan_dir.exists():
            backup_dir.replace(yuan_dir)
        raise
    else:
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)

    # 若之前有遗留 _incomplete，成功后清理
    incomplete_dir = ep_dir / "_incomplete"
    if incomplete_dir.exists():
        shutil.rmtree(incomplete_dir, ignore_errors=True)

    meta = {
        "work_name": work_name,
        "episode_dir_name": ep_dir_name,
        "episode_title": ep_title,
        "episode_url": episode_url,
        "page_count": captured_count,
        "expected_canvas_count": expected_canvas_count,
        "official_main_pages": official_main_pages,
        "reader_total_pages": reader_total,
        "page_files": final_names,
        "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
    }
    meta_tmp = ep_dir / "meta.json.tmp"
    meta_tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    meta_tmp.replace(ep_dir / "meta.json")
    return {"status": "ok", **meta}


def yuan_is_ready(ep_dir: Path) -> bool:
    imgs = list_images(ep_dir / "yuan")
    if not imgs:
        return False
    meta_path = ep_dir / "meta.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        if not isinstance(meta, dict):
            return False
        expected = meta.get("page_count")
        if isinstance(expected, int) and expected > 0 and len(imgs) != expected:
            return False
        official = meta.get("official_main_pages")
        if isinstance(official, int) and official > 0 and len(imgs) != official:
            return False
    return True


def raw_export_is_ready(ep_dir: Path, base_name: str) -> bool:
    imgs = list_images(ep_dir / "yuan")
    md_path = ep_dir / f"{base_name}.md"
    return (
        bool(imgs)
        and md_path.is_file()
        and md_path.stat().st_size > 0
        and is_valid_pdf(ep_dir / f"{base_name}.pdf", expected_pages=len(imgs))
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch free manga pages from ichicomi.com with page-count verification and atomic writes."
    )
    parser.add_argument("--series-url", default=DEFAULT_SERIES_URL, help="Series or listing URL on ichicomi.com")
    parser.add_argument("--works", nargs="*", default=DEFAULT_WORKS, help="Target work titles")
    parser.add_argument("--episode", default=None, help="Exact episode number or title to fetch from a series")
    parser.add_argument("--episode-url", default=None, help="Direct episode URL to fetch")
    parser.add_argument(
        "--batch-json",
        default=None,
        help="JSON list of {work_name, episode_url, episode_dir_name?, episode_title?} to fetch (skips ready yuan/ unless --force)",
    )
    parser.add_argument("--output-root", default=str(DEFAULT_OUTPUT_ROOT), help="Root output directory")
    parser.add_argument("--scan-all-tabs", action="store_true", help="Scan all pagination tabs in episode list")
    parser.add_argument("--export-raw", action="store_true", help="Export original Markdown and A4 PDF alongside yuan/")
    parser.add_argument("--max-retries", type=int, default=3, help="Extra sweep passes when canvas pages are missed")
    parser.add_argument("--dry-run", action="store_true", help="Preview episode actions without writing output")
    parser.add_argument("--force", action="store_true", help="Force re-capture and overwrite existing yuan images and raw MD/PDF across all modes")
    parser.add_argument("--fail-on-incomplete", action="store_true", help="Exit with code 2 if any episode is incomplete or fails")
    args = parser.parse_args()

    output_root = Path(args.output_root)
    summary = {"captured": [], "skipped": [], "incomplete": [], "failed": []}

    def batch_target(item: Dict) -> Tuple[str, str, str, Path]:
        work_name = item["work_name"]
        url = item["episode_url"]
        title = item.get("episode_title") or ""
        work_dir_name = sanitize_filename(work_name)
        validate_batch_directory_name(work_dir_name, "work_name")
        work_dir = output_root / work_dir_name
        directory_name = item.get("episode_dir_name")
        if directory_name is None:
            directory = resolve_episode_directory(work_dir, title, url)
        else:
            validate_batch_directory_name(directory_name, "episode_dir_name")
            directory = work_dir / directory_name

        resolved_work_dir = output_root.resolve() / work_dir_name
        if work_dir.resolve() != resolved_work_dir or directory.resolve() != resolved_work_dir / directory.name:
            raise ValueError(f"章节目录必须位于作品目录内，收到 {directory}")
        return work_name, url, title, directory

    if args.batch_json:
        batch_items = json.loads(Path(args.batch_json).read_text(encoding="utf-8"))
        for index, item in enumerate(batch_items, start=1):
            try:
                work_name, url, _, ep_dir = batch_target(item)
            except (ValueError, OSError) as exc:
                parser.error(f"--batch-json 第 {index} 项目录无效，{exc}")
            if args.dry_run:
                base_name = f"{sanitize_filename(work_name)}{ep_dir.name}"
                if not args.force and has_archived_localization(ep_dir, base_name):
                    status = "SKIP_ARCHIVED"
                else:
                    has_yuan = yuan_is_ready(ep_dir)
                    raw_ready = (not args.export_raw) or raw_export_is_ready(ep_dir, base_name)
                    if has_yuan and raw_ready and not args.force:
                        status = "SKIP_EXISTS"
                    elif has_yuan and not args.force:
                        status = "NEED_EXPORT_RAW"
                    else:
                        status = "NEED_CAPTURE"
                print(f"[DRY_RUN] {work_name}/{ep_dir.name} ({status}) url={url}", flush=True)
        if args.dry_run:
            return

    with sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=p.chromium.executable_path,
            headless=True,
        )
        context = browser.new_context(
            viewport={"width": 1920, "height": 1200},
            device_scale_factor=2,
        )
        page = context.new_page()

        try:
            if args.batch_json:
                total_batch = len(batch_items)
                for b_idx, item in enumerate(batch_items, start=1):
                    work_name, ep_url, ep_title, ep_dir = batch_target(item)
                    ep_dir_name = ep_dir.name
                    base_name = f"{sanitize_filename(work_name)}{ep_dir_name}"
                    print(
                        f"\n[BATCH {b_idx}/{total_batch}] {work_name}/{ep_dir_name} ({ep_title}) -> {ep_url}",
                        flush=True,
                    )
                    if not args.force and has_archived_localization(ep_dir, base_name):
                        print(f"[SKIP_ARCHIVED] {work_name}/{ep_dir_name}", flush=True)
                        summary["skipped"].append(f"{work_name}/{ep_dir_name}")
                        continue

                    has_yuan = yuan_is_ready(ep_dir)
                    raw_ready = (not args.export_raw) or raw_export_is_ready(ep_dir, base_name)
                    if has_yuan and raw_ready and not args.force:
                        print(f"[SKIP_EXISTS] {work_name}/{ep_dir_name} -> {ep_dir}", flush=True)
                        summary["skipped"].append(f"{work_name}/{ep_dir_name}")
                        continue

                    try:
                        if not has_yuan or args.force:
                            res = capture_episode_pages(
                                page,
                                ep_url,
                                ep_dir,
                                work_name,
                                ep_dir_name,
                                ep_title,
                                max_retry_passes=args.max_retries,
                            )
                            if res["status"] != "ok":
                                print(
                                    f"[INCOMPLETE] {work_name}/{ep_dir_name} captured={res['captured_pages']}/"
                                    f"{res.get('official_main_pages') or res['expected_canvas_count']} -> {ep_dir / '_incomplete'}",
                                    flush=True,
                                )
                                summary["incomplete"].append(f"{work_name}/{ep_dir_name}")
                                continue
                            print(
                                f"[CAPTURED] {work_name}/{ep_dir_name} pages={res['page_count']}/{res.get('official_main_pages')}",
                                flush=True,
                            )
                            summary["captured"].append(f"{work_name}/{ep_dir_name}")
                        else:
                            print(f"[REUSE_YUAN] {work_name}/{ep_dir_name}", flush=True)

                        if args.export_raw:
                            md_out, pdf_out = generate_markdown_and_pdf(ep_dir, work_name, ep_dir_name, force=args.force)
                            print(f"[EXPORT_RAW] md={md_out}, pdf={pdf_out}", flush=True)
                    except Exception as exc:
                        print(f"[ERROR] {work_name}/{ep_dir_name}: {exc}", flush=True)
                        summary["failed"].append(f"{work_name}/{ep_dir_name}: {exc}")

            elif args.episode_url:
                if not args.works:
                    raise RuntimeError("Please pass --works <work_name> when using --episode-url")
                work_name = args.works[0]
                try:
                    page.goto(args.episode_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                    if page.locator(".js-viewer-content").count() == 0:
                        print(f"[SKIP_PAID_OR_LOCKED] {work_name} ({args.episode_url}) viewer unavailable", flush=True)
                        return

                    detected_title = extract_page_episode_title(page, work_name)
                    ep_title = args.episode or detected_title
                    directory_title = ep_title.rsplit(" / ", 1)[-1] if not args.episode else ep_title
                    ep_dir = resolve_episode_directory(
                        output_root / sanitize_filename(work_name), directory_title, args.episode_url,
                    )
                    ep_dir_name = ep_dir.name
                    base_name = f"{sanitize_filename(work_name)}{ep_dir_name}"
                    print(
                        f"[TARGET] {work_name} / {ep_dir_name} (title={ep_title!r}, url={args.episode_url})",
                        flush=True,
                    )

                    if not args.force and has_archived_localization(ep_dir, base_name):
                        print(f"[SKIP_ARCHIVED] {work_name} {ep_dir_name} -> {ep_dir}", flush=True)
                        summary["skipped"].append(f"{work_name}/{ep_dir_name}")
                        return

                    if args.dry_run:
                        status = "READY_YUAN" if yuan_is_ready(ep_dir) else "NEED_CAPTURE"
                        print(f"[DRY_RUN] {work_name} {ep_dir_name} ({status})", flush=True)
                        return

                    if args.force or not yuan_is_ready(ep_dir):
                        res = capture_episode_pages(
                            page,
                            args.episode_url,
                            ep_dir,
                            work_name,
                            ep_dir_name,
                            ep_title,
                            max_retry_passes=args.max_retries,
                        )
                        if res["status"] != "ok":
                            print(
                                f"[INCOMPLETE] {work_name}/{ep_dir_name} captured={res['captured_pages']}/"
                                f"{res['expected_canvas_count']} reader={res['reader_total_pages']} -> {ep_dir / '_incomplete'}",
                                flush=True,
                            )
                            summary["incomplete"].append(f"{work_name}/{ep_dir_name}")
                        else:
                            print(f"[CAPTURED] {work_name}/{ep_dir_name} pages={res['page_count']}", flush=True)
                            summary["captured"].append(f"{work_name}/{ep_dir_name}")

                    if args.export_raw and not summary["incomplete"]:
                        md_path, pdf_path = generate_markdown_and_pdf(ep_dir, work_name, ep_dir_name, force=args.force)
                        print(f"[EXPORT_RAW] md={md_path}, pdf={pdf_path}", flush=True)
                except Exception as exc:
                    if not args.fail_on_incomplete:
                        raise
                    failure = f"{work_name} ({args.episode_url}): {exc}"
                    print(f"[ERROR] {failure}", flush=True)
                    summary["failed"].append(failure)
            else:
                requested_title = normalize_episode_title(args.episode) if args.episode else None
                requested_number = episode_number(requested_title, exact=True) if requested_title else None
                entry_map = find_series_entry_urls(page, args.series_url, args.works)
                print(f"[SERIES_ENTRIES] {entry_map}", flush=True)
                for w in args.works:
                    if w not in entry_map:
                        print(f"[NOT_FOUND_ON_SERIES_PAGE] {w} on {args.series_url}", flush=True)

                for work_name, entry_url in entry_map.items():
                    episodes = collect_episodes_from_work_page(
                        page,
                        entry_url,
                        scan_all_tabs=args.scan_all_tabs or bool(args.episode),
                    )
                    print(f"\n=== {work_name} (scanned {len(episodes)} episodes) ===", flush=True)
                    number_counts = Counter(episode_number(ep["title"]) for ep in episodes)
                    work_dir = output_root / sanitize_filename(work_name)

                    for ep in episodes:
                        ep_title = ep["title"]
                        number = episode_number(ep_title)

                        if requested_number is not None and number != requested_number:
                            continue
                        if requested_title and requested_number is None and normalize_episode_title(ep_title) != requested_title:
                            continue

                        if not ep["isFree"]:
                            if args.episode:
                                print(f"[SKIP_PAID] {work_name} {ep_title} requires {ep['priceText'] or 'payment'}", flush=True)
                            continue

                        ep_dir = resolve_episode_directory(
                            work_dir, ep_title, ep["href"], prefer_id=number_counts[number] > 1,
                        )
                        ep_dir_name = ep_dir.name
                        base_name = f"{sanitize_filename(work_name)}{ep_dir_name}"

                        if not args.force and has_archived_localization(ep_dir, base_name):
                            print(f"[SKIP_ARCHIVED] {work_name} {ep_title} -> {ep_dir}", flush=True)
                            summary["skipped"].append(f"{work_name}/{ep_dir_name}")
                            continue

                        has_yuan = yuan_is_ready(ep_dir)
                        raw_ready = (not args.export_raw) or raw_export_is_ready(ep_dir, base_name)

                        if has_yuan and raw_ready and not args.force:
                            print(f"[SKIP_EXISTS] {work_name} {ep_title} -> {ep_dir}", flush=True)
                            summary["skipped"].append(f"{work_name}/{ep_dir_name}")
                            continue

                        if args.dry_run:
                            status = "NEED_EXPORT_RAW" if has_yuan else "NEED_CAPTURE"
                            print(f"[DRY_RUN] {work_name} {ep_title} ({status}) url={ep['href']}", flush=True)
                            continue

                        try:
                            if not has_yuan or args.force:
                                print(f"[CAPTURING] {work_name} {ep_title} -> {ep_dir / 'yuan'}", flush=True)
                                res = capture_episode_pages(
                                    page,
                                    ep["href"],
                                    ep_dir,
                                    work_name,
                                    ep_dir_name,
                                    ep_title,
                                    max_retry_passes=args.max_retries,
                                )
                                if res["status"] != "ok":
                                    print(
                                        f"[INCOMPLETE] {work_name}/{ep_dir_name} captured={res['captured_pages']}/"
                                        f"{res.get('official_main_pages') or res['expected_canvas_count']} reader={res['reader_total_pages']} -> {ep_dir / '_incomplete'}",
                                        flush=True,
                                    )
                                    summary["incomplete"].append(f"{work_name}/{ep_dir_name}")
                                    continue
                                print(f"[CAPTURED] {work_name}/{ep_dir_name} pages={res['page_count']}", flush=True)
                                summary["captured"].append(f"{work_name}/{ep_dir_name}")
                            else:
                                print(f"[REUSE_YUAN] {work_name} {ep_title}", flush=True)

                            if args.export_raw:
                                md_out, pdf_out = generate_markdown_and_pdf(ep_dir, work_name, ep_dir_name, force=args.force)
                                print(f"[EXPORT_RAW] md={md_out}, pdf={pdf_out}", flush=True)
                        except Exception as exc:
                            print(f"[ERROR] {work_name}/{ep_dir_name}: {exc}", flush=True)
                            summary["failed"].append(f"{work_name}/{ep_dir_name}: {exc}")
                            continue
        finally:
            context.close()
            browser.close()

    print(
        f"\n[SUMMARY] captured={len(summary['captured'])}, skipped={len(summary['skipped'])}, "
        f"incomplete={len(summary['incomplete'])}, failed={len(summary['failed'])}",
        flush=True,
    )
    if summary["incomplete"]:
        print("[SUMMARY_INCOMPLETE]", ", ".join(summary["incomplete"]), flush=True)
    if summary["failed"]:
        print("[SUMMARY_FAILED]", " | ".join(summary["failed"]), flush=True)
    if args.fail_on_incomplete and (summary["incomplete"] or summary["failed"]):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
