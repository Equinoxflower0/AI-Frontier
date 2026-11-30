"""
fetch_github_trending.py
========================
玩法实验室 v5 数据源：从 GitHub 拉取「近 7 天热度高、star 多、国内可实践」的 AI 项目。

设计要点（对应 2026-11-30 定稿策划）：
  - 三路搜索：① 本周新建仓库 ② 本周活跃老项目 ③ Top 候选的 star 增量复核
  - 反刷量：7 天内新建却 star 异常高、且 commit 数过少 → 剔除
  - README 抓取 + Quick Start 提取：抓不到可运行命令的项目不收
  - 全部网络请求零 LLM token；认证用内置 GITHUB_TOKEN，本地无 token 时自动降频

输出：候选条目 list[dict]，交由 fetch_ai_play.py 做闸门 / 去重 / 富化。
"""

import sys
import json
import re
import os
import time
import gzip
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

sys.path.insert(0, str(Path(__file__).parent))
import _utf8  # noqa: F401

from content_quality import has_ai_signal, strip_html

API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
USER_AGENT = "AI-Frontier-Play-Bot/2.0 (+https://equinoxflower0.github.io/AI-Frontier/)"

# ---------------- 可调参数 ----------------
WINDOW_DAYS = 7               # 新鲜度窗口
FALLBACK_DAYS = 14            # 候选不足时的放宽窗口
MIN_STARS_NEW = 50            # ① 新建仓库门槛
ACTIVE_MIN_STARS = 1000       # ② 活跃项目门槛下限
ACTIVE_MAX_STARS = 50000      # ② 活跃项目门槛上限（避开刷量巨仓）
ACTIVE_CREATED_AFTER = "2025-01-01"   # ② 活跃项目也要求不算太老
MIN_ITEMS = 15                # 低于此数触发放宽窗口
PER_QUERY = 25
MAX_NEW_POOL = 60             # 本周新建池最多抓多少份 README（主）
MAX_ACTIVE_POOL = 40          # 本周活跃池最多抓多少份 README（补）
MAX_STAR_DELTA_PROBE = 20     # 最多对多少候选做 star 增量复核（仅认证时）
README_LIMIT = 30000          # README 截断字符数

# 单词关键词，避免查询里出现空格导致 AND 数量超限
KEYWORDS = [
    "llm", "agent", "rag", "mcp", "diffusion",
    "ollama", "transformer", "chatbot", "deepseek", "qwen",
]

# 清单型仓库特征（书单不是能跑的项目）
LIST_REPO_RE = re.compile(
    r"\b(awesome|curated|list\s+of|resources|roadmap|cheat\s*sheet|"
    r"collection|papers|awesome-list|interview|模板合集)\b|"
    r"清单|合集|导航|资源汇总|论文列表",
    re.I,
)

# Quick Start 标题
# v5.1（2026-11-30）：旧版只认「标题开头就是关键词」，导致「## 软件部署」
# 因前面多了「软件」二字不匹配、「### 4. 从电脑同步代码」因编号前缀不匹配，
# 反而命中「## 使用教学」并抓到最后一步的 `make run`。现在允许编号前缀，
# 并补齐中文部署/环境/同步/编译类章节。
QS_HEADING_RE = re.compile(
    r"^#{1,4}\s*(?:\d+[\.、)]\s*)?(?:"
    r"quick\s*start|getting\s+started|installation|install|setup|deploy(?:ment)?|"
    r"usage|how\s+to\s+run|run|prerequisites|build|"
    r"快速开始|快速上手|安装|软件部署|部署|环境准备|环境配置|配置环境|"
    r"从电脑同步代码|同步代码|本地运行|运行|使用|上手|编译|构建|启动"
    r")[^\n]*$",
    re.I | re.M,
)
CODE_BLOCK_RE = re.compile(
    r"```(?:bash|sh|shell|console|zsh|python|powershell|cmd|dockerfile)?\s*\n(.*?)```",
    re.S | re.I,
)
RUN_CMD_RE = re.compile(
    r"^\s*(?:\$\s*)?(git\s+clone|pip\s+install|pip3\s+install|uv\s+(?:run|pip|sync)|"
    r"npm\s+(?:install|run|start)|pnpm\s+(?:install|run)|yarn\s+(?:install|dev)|"
    r"docker\s+(?:run|compose)|conda\s+create|make\s+\w+|python\s+\S+\.py|"
    r"ollama\s+(?:run|pull)|cargo\s+(?:run|install)|go\s+run|bash\s+\S+\.sh)\b.*$",
    re.I | re.M,
)

# 「安装型」命令：能作为上手第一步，单独复制即可开始
_SETUP_CMD_RE = re.compile(
    r"^\s*(?:git\s+clone|pip3?\s+install|uv\s+(?:sync|pip|run|tool)|"
    r"npm\s+(?:install|ci)|pnpm\s+install|yarn\s+install|"
    r"docker\s+(?:run|compose|build)|make\s+(?:setup|install)|conda\s+create|"
    r"curl\s+.{0,200}\|\s*(?:sh|bash)|wget\s+.{0,200}\|\s*(?:sh|bash)|"
    r"cargo\s+install|go\s+install|brew\s+install|apt\s+install|sudo\s+apt|"
    r"poetry\s+install|bun\s+install|npx\s+|pipx\s+install|winget\s+install|"
    r"\.?/\S*install\S*)",
    re.I | re.M,
)
# 「启动型」命令：必须已经 clone + 装好依赖，单独复制必然报错
_START_CMD_RE = re.compile(
    r"^\s*(?:make\s+(?:run|start|dev|serve|up)|npm\s+(?:run|start|dev)|"
    r"pnpm\s+(?:dev|start)|yarn\s+(?:dev|start)|"
    r"python3?\s+(?:main|app|server|run|demo)\S*\.py|python3?\s+-m\s+|"
    r"node\s+\S+\.js|docker\s+compose\s+up|\./\S+)",
    re.I | re.M,
)
# README 里真实出现过的配置线索（用于 prompt 与文案校验，杜绝 LLM 编造变量名）
_CONFIG_LINE_RE = re.compile(
    r"api[_-]?key|base[_-]?url|endpoint|voice-key|make\s+\w+-key|"
    r"export\s+[A-Z_]|\.env\b|OPENAI_|HF_|dashscope|compatible-mode",
    re.I,
)
# 占位符命令不能复制执行：README 里的 `git clone <本仓库地址>` / `YOUR_XXX` /
# `curl -fsSL ... | bash` 属于示例，抓进来只会制造第二个「看起来不能执行」的卡片
_PLACEHOLDER_RE = re.compile(r"<[^>]{1,40}>|YOUR_[A-Z_]+|\bTODO\b|\.\.\.|\bxxx\b", re.I)

_TOKEN = None


def _token() -> str:
    """优先环境变量（CI 注入），其次 .env 里的可选 GITHUB_TOKEN。"""
    global _TOKEN
    if _TOKEN is not None:
        return _TOKEN
    t = os.environ.get("GITHUB_TOKEN", "").strip()
    if not t:
        env_file = Path(__file__).parent.parent / ".env"
        if env_file.exists():
            for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("GITHUB_TOKEN="):
                    t = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    _TOKEN = t
    return t


def _sleep():
    """认证 30 次/分钟、匿名 10 次/分钟 → 匿名时放慢。"""
    time.sleep(0.8 if _token() else 2.2)


def _get(url: str, accept: str = "application/vnd.github+json",
         timeout: int = 20, retries: int = 3, want_headers: bool = False):
    """带重试的 GET；返回 bytes 或 (bytes, headers)。失败返回 None。"""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "en-US,en;q=0.9",
    }
    tok = _token()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    for attempt in range(retries):
        try:
            req = Request(url, headers=headers)
            with urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                enc = resp.headers.get("Content-Encoding", "")
                if enc == "gzip":
                    data = gzip.decompress(data)
                elif enc == "deflate":
                    data = zlib.decompress(data, -zlib.MAX_WBITS)
                if want_headers:
                    return data, dict(resp.headers)
                return data
        except HTTPError as e:
            # 403/429 多为限流，退避后重试
            if e.code in (403, 429) and attempt < retries - 1:
                time.sleep(3 * (attempt + 1))
                continue
            return None
        except (URLError, TimeoutError, OSError):
            if attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            return None
        except Exception:
            return None
    return None


def _date_since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def search_repos(query: str, per_page: int = PER_QUERY) -> list:
    """单次 GitHub 仓库搜索。返回 items（含 incomplete_results 检查）。"""
    from urllib.parse import urlencode
    url = f"{API}/search/repositories?" + urlencode({
        "q": query, "sort": "stars", "order": "desc", "per_page": per_page,
    })
    data = _get(url)
    if not data:
        return []
    try:
        j = json.loads(data)
    except Exception:
        return []
    if j.get("incomplete_results"):
        print(f"    [warn] 搜索结果不完整: {query[:60]}")
    return j.get("items", []) or []


def collect_candidates(window_days: int = WINDOW_DAYS) -> list:
    """三路搜索 → 合并去重 → 返回原始 repo dict 列表。"""
    since = _date_since(window_days)
    seen, repos = set(), []

    pools = [
        ("本周新建", f"{{kw}} in:name,description created:>={since} stars:>={MIN_STARS_NEW}"),
        ("本周活跃", f"{{kw}} in:name,description pushed:>={since} "
                     f"stars:{ACTIVE_MIN_STARS}..{ACTIVE_MAX_STARS} "
                     f"created:>={ACTIVE_CREATED_AFTER}"),
    ]

    for pool_name, tmpl in pools:
        got = 0
        for kw in KEYWORDS:
            q = tmpl.format(kw=kw)
            items = search_repos(q)
            for r in items:
                full = r.get("full_name") or ""
                if not full or full in seen:
                    continue
                seen.add(full)
                r["_pool"] = pool_name
                repos.append(r)
            got += len(items)
            _sleep()
        print(f"  [{pool_name}] {len(KEYWORDS)} 次搜索 / 命中 {got} 条 / 去重后累计 {len(repos)}")

    print(f"  GitHub 候选合计：{len(repos)} 个仓库")
    return repos


# ------------------------------------------------------------------
# README / Quick Start
# ------------------------------------------------------------------

def fetch_readme(full_name: str) -> str:
    """用 raw.githubusercontent.com 的 HEAD ref，避免额外消耗 API 额度。"""
    for name in ("README.md", "readme.md", "README.MD", "README.rst", "README.txt"):
        data = _get(f"{RAW}/{full_name}/HEAD/{name}",
                    accept="text/plain", timeout=15, retries=2)
        if data:
            try:
                return data.decode("utf-8", errors="ignore")[:README_LIMIT]
            except Exception:
                return ""
        time.sleep(0.15)
    return ""


_CMD_START_RE = re.compile(
    r"^(?:git|pip|pip3|uv|npm|pnpm|yarn|docker|conda|make|python|python3|node|npx|bun|"
    r"deno|cargo|go|bash|sh|curl|wget|ollama|llama|codex|omx|winget|irm|iex|sudo|"
    r"apt|brew|export|set|cd|cp|mv|chmod|systemctl|poetry|hatch|just|task|\./|\$)\b",
    re.I,
)
_DOC_LINE_RE = re.compile(r"^(?:[!\[][!\[]|\[!|\*\*|<!--|\||#{1,3}\s|>\s*\[|https?://\S+\s*$)")


def _clean_command_block(block: str) -> str:
    """把代码块清洗成可直接复制的命令：去掉注释、markdown 文档行、引用前缀。"""
    lines = []
    for raw in block.splitlines():
        ln = raw.strip()
        if not ln:
            continue
        ln = re.sub(r"^[>$]\s*", "", ln).strip()   # 去掉 shell 提示符 / markdown 引用
        ln = re.sub(r"\s+#\s.*$", "", ln).strip()  # 去掉行内注释（不影响 URL 里的 #）
        if not ln or ln.startswith("#") or _DOC_LINE_RE.match(ln):
            continue
        if "[![" in ln or "](" in ln:
            continue
        # v5.1：含占位符的行整行丢弃，绝不让示例文本冒充可复制命令
        if _PLACEHOLDER_RE.search(ln):
            continue
        lines.append(ln)
    return "\n".join(lines[:8]).strip()


def _quick_start_candidates(readme: str) -> list:
    """收集候选代码块。

    v5.1：旧版对每个标题只取「后 1600 字内的第一个代码块」，恰好抓到
    「使用教学 → 启动」下的 `make run`。现在每个标题取前 2 个代码块，
    再全文扫一遍含安装命令的块，最后统一定分选最优。
    """
    # 返回 (代码块, 是否位于某个 Quick Start 类标题下的第一个代码块)
    # 标题相关性很重要：否则 README 靠后的「从源码构建」段落会挤掉真正的 Quick Start
    candidates = []
    for m in QS_HEADING_RE.finditer(readme):
        chunk = readme[m.end(): m.end() + 2000]
        for j, cm in enumerate(list(CODE_BLOCK_RE.finditer(chunk))[:2]):
            candidates.append((cm.group(1), j == 0))
        if len(candidates) >= 16:
            break
    # 标准标题缺失 / 部署步骤藏在小标题下时，直接找含安装命令的块
    for cm in CODE_BLOCK_RE.finditer(readme[:25000]):
        if _SETUP_CMD_RE.search(cm.group(1)):
            candidates.append((cm.group(1), False))
        if len(candidates) >= 22:
            break
    if not candidates:
        found = [mm.group(0).strip() for mm in RUN_CMD_RE.finditer(readme[:8000])]
        if found:
            candidates.append(("\n".join(found[:6]), False))
    return candidates


def _score_command_block(cmd: str, heading_first: bool = False) -> tuple:
    """返回 (得分, 安装命令数, 是否纯启动命令)。优先「简洁、可直接执行」。"""
    if len(cmd) < 8 or len(cmd) > 600:
        return -999, 0, False
    lines = [ln for ln in cmd.splitlines() if ln.strip()]
    # 至少一行必须以命令动词开头，杜绝把 markdown 说明当成运行命令
    if not any(_CMD_START_RE.match(ln) for ln in lines):
        return -999, 0, False
    setup_hits = len(_SETUP_CMD_RE.findall(cmd))
    start_hits = len(_START_CMD_RE.findall(cmd))
    score = min(setup_hits, 3) * 6
    if re.search(r"^\s*git\s+clone", cmd, re.I | re.M):
        score += 3
    if re.search(r"^\s*cd\s+", cmd, re.I | re.M):
        score += 1
    # 单行安装命令最可靠（pip install X / curl…|sh / npx X），优先保留
    if len(lines) == 1 and setup_hits >= 1:
        score += 8
    if len(lines) > 1:
        score += 1
    if heading_first:
        score += 6
    start_only = setup_hits == 0 and start_hits > 0
    if start_only:
        score -= 5
    return score, setup_hits, start_only


def extract_config_hint(readme: str, limit: int = 6) -> str:
    """抽 README 里真实出现过的配置行，供评分 prompt 引用、并校验文案。

    只收 <200 字的短行，避免把 markdown 表格/长段落塞进数据文件。
    """
    lines = []
    for ln in readme[:25000].splitlines():
        s = ln.strip()
        if s and len(s) < 200 and _CONFIG_LINE_RE.search(s):
            lines.append(s)
        if len(lines) >= limit:
            break
    return " | ".join(lines)[:300]


def analyze_quick_start(readme: str) -> dict:
    """提取 Quick Start，并判定它是不是「需要前置步骤的启动命令」。"""
    empty = {"quick_start": "", "quick_start_kind": "", "needs_setup": False,
             "setup_hint": "", "command_score": -999}
    if not readme:
        return empty
    best, best_score, start_only = "", -999, False
    for block, heading_first in _quick_start_candidates(readme):
        cmd = _clean_command_block(block)
        sc, _setup_hits, so = _score_command_block(cmd, heading_first)
        if sc > best_score:
            best, best_score, start_only = cmd, sc, so
    if not best:
        return empty
    hint = ""
    if start_only:
        if re.search(r"^\s*make\s+", best, re.I | re.M):
            hint = ("需先 git clone 仓库并 cd 进项目目录，按 README 的部署章节执行 "
                    "make setup 装好依赖；下方只是最后的启动命令。")
        elif re.search(r"^\s*(?:npm|pnpm|yarn)\s+", best, re.I | re.M):
            hint = "需先 git clone 仓库并执行 npm install 安装依赖；下方只是启动命令。"
        elif re.search(r"^\s*python", best, re.I | re.M):
            hint = ("需先 git clone 仓库，按 README 安装 requirements / pyproject 依赖；"
                    "下方只是启动入口。")
        else:
            hint = "需先 git clone 仓库并按 README 完成部署与依赖安装；下方只是启动命令。"
    return {
        "quick_start": best,
        "quick_start_kind": "start" if start_only else "install",
        "needs_setup": start_only,
        "setup_hint": hint,
        "command_score": best_score,
    }


def extract_quick_start(readme: str) -> str:
    """向后兼容：只需命令文本时调用本函数。"""
    return analyze_quick_start(readme)["quick_start"]


def looks_like_list_repo(name: str, desc: str, readme: str) -> bool:
    """判断是不是 awesome-* 之类的链接清单。"""
    head = f"{name} {desc}"
    if LIST_REPO_RE.search(head):
        return True
    if readme:
        body = readme[:12000]
        links = len(re.findall(r"\[[^\]]+\]\(https?://", body))
        code = len(CODE_BLOCK_RE.findall(body))
        if links >= 25 and code == 0:
            return True
        if len(body) < 300 and links >= 8:
            return True
    return False


# ------------------------------------------------------------------
# 反刷量 / star 增量
# ------------------------------------------------------------------

def suspicious_star_spike(repo: dict, window_days: int = WINDOW_DAYS) -> bool:
    """7 天内新建却 star 异常高、commit 又很少 → 疑似刷量/仿冒。"""
    stars = int(repo.get("stargazers_count") or 0)
    created = (repo.get("created_at") or "")[:10]
    if created < _date_since(window_days) or stars < 3000:
        return False
    full = repo.get("full_name", "")
    data = _get(f"{API}/repos/{full}/commits?per_page=5", timeout=15, retries=2)
    if not data:
        return False
    try:
        commits = json.loads(data)
    except Exception:
        return False
    return isinstance(commits, list) and len(commits) < 5


def estimate_star_delta(full_name: str, total_stars: int, window_days: int = WINDOW_DAYS):
    """用 stargazers 最后一页的 starred_at 估算近 N 日新增 star（排序信号，非精确值）。

    返回 int 或 None（失败/超大仓库）。限制：单页最多 100，故 >100/周 会低估。
    """
    if total_stars > 40000 or total_stars < 1:
        return None
    base = f"{API}/repos/{full_name}/stargazers?per_page=100"
    accept = "application/vnd.github.star+json"
    first = _get(base, accept=accept, timeout=15, retries=2, want_headers=True)
    if not first:
        return None
    data, headers = first
    link = headers.get("Link") or headers.get("link") or ""
    m = re.search(r'[?&]page=(\d+)>;\s*rel="last"', link)
    if m and int(m.group(1)) > 1:
        _sleep()
        data = _get(f"{base}&page={m.group(1)}", accept=accept, timeout=15, retries=2)
        if not data:
            return None
    try:
        arr = json.loads(data)
    except Exception:
        return None
    if not isinstance(arr, list) or not arr or not isinstance(arr[0], dict):
        return None
    since = (datetime.now(timezone.utc) - timedelta(days=window_days)).strftime("%Y-%m-%d")
    return sum(1 for s in arr if isinstance(s, dict) and (s.get("starred_at") or "")[:10] >= since)


# ------------------------------------------------------------------
# 跨期历史（近 7 天上榜过的仓库不重复上榜，实现「按周滚动」）
# ------------------------------------------------------------------
HISTORY_FILE = Path(__file__).parent / "data" / "play_history.json"


def load_history() -> dict:
    try:
        return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"repos": {}}


def prune_history(history: dict, days: int = WINDOW_DAYS) -> dict:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    repos = history.get("repos") or {}
    history["repos"] = {k: v for k, v in repos.items() if str(v)[:10] >= cutoff}
    return history


def filter_seen(repos: list, history: dict) -> list:
    seen = set((history.get("repos") or {}).keys())
    return [r for r in repos if r.get("full_name") not in seen]


def update_history(history: dict, full_names: list) -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    repos = history.setdefault("repos", {})
    for n in full_names:
        repos.setdefault(n, today)
    history["repos"] = prune_history(history)["repos"]
    history["updated_at"] = datetime.now(timezone.utc).isoformat()
    try:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False, indent=2),
                                encoding="utf-8")
    except OSError as e:
        print(f"    [warn] 玩法历史写入失败: {e}")
    return history


# ------------------------------------------------------------------
# 主入口
# ------------------------------------------------------------------

def collect() -> list:
    """返回可直接交给闸门的玩法条目 list[dict]。"""
    print("[GitHub 热榜] 开始采集（零 LLM token）")
    print(f"  认证状态: {'GITHUB_TOKEN 已注入' if _token() else '匿名（自动降频）'}")

    repos = collect_candidates(WINDOW_DAYS)
    if len(repos) < MIN_ITEMS:
        print(f"  候选 {len(repos)} < {MIN_ITEMS}，窗口放宽到 {FALLBACK_DAYS} 天")
        extra = collect_candidates(FALLBACK_DAYS)
        have = {r.get("full_name") for r in repos}
        repos.extend(r for r in extra if r.get("full_name") not in have)

    history = prune_history(load_history())
    before = len(repos)
    repos = filter_seen(repos, history)
    print(f"  跨期去重（近 {WINDOW_DAYS} 天已上榜）：{before} → {len(repos)}")

    # 基础硬过滤（不消耗额外请求）
    kept = []
    for r in repos:
        full = r.get("full_name") or ""
        if not full or r.get("fork") or r.get("archived") or r.get("disabled"):
            continue
        stars = int(r.get("stargazers_count") or 0)
        if stars < MIN_STARS_NEW:
            continue
        desc = (r.get("description") or "").strip()
        text = f"{full} {desc}"
        if not has_ai_signal(text) and not any(k in text.lower() for k in KEYWORDS):
            continue
        if LIST_REPO_RE.search(f"{full} {desc}"):
            continue
        kept.append(r)
    print(f"  基础过滤（非 fork / 非 archived / AI 相关 / 非清单）：{len(repos)} → {len(kept)}")

    # 分池配额：新建池是「本周热度」的主体，绝不能被高 star 老项目全挤掉。
    # 旧写法统一按 star 排序取 Top60，实测 18 条上榜的全是活跃池老项目，
    # 本周新建一条都没有 —— 与「一周内热度高」的诉求相反。
    new_pool = sorted([r for r in kept if r.get("_pool") == "本周新建"],
                      key=lambda r: -int(r.get("stargazers_count") or 0))[:MAX_NEW_POOL]
    active_pool = sorted([r for r in kept if r.get("_pool") != "本周新建"],
                         key=lambda r: -int(r.get("stargazers_count") or 0))[:MAX_ACTIVE_POOL]
    kept = new_pool + active_pool
    print(f"  README 抓取配额：新建池 {len(new_pool)} + 活跃池 {len(active_pool)} = {len(kept)}")

    items, spike_rejected = [], 0
    for i, r in enumerate(kept, 1):
        full = r.get("full_name", "")
        if suspicious_star_spike(r):
            spike_rejected += 1
            continue
        readme = fetch_readme(full)
        if looks_like_list_repo(full, r.get("description") or "", readme):
            continue
        qs_meta = analyze_quick_start(readme)
        qs = qs_meta["quick_start"]
        if not qs:
            continue
        stars = int(r.get("stargazers_count") or 0)
        created = (r.get("created_at") or "")[:10]
        # 7 天内新建的仓库，全部 star 都是本周涨的 —— 最可靠的「一周热度」指标。
        # stargazers 的 star+json 时间戳接口匿名调用返回 401，故活跃池留空，
        # 只在 CI 认证时尝试复核。
        stars_7d = stars if created >= _date_since(WINDOW_DAYS) else None
        topics = r.get("topics") or []
        lic = (r.get("license") or {}).get("spdx_id") if r.get("license") else None
        desc = strip_html(r.get("description") or "", max_len=300)
        items.append({
            "title": f"{full} — {desc[:70]}" if desc else full,
            "link": r.get("html_url") or f"https://github.com/{full}",
            "description": desc,
            "pubDate": (r.get("pushed_at") or "")[:10],
            "source_id": "github-trending",
            "source_name": f"GitHub · {r.get('_pool', '本周热榜')}",
            "source_category": "玩法",
            "source_lang": "en",
            "source_type": "community",
            "play_type": "runnable_demo",
            "is_demo": True,
            "_trusted_actionable": True,
            "_raw": {
                "full_name": full,
                "stars": stars,
                "stars_7d": stars_7d,
                "forks": int(r.get("forks_count") or 0),
                "language": r.get("language"),
                "license": lic,
                "topics": topics,
                "created_at": (r.get("created_at") or "")[:10],
                "pushed_at": (r.get("pushed_at") or "")[:10],
                "default_branch": r.get("default_branch") or "main",
                "open_issues": int(r.get("open_issues_count") or 0),
                "pool": r.get("_pool", ""),
                "quick_start": qs,
                "quick_start_kind": qs_meta["quick_start_kind"],
                "needs_setup": qs_meta["needs_setup"],
                "setup_hint": qs_meta["setup_hint"],
                "config_hint": extract_config_hint(readme),
                "readme_text": readme[:8000],
            },
        })
        # raw.githubusercontent.com 不消耗 API core 额度，无需按 core 限流降频
        time.sleep(0.1)
        if i % 20 == 0:
            print(f"    README 抓取 {i}/{len(kept)} … 已准入 {len(items)}")

    print(f"  README/Quick Start 闸门后：{len(items)} 条（刷量剔除 {spike_rejected}）")

    # star 增量复核只对「活跃池 + 已认证」做；匿名时该接口恒返回 401，跳过。
    if _token():
        probed = 0
        for it in items:
            raw = it["_raw"]
            if raw.get("stars_7d") is not None:
                continue
            if probed >= MAX_STAR_DELTA_PROBE:
                break
            d = estimate_star_delta(raw["full_name"], raw["stars"])
            if d is not None:
                raw["stars_7d"] = d
            probed += 1
            _sleep()

    # 排序：7 日增量优先（有值才用），其次总 star
    items.sort(key=lambda x: -(x["_raw"].get("stars_7d") or 0) * 10
                            - x["_raw"].get("stars", 0))
    update_history(history, [it["_raw"]["full_name"] for it in items])
    print(f"  最终候选 {len(items)} 条，历史库已更新（{HISTORY_FILE.name}）")
    return items


if __name__ == "__main__":
    out = collect()
    print(json.dumps({
        "total": len(out),
        "top5": [{"name": i["_raw"]["full_name"],
                  "stars": i["_raw"]["stars"],
                  "stars_7d": i["_raw"]["stars_7d"],
                  "qs": i["_raw"]["quick_start"][:80]} for i in out[:5]],
    }, ensure_ascii=False, indent=2))
