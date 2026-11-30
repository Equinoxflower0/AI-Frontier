"""
play_gate.py
============
玩法实验室 v5 双闸门：可实践性 + 国内可达性。

背景：旧版 is_actionable_play 只判断「链接是不是 github.com」，导致 HF Spaces、
需 ChatGPT Plus 的项目、以及 awesome-* 清单仓库全部混入，国内用户点进去跑不起来。

本模块输出国内可达性四级：
  A 本地直跑  —— 无需境外账号，clone 下来按命令跑
  B 国内平替  —— 需 LLM API 但可换国产模型 / HF 可走镜像
  C 需绕行    —— 依赖 HF 原站 / Colab / 境外 SaaS，折叠到进阶区
  D 不可行    —— 强绑 ChatGPT Plus / Claude / 境外付费且无平替 → 拒收

判定以规则词表为主（零 token），LLM 只在 score_play.py 里对同一次调用做复核，
不新增任何 LLM 请求次数。
"""

import re
from typing import Optional

DOMESTIC_META = {
    "A": {"label": "本地直跑", "emoji": "\U0001f7e2", "color": "emerald", "rank": 0},
    "B": {"label": "国内平替", "emoji": "\U0001f7e1", "color": "amber",   "rank": 1},
    "C": {"label": "需绕行",   "emoji": "\U0001f7e0", "color": "orange",  "rank": 2},
    "D": {"label": "不可行",   "emoji": "\U0001f534", "color": "red",     "rank": 3},
}

# ---------------------------------------------------------------------------
# v5.1（2026-11-30）：实体硬件项目闸门
# 起因：桌面人形机器人项目（需 BOM 采购 / 焊接 20 个舵机 / 3D 打印 25 件 /
# 刷树莓派镜像 / 烧录固件）被当成「约 10min、复制命令即可跑」的软件玩法收录。
# 玩法实验室的定位是「照着 README 就能在电脑上跑」，硬件项目不满足该前提。
# 想重新放开时把下面开关改成 True 即可（渲染层会加红色「需实体硬件」徽章）。
# ---------------------------------------------------------------------------
ALLOW_HARDWARE_PLAYS = False

# 核心词：几乎只在硬件项目里出现
_HARDWARE_CORE = [
    r"\bBOM\b|物料清单",
    r"舵机|总线舵机|servo\s*motor|\bXL330\b",
    r"3D\s*打印|3d\s*print|结构件|打印件",
    r"焊接|电烙铁|热缩管|压线钳|焊点",
    r"树莓派|raspberry\s*pi|\bOpenRB\b|\bBMI088\b|\bESP32\b|\bArduino\b|主控板|舵机控制板",
    r"18650|电池组|锂电池",
    r"人形机器人|机械臂|robot\s*arm|\bPCB\b|打板|步进电机|直流电机",
]
# 辅助词：单独出现不足以判定（软件项目也可能提到「串口」「标定」）
_HARDWARE_ACTION = [
    r"烧录|固件|刷镜像|\.img\.xz|接线|装配|螺丝|轴承|上电检查|杜邦线|分线|外壳",
]


def judge_hardware(item: dict) -> tuple:
    """返回 (是否需要实体硬件, 命中的核心词类别列表)。"""
    raw = item.get("_raw") or {}
    readme = raw.get("readme_text") or raw.get("readme_head") or ""
    local_text = " ".join(str(item.get(k) or "") for k in
                          ("title", "title_zh", "description", "summary_zh", "why_try"))
    text = " ".join([local_text, readme[:12000],
                     " ".join(raw.get("topics") or [])])
    core = [p for p in _HARDWARE_CORE if re.search(p, text, re.I)]
    action = [p for p in _HARDWARE_ACTION if re.search(p, text, re.I)]
    # 命中 ≥2 类核心词，或 1 类核心词 + ≥2 类硬件动作 → 判定为硬件项目
    needed = len(core) >= 2 or (len(core) == 1 and len(action) >= 2)
    # 存量数据已被 pop 掉 README 全文、且网络抓取失败时，用卡片文案里的
    # 强信号兜底，避免硬件项目重新漏网
    if not needed and not readme and re.search(
            r"机器人硬件|实体机器人|人形机器人|桌面机器人|需自购|需自备.{0,12}硬件|"
            r"物料清单|焊接|舵机|3D\s*打印|烧录固件", local_text, re.I):
        needed, core = True, ["卡片文案:硬件强信号"]
    return needed, core[:4]

# 强绑境外付费 / 账号，且没有可替换接口
_HARD_BLOCK = [
    r"chatgpt\s*plus", r"chatgpt\.com", r"chat\.openai\.com",
    r"claude\.ai", r"claude\s*pro", r"anthropic[_-]?api[_-]?key",
    r"midjourney", r"sora\.com", r"perplexity\s*pro",
    r"only\s+supports?\s+openai", r"requires?\s+an?\s+openai\s+api\s+key",
    r"必须.*(chatgpt|claude).*会员",
]

# 可替换 / 可本地化的信号
_REPLACEABLE = [
    r"openai[_-]?base[_-]?url", r"base[_-]?url", r"api[_-]?base",
    r"openai[_-]?compatible", r"compatible\s+api", r"custom\s+endpoint",
    r"deepseek", r"qwen", r"通义", r"glm-", r"zhipu", r"智谱",
    r"moonshot", r"kimi", r"siliconflow", r"硅基流动", r"dashscope",
    r"ollama", r"vllm", r"lm\s*studio", r"llama\.cpp", r"local\s+model",
    r"本地模型", r"自建模型", r"任意\s*openai",
]

# 涉及境外模型厂商 / 客户端登录：只认「必须提供 key / 必须登录」的强写法，
# 避免把「README 里顺带提到 OpenAI」的项目全部误判成需绕行。
_API_DEPENDENCY = [
    r"openai[_-]?api[_-]?key", r"openai\.api_key",
    r"requires?\s+(?:an?\s+)?openai", r"set\s+(?:your\s+)?openai",
    r"anthropic[_-]?api[_-]?key", r"claude\s+api\s+key",
    r"gemini[_-]?api[_-]?key", r"codex\s+login",
]

# 需绕行的境外资源信号
_OVERSEAS_RES = [
    r"huggingface\.co", r"huggingface_hub", r"from_pretrained",
    r"colab\.research\.google\.com", r"replicate\.com", r"gradio\.live",
    r"ngrok", r"openai\.com", r"api\.openai\.com",
]

# 镜像 / 国内下载通道（把 C 降级成 B）
_MIRROR = [
    r"hf-mirror", r"hf[_-]?endpoint", r"modelscope", r"魔搭",
    r"镜像站", r"国内镜像", r"mirror\.ghproxy",
]

# 本地直跑信号
_LOCAL = [
    r"no\s+api\s+key", r"fully\s+local", r"runs?\s+locally", r"offline",
    r"无需\s*(api|联网|账号)", r"纯本地", r"本地运行", r"本地部署",
    r"git\s+clone", r"pip\s+install", r"docker\s+(?:run|compose)",
    r"ollama\s+(?:run|pull)", r"uv\s+(?:run|sync)", r"npm\s+install",
]

_DEPRECATED = re.compile(
    r"\b(this project is|is)\s+(deprecated|no longer maintained|archived)\b|"
    r"\bwork in progress\b|\bnot ready for (production|use)\b|"
    r"已停止维护|不再维护|请勿用于生产",
    re.I,
)


def _hits(text: str, patterns: list) -> list:
    found = []
    for p in patterns:
        if re.search(p, text, re.I):
            found.append(p)
    return found


def judge_domestic(item: dict) -> tuple:
    """返回 (level, note, evidence list)。"""
    raw = item.get("_raw") or {}
    readme = raw.get("readme_text") or raw.get("readme_head") or ""
    qs = raw.get("quick_start") or ""
    text = " ".join([
        item.get("title", ""), item.get("description", ""),
        qs, readme[:8000], " ".join(raw.get("topics") or []),
    ])

    hard = _hits(text, _HARD_BLOCK)
    repl = _hits(text, _REPLACEABLE)
    overseas = _hits(text, _OVERSEAS_RES)
    mirror = _hits(text, _MIRROR)
    local = _hits(text, _LOCAL)
    api_dep = _hits(text, _API_DEPENDENCY)

    evidence = []
    for name, hs in (("hard", hard), ("replaceable", repl),
                     ("overseas", overseas), ("mirror", mirror),
                     ("api", api_dep), ("local", local)):
        if hs:
            evidence.append(f"{name}:{','.join(hs[:3])}")

    # D：强绑境外付费且完全无可替换接口
    if hard and not repl and not mirror:
        return "D", "强依赖 ChatGPT / Claude 等境外账号或付费 API，且未提供可替换接口，本站不收录。", evidence

    # B：有可替换接口，或 HF 资源有国内镜像
    # v5.1：不再写死 OPENAI_API_KEY / OPENAI_BASE_URL / 具体域名。
    # 旧版规则层自己就在编造变量名，LLM 有样学样编出 dashscope / compatible-mode。
    if repl or mirror:
        notes = []
        if repl:
            notes.append("如需填写模型 API Key，优先选 DeepSeek / 通义等国产兼容端点；"
                         "具体变量名和配置命令以 README 为准。")
        if mirror or _hits(text, [r"huggingface\.co", r"from_pretrained"]):
            notes.append("模型权重可走国内镜像或 ModelScope，具体地址以 README 为准。")
        return "B", " ".join(notes), evidence

    # C：依赖境外资源 / 境外模型客户端，且没有镜像或平替
    if overseas or api_dep:
        return "C", ("项目涉及境外模型 API 或客户端登录，需自备账号与网络；"
                     "若 README 提供兼容端点，可换成国产模型。"), evidence

    # A：有明确的本地运行命令且无境外依赖
    if local:
        if raw.get("needs_setup"):
            return "A", "无需境外账号；请先按 README 完成部署与依赖安装，再执行下方启动命令。", evidence
        return "A", "无需境外账号，按下方命令在本地安装运行即可。", evidence

    # 无明确信号：保守归 B，并在页面上提示以 README 为准
    return "B", "未在 README 中发现境外强依赖；具体配置方式以 README 为准。", evidence


def is_practicable(item: dict) -> tuple:
    """可实践性硬闸门，返回 (是否准入, 拒绝原因)。"""
    raw = item.get("_raw") or {}
    readme = raw.get("readme_text") or raw.get("readme_head") or ""
    qs = raw.get("quick_start") or ""
    stars = int(raw.get("stars") or 0)

    if not qs:
        return False, "无 Quick Start 命令"
    if len(readme) < 300:
        return False, "README 过短"
    if _DEPRECATED.search(readme[:4000]):
        return False, "项目已声明停止维护"
    # v5.1：需自购/组装实体硬件的项目不属于「照着 README 就能跑」的软件玩法
    if not ALLOW_HARDWARE_PLAYS:
        hw = item.get("hardware_required")
        if hw is None:
            hw, _ = judge_hardware(item)
        if hw:
            return False, "需自购实体硬件（非软件玩法）"
    if not raw.get("license") and stars < 200:
        return False, "无开源协议且 star 偏低"
    if raw.get("pool") == "本周活跃" and (raw.get("pushed_at") or "") < "2026-01-01":
        return False, "活跃池项目近期无更新"
    return True, ""


def apply_gate(items: list) -> tuple:
    """对候选跑双闸门，返回 (保留, 统计 dict)。D 级直接拒收。"""
    kept, stats = [], {"total": len(items), "practicable_reject": {},
                       "domestic": {"A": 0, "B": 0, "C": 0, "D": 0}}

    for it in items:
        # 硬件判定必须在 pop readme_text 之前完成，结果留给渲染层（开关打开时）
        hw, hw_evidence = judge_hardware(it)
        it["hardware_required"] = hw
        it["hardware_evidence"] = hw_evidence
        ok, reason = is_practicable(it)
        if not ok:
            stats["practicable_reject"][reason] = stats["practicable_reject"].get(reason, 0) + 1
            continue
        level, note, evidence = judge_domestic(it)
        stats["domestic"][level] += 1
        if level == "D":
            continue
        meta = DOMESTIC_META[level]
        it["domestic_level"] = level
        it["domestic_label"] = meta["label"]
        it["domestic_color"] = meta["color"]
        it["domestic_emoji"] = meta["emoji"]
        it["domestic_rank"] = meta["rank"]
        it["domestic_note"] = note
        it["domestic_evidence"] = evidence
        # README 全文不落盘，避免 raw_play.json 膨胀；只留证据与命令
        raw = it.setdefault("_raw", {})
        raw.pop("readme_text", None)
        raw.pop("readme_head", None)
        kept.append(it)

    stats["kept"] = len(kept)
    return kept, stats


def domestic_badge(item: dict) -> str:
    """渲染层用的徽章 HTML。"""
    level = item.get("domestic_level")
    if level not in DOMESTIC_META:
        return ""
    m = DOMESTIC_META[level]
    return (f'<span class="inline-flex items-center px-2 py-0.5 rounded-full '
            f'bg-{m["color"]}-50 text-{m["color"]}-700 text-xs font-semibold '
            f'border border-{m["color"]}-200" title="{item.get("domestic_note", "")}">'
            f'{m["emoji"]} {m["label"]}</span>')
