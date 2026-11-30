"""
render_playground.py
====================
AI玩法实验室 - 渲染脚本

输出 playground.html：
  - Hero 区（标题 + 实时统计）
  - 筛选区（玩法类型 / 难度 / 可信度 / 复制度）
  - 玩法卡片网格（按"可玩性 + 可信度"排序）
  - 每张卡片突出：难度★、时间⏱、工具、复制度；标题与「项目详情」按钮进入站内详情页
"""

import json
import re
import sys
from datetime import datetime, timedelta
from collections import Counter
from pathlib import Path as _Path

sys.path.insert(0, str(_Path(__file__).parent))
import _utf8  # noqa: F401

from floating_home import render_floating_home
from content_quality import safe_filename
from render_project_pages import project_slug

INPUT_FILE = _Path(__file__).parent / "data" / "scored_play.json"
OUTPUT_FILE = _Path(__file__).parent.parent / "playground.html"


PLAY_TYPE_META = {
    "prompt":         {"color": "indigo",  "emoji": "\U0001f4ac", "label": "Prompt 模板",     "desc": "复制即可用"},
    "tool_workflow":  {"color": "purple",  "emoji": "\U0001f9ed", "label": "工作流",          "desc": "组合多个工具"},
    "tool_chain":     {"color": "cyan",    "emoji": "\U0001f517", "label": "工具链",          "desc": "多个工具组合"},
    "runnable_demo":  {"color": "emerald", "emoji": "\U0001f680", "label": "可运行项目",      "desc": "clone 后即跑"},
    "tutorial":       {"color": "amber",   "emoji": "\U0001f4d6", "label": "教程指引",        "desc": "步骤化教学"},
}

# 国内可达性徽章：class 全部写成字面量，确保 Tailwind 静态扫描能收进 CSS
DOMESTIC_BADGE = {
    "A": '<span class="inline-flex items-center px-2 py-0.5 rounded-full bg-emerald-50 text-emerald-700 text-xs font-semibold border border-emerald-200">🟢 本地直跑</span>',
    "B": '<span class="inline-flex items-center px-2 py-0.5 rounded-full bg-amber-50 text-amber-700 text-xs font-semibold border border-amber-200">🟡 国内平替</span>',
    "C": '<span class="inline-flex items-center px-2 py-0.5 rounded-full bg-orange-50 text-orange-700 text-xs font-semibold border border-orange-200">🟠 需绕行</span>',
}
DOMESTIC_LABEL = {"A": "本地直跑", "B": "国内平替", "C": "需绕行"}


# ============================================================
# HTML 工具
# ============================================================

def _esc(s) -> str:
    """HTML 转义"""
    if not s:
        return ""
    return (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _stars(n: int, max_n: int = 5) -> str:
    n = max(0, min(max_n, int(n or 0)))
    return "\u2605" * n + "\u2606" * (max_n - n)


def difficulty_badge(diff: int) -> str:
    """难度徽章"""
    diff = max(1, min(5, int(diff or 3)))
    color_map = {5: "emerald", 4: "lime", 3: "amber", 2: "orange", 1: "rose"}
    label_map = {5: "0 基础", 4: "零代码", 3: "需环境", 2: "需配置", 1: "需工程"}
    color = color_map.get(diff, "slate")
    label = label_map.get(diff, "")
    return (
        f'<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-semibold '
        f'bg-{color}-100 text-{color}-700">'
        f'<span class="text-amber-500">{_stars(diff)}</span>'
        f'<span>{label}</span></span>'
    )


def tier_badge(item: dict) -> str:
    src = item.get("source_label", "")
    tier = item.get("source_tier", "")
    color_map = {"S": "emerald", "A": "blue", "B": "amber", "C": "slate"}
    color = color_map.get(tier, "slate")
    # v4 新增：国内源额外标"国内"红章
    domestic_flag = ""
    if item.get("is_domestic") or item.get("source_id", "").endswith("-play"):
        if not any(x in item.get("source_id", "") for x in ["github-play", "hf-space", "ph-ai", "reddit"]):
            domestic_flag = (
                f' <span class="inline-flex items-center px-1.5 py-0.5 rounded text-xs '
                f'bg-red-50 text-red-600 border border-red-200">国内</span>'
            )
    return (
        f'<span class="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-semibold '
        f'bg-{color}-50 text-{color}-700 border border-{color}-200">'
        f'{src} \u00b7 {tier}级</span>'
        f'{domestic_flag}'
    )


def play_type_badge(pt: str) -> str:
    m = PLAY_TYPE_META.get(pt, PLAY_TYPE_META["tool_chain"])
    return (
        f'<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-semibold '
        f'bg-{m["color"]}-100 text-{m["color"]}-700">'
        f'{m["emoji"]} {m["label"]}</span>'
    )


def tools_badges(tools: list) -> str:
    if not tools or tools == ["未标注"]:
        return ""
    html = "".join(
        f'<span class="inline-flex items-center px-1.5 py-0.5 rounded text-xs '
        f'bg-slate-100 text-slate-600">{_esc(t)}</span>'
        for t in tools[:4]
    )
    if len(tools) > 4:
        html += f'<span class="text-xs text-slate-400">+{len(tools) - 4}</span>'
    return html


# ============================================================
# 卡片
# ============================================================

def render_card(item: dict, idx: int, tutorial_url: str = "") -> str:
    """玩法卡片（tutorial_url 不为空时显示「查看教程+原文」双按钮）"""
    title = item.get("title_zh", item.get("title", ""))
    summary = item.get("summary_zh", "")
    why = item.get("why_try", "")
    link = item.get("link", "#")
    diff = item.get("difficulty", 3)
    copy = item.get("copyable_score", 3)
    time_min = item.get("time_estimate", "30min")
    tools = item.get("tools", [])
    play_type = item.get("play_type", "tool_chain")
    pt_meta = PLAY_TYPE_META.get(play_type, PLAY_TYPE_META["tool_chain"])
    score = item.get("playability_score", 6.0)

    # v5：GitHub 元数据 / 国内可达性 / 可复制运行命令
    raw = item.get("_raw") or {}
    stars = int(raw.get("stars") or 0)
    stars_7d = raw.get("stars_7d")
    language = raw.get("language") or ""
    lic = raw.get("license") or ""
    pushed = raw.get("pushed_at") or ""
    quick_start = (raw.get("quick_start") or "").strip()
    needs_setup = bool(raw.get("needs_setup"))
    setup_hint = (raw.get("setup_hint") or "").strip()
    hardware_required = bool(item.get("hardware_required"))
    domestic = item.get("domestic_level") or "B"
    if domestic not in DOMESTIC_BADGE:
        domestic = "B"
    domestic_note = item.get("domestic_note") or ""
    dom_badge = DOMESTIC_BADGE[domestic]

    star_text = f"{stars:,}"
    if stars_7d is not None:
        star_text += f" · 近7日 +{int(stars_7d)}"
    gh_meta_html = (
        '<div class="flex items-center gap-1.5 mb-3 flex-wrap text-xs">'
        f'<span class="inline-flex items-center px-2 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200 font-semibold">⭐ {_esc(star_text)}</span>'
        + (f'<span class="inline-flex items-center px-2 py-0.5 rounded bg-slate-100 text-slate-600 border border-slate-200">{_esc(language)}</span>' if language else '')
        + (f'<span class="inline-flex items-center px-2 py-0.5 rounded bg-slate-100 text-slate-600 border border-slate-200">{_esc(lic)}</span>' if lic else '')
        + (f'<span class="inline-flex items-center px-2 py-0.5 rounded bg-slate-100 text-slate-600 border border-slate-200">更新 {_esc(pushed)}</span>' if pushed else '')
        + '</div>'
    )
    note_html = (
        f'<div class="mb-3 px-3 py-2 rounded-lg bg-blue-50 border border-blue-100 text-xs text-blue-800 leading-relaxed">'
        f'<span class="font-semibold">国内上手提示：</span>{_esc(domestic_note[:110])}</div>'
    ) if domestic_note else ''
    # v5.1：启动型命令不能冒充「Quick Start」，必须显式告知前置步骤
    qs_label = ("启动命令 · 需先完成部署" if needs_setup
                else "Quick Start · 来自 README")
    qs_warn = (
        '<div class="mb-3 px-3 py-2 rounded-lg bg-amber-50 border border-amber-200 '
        'text-xs text-amber-900 leading-relaxed">'
        f'<span class="font-semibold">\u26a0 前置步骤：</span>{_esc(setup_hint[:150])}</div>'
    ) if (needs_setup and setup_hint) else ''
    qs_html = (
        qs_warn +
        '<div class="mb-4 rounded-lg overflow-hidden border border-slate-700 bg-slate-900 text-slate-100">'
        '<div class="flex items-center justify-between px-3 py-1.5 border-b border-slate-700 text-xs">'
        f'<span class="font-semibold text-slate-300">{_esc(qs_label)}</span>'
        '<button type="button" class="copy-cmd px-2 py-0.5 rounded bg-slate-700 hover:bg-slate-600 text-xs text-white">复制命令</button>'
        '</div>'
        f'<pre class="px-3 py-2 text-xs overflow-x-auto whitespace-pre-wrap leading-relaxed"><code>{_esc(quick_start[:600])}</code></pre>'
        '</div>'
    ) if quick_start else ''
    # 硬件项目默认已由闸门拒收；开关 ALLOW_HARDWARE_PLAYS 打开时给醒目警示
    hw_badge = (
        '<span class="inline-flex items-center px-2 py-0.5 rounded-full '
        'bg-red-50 text-red-700 text-xs font-semibold border border-red-200" '
        'title="需自行采购与组装实体硬件">\u26a0 需实体硬件</span>'
    ) if hardware_required else ''
    time_text = "视部署而定" if needs_setup else f"约 {time_min}"

    # 教程徽章（教程可用时显示）
    tut_badge = ''
    if tutorial_url:
        tut_badge = (
            '<span class="inline-flex items-center px-2 py-0.5 rounded-full '
            'bg-indigo-50 text-indigo-700 text-xs font-semibold border '
            'border-indigo-200" title="本站教程可用">\U0001f4d6 教程</span>'
        )

    # v5.2：卡片标题与主按钮都指向站内项目详情页（概述 / 效果 / 装完怎么用），
    # GitHub 原文保留为次要出口，教程页作为可选补充。
    detail_url = f"projects/{project_slug(item)}.html"
    cta_parts = [
        '<div class="flex items-center gap-2">',
        f'<a href="{_esc(detail_url)}" '
        'class="flex-1 inline-flex items-center justify-center gap-1.5 px-3 py-2.5 '
        'bg-gradient-to-r from-indigo-500 to-purple-500 text-white font-semibold '
        'rounded-lg hover:shadow-lg transition text-sm">'
        '\U0001f50d 项目详情</a>',
    ]
    if tutorial_url:
        cta_parts.append(
            f'<a href="{_esc(tutorial_url)}" '
            'class="inline-flex items-center justify-center gap-1 px-3 py-2.5 '
            'bg-white border border-slate-300 text-slate-700 font-medium rounded-lg '
            'hover:bg-slate-50 transition text-xs">\U0001f4d6 教程</a>')
    cta_parts.append(
        f'<a href="{_esc(link)}" target="_blank" rel="noopener nofollow" '
        'class="inline-flex items-center justify-center gap-1 px-3 py-2.5 '
        'bg-white border border-slate-300 text-slate-700 font-medium rounded-lg '
        f'hover:border-{pt_meta["color"]}-400 hover:text-{pt_meta["color"]}-700 '
        'transition text-xs">原文 \u2197</a>')
    cta_parts.append('</div>')
    cta_html = "".join(cta_parts)

    # 工具标签
    tools_block = ''
    if tools and tools != ["未标注"]:
        tools_block = (
            '<div class="flex items-center gap-1.5 mb-4 flex-wrap">'
            + tools_badges(tools)
            + '</div>'
        )

    # data-tutorials-available 标记
    tut_avail = '1' if tutorial_url else '0'

    # 注意 f-string 里的 {{ 和 }} 是字面 { 和 }
    return f'''
<article class="play-card group relative bg-white rounded-2xl border border-slate-200 p-6 hover:border-{pt_meta["color"]}-300 hover:shadow-xl transition-all duration-200"
         data-play-type="{play_type}" data-difficulty="{diff}"
         data-source-tier="{item.get("source_tier", "B")}"
         data-copyable="{copy}"
         data-score="{score}"
         data-domestic="{domestic}"
         data-stars="{stars}"
         data-stars7d="{int(stars_7d) if stars_7d is not None else 0}"
         data-pushed="{pushed}"
         data-tutorials-available="{tut_avail}">
  <!-- 顶部标签 -->
  <div class="flex items-center gap-2 mb-3 flex-wrap">
    {play_type_badge(play_type)}
    {dom_badge}
    {hw_badge}
    {tier_badge(item)}
    <span class="inline-flex items-center px-2 py-0.5 rounded-full bg-amber-50 text-amber-700 text-xs font-semibold border border-amber-200" title="可玩性评分">
      \U0001f3ae {score:.1f}
    </span>
    {tut_badge}
  </div>

  <!-- 标题：点击进入站内项目详情页 -->
  <h3 class="text-lg font-bold mb-2 leading-tight">
    <a href="{_esc(detail_url)}" class="text-slate-900 hover:text-{pt_meta["color"]}-700 hover:underline transition"
       title="查看项目概述、效果展示与装完之后怎么用">
      {_esc(title)}
    </a>
  </h3>

  <!-- 摘要 -->
  <p class="text-sm text-slate-600 mb-3 leading-relaxed line-clamp-2">
    {_esc(summary[:150])}
  </p>

  <!-- why_try 块 -->
  <div class="bg-{pt_meta["color"]}-50 border-l-2 border-{pt_meta["color"]}-400 pl-3 pr-2 py-2 mb-4 rounded-r text-sm text-slate-700">
    <span class="text-{pt_meta["color"]}-600 font-semibold">\u2728 为什么试</span>
    <span class="ml-1">{_esc(why[:120])}</span>
  </div>

  <!-- 元数据栏 -->
  <div class="flex items-center gap-2 mb-3 flex-wrap">
    {difficulty_badge(diff)}
    <span class="inline-flex items-center px-2 py-0.5 rounded text-xs bg-blue-50 text-blue-700 border border-blue-200">
      \u23f1 {time_text}
    </span>
    <span class="inline-flex items-center px-2 py-0.5 rounded text-xs bg-pink-50 text-pink-700 border border-pink-200" title="可复制度">
      \U0001f4cb 复制度 {copy}/5
    </span>
  </div>

  <!-- GitHub 元数据 / 国内提示 / 运行命令 -->
  {gh_meta_html}
  {note_html}
  {qs_html}

  <!-- 工具标签 -->
  {tools_block}

  <!-- CTA 按钮：项目详情为主，教程与 GitHub 原文为次要出口 -->
  {cta_html}

  <!-- 来源 -->
  <div class="mt-3 text-xs text-slate-400 truncate">
    {_esc(item.get("source_name", ""))}
  </div>
</article>'''
def render_filters(items: list) -> str:
    """筛选器（动态生成）"""
    # 玩法类型计数
    pt_cnt = Counter(it.get("play_type", "tool_chain") for it in items)

    # 难度 1-5 + 可信度 S/A/B/C
    diff_cnt = Counter(it.get("difficulty", 3) for it in items)
    tier_cnt = Counter(it.get("source_tier", "B") for it in items)

    pt_html = ""
    for pt, m in PLAY_TYPE_META.items():
        n = pt_cnt.get(pt, 0)
        if n == 0:
            continue          # 空筛选项没有意义，只会让页面显得内容很少
        pt_html += f'''
    <button data-filter-group="type" data-filter-value="{pt}" class="filter-btn filter-type-btn px-3 py-1.5 rounded-full bg-slate-100 text-slate-700 hover:bg-{m['color']}-100 hover:text-{m['color']}-700 text-xs">
      {m['emoji']} {m['label']} <span class="text-slate-400">({n})</span>
    </button>'''

    # 难度：5 = 最容易（复制即用），1 = 最难（需工程基础）
    diff_html = ""
    for d, label in [(5, "\U0001f331 复制即用"), (4, "\U0001f680 打开即试"),
                     (3, "\U0001f527 需装环境"), (2, "\u2699\ufe0f 需改代码"),
                     (1, "\U0001f3d7\ufe0f 需工程基础")]:
        n = diff_cnt.get(d, 0)
        if n == 0:
            continue
        diff_html += f'''
    <button data-filter-group="diff" data-filter-value="{d}" class="filter-btn filter-diff-btn px-3 py-1.5 rounded-full bg-slate-100 text-slate-700 hover:bg-emerald-100 hover:text-emerald-700 text-xs">
      {label} <span class="text-slate-400">({n})</span>
    </button>'''

    tier_html = ""
    tier_color = {"S": "emerald", "A": "blue", "B": "amber", "C": "slate"}
    for t in ["S", "A", "B", "C"]:
        tier_label = {"S": "\U0001f7e2 官方", "A": "\U0001f535 权威", "B": "\U0001f7e1 社区", "C": "\u26aa 自媒体"}[t]
        n = tier_cnt.get(t, 0)
        if n == 0:
            continue
        tier_html += f'''
    <button data-filter-group="tier" data-filter-value="{t}" class="filter-btn filter-tier-btn px-3 py-1.5 rounded-full bg-slate-100 text-slate-700 hover:bg-{tier_color[t]}-100 hover:text-{tier_color[t]}-700 text-xs">
      {tier_label} <span class="text-slate-400">({n})</span>
    </button>'''

    dom_cnt = Counter(it.get("domestic_level", "B") for it in items)
    n_ab = dom_cnt.get("A", 0) + dom_cnt.get("B", 0)
    n_c = dom_cnt.get("C", 0)
    dom_html = (
        f'<button data-filter-group="dom" data-filter-value="AB" '
        f'class="filter-btn filter-dom-btn px-3 py-1.5 rounded-full bg-indigo-200 font-bold text-indigo-800 text-xs">'
        f'🟢🟡 国内可实践 <span class="text-slate-500">({n_ab})</span></button>'
    )
    if n_c:
        dom_html += (
            f'<button data-filter-group="dom" data-filter-value="C" '
            f'class="filter-btn filter-dom-btn px-3 py-1.5 rounded-full bg-slate-100 text-slate-700 hover:bg-orange-100 hover:text-orange-700 text-xs">'
            f'🟠 需绕行 <span class="text-slate-400">({n_c})</span></button>'
        )
    dom_html += (
        '<button data-filter-group="dom" data-filter-value="all" '
        'class="filter-btn filter-dom-btn px-3 py-1.5 rounded-full bg-slate-100 text-slate-700 hover:bg-slate-200 text-xs">'
        '全部显示</button>'
    )

    return f'''
<div class="bg-white border border-slate-200 rounded-2xl p-5 mb-8 space-y-4">
  <div>
    <div class="text-xs text-slate-500 mb-2 font-semibold">🇨🇳 国内可实践性（默认只显示能直接上手的项目）</div>
    <div class="flex items-center gap-2 flex-wrap">
      {dom_html}
    </div>
  </div>
  <div>
    <div class="text-xs text-slate-500 mb-2 font-semibold">\U0001f3ae 按玩法类型</div>
    <div class="flex items-center gap-2 flex-wrap">
      {pt_html}
    </div>
  </div>
  <div>
    <div class="text-xs text-slate-500 mb-2 font-semibold">\u2b50 按上手难度</div>
    <div class="flex items-center gap-2 flex-wrap">
      {diff_html}
    </div>
  </div>
  <div>
    <div class="text-xs text-slate-500 mb-2 font-semibold">\U0001f50d 按可信度</div>
    <div class="flex items-center gap-2 flex-wrap">
      {tier_html}
    </div>
  </div>
  <div>
    <div class="text-xs text-slate-500 mb-2 font-semibold">⇅ 排序</div>
    <div class="flex items-center gap-2 flex-wrap">
      <button data-sort="hot" class="sort-btn px-3 py-1.5 rounded-full bg-indigo-200 font-bold text-indigo-800 text-xs">🔥 本周最热</button>
      <button data-sort="new" class="sort-btn px-3 py-1.5 rounded-full bg-slate-100 text-slate-700 hover:bg-slate-200 text-xs">🕒 最近更新</button>
      <button data-sort="easy" class="sort-btn px-3 py-1.5 rounded-full bg-slate-100 text-slate-700 hover:bg-slate-200 text-xs">🌱 最易上手</button>
    </div>
  </div>
  <div class="flex items-center gap-3 pt-2 border-t border-slate-100">
    <button id="resetFilter" class="text-xs text-slate-500 hover:text-slate-900 underline">
      \u21ba 重置所有筛选
    </button>
    <span class="text-xs text-slate-400">
      当前显示 <span id="showCount" class="font-bold text-slate-900">{n_ab}</span> 条 / 共 {len(items)} 条
    </span>
  </div>
</div>'''


# ============================================================
# JS 筛选
# ============================================================

JS_FILTER = """
<script>
(function() {
  var activeType = 'all', activeDiff = 'all', activeTier = 'all', activeDom = 'AB', activeSort = 'hot';
  var grid = document.getElementById('playGrid');
  var cards = Array.prototype.slice.call(document.querySelectorAll('.play-card'));

  function applyFilter() {
    var n = 0;
    cards.forEach(function(c) {
      var t = c.getAttribute('data-play-type');
      var d = c.getAttribute('data-difficulty');
      var tier = c.getAttribute('data-source-tier');
      var dom = c.getAttribute('data-domestic') || 'B';
      var domMatch = activeDom === 'all' ||
                     (activeDom === 'AB' && (dom === 'A' || dom === 'B')) ||
                     activeDom === dom;
      var match = (activeType === 'all' || t === activeType) &&
                  (activeDiff === 'all' || d === activeDiff) &&
                  (activeTier === 'all' || tier === activeTier) && domMatch;
      c.style.display = match ? '' : 'none';
      if (match) n++;
    });
    var sc = document.getElementById('showCount');
    if (sc) sc.textContent = n;
    var empty = document.getElementById('playEmpty');
    if (empty) empty.style.display = n === 0 ? '' : 'none';
  }

  function applySort(mode) {
    var arr = cards.slice();
    arr.sort(function(a, b) {
      if (mode === 'new') {
        return (b.getAttribute('data-pushed') || '').localeCompare(a.getAttribute('data-pushed') || '');
      }
      if (mode === 'easy') {
        var dd = (parseInt(b.getAttribute('data-difficulty')) || 0) -
                 (parseInt(a.getAttribute('data-difficulty')) || 0);
        if (dd) return dd;
        return (parseFloat(b.getAttribute('data-score')) || 0) -
               (parseFloat(a.getAttribute('data-score')) || 0);
      }
      var sd = (parseInt(b.getAttribute('data-stars7d')) || 0) -
               (parseInt(a.getAttribute('data-stars7d')) || 0);
      if (sd) return sd;
      return (parseInt(b.getAttribute('data-stars')) || 0) -
             (parseInt(a.getAttribute('data-stars')) || 0);
    });
    if (grid) arr.forEach(function(c) { grid.appendChild(c); });
  }

  function deactivate(sel) {
    document.querySelectorAll(sel).forEach(function(b) {
      b.classList.remove('bg-indigo-200', 'font-bold', 'text-indigo-800');
    });
  }
  function activate(b) {
    b.classList.add('bg-indigo-200', 'font-bold', 'text-indigo-800');
  }

  document.querySelectorAll('.filter-btn').forEach(function(btn) {
    btn.addEventListener('click', function() {
      var g = btn.getAttribute('data-filter-group');
      var v = btn.getAttribute('data-filter-value');
      deactivate('.filter-btn[data-filter-group="' + g + '"]');
      activate(btn);
      if (g === 'type') activeType = v;
      if (g === 'diff') activeDiff = v;
      if (g === 'tier') activeTier = v;
      if (g === 'dom') activeDom = v;
      applyFilter();
    });
  });

  document.querySelectorAll('.sort-btn').forEach(function(btn) {
    btn.addEventListener('click', function() {
      deactivate('.sort-btn');
      activate(btn);
      activeSort = btn.getAttribute('data-sort');
      applySort(activeSort);
    });
  });

  document.getElementById('resetFilter').addEventListener('click', function(e) {
    e.preventDefault();
    activeType = activeDiff = activeTier = 'all';
    activeDom = 'AB'; activeSort = 'hot';
    deactivate('.filter-btn, .sort-btn');
    document.querySelectorAll('.filter-dom-btn[data-filter-value="AB"], .sort-btn[data-sort="hot"]').forEach(activate);
    applySort('hot');
    applyFilter();
  });

  document.querySelectorAll('.copy-cmd').forEach(function(btn) {
    btn.addEventListener('click', function() {
      var head = btn.closest('div');
      var shell = head ? head.parentElement : null;
      var code = shell ? shell.querySelector('code') : null;
      var text = code ? code.textContent : '';
      var done = function() {
        var old = btn.textContent;
        btn.textContent = '已复制 ✓';
        setTimeout(function() { btn.textContent = old; }, 1500);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, done);
      } else {
        var ta = document.createElement('textarea');
        ta.value = text; document.body.appendChild(ta); ta.select();
        try { document.execCommand('copy'); done(); } catch (err) {}
        document.body.removeChild(ta);
      }
    });
  });

  applySort('hot');
  applyFilter();
})();
</script>
"""


# ============================================================
# 主渲染
# ============================================================

def render_html(items: list) -> str:
    # 统计
    total = len(items)
    by_type = Counter(it.get("play_type", "tool_chain") for it in items)
    n_official = sum(1 for it in items if it.get("source_tier") == "S")
    avg_diff = sum(it.get("difficulty", 3) for it in items) / total if total > 0 else 3

    dom_cnt = Counter(it.get("domestic_level", "B") for it in items)
    n_ab = dom_cnt.get("A", 0) + dom_cnt.get("B", 0)
    week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    n_new = sum(1 for it in items
                if (it.get("_raw") or {}).get("created_at", "") >= week_ago)

    # Hero 副标题按真实数据拼，不写死
    hero_sub = (f"本周从 GitHub 挑出 {total} 个能跑起来的 AI 项目 · "
                f"{n_ab} 个国内可直接上手 · 每条都附可复制的运行命令")

    # 加载教程缓存（v5 教程社区）
    cache = {}
    cache_file = _Path(__file__).parent / "data" / "tutorials_cache.json"
    if cache_file.exists():
        try:
            with open(cache_file, encoding="utf-8") as f:
                cache = json.load(f)
        except (json.JSONDecodeError, OSError):
            cache = {}

    import hashlib
    def _cache_key(item):
        title_hash = hashlib.md5(item.get("title", "").encode("utf-8")).hexdigest()[:8]
        return f"{safe_filename(item.get('source_id', 'unknown'))}-{title_hash}"

    def _render_with_tutorial(item, idx):
        ckey = _cache_key(item)
        tut = cache.get(ckey, {}).get("tutorial", {})
        tutorial_url = f"tutorials/{safe_filename(ckey)}.html" if tut and not tut.get("_fallback") else ""
        return render_card(item, idx, tutorial_url)

    cards = "\n".join(_render_with_tutorial(it, i) for i, it in enumerate(items, 1))

    # 头部导航 + 顶部 logo
    today = datetime.now().strftime("%Y-%m-%d")

    return f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>GitHub 本周热榜 · AI玩法实验室</title>
<meta name="description" content="每周从 GitHub 挑出热度高、star 多、国内能跑起来的 AI 开源项目，附可复制的运行命令与国内平替指引">
<link rel="stylesheet" href="assets/tailwind.css">
<style>
  body {{ font-family: "PingFang SC", "Microsoft YaHei", system-ui, sans-serif; }}
  .play-card {{ transition: all .2s ease; }}
  .filter-btn {{ transition: all .15s ease; cursor: pointer; user-select: none; }}
  .filter-btn:hover {{ transform: translateY(-1px); }}
</style>
</head>
<body class="bg-slate-50 text-slate-900">

<!-- 顶部导航 -->
<nav class="bg-white border-b border-slate-200 sticky top-0 z-40">
  <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8">
    <div class="flex items-center justify-between h-16">
      <a href="index.html" class="flex items-center gap-2">
        <span class="text-2xl">\U0001f30d</span>
        <span class="font-bold text-lg">AI Frontier</span>
        <span class="text-xs text-slate-400 ml-2">| 全球AI前沿</span>
      </a>
      <div class="hidden md:flex items-center gap-6 text-sm font-medium">
        <a href="index.html" class="text-slate-600 hover:text-slate-900">资讯</a>
        <a href="playground.html" class="text-slate-900 border-b-2 border-indigo-500">玩法实验室</a>
        <a href="tutorials/index.html" class="text-slate-600 hover:text-slate-900 flex items-center gap-1">全部教程</a>
        <a href="archive.html" class="text-slate-600 hover:text-slate-900">📅 往期资讯</a>
        <a href="search.html" class="text-slate-600 hover:text-slate-900">🔍 站内搜索</a>
        <a href="daily-brief-{today}.html" class="text-slate-600 hover:text-slate-900">日报</a>
      </div>
    </div>
  </div>
</nav>

<!-- Hero -->
<header class="bg-gradient-to-br from-indigo-600 via-purple-600 to-pink-600 text-white">
  <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-12 sm:py-16">
    <div class="text-xs font-bold tracking-widest uppercase opacity-80 mb-2">PLAYGROUND</div>
    <h1 class="text-3xl sm:text-4xl lg:text-5xl font-bold mb-4">\U0001f3ae AI玩法实验室</h1>
    <p class="text-lg sm:text-xl opacity-90 mb-6 max-w-3xl">
      {hero_sub}
    </p>

    <!-- 数据 -->
    <div class="grid grid-cols-2 sm:grid-cols-4 gap-4 max-w-3xl">
      <div class="bg-white/10 backdrop-blur border border-white/20 rounded-xl p-4">
        <div class="text-2xl sm:text-3xl font-bold">{total}</div>
        <div class="text-sm opacity-80 mt-1">玩法项目</div>
      </div>
      <div class="bg-white/10 backdrop-blur border border-white/20 rounded-xl p-4">
        <div class="text-2xl sm:text-3xl font-bold">{n_ab}</div>
        <div class="text-sm opacity-80 mt-1">国内可实践</div>
      </div>
      <div class="bg-white/10 backdrop-blur border border-white/20 rounded-xl p-4">
        <div class="text-2xl sm:text-3xl font-bold">{n_new}</div>
        <div class="text-sm opacity-80 mt-1">本周新建</div>
      </div>
      <div class="bg-white/10 backdrop-blur border border-white/20 rounded-xl p-4">
        <div class="text-2xl sm:text-3xl font-bold">{avg_diff:.1f}</div>
        <div class="text-sm opacity-80 mt-1">平均难度\uff085=最易\uff09</div>
      </div>
    </div>
  </div>
</header>

<!-- 主体 -->
<main class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-10">

  <!-- 筛选器 -->
  {render_filters(items)}

  <!-- 卡片网格 -->
  <div id="playGrid" class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-5">
    {cards}
  </div>

  <!-- 空状态 -->
  <div id="playEmpty" style="display:none;" class="mt-12 text-center py-16 bg-white rounded-2xl border border-slate-200">
    <div class="text-5xl mb-3">\U0001f914</div>
    <div class="text-slate-500">当前筛选条件下暂无玩法，试试调整筛选器。</div>
    <button onclick="document.getElementById('resetFilter').click()" class="mt-4 text-indigo-600 hover:underline text-sm">
      重置筛选条件
    </button>
  </div>

</main>

<!-- 底部 -->
<footer class="bg-slate-900 text-slate-400 mt-20">
  <div class="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-10 text-center text-sm">
    <p>\U0001f30d AI Frontier \u00b7 全球 AI 前沿资讯 \u00b7 玩法实验室</p>
    <p class="mt-2 text-xs opacity-60">来源：GitHub 近 7 天热门 AI 开源项目 · 已剔除资源清单、停维护项目与国内不可行项目 · 等级判定依据 README，如有误判欢迎反馈 \u00b7 点项目标题看概述、效果展示与「装完之后怎么用」</p>
  </div>
</footer>

{JS_FILTER}
{render_floating_home(href="index.html", label="返回首页")}
</body>
</html>
'''


def main():
    if not INPUT_FILE.exists():
        print(f"[ERROR] {INPUT_FILE} 不存在，先跑 fetch_ai_play.py + score_play.py")
        sys.exit(1)
    with open(INPUT_FILE, encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("items", [])
    print(f"\U0001f3ae 渲染 {len(items)} 条玩法到 playground.html")

    html = render_html(items)
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_FILE.write_text(html, encoding="utf-8")
    print(f"[OK] {OUTPUT_FILE}  ({len(html.encode('utf-8'))/1024:.1f} KB)")


if __name__ == "__main__":
    main()
