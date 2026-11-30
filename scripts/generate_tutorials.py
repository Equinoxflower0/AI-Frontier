"""
generate_tutorials.py
====================
AI 玩法实验室 · LLM 教程生成脚本（v1）

输入：scored_play.json + tutorials_cache.json（增量缓存）
输出：更新 tutorials_cache.json

策略：
1. 每天只对前 N 条玩法（按分数排序）生成完整教程，节省 token
2. 缓存：title+url 没变就复用，变了才重新生成
3. 中文玩法直接生成（已经是中文描述）
4. LLM 失败时回退（标记 skip，下次重试）
5. JSON 严格解析（剥 Markdown 包裹）
"""

import json
import os
import re
import sys
import time
import hashlib
from datetime import datetime, timezone
from pathlib import Path as _Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

sys.path.insert(0, str(_Path(__file__).parent))
import _utf8  # noqa: F401

from tutorials_schema import TUTORIAL_PROMPT_ZH, TUTORIAL_FIELDS
from content_quality import safe_filename

# ============================================================
# 路径 & 配置
# ============================================================
SCORED_FILE = _Path(__file__).parent / "data" / "scored_play.json"
CACHE_FILE = _Path(__file__).parent / "data" / "tutorials_cache.json"

MAX_NEW_TUTORIALS_PER_DAY = 20   # 每天最多生成 20 篇新教程（防 token 浪费）
MAX_TUTORIALS_TOTAL = 60         # 缓存上限（最热 60 篇）

# v5（2026-11-30 定稿）：GitHub 项目自带 README + Quick Start，长篇 LLM 教程
# 不再是刚需。改成规则拼装「部署速通」页 —— 零 LLM token，且避免整体替换后
# 每天 25 个全新仓库导致缓存天天 miss、跑满 20 篇长输出的 token 暴涨。
USE_LLM_TUTORIALS = False


def build_repo_tutorial(item: dict) -> dict:
    """规则版教程：直接从 README 的 Quick Start 拼装，零 LLM token。"""
    title = item.get("title_zh") or item.get("title", "未命名项目")
    raw = item.get("_raw") or {}
    qs = (raw.get("quick_start") or "").strip()
    stars = raw.get("stars", 0)
    lang = raw.get("language") or "以仓库 README 为准"
    lic = raw.get("license") or "未标注开源协议"
    note = item.get("domestic_note") or ""
    level = item.get("domestic_label") or "国内可实践"
    link = item.get("link", "")
    needs_setup = bool(raw.get("needs_setup"))
    setup_hint = (raw.get("setup_hint") or "").strip()
    hardware_required = bool(item.get("hardware_required"))

    cmds = [ln.strip() for ln in qs.splitlines()
            if ln.strip() and not ln.strip().startswith("#")][:6]
    # v5.1：启动型命令必须把「先部署」写成第一步骤，不能让读者直接照抄
    if needs_setup:
        steps = [{
            "title": "先完成部署（必做）",
            "content": (f"下方的运行命令是项目启动入口，单独复制会报错。先执行 "
                        f"git clone {link} 把仓库拉到本地、cd 进项目目录，"
                        f"再按 README 的部署章节安装 {lang} 依赖"
                        f"（本项目 {stars} stars，{lic}，国内可达性「{level}」）。"),
            "tip": setup_hint[:120] or "跳过这一步通常会报 No rule to make target / module not found",
        }]
    else:
        steps = [{
            "title": "准备环境",
            "content": f"打开仓库 {link} 阅读 README，准备 {lang} 运行环境。"
                       f"本项目目前 {stars} stars，{lic}，国内可达性判定为「{level}」。",
            "tip": "建议先 git clone 到本地，别直接在网页上照抄命令",
        }]
    for i, c in enumerate(cmds, 1):
        steps.append({"title": f"按 Quick Start 执行 · 第 {i} 步",
                      "content": c, "tip": "逐行执行；报依赖错误先看 requirements / pyproject"})
    if note:
        steps.append({"title": "国内环境适配", "content": note,
                      "tip": "换用国产模型端点或镜像后，其余命令不变"})
    steps.append({
        "title": "验证跑通",
        "content": "命令执行完成后，用 README 里的示例输入跑一遍；"
                   "若报错，优先查仓库 issues 里的同类问题。",
        "tip": "",
    })

    intro = (f"{title} 是 GitHub 近 7 天热门的 AI 开源项目。"
             f"这篇速通教程依据仓库 README 的运行命令整理。")
    if needs_setup:
        intro += "注意：下方的命令只是启动入口，需先按第 1 步完成部署与依赖安装。"
    elif hardware_required:
        intro += "注意：本项目需要自行采购与组装实体硬件，无法只在电脑上完成。"
    else:
        intro += "照着做即可在本地跑起来。"

    return {
        "intro": intro,
        "background": (item.get("summary_zh") or item.get("description") or "")[:300],
        "prerequisites": [
            {"name": "Git + 对应语言运行时", "desc": f"{lang} 环境，具体版本以 README 为准", "url": ""},
            {"name": "网络与依赖源", "desc": "建议配置国内 pip / npm 镜像，避免下载超时", "url": ""},
        ],
        "steps": steps,
        "expected_result": "命令执行成功后，可用 README 的示例输入得到项目演示效果。",
        "faq": [
            {"q": "需要境外账号或付费 API 吗？",
             "a": note or "本项目判定为国内可实践，按上方命令即可运行；如 README 另有要求请以原文为准。"},
            {"q": "依赖下载太慢怎么办？",
             "a": "把 pip / npm 换成国内镜像；涉及 HuggingFace 权重时可设 HF_ENDPOINT=https://hf-mirror.com。"},
        ],
        "variants": [],
        "summary": (item.get("summary_zh") or title)[:120],
    }

# 教程排序权重：playability_score * 1.5 + (可复制度 * 0.5)
SORT_WEIGHT_PLAYS = 1.5
SORT_WEIGHT_COPY = 0.5


# ============================================================
# LLM 调用（与 score_play.py 风格一致）
# ============================================================

def call_llm(prompt: str, api_key: str, base_url: str = "https://api.deepseek.com",
             model: str = "deepseek-chat", timeout: int = 60) -> str:
    """调用 DeepSeek 兼容 API，返回原始文本"""
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
        "max_tokens": 2000,
    }).encode()
    req = Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        result = json.loads(resp.read().decode())
    return result["choices"][0]["message"]["content"].strip()


def parse_llm_json(text: str) -> dict:
    """剥 Markdown 包裹 + 解析 JSON"""
    text = re.sub(r"^```(?:json)?\s*", "", text.strip())
    text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


# ============================================================
# 教程生成主逻辑
# ============================================================

def build_prompt(item: dict) -> str:
    """拼装教程生成的 LLM Prompt"""
    return TUTORIAL_PROMPT_ZH.format(
        title=item.get("title_zh") or item.get("title", "")[:200],
        source=item.get("source_name", "未知来源"),
        source_url=item.get("link", ""),
        play_type=item.get("play_type", "tool_chain"),
        difficulty=item.get("difficulty", 3),
        tools=", ".join(item.get("tools", [])) or "未标注",
        description=(item.get("description") or item.get("summary_zh") or "")[:500],
    )


def generate_one(item: dict, api_key: str) -> dict:
    """对一条玩法生成教程。

    v5 默认走规则版（零 LLM token）；把 USE_LLM_TUTORIALS 改回 True 可恢复
    旧的长文 LLM 教程。两条路径产出的字段结构完全一致，渲染层无需改动。
    """
    if not USE_LLM_TUTORIALS:
        return build_repo_tutorial(item)
    prompt = build_prompt(item)
    text = call_llm(prompt, api_key)
    tutorial = parse_llm_json(text)
    # 字段完整性校验（缺关键字段则视为失败）
    for f in ("intro", "background", "steps", "expected_result", "summary"):
        if f not in tutorial:
            raise ValueError(f"missing field: {f}")
    if not isinstance(tutorial.get("steps"), list) or len(tutorial["steps"]) < 2:
        raise ValueError("steps 数量不足")
    return tutorial


def fallback_tutorial(item: dict) -> dict:
    """LLM 失败时的占位教程（保留卡片展示 + 原文链接）"""
    title = item.get("title_zh") or item.get("title", "未命名玩法")
    return {
        "_fallback": True,
        "intro": f"本玩法来自 {item.get('source_name', '未知来源')}，LLM 暂未生成详细教程，可直接查看原文。",
        "background": item.get("description", "")[:300] or "暂无描述",
        "prerequisites": [],
        "steps": [
            {"title": "查看原文", "content": f"由于 token 限额或网络问题，本玩法暂未生成结构化教程。请直接访问原文链接查看详细内容。", "tip": ""}
        ],
        "expected_result": "",
        "faq": [],
        "variants": [],
        "summary": item.get("summary_zh", "")[:80] or title,
    }


# ============================================================
# 排序 + 缓存管理
# ============================================================

def calc_priority(item: dict) -> float:
    """教程生成优先级：可玩性 * 1.5 + 可复制度 * 0.5 + 难度加成（越简单越优先）"""
    plays = float(item.get("playability_score", 5))
    copy = float(item.get("copyable_score", 3))
    diff = float(item.get("difficulty", 3))  # 5 = 最简单
    return plays * SORT_WEIGHT_PLAYS + copy * SORT_WEIGHT_COPY + diff * 0.3


def load_cache() -> dict:
    """加载教程缓存，兼容空文件"""
    if CACHE_FILE.exists():
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def save_cache(cache: dict):
    """保存教程缓存"""
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def cache_signature(item: dict) -> str:
    """缓存签名：title + url 一致则视为同一玩法"""
    return f"{item.get('title', '')[:80]}|{item.get('link', '')[:120]}"


def cache_key(item: dict) -> str:
    """缓存 key：source_id + 标题 hash 前 8 位（解决同源多篇 key 冲突）

    source_id 必须做文件名安全化：HF Space 的 id 形如 "mfakename/Z-Image-Turbo"，
    带斜杠，直接当 key 会把 "/" 带进教程页文件名，Linux 上直接 FileNotFoundError。
    """
    title_hash = hashlib.md5(item.get("title", "").encode("utf-8")).hexdigest()[:8]
    return f"{safe_filename(item.get('source_id', 'unknown'))}-{title_hash}"


# ============================================================
# 主流程
# ============================================================

def main():
    if not SCORED_FILE.exists():
        print(f"[ERROR] 找不到 {SCORED_FILE}，先跑 score_play.py")
        sys.exit(1)

    with open(SCORED_FILE, encoding="utf-8") as f:
        data = json.load(f)
    items = data.get("items", [])
    print(f"📚 AI 玩法实验室 · 教程生成")
    print(f"   玩法总数：{len(items)}")

    # 加载 .env（DEEPSEEK_API_KEY）
    env_file = _Path(__file__).parent.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    api_key = os.environ.get("DEEPSEEK_API_KEY")
    if not api_key:
        print("[WARN] 未配置 DEEPSEEK_API_KEY，全部走 fallback（仅展示原文链接）")
    else:
        print("[OK] 检测到 API key，将 LLM 生成教程")

    # 加载缓存
    cache = load_cache()
    # v5 整体替换：旧版教程来自 HF / 媒体文章 / awesome 清单，与新玩法无关，
    # 一次性清空，避免旧条目占满 60 篇上限、也避免与新 key 混在缓存里。
    legacy = [k for k, v in cache.items()
              if (v.get("play_meta") or {}).get("source_id") != "github-trending"]
    if legacy:
        print(f"   v5 整体替换：清理 {len(legacy)} 篇旧版教程缓存")
        cache = {}
    print(f"   缓存命中：{len(cache)} 篇已生成教程")

    # 按优先级排序
    ranked = sorted(items, key=calc_priority, reverse=True)

    # 筛选待生成：不在缓存 OR 缓存签名不一致 OR fallback 占位
    to_generate = []
    for it in ranked:
        ckey = cache_key(it)
        sig = cache_signature(it)
        prev = cache.get(ckey)
        # 没有缓存 或 签名变了 或 上次 fallback → 加入待生成
        if not prev or prev.get("_sig") != sig or prev.get("tutorial", {}).get("_fallback"):
            to_generate.append(it)

    # 限制每天最多生成数量（按优先级取前 N）
    if len(to_generate) > MAX_NEW_TUTORIALS_PER_DAY:
        to_generate = to_generate[:MAX_NEW_TUTORIALS_PER_DAY]
    print(f"   待生成：{len(to_generate)} 篇（按优先级排序）")

    # 真正生成
    generated = 0
    fallback_cnt = 0
    for i, it in enumerate(to_generate, 1):
        ckey = cache_key(it)
        title = (it.get("title_zh") or it.get("title", ""))[:40]
        print(f"  [{i}/{len(to_generate)}] {title} ...", end="")

        tutorial = None
        if USE_LLM_TUTORIALS and api_key:
            try:
                tutorial = generate_one(it, api_key)
                generated += 1
                print(" ✓ LLM")
            except Exception as e:
                print(f" ⚠ {type(e).__name__}: {str(e)[:50]}")
                tutorial = fallback_tutorial(it)
                fallback_cnt += 1
        else:
            try:
                tutorial = generate_one(it, api_key)
                generated += 1
                print(" ✓ 规则（零 token）")
            except Exception as e:
                print(f" ⚠ {type(e).__name__}: {str(e)[:50]}")
                tutorial = fallback_tutorial(it)
                fallback_cnt += 1

        cache[ckey] = {
            "_sig": cache_signature(it),
            "tutorial": tutorial,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "play_meta": {  # 缓存元数据供渲染使用
                "title_zh": it.get("title_zh") or it.get("title", ""),
                "title_en": it.get("title", ""),
                "source_id": it.get("source_id", ""),
                "source_name": it.get("source_name", ""),
                "source_label": it.get("source_label", ""),
                "source_tier": it.get("source_tier", ""),
                "source_color": it.get("source_color", ""),
                "source_emoji": it.get("source_emoji", ""),
                "play_type": it.get("play_type", "tool_chain"),
                "difficulty": it.get("difficulty", 3),
                "time_estimate": it.get("time_estimate", "30min"),
                "tools": it.get("tools", []),
                "link": it.get("link", ""),
                "is_domestic": it.get("is_domestic", False),
                "tags": it.get("tags", []),
                "playability_score": it.get("playability_score", 5.0),
            },
        }
        time.sleep(0.6 if USE_LLM_TUTORIALS else 0.02)

    # 缓存上限：保留优先级最高的 MAX_TUTORIALS_TOTAL 条
    if len(cache) > MAX_TUTORIALS_TOTAL:
        item_map = {cache_key(it): it for it in items}
        sorted_cache_keys = sorted(
            cache.keys(),
            key=lambda k: calc_priority(item_map.get(k, {})),
            reverse=True
        )[:MAX_TUTORIALS_TOTAL]
        cache = {k: cache[k] for k in sorted_cache_keys if k in cache}
        print(f"   缓存清理：保留 {MAX_TUTORIALS_TOTAL} 篇优先级最高的教程")

    save_cache(cache)

    # 统计
    total = len(cache)
    real_cnt = sum(1 for v in cache.values() if not v.get("tutorial", {}).get("_fallback"))
    print(f"\n========================================")
    print(f"📚 教程生成完成")
    mode_txt = "LLM 生成" if USE_LLM_TUTORIALS else "依据 README 规则拼装（零 token）"
    print(f"   本次新生成：{generated} 篇（{mode_txt}）")
    print(f"   本次 fallback：{fallback_cnt} 篇")
    print(f"   缓存总数：{total} 篇（其中 {real_cnt} 篇完整版）")
    print(f"   输出文件：{CACHE_FILE}")
    print(f"========================================")


if __name__ == "__main__":
    main()