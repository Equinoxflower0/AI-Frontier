"""
run_pipeline.py
===============
一键运行完整流水线：抓取 → 评分 → 渲染（v5 新增教程生成+渲染）

使用：
  python run_pipeline.py                   # 完整跑（规则评分）
  python run_pipeline.py --mode llm        # 完整跑（LLM 评分，需 API key）
  python run_pipeline.py --skip-fetch      # 跳过抓取（用已有数据）
  python run_pipeline.py --skip-score      # 跳过评分
  python run_pipeline.py --skip-tutorials  # 跳过教程生成（节省 token）
"""

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _utf8  # noqa: F401  —— 强制 UTF-8 输出，防止 GBK 控制台崩溃

SCRIPT_DIR = Path(__file__).parent


def run_step(label: str, args: list):
    print()
    print("=" * 70)
    print(f"▶ {label}")
    print("=" * 70)
    cmd = [sys.executable] + args
    r = subprocess.run(cmd, cwd=str(SCRIPT_DIR.parent))
    if r.returncode != 0:
        print(f"❌ {label} 失败（exit={r.returncode}）")
        sys.exit(1)


def build_css():
    """重新编译 Tailwind CSS。

    必须在所有页面渲染之后执行：Tailwind 按页面里实际出现的 class 生成样式，
    新渲染出来的页面若带来新 class，不重编译就会缺样式。
    找不到本地构建工具时只告警、不中断——旧 CSS 仍可用，其余产物不受影响。
    """
    print()
    print("=" * 70)
    print("▶ 步骤 14/14 · 编译 Tailwind CSS")
    print("=" * 70)

    root = SCRIPT_DIR.parent
    bin_name = "tailwindcss.cmd" if sys.platform == "win32" else "tailwindcss"
    local_bin = root / "node_modules" / ".bin" / bin_name

    if not local_bin.exists():
        print("⚠ 未找到 node_modules/.bin/tailwindcss，跳过 CSS 编译")
        print("  首次部署请先执行：npm install")
        print("  现有 assets/tailwind.css 继续可用，但新页面的新增 class 会缺样式")
        return

    cmd = [
        str(local_bin), "-c", "tailwind.config.js",
        "-i", "assets/tailwind.input.css",
        "-o", "assets/tailwind.css", "--minify",
    ]
    r = subprocess.run(cmd, cwd=str(root))
    if r.returncode != 0:
        print(f"⚠ CSS 编译失败（exit={r.returncode}），沿用旧 CSS")
        print("  若本次渲染引入了新 class，页面会缺对应样式")
    else:
        print("✅ CSS 已重新编译")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="rule", choices=["rule", "llm"],
                        help="rule=规则评分, llm=LLM 评分")
    parser.add_argument("--skip-fetch", action="store_true", help="跳过抓取（用已有数据）")
    parser.add_argument("--skip-score", action="store_true", help="跳过评分")
    parser.add_argument("--skip-tutorials", action="store_true", help="跳过教程生成（节省 token）")
    args = parser.parse_args()

    print("\n🚀 AI Frontier · 完整流水线")
    print(f"   mode = {args.mode}")
    print(f"   skip_fetch = {args.skip_fetch}")
    print(f"   skip_score = {args.skip_score}")

    if not args.skip_fetch:
        run_step("步骤 1/13 · 抓取资讯", ["scripts/fetch_ai_news.py"])

    if not args.skip_score:
        run_step(f"步骤 2/14 · 资讯评分+摘要（{args.mode} 模式）",
                 ["scripts/score_and_summarize.py", "--mode", args.mode])

    if not args.skip_fetch:
        run_step("步骤 3/14 · 抓取 AI玩法", ["scripts/fetch_ai_play.py"])

    if not args.skip_score:
        run_step(f"步骤 4/14 · 玩法 LLM 翻译+评分（{args.mode} 模式）",
                 ["scripts/score_play.py"])

    run_step("步骤 5/14 · 渲染日报", ["scripts/render_brief.py"])
    run_step("步骤 6/14 · 渲染首页", ["scripts/render_index.py"])
    run_step("步骤 7/14 · 渲染玩法实验室", ["scripts/render_playground.py"])

    # v5：教程改规则拼装「部署速通」页，零 LLM token
    if not args.skip_tutorials:
        run_step("步骤 8/14 · 规则拼装教程（零 token）",
                 ["scripts/generate_tutorials.py"])
        run_step("步骤 9/14 · 渲染教程详情页 + 索引页",
                 ["scripts/render_tutorials.py"])
    else:
        print()
        print("=" * 70)
        print("⏭ 跳过教程生成（--skip-tutorials）")
        print("=" * 70)

    # v5.2：项目详情页必须在 build_search_index / generate_seo / build_css 之前
    run_step("步骤 10/14 · 生成项目详情页（概述/效果/装完怎么用）",
             ["scripts/render_project_pages.py"])

    # 往期归档：扫描根目录所有 daily-brief-*.html，重建 archive.html
    run_step("步骤 11/14 · 渲染往期资讯归档", ["scripts/render_archive.py"])

    # 站内搜索：解析全部历史日报 → search-index.json
    run_step("步骤 12/14 · 构建站内搜索索引", ["scripts/build_search_index.py"])

    # SEO：sitemap / rss / robots（从本地实际页面与最新一期日报生成）
    run_step("步骤 13/14 · 生成 sitemap / RSS / robots", ["scripts/generate_seo.py"])

    # 必须在全部渲染之后：按最终页面的 class 生成样式
    build_css()

    print("\n" + "=" * 70)
    print("✅ 流水线完成！首页 + 日报 + 玩法实验室 + 项目详情 + 教程 + 归档 + SEO 均已更新")
    print("   🔎 项目详情：projects/index.html + 每个项目的详情页")
    if not args.skip_tutorials:
        print("   📚 教程页：tutorials/index.html + 详情页")
    print("   📅 往期归档：archive.html")
    print("   🔎 订阅与收录：rss.xml / sitemap.xml / robots.txt")
    print("=" * 70)


if __name__ == "__main__":
    main()