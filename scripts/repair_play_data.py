"""
repair_play_data.py
===================
v5.1（2026-11-30）存量数据修补：把 v5 首日抓错的内容按新规则重算。

起因（用户实测反馈）：桌面人形机器人项目的 Quick Start 显示 `make run`，
单独复制必然报错；卡片还写着「约 10min / 复制度 3/5」和编造的
「把 base_url 改成 dashscope 兼容端点」。

本脚本做四件事（全部复用正式流水线里的同一套判定函数，不另写一套逻辑）：
  1. 重新抓 README → 用新版 analyze_quick_start 重算命令，标记 needs_setup
  2. judge_hardware 判定需实体硬件的项目 → 从榜单剔除（开关在 play_gate.py）
  3. _note_is_grounded 校验 domestic_note → 编造的回退到规则层 note
  4. needs_setup 项目修正 why_try / 难度 / 复制度 / 耗时，并失效对应教程缓存

用法：
  python scripts/repair_play_data.py            # 预演，只打印不写盘
  python scripts/repair_play_data.py --apply    # 实际写盘
  python scripts/repair_play_data.py --offline  # 不联网，仅用本地文本兜底
"""

import sys
import re
import json
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _utf8  # noqa: F401

from fetch_github_trending import (
    analyze_quick_start, extract_config_hint, _PLACEHOLDER_RE, _get, RAW, API,
)
from play_gate import judge_hardware, judge_domestic, ALLOW_HARDWARE_PLAYS
from score_play import _note_is_grounded
from generate_tutorials import cache_key

DATA = Path(__file__).parent / "data"
SCORED = DATA / "scored_play.json"
RAW = DATA / "raw_play.json"
CACHE = DATA / "tutorials_cache.json"

# 只要命令里任意位置出现安装动词、且无占位符，就认为「原本就能直接执行」，
# 一律保留原命令 —— 不拿 README 靠后的源码构建段落去替换它。
_INSTALL_ANY = re.compile(
    r"\b(?:pip3?\s+install|npm\s+install|pnpm\s+install|yarn\s+install|npx\s+|"
    r"uv\s+(?:tool|pip|sync)|brew\s+install|winget\s+install|pipx\s+install|"
    r"curl\s+.{0,200}\|\s*(?:sh|bash|iex)|wget\s+.{0,200}\|\s*(?:sh|bash)|"
    r"irm\s+https?://|iwr\s+https?://|curl\s+-(?:LO|O|fsSL|L)\s+https?://|"
    r"docker\s+(?:run|compose)|go\s+install|cargo\s+install|git\s+clone|"
    r"make\s+setup|poetry\s+install|bash\s+<\(curl)",
    re.I,
)
_BAD_WHY = re.compile(
    r"clone.{0,14}(?:即可|就能)|即可启动|即可运行|直接运行|分钟跑起来|一键启动"
)


def _quick_readme(full_name: str) -> str:
    """轻量版 README 抓取：只试两个常见文件名、单次请求、短超时。

    正式流水线用的 fetch_readme 会对 5 个文件名各重试 2 次，遇到 README
    缺失的仓库可能卡 150 秒；修补 39 条存量数据时没必要。
    """
    urls = [
        (f"{RAW}/{full_name}/HEAD/README.md", "text/plain"),
        (f"{RAW}/{full_name}/HEAD/readme.md", "text/plain"),
        # raw.githubusercontent.com 偶发超时，走官方 API 兜底（不额外消耗配额）
        (f"{API}/repos/{full_name}/readme", "application/vnd.github.raw+json"),
    ]
    for url, acc in urls:
        data = _get(url, accept=acc, timeout=10, retries=2)
        if data:
            return data.decode("utf-8", errors="ignore")[:30000]
    return ""


def _probe(it: dict, readme: str) -> dict:
    """造一份带 readme_text 的临时副本，供闸门函数判定（不落盘）。"""
    p = dict(it)
    r = dict(it.get("_raw") or {})
    if readme:
        r["readme_text"] = readme[:12000]
    p["_raw"] = r
    return p


def main():
    apply = "--apply" in sys.argv
    offline = "--offline" in sys.argv
    print("=" * 72)
    print("v5.1 存量数据修补" + ("（写盘）" if apply else "（预演，不写盘）"))
    print("=" * 72)

    scored = json.loads(SCORED.read_text(encoding="utf-8"))
    raw_data = json.loads(RAW.read_text(encoding="utf-8")) if RAW.exists() else None
    cache = json.loads(CACHE.read_text(encoding="utf-8")) if CACHE.exists() else {}

    items = scored["items"]
    kept, removed_links, changed_keys, report = [], set(), set(), []

    for i, it in enumerate(items, 1):
        raw = it.setdefault("_raw", {})
        full = raw.get("full_name") or ""
        link = it.get("link") or ""
        changed_keys.add(cache_key(it))

        readme = ""
        if full and not offline:
            try:
                readme = _quick_readme(full)
            except Exception as e:
                print(f"  ! README 抓取失败 {full}: {type(e).__name__}")
        probe = _probe(it, readme)

        # ① 硬件闸门
        hw, ev = judge_hardware(probe)
        it["hardware_required"] = hw
        it["hardware_evidence"] = ev
        if hw and not ALLOW_HARDWARE_PLAYS:
            removed_links.add(link)
            report.append(("剔除·需实体硬件", full, " / ".join(ev[:2])))
            continue

        # ② Quick Start：保守策略，只重算「本身就不是可执行安装命令」的条目
        old_qs = (raw.get("quick_start") or "").strip()
        broken = (not old_qs or bool(_PLACEHOLDER_RE.search(old_qs))
                  or not _INSTALL_ANY.search(old_qs))
        meta = analyze_quick_start(readme) if readme else None
        if broken and meta and meta["quick_start"]:
            raw["quick_start"] = meta["quick_start"]
            raw["quick_start_kind"] = meta["quick_start_kind"]
            raw["needs_setup"] = meta["needs_setup"]
            raw["setup_hint"] = meta["setup_hint"]
            if old_qs != meta["quick_start"]:
                report.append(("命令修正", full,
                               f"{old_qs[:45]!r} -> {meta['quick_start'][:45]!r}"))
        else:
            raw["quick_start_kind"] = "install" if not broken else "start"
            raw["needs_setup"] = bool(broken)
            raw["setup_hint"] = ("" if not broken else
                                 "需先 git clone 仓库并按 README 完成部署与依赖安装；"
                                 "下方只是最后一步启动命令。")
        raw["config_hint"] = extract_config_hint(readme) if readme else (raw.get("config_hint") or "")

        # ③ 国内提示去编造
        note = it.get("domestic_note") or ""
        if note and not _note_is_grounded(note, it):
            _lvl, new_note, new_ev = judge_domestic(probe)
            it["domestic_note"] = new_note
            it["domestic_evidence"] = new_ev
            report.append(("国内提示去编造", full, note[:55]))

        # ④ 启动型命令：文案与评分不得再伪装成「10 分钟复制即用」
        if raw.get("needs_setup"):
            why = it.get("why_try") or ""
            if _BAD_WHY.search(why):
                it["why_try"] = ("需先 git clone 仓库并按 README 完成部署与依赖安装；"
                                 + (raw.get("setup_hint") or "下方命令只是启动入口。")[:80])
                report.append(("why_try 修正", full, why[:45]))
            it["difficulty"] = min(int(it.get("difficulty", 3) or 3), 2)
            it["playability_score"] = round(min(float(it.get("playability_score", 6) or 6), 6.0), 1)
            it["copyable_score"] = min(int(it.get("copyable_score", 3) or 3), 2)
            it["time_estimate"] = "视部署而定"
            report.append(("标记需前置步骤", full, raw.get("quick_start", "")[:45]))

        # README 全文不落盘
        raw.pop("readme_text", None)
        raw.pop("readme_head", None)
        kept.append(it)
        if i % 10 == 0:
            print(f"  … 已处理 {i}/{len(items)}")

    print("\n---- 变更明细 ----")
    for kind, name, detail in report:
        print(f"  [{kind}] {name}\n      {detail}")
    print(f"\n合计：{len(report)} 项变更；玩法 {len(items)} → {len(kept)} 条")

    if not apply:
        print("\n（预演结束，未写盘。加 --apply 实际执行）")
        return

    scored["items"] = kept
    scored["items_total"] = len(kept)
    SCORED.write_text(json.dumps(scored, ensure_ascii=False, indent=2), encoding="utf-8")

    if raw_data and removed_links:
        raw_data["items"] = [x for x in raw_data.get("items", [])
                             if (x.get("link") or "") not in removed_links]
        raw_data["items_total"] = len(raw_data["items"])
        RAW.write_text(json.dumps(raw_data, ensure_ascii=False, indent=2), encoding="utf-8")

    # 让受影响的教程用新逻辑重新生成；render_tutorials.py 会清理多余 HTML 页
    hit = [k for k in cache if k in changed_keys]
    for k in hit:
        cache.pop(k, None)
    CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写盘：scored_play.json / raw_play.json；失效教程缓存 {len(hit)} 篇")


if __name__ == "__main__":
    main()
