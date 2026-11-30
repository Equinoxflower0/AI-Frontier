"""
fetch_ai_play.py
================
AI 玩法实验室 - 采集入口（v5 · 2026-11-30 整体替换）

定稿策划：玩法实验室只保留一个来源 —— GitHub 上「近 7 天热度高、star 多、
且国内用户照着 README 就能跑」的 AI 开源项目。
HF Spaces / Product Hunt / Reddit / 国内媒体源 / awesome-* 清单仓库全部下线。

链路：
  fetch_github_trending.collect()  → 三路搜索 + README + Quick Start + 反刷量
  play_gate.apply_gate()           → 可实践性硬闸门 + 国内可达性四级（D 级拒收）
  本脚本                            → 清洗 / 去重 / 元数据富化 / 排序
  → scripts/data/raw_play.json

输出契约与 v4 完全一致（items / items_total / by_type / by_tier / fetched_at），
下游 score_play.py / render_playground.py / generate_tutorials.py 无需感知来源变化。
"""

import sys
import json
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _utf8  # noqa: F401

from sources_play_config import (
    infer_play_type, infer_tools, infer_difficulty, infer_copyable_score,
    TIME_ESTIMATE_DEFAULT,
)
from sources_config import reliability_of
from content_quality import strip_html, clean_link, dedupe_items
from fetch_github_trending import collect
from play_gate import apply_gate

OUTPUT_FILE = Path(__file__).parent / "data" / "raw_play.json"


def _clean_fields(item: dict) -> dict:
    item["title"] = strip_html(item.get("title", ""), max_len=200)
    item["description"] = strip_html(item.get("description", ""), max_len=400)
    item["link"] = clean_link(item.get("link", ""))
    return item


def _enrich(item: dict) -> dict:
    item.setdefault("play_type", infer_play_type(item))
    item.setdefault("difficulty", infer_difficulty(item))
    item.setdefault("copyable_score", infer_copyable_score(item))
    item.setdefault("tools", infer_tools(item))
    item.setdefault("time_estimate", TIME_ESTIMATE_DEFAULT.get(item["play_type"], "30min"))
    item.setdefault("is_demo", item["play_type"] == "runnable_demo")

    rl = reliability_of(item.get("source_type", "community"))
    item["source_tier"] = rl["level"]
    item["source_color"] = rl["color"]
    item["source_emoji"] = rl["emoji"]
    item["source_label"] = rl["label"]
    item["source_weight"] = rl["weight"]
    return item


def _dedupe(items: list) -> list:
    for it in items:
        it["source_weight"] = reliability_of(it.get("source_type", "community"))["weight"]
    return dedupe_items(items, title_key="title", link_key="link",
                        weight_key="source_weight", threshold=0.80,
                        guard_numbers=True)


def main():
    started = datetime.now(timezone.utc).isoformat()
    print("AI 玩法实验室 v5 · GitHub 本周热榜采集\n")

    # 1. 抓取（零 LLM token）
    candidates = collect()

    # 2. 双闸门：可实践性 + 国内可达性（D 级直接拒收）
    gated, gate_stats = apply_gate(candidates)
    print(f"\n[闸门] {gate_stats['total']} 条 → 准入 {gate_stats['kept']} 条")
    for reason, n in sorted(gate_stats["practicable_reject"].items(), key=lambda x: -x[1]):
        print(f"    - 可实践性拒绝 / {reason}: {n} 条")
    d = gate_stats["domestic"]
    print(f"    - 国内可达性: 本地直跑 {d['A']} / 国内平替 {d['B']} / "
          f"需绕行 {d['C']} / 不可行已拒 {d['D']}")

    # 3. 清洗 + 去重 + 富化
    items = [_clean_fields(it) for it in gated]
    items = [it for it in items if it.get("link")]
    before = len(items)
    items = _dedupe(items)
    print(f"    去重: {before} → {len(items)}")
    items = [_enrich(it) for it in items]

    # 4. 排序：国内可达性优先 → 7 日 star 增量 → 总 star
    def sort_key(it):
        raw = it.get("_raw") or {}
        return (
            it.get("domestic_rank", 3),
            -(raw.get("stars_7d") or 0),
            -raw.get("stars", 0),
        )
    items.sort(key=sort_key)

    by_type, by_tier = {}, {}
    for it in items:
        by_type[it["play_type"]] = by_type.get(it["play_type"], 0) + 1
        by_tier[it["source_label"]] = by_tier.get(it["source_label"], 0) + 1

    result = {
        "items": items,
        "items_total": len(items),
        "by_type": by_type,
        "by_tier": by_tier,
        "gate_stats": gate_stats,
        "fetched_at": started,
    }
    OUTPUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(f"\n{'=' * 40}")
    print(f"共 {len(items)} 条可实践玩法")
    print(f"  按类型: {by_type}")
    print(f"  按可信度: {by_tier}")
    print(f"  输出: {OUTPUT_FILE}")
    print(f"{'=' * 40}")


if __name__ == "__main__":
    main()
