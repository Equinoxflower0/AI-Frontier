"""
render_project_pages.py — 项目详情页生成器（v5.2）

用户反馈：玩法卡片只能「立即打开」跳到 GitHub，装完之后不知道怎么用。
本模块为 38 条玩法各生成一个站内详情页 projects/<slug>.html，包含：

  1. 项目概述       —— 中文摘要 + README 原文简介（不编造）
  2. 效果展示       —— README 里的 demo / screenshot 图片，下载到 assets/projects/
                       本地引用 + 署名；没有截图时诚实说明，不硬凑
  3. 装完之后怎么用 —— 明确区分「安装命令（卡片 Quick Start）」与
                       「运行命令（README Usage 章节）」；抓不到就不写，
                       绝不由模型编造

设计约束：
  - 零 LLM token，全部规则拼装（与 generate_tutorials.py 一致）
  - 素材抓取走 curl 子进程（本机 Python urllib 走代理不稳定），并发 6 线程
  - 成功结果缓存到 scripts/data/project_assets.json；失败不缓存，
    明早 CI 会自动补抓（自愈）
  - 图片本地化，保持「全站无外链图片」的既有约定；单张限 800KB / GIF 1.2MB

用法：
  python scripts/render_project_pages.py              # 生成/增量更新
  python scripts/render_project_pages.py --refresh    # 忽略缓存重新抓 README
"""

import argparse
import hashlib
import html
import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _utf8  # noqa: F401  —— 强制 UTF-8 输出，防止 GBK 控制台崩溃
from content_quality import safe_filename
from fetch_github_trending import RAW, CODE_BLOCK_RE, _clean_command_block, _PLACEHOLDER_RE

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "scripts" / "data"
CACHE_FILE = DATA / "project_assets.json"
OUT_DIR = ROOT / "projects"
IMG_DIR = ROOT / "assets" / "projects"
PLAY_DATA = DATA / "scored_play.json"
TUT_CACHE = DATA / "tutorials_cache.json"

MAX_IMAGES_PER_PROJECT = 2
MAX_IMAGES_TOTAL = 46
IMG_LIMIT = 800 * 1024
GIF_LIMIT = 2 * 1024 * 1024   # README 里的 demo.gif 常 1~2MB，太严会让效果展示全空
WORKERS = 6

BADGE_RE = re.compile(
    r"shields\.io|badge\.svg|trendshift|actions/workflows/.+/badge|"
    r"star-history|visitor-badge|buymeacoffee|opencollective|sponsor|"
    r"/(?:icon|logo|favicon)\.(?:svg|png|jpg)|api\.netlify\.com|"
    r"img\.shields|badgen\.net|coveralls|codecov|github\.com/.+/actions",
    re.I,
)
STRONG_IMG_RE = re.compile(
    r"demo|screenshot|preview|example|showcase|界面|截图|演示|效果|示例|overview|gif",
    re.I,
)
IMG_MD_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)")
IMG_HTML_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)
DOC_LINE_RE = re.compile(r"^\s*(?:[|>#*\-]|\d+\.|<!--|<p|</p|\[!\[)", re.I)
USAGE_HEADING_RE = re.compile(
    r"^#{1,4}\s*(?:\d+[\.、]\s*)?(usage|how to (?:run|use)|getting started|"
    r"quick ?start|running|run|start|launch|demo|example|command line|cli|"
    r"使用|用法|运行|启动|快速开始|上手|示例|演示)[^\n]*$",
    re.I | re.M,
)
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
TAG_RE = re.compile(r"<[^>]+>")
# 纯安装命令块不算「运行命令」：Quick Start 里已经列过，重复展示只会让读者更糊涂
INSTALL_ONLY_CMD_RE = re.compile(
    r"^\s*(?:git\s+clone|pip3?\s+install|npm\s+install|pnpm\s+install|"
    r"yarn\s+install|uv\s+(?:tool|pip|sync)|brew\s+install|winget\s+install|"
    r"pipx\s+install|poetry\s+install|cargo\s+install|go\s+install|"
    r"apt\s+install|sudo\s+apt|scoop\s+install|"
    r"curl\s+\S+\s*\|\s*(?:sh|bash)|wget\s+\S+\s*\|\s*(?:sh|bash))",
    re.I,
)


def _esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def _clean_md(s: str, limit: int = 400) -> str:
    """markdown → 可读纯文本。"""
    s = MD_LINK_RE.sub(r"\1", s or "")
    s = TAG_RE.sub(" ", s)
    s = re.sub(r"[`*_~]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def project_slug(item: dict) -> str:
    """稳定的详情页文件名；render_playground.py 也调用它，必须保持一致。"""
    raw = item.get("_raw") or {}
    full = (raw.get("full_name") or item.get("link", "")
            ).replace("https://github.com/", "").strip("/")
    if not full:
        full = item.get("title_zh") or item.get("title") or "unknown"
    h = hashlib.md5(full.encode("utf-8")).hexdigest()[:8]
    return f"{safe_filename(full)}-{h}"


def tutorial_page_for(item: dict) -> str:
    """复用 render_playground.py 的教程缓存 key 算法，返回相对链接。"""
    try:
        cache = json.loads(TUT_CACHE.read_text(encoding="utf-8"))
    except Exception:
        return ""
    # 必须与 render_playground.py 的 _cache_key 完全一致：用 item["title"]
    title = item.get("title", "")
    th = hashlib.md5(title.encode("utf-8")).hexdigest()[:8]
    ckey = f"{safe_filename(item.get('source_id', 'unknown'))}-{th}"
    t = cache.get(ckey)
    if t and not (t.get("tutorial") or {}).get("_fallback"):
        return f"tutorials/{safe_filename(ckey)}.html"
    return ""


def _curl_text(url: str, timeout: int = 9, accept: str = "") -> str:
    """curl 取文本；失败返回空串（不抛异常，便于并发降级）。"""
    try:
        cmd = ["curl", "-sL", "--max-time", str(timeout), "--retry", "1",
               "--retry-delay", "1", "-H", "User-Agent: AI-Frontier"]
        if accept:
            cmd += ["-H", f"Accept: {accept}"]
        cmd.append(url)
        r = subprocess.run(cmd, capture_output=True, timeout=timeout * 2 + 8)
        if r.returncode != 0:
            return ""
        return r.stdout.decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _curl_file(url: str, dest: Path, timeout: int = 12) -> bool:
    """curl 下载到文件；成功返回 True。"""
    try:
        r = subprocess.run(
            ["curl", "-sL", "--max-time", str(timeout), "--retry", "1",
             "--retry-delay", "1", "-H", "User-Agent: AI-Frontier",
             "-o", str(dest), "-w", "%{http_code}", url],
            capture_output=True, text=True, timeout=timeout * 2 + 10,
        )
        code = (r.stdout or "").strip()[-3:]
        if code != "200" or not dest.exists() or dest.stat().st_size < 512:
            if dest.exists():
                dest.unlink()
            return False
        return True
    except Exception:
        if dest.exists():
            dest.unlink()
        return False


def fetch_readme(full_name: str) -> str:
    """raw 优先，API 兜底；都失败返回空串（本轮降级，下次自愈）。"""
    for name in ("README.md", "readme.md", "README.MD"):
        t = _curl_text(f"{RAW}/{full_name}/HEAD/{name}")
        if len(t) > 200:
            return t[:60000]
    # raw 不通时走 API 的 raw 媒体类型（避免拿到 base64 JSON）
    t = _curl_text(
        f"https://api.github.com/repos/{full_name}/readme",
        accept="application/vnd.github.raw+json",
    )
    if len(t) > 200 and not t.lstrip().startswith("{"):
        return t[:60000]
    return ""


def _abs_img_url(src: str, full_name: str) -> str:
    src = src.strip().strip('"').strip("'")
    if src.startswith("data:") or src.startswith("//"):
        return ""
    if src.startswith(("http://", "https://")):
        return src.replace("http://", "https://")
    src = src.lstrip("/").replace("./", "")
    return f"{RAW}/{full_name}/HEAD/{src}"


def extract_images(readme: str, full_name: str) -> list:
    """挑出 demo / screenshot 类图片，过滤 badge 与 logo。"""
    found = []
    heads = [(m.start(), m.group(0)) for m in USAGE_HEADING_RE.finditer(readme)]
    for m in IMG_MD_RE.finditer(readme):
        alt, src = m.group(1).strip(), m.group(2).strip()
        url = _abs_img_url(src, full_name)
        if not url or BADGE_RE.search(url) or BADGE_RE.search(alt):
            continue
        if re.search(r"/(?:icon|logo|favicon)[-_.]", url, re.I):
            continue
        pos = m.start()
        near_usage = any(0 < pos - p < 9000 for p, _ in heads)
        score = 3 if STRONG_IMG_RE.search(alt) else 0
        score += 2 if STRONG_IMG_RE.search(url) else 0
        score += 1 if near_usage else 0
        score += 1 if re.search(r"\.(png|jpe?g|webp)(\?|$)", url, re.I) else 0
        score -= 2 if url.lower().endswith(".gif") else 0
        found.append((score, pos, {"url": url, "alt": _clean_md(alt, 90)}))
    for m in IMG_HTML_RE.finditer(readme):
        url = _abs_img_url(m.group(1), full_name)
        if not url or BADGE_RE.search(url):
            continue
        found.append((1, m.start(), {"url": url, "alt": ""}))
    found.sort(key=lambda x: (-x[0], x[1]))
    out, seen = [], set()
    for _, _, img in found:
        if img["url"] in seen:
            continue
        seen.add(img["url"])
        out.append(img)
        if len(out) >= MAX_IMAGES_PER_PROJECT:
            break
    return out


def extract_overview(readme: str) -> str:
    """README 里第一段像样的介绍文字（跳过 badge / 标题 / 表格）。"""
    for para in re.split(r"\n\s*\n", readme[:6000]):
        p = para.strip()
        if not p or DOC_LINE_RE.match(p.splitlines()[0]):
            continue
        p = _clean_md(p, 500)
        if len(p) >= 60 and not re.match(r"^(English|中文|日本語|Deutsch)\b", p):
            return p
    return ""


def extract_usage(readme: str) -> list:
    """从 Usage / 使用 等章节抽取可复制的运行命令块。"""
    blocks = []
    for m in USAGE_HEADING_RE.finditer(readme):
        chunk = readme[m.end(): m.end() + 2600]
        for cm in list(CODE_BLOCK_RE.finditer(chunk))[:3]:
            cmd = _clean_command_block(cm.group(1))
            if not cmd or len(cmd) > 500 or _PLACEHOLDER_RE.search(cmd):
                continue
            lines = [ln for ln in cmd.splitlines() if ln.strip()]
            if not lines or not any(
                    re.match(r"^\s*(?:[a-z][\w.-]*|npx|uvx|sudo|\./)", ln, re.I)
                    for ln in lines):
                continue
            if all(INSTALL_ONLY_CMD_RE.match(ln) for ln in lines):
                continue
            blocks.append(cmd)
        if len(blocks) >= 6:
            break
    # 去重保序
    out, seen = [], set()
    for b in blocks:
        k = b.strip()
        if k not in seen:
            seen.add(k)
            out.append(k[:500])
    return out[:4]


def collect_assets(item: dict, cache: dict, refresh: bool) -> dict:
    raw = item.get("_raw") or {}
    full = raw.get("full_name") or item.get("link", "").replace(
        "https://github.com/", "").strip("/")
    slug = project_slug(item)
    cached = cache.get(slug)
    if cached and cached.get("ok") and not refresh:
        return cached

    readme = fetch_readme(full) if full else ""
    if not readme:
        return {"ok": False, "full_name": full, "overview": "",
                "usage": [], "images": []}

    return {
        "ok": True,
        "full_name": full,
        "overview": extract_overview(readme),
        "usage": extract_usage(readme),
        "images": extract_images(readme, full),
        "ts": datetime.now().strftime("%Y-%m-%d"),
    }


def download_images(all_assets: list) -> int:
    """并发下载图片到本地；返回成功张数。"""
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    jobs = []
    for slug, a in all_assets:
        for i, img in enumerate(a.get("images") or [], 1):
            ext = ".gif" if img["url"].lower().split("?")[0].endswith(".gif") else (
                ".webp" if ".webp" in img["url"].lower() else
                ".png" if ".png" in img["url"].lower() else ".jpg")
            local = IMG_DIR / f"{slug}-{i}{ext}"
            img["local"] = f"assets/projects/{local.name}"
            img["limit"] = GIF_LIMIT if ext == ".gif" else IMG_LIMIT
            if not local.exists() or local.stat().st_size < 512:
                jobs.append((img["url"], local, img["limit"]))
    if len(jobs) > MAX_IMAGES_TOTAL:
        jobs = jobs[:MAX_IMAGES_TOTAL]

    ok = 0
    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        futs = {ex.submit(_curl_file, u, p): p for u, p, _ in jobs}
        for f in as_completed(futs):
            p = futs[f]
            try:
                good = f.result()
            except Exception:
                good = False
            if good:
                lim = next((j[2] for j in jobs if j[1] == p), IMG_LIMIT)
                if p.stat().st_size > lim:
                    p.unlink()
                else:
                    ok += 1
    return ok


# ------------------------------------------------------------------
# 页面渲染
# ------------------------------------------------------------------

NAV = '''<nav class="bg-white border-b border-slate-200 sticky top-0 z-40">
  <div class="max-w-5xl mx-auto px-4 sm:px-6">
    <div class="flex items-center justify-between h-16">
      <a href="../index.html" class="flex items-center gap-2">
        <span class="text-2xl">🌍</span>
        <span class="font-bold text-lg">AI Frontier</span>
        <span class="text-xs text-slate-400 ml-2">| 全球AI前沿</span>
      </a>
      <div class="hidden md:flex items-center gap-5 text-sm font-medium">
        <a href="../index.html" class="text-slate-600 hover:text-slate-900">资讯</a>
        <a href="../playground.html" class="text-indigo-600 border-b-2 border-indigo-500">玩法实验室</a>
        <a href="../tutorials/index.html" class="text-slate-600 hover:text-slate-900">全部教程</a>
        <a href="../archive.html" class="text-slate-600 hover:text-slate-900">往期资讯</a>
        <a href="../search.html" class="text-slate-600 hover:text-slate-900">站内搜索</a>
      </div>
    </div>
  </div>
</nav>'''


def code_block(title: str, cmd: str, note: str = "") -> str:
    return f'''<div class="rounded-xl overflow-hidden border border-slate-700 bg-slate-900 mb-4">
  <div class="px-4 py-2 border-b border-slate-700 text-xs text-slate-300 font-semibold">{_esc(title)}</div>
  <pre class="px-4 py-3 text-xs text-slate-100 overflow-x-auto whitespace-pre-wrap leading-relaxed"><code>{_esc(cmd)}</code></pre>
</div>
{f'<p class="text-xs text-slate-500 -mt-2 mb-5">{_esc(note)}</p>' if note else ''}'''


def render_page(item: dict, asset: dict, tut_url: str) -> str:
    raw = item.get("_raw") or {}
    title = item.get("title_zh") or item.get("title") or "未命名项目"
    full = raw.get("full_name") or (item.get("link") or "").replace(
        "https://github.com/", "").strip("/")
    link = item.get("link") or f"https://github.com/{full}"
    stars = raw.get("stars", 0)
    lang = raw.get("language") or "未标注"
    lic = raw.get("license") or "未标注"
    level = item.get("domestic_label") or item.get("domestic_level") or "B"
    summary = item.get("summary_zh") or item.get("description") or ""
    why = item.get("why_try") or ""
    qs = (raw.get("quick_start") or "").strip()
    needs_setup = bool(raw.get("needs_setup"))
    setup_hint = (raw.get("setup_hint") or "").strip()
    overview = asset.get("overview") or ""
    usage = asset.get("usage") or []
    imgs = [i for i in (asset.get("images") or [])
            if i.get("local") and (ROOT / i["local"]).exists()]

    # ① 效果展示
    if imgs:
        cards = "".join(
            f'''<figure class="mb-5">
  <img src="../{_esc(i['local'])}" alt="{_esc(i.get('alt') or title)}"
       loading="lazy" class="w-full rounded-xl border border-slate-200 bg-white">
  <figcaption class="text-xs text-slate-500 mt-2">
    {_esc(i.get('alt') or '项目 README 中的效果截图')} · 图片来自项目 README，版权归原作者
  </figcaption>
</figure>''' for i in imgs)
        gallery = cards + (
            '<p class="text-xs text-slate-400">以上为项目作者提供的效果展示，'
            '实际界面与结果随版本、本机环境可能不同。</p>')
    else:
        gallery = (
            '<div class="rounded-xl border border-dashed border-slate-300 bg-white p-6 text-sm text-slate-600">'
            '该项目 README 未提供效果截图，因此这里不放示意图。'
            '想直观看效果，可点下方「查看 GitHub 原文」看仓库首页的 Demo 或截图；'
            '也可以按下面的命令在本地跑一次，输出即是最真实的效果。'
            '</div>')
        if why:
            gallery += (f'<div class="mt-4 bg-indigo-50 border-l-2 border-indigo-400 '
                        f'pl-4 pr-3 py-3 rounded-r text-sm text-slate-700">'
                        f'<span class="font-semibold text-indigo-700">跑起来能得到什么：</span>'
                        f'{_esc(why)}</div>')

    # ② 装完之后怎么用：安装与运行严格分开，绝不编造
    install_html = code_block(
        "第 1 步 · 安装（卡片上的 Quick Start）", qs,
        "这段来自项目 README 的安装/部署命令，执行完只是把工具装上，项目还不会自己运行。"
    ) if qs else '<p class="text-sm text-slate-500 mb-5">README 未提供明确安装命令，请以仓库 README 为准。</p>'

    run_html = ""
    if usage:
        # 去掉与安装命令完全重复的代码块
        uniq = [u for u in usage if u.strip() != qs.strip()]
        if uniq:
            run_html = "".join(
                code_block(f"第 2 步 · 装完之后运行 · 用法 {i}", u)
                for i, u in enumerate(uniq[:3], 1))
            run_html += (
                '<p class="text-sm text-slate-600 mb-5">以上命令摘自仓库 README 的 '
                'Usage / 使用章节。看到预期输出即表示跑通；若报「不是内部或外部命令」，'
                '通常是 PATH 未刷新 —— 关掉终端重新开一个窗口再试。</p>')
        else:
            run_html = (
                '<p class="text-sm text-slate-600 mb-5">本次从 README 只提取到与上方相同的命令，'
                '未发现独立的运行步骤。这不代表项目不需要启动 —— '
                '请以 GitHub 原文的 Usage / 使用章节为准。</p>')
    else:
        run_html = (
            '<div class="rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-slate-700 mb-5">'
            '该仓库 README 没有可提取的 Usage 运行命令，因此这里不猜测用法。'
            '请点下方「查看 GitHub 原文」，看 README 的 Usage / 使用 / Examples 章节。'
            '</div>')

    setup_warn = ""
    if needs_setup:
        setup_warn = (
            '<div class="rounded-xl border border-orange-200 bg-orange-50 p-4 text-sm text-slate-700 mb-5">'
            '<span class="font-semibold text-orange-700">注意：这是启动型命令。</span> '
            + _esc(setup_hint or "需先 git clone 仓库、按 README 完成依赖安装，单独复制会报错。")
            + '</div>')

    tut_link = (f'<a href="../{_esc(tut_url)}" class="inline-flex items-center px-4 py-2 '
                f'rounded-lg bg-indigo-50 text-indigo-700 text-sm font-semibold '
                f'border border-indigo-200 hover:bg-indigo-100">📖 查看分步教程</a>') if tut_url else ""

    meta = (
        f'<span class="px-2.5 py-1 rounded-full bg-slate-100 text-slate-700 text-xs">⭐ {stars} stars</span>'
        f'<span class="px-2.5 py-1 rounded-full bg-slate-100 text-slate-700 text-xs">{_esc(lang)}</span>'
        f'<span class="px-2.5 py-1 rounded-full bg-slate-100 text-slate-700 text-xs">{_esc(lic)}</span>'
        f'<span class="px-2.5 py-1 rounded-full bg-emerald-50 text-emerald-700 text-xs '
        f'border border-emerald-200">{_esc(level)}</span>'
    )

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_esc(title)} · 项目详情 · AI Frontier</title>
<meta name="description" content="{_esc(summary[:150])}">
<link rel="stylesheet" href="../assets/tailwind.css">
</head>
<body class="bg-slate-50 text-slate-900">
{NAV}
<main class="max-w-5xl mx-auto px-4 sm:px-6 py-8">
  <div class="text-sm text-slate-500 mb-6 flex items-center gap-2 flex-wrap">
    <a href="../index.html" class="hover:text-indigo-600">首页</a><span>/</span>
    <a href="../playground.html" class="hover:text-indigo-600">玩法实验室</a><span>/</span>
    <span class="text-slate-800">项目详情</span>
  </div>

  <header class="bg-white rounded-2xl border border-slate-200 p-6 sm:p-8 mb-6">
    <div class="flex flex-wrap gap-2 mb-4">{meta}</div>
    <h1 class="text-2xl sm:text-3xl font-black leading-tight mb-2">{_esc(title)}</h1>
    <p class="text-sm text-slate-500 mb-4">{_esc(full)}</p>
    <p class="text-base text-slate-700 leading-relaxed">{_esc(summary)}</p>
    <div class="flex flex-wrap gap-3 mt-6">
      <a href="{_esc(link)}" target="_blank" rel="noopener nofollow"
         class="inline-flex items-center px-4 py-2 rounded-lg bg-slate-900 text-white text-sm font-semibold hover:bg-slate-700">
        查看 GitHub 原文 ↗
      </a>
      {tut_link}
      <a href="../playground.html" class="inline-flex items-center px-4 py-2 rounded-lg
         bg-white border border-slate-300 text-slate-700 text-sm hover:border-slate-400">← 返回玩法实验室</a>
    </div>
  </header>

  <section class="bg-white rounded-2xl border border-slate-200 p-6 sm:p-8 mb-6">
    <h2 class="text-xl font-bold mb-4 flex items-center gap-2">📌 这个项目是什么</h2>
    <p class="text-sm text-slate-700 leading-relaxed mb-4">{_esc(summary)}</p>
    {f'<p class="text-sm text-slate-600 leading-relaxed border-l-2 border-slate-200 pl-4">{_esc(overview)}</p>' if overview else ''}
    {f'<p class="text-xs text-slate-400 mt-3">上段为项目 README 原文简介，由本站自动摘录，未做改写。</p>' if overview else ''}
  </section>

  <section class="bg-white rounded-2xl border border-slate-200 p-6 sm:p-8 mb-6">
    <h2 class="text-xl font-bold mb-4 flex items-center gap-2">🖼 效果展示</h2>
    {gallery}
  </section>

  <section class="bg-white rounded-2xl border border-slate-200 p-6 sm:p-8 mb-6">
    <h2 class="text-xl font-bold mb-2 flex items-center gap-2">🚀 装完之后怎么用</h2>
    <p class="text-sm text-slate-500 mb-5">安装 ≠ 运行。下面把两段命令分开写，照顺序执行。</p>
    {setup_warn}
    {install_html}
    <h3 class="text-base font-bold mb-3 mt-7 text-slate-800">运行</h3>
    {run_html}
    <div class="rounded-xl bg-slate-50 border border-slate-200 p-4 text-sm text-slate-600">
      <span class="font-semibold text-slate-800">怎么判断跑通了：</span>
      命令有正常输出、没有报错、且能看到工具打印的界面或结果表，即为成功。
      若只出现「不是内部或外部命令」，说明 PATH 未刷新，关掉终端重新开一个窗口再试；
      若命令执行后没有任何反应，回到 GitHub 原文核对 README 的 Usage 章节。
    </div>
  </section>

  <section class="bg-white rounded-2xl border border-slate-200 p-6 sm:p-8 mb-10">
    <h2 class="text-xl font-bold mb-4 flex items-center gap-2">❓ 上手前须知</h2>
    <div class="space-y-4 text-sm text-slate-700">
      <div><p class="font-semibold mb-1">国内网络能直接用吗？</p>
        <p>{_esc(item.get('domestic_note') or '判定依据项目 README，具体以原文为准。')}</p></div>
      <div><p class="font-semibold mb-1">需要额外账号或付费 API 吗？</p>
        <p>以仓库 README 为准；本站不代替项目声明，也不会替你推断配置项。</p></div>
      <div><p class="font-semibold mb-1">为什么没有更详细的步骤？</p>
        <p>本页内容全部由项目 README 自动摘录整理，未使用 AI 补写，
           因此 README 里没写的东西这里也不会编。完整说明请看 GitHub 原文。</p></div>
    </div>
  </section>

  <footer class="text-center text-xs text-slate-400 pb-8">
    AI Frontier · 内容摘自项目 README · 生成于 {datetime.now().strftime('%Y-%m-%d')}
  </footer>
</main>
</body>
</html>'''


def render_index(pages: list) -> str:
    items = "".join(
        f'''<a href="{_esc(p['slug'])}.html" class="block bg-white rounded-xl border border-slate-200 p-5 hover:border-indigo-300 hover:shadow-md transition">
  <h3 class="font-bold text-slate-900 mb-2">{_esc(p['title'])}</h3>
  <p class="text-sm text-slate-600 line-clamp-2">{_esc(p['summary'][:110])}</p>
</a>''' for p in pages)
    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>AI 项目详情 · AI Frontier</title>
<link rel="stylesheet" href="../assets/tailwind.css">
</head>
<body class="bg-slate-50 text-slate-900">
{NAV}
<main class="max-w-5xl mx-auto px-4 sm:px-6 py-10">
  <h1 class="text-3xl font-black mb-2">AI 项目详情</h1>
  <p class="text-sm text-slate-600 mb-8">共 {len(pages)} 个项目 · 每个页面包含项目概述、效果展示与「装完之后怎么用」。</p>
  <div class="grid grid-cols-1 md:grid-cols-2 gap-4">{items}</div>
</main>
</body>
</html>'''


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="忽略缓存，重新抓 README")
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    DATA.mkdir(parents=True, exist_ok=True)

    plays = json.loads(PLAY_DATA.read_text(encoding="utf-8"))["items"]
    try:
        cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        cache = {}

    print(f"=== 项目详情页 · 共 {len(plays)} 条 ===")
    todo = [it for it in plays
            if args.refresh or not cache.get(project_slug(it), {}).get("ok")]
    print(f"  需抓取 README：{len(todo)} 条（缓存命中 {len(plays)-len(todo)} 条）")

    if todo:
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            futs = {ex.submit(collect_assets, it, cache, args.refresh): it
                    for it in todo}
            for f in as_completed(futs):
                it = futs[f]
                slug = project_slug(it)
                try:
                    res = f.result()
                except Exception as e:
                    print(f"  [WARN] {slug} 抓取异常：{e}")
                    continue
                if res.get("ok"):
                    cache[slug] = res
        CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                              encoding="utf-8")

    assets = [(project_slug(it), cache.get(project_slug(it), {})) for it in plays]
    ok_cnt = sum(1 for _, a in assets if a.get("ok"))
    img_cnt = download_images(assets)
    print(f"  README 可用 {ok_cnt}/{len(plays)} 条 · 图片下载/复用 {img_cnt} 张")

    # 图片落盘状态回写缓存（local 字段已由 download_images 写入）
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                          encoding="utf-8")

    pages = []
    for it in plays:
        slug = project_slug(it)
        asset = cache.get(slug, {})
        tut = tutorial_page_for(it)
        (OUT_DIR / f"{slug}.html").write_text(
            render_page(it, asset, tut), encoding="utf-8")
        pages.append({
            "slug": slug,
            "title": it.get("title_zh") or it.get("title") or "",
            "summary": it.get("summary_zh") or it.get("description") or "",
        })

    (OUT_DIR / "index.html").write_text(render_index(pages), encoding="utf-8")
    print(f"[OK] 生成 {len(pages)} 个项目详情页 + projects/index.html")
    print(f"[OK] 素材缓存 {CACHE_FILE.name}（{len(cache)} 条）")


if __name__ == "__main__":
    main()
