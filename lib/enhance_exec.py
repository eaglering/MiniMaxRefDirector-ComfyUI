"""提示词增强技能池运行时（resources/skill_enhances）。

从 spa_server.py 下沉的共用实现：seed.json 清单读取、路径校验、script /
context_script 加载与链式执行。供三处复用：
- spa_server.py 的 skill_enhances 系列路由（列表 / 文档 / prompt_enhance）
- lib/skill_market.py（市场安装时生成/校验 seed.json 条目）
- lib/proxy_api.py（中间代理对回复做 script 本地后处理）

文件式管理约定（seed.json）：
- id 全局唯一；doc = md 文档（注入 system 指令）；script = py 脚本（LLM 生成后
  链式执行 run(text, ctx) -> str）；context_script = py 脚本（LLM 生成前执行
  build_context(description, ctx) -> str，返回值拼入 system）。
- 路径相对本目录，支持子目录技能包；增删技能改清单 + 放文件即可，无需重启。
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import logging
import os
import re

log = logging.getLogger(__name__)

_SKILL_ENHANCES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "resources", "skill_enhances",
)

# 通用路由桥接适配器（中间件内置，见 resources/skill_enhances/_route_bridge.py）：
# 技能包含 scripts/route_reference.py 且未声明 context_script 时自动登记，
# 由中间件在 LLM 调用前代跑检索并注入结果，技能包文件保持只读不改。
_ROUTE_BRIDGE_PATH = os.path.join(_SKILL_ENHANCES_DIR, "_route_bridge.py")
_ROUTE_SCRIPT_REL = ("scripts", "route_reference.py")

# 桥接技能的 doc 注入前转写：剥离「让 LLM 自己执行命令」的代码块与相关行，
# 并追加运行环境说明（命令由中间件代跑，环境无命令执行/文件推送能力）。
_CMD_FENCE_RE = re.compile(r"```[^\n]*\n[^`]*?route_reference\.py[^`]*?```", re.S)
_BRIDGE_DOC_NOTE = (

    "\n\n---\n\n"
    "> **运行环境说明（中间件注入，覆盖本文档中与本说明冲突的操作性要求）**：\n"
    "> 本环境为单轮提示词增强，无命令执行、无文件推送、无多轮确认能力；\n"
    "> 文中涉及检索/读正文的命令均已由中间件代为执行，检索结果见下方「检索资料」部分；\n"
    "> 请直接依据注入资料完成创作输出，不要尝试执行命令，不要要求推送 GIF 样本文件，"
    "> 不要输出等待确认的多轮流程。"
)


def doc_for_llm(item: dict, content: str) -> str:
    """技能 doc 注入 LLM 前的转写：桥接技能剥离命令代码块并附环境说明。

    非桥接技能原样返回；仅内存转写，不改技能包文件。
    """
    if not item.get("_bridged"):
        return content
    content = _CMD_FENCE_RE.sub("", content)
    content = "\n".join(
        ln for ln in content.splitlines() if "route_reference.py" not in ln
    )
    return content + _BRIDGE_DOC_NOTE

# md 全文上限（字符）。本地 Strata 引擎受 64K 上下文约束，200K 字符的
# 大型技能文档会占满 160K+ tokens 导致 HTTP 400；24K 字符约 20K tokens，
# 保留核心规则且给会话历史和全局提示词留出余量。
ENHANCE_DOC_MAX = 24_000
ENHANCE_SCRIPT_TIMEOUT = 30.0      # 单个脚本执行超时（秒）
CONTEXT_TIMEOUT = ENHANCE_SCRIPT_TIMEOUT * 2  # context_script 含预检索，超时翻倍


def skill_enhances_dir() -> str:
    """skill_enhances 根目录绝对路径。"""
    return _SKILL_ENHANCES_DIR


def enhance_rel_path(rel: str) -> str | None:
    """校验相对路径（仅允许本目录内、非绝对、无 .. 穿越），返回全路径。"""
    rel = str(rel or "").strip().replace("\\", "/")
    if not rel or os.path.isabs(rel) or ".." in rel.split("/"):
        return None
    full = os.path.join(_SKILL_ENHANCES_DIR, *rel.split("/"))
    if not os.path.realpath(full).startswith(os.path.realpath(_SKILL_ENHANCES_DIR)):
        return None
    return full


def manifest() -> list[dict]:
    """读取 seed.json 技能清单（校验 doc/script 文件存在，路径穿越条目剔除）。

    返回条目含内部字段 _doc/_script/_context（全路径），对外用 public() 剥离。
    """
    path = os.path.join(_SKILL_ENHANCES_DIR, "seed.json")
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception:
        log.warning("[SPA] skill_enhances seed.json 读取失败", exc_info=True)
        return []
    items = data if isinstance(data, list) else (data.get("skills") or [])
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "").strip()
        if not sid:
            continue
        doc_full = enhance_rel_path(str(it.get("doc") or "")) if it.get("doc") else None
        script_full = enhance_rel_path(str(it.get("script") or "")) if it.get("script") else None
        context_full = enhance_rel_path(str(it.get("context_script") or "")) if it.get("context_script") else None
        # 路由型技能包自动桥接：包内有 scripts/route_reference.py 且未声明
        # context_script 时，登记通用适配器（技能包文件保持只读）。
        first_path = next((p for p in (doc_full, script_full, context_full) if p), None)
        pkg_dir = os.path.dirname(first_path) if first_path else ""
        bridged = False
        if context_full is None and pkg_dir and pkg_dir != _SKILL_ENHANCES_DIR \
                and os.path.isfile(os.path.join(pkg_dir, *_ROUTE_SCRIPT_REL)):
            context_full = _ROUTE_BRIDGE_PATH
            bridged = True
        out.append({
            "id": sid,
            "name": str(it.get("name") or sid),
            "description": str(it.get("description") or ""),
            "tags": [str(t).strip() for t in (it.get("tags") or []) if str(t).strip()],
            "hasDoc": bool(doc_full) and os.path.isfile(doc_full),
            "hasScript": bool(script_full) and os.path.isfile(script_full),
            "hasContext": bool(context_full) and os.path.isfile(context_full),
            "_doc": doc_full or "",        # 内部字段：doc 全路径（列表路由剥离）
            "_script": script_full or "",  # 内部字段：script 全路径（列表路由剥离）
            "_context": context_full or "",  # 内部字段：context_script 全路径（列表路由剥离）
            "_pkg": pkg_dir or "",         # 内部字段：技能包目录（桥接 build_context 用）
            "_bridged": bridged,           # 内部字段：是否路由桥接（doc_for_llm 转写用）
        })
    return out


def public(item: dict) -> dict:
    """剥掉内部路径字段后的技能条目（返回前端）。"""
    return {k: v for k, v in item.items() if not k.startswith("_")}


def doc_content(full_path: str) -> str:
    """读取 md 全文（超出上限截断）。"""
    with open(full_path, encoding="utf-8-sig") as f:
        return f.read(ENHANCE_DOC_MAX)


# 大型技能文档的上下文注入策略：保留开头版本说明 + 文末权威补丁，省略中间参考库。
_DOC_HEAD_KEEP = 4_000
_DOC_TAIL_MARKER = "第十一章 · v14"


def doc_for_context(item: dict, full_path: str) -> tuple[str, bool]:
    """返回适合 system 注入的文档文本与是否省略过内容。

    战斗技能 SKILL.md 约 37 万字符，整篇注入会占满 64K tokens。开头 4K
    是版本/优先级说明，文末「第十一章」是推翻旧规的权威补丁；两段合计
    约 22K 字符，能完整保留出稿依据且适配本地 Strata 的 64K 上下文。
    """
    with open(full_path, encoding="utf-8-sig") as f:
        content = f.read()
    if len(content) <= ENHANCE_DOC_MAX:
        return content, False
    head = content[:_DOC_HEAD_KEEP]
    idx = content.find(_DOC_TAIL_MARKER)
    tail = content[idx:] if idx >= 0 else ""
    note = "\n\n……（中间参考库已省略以适配 64K 上下文；以下为文末权威补丁全文）……\n\n"
    if tail:
        room = ENHANCE_DOC_MAX - len(head) - len(note)
        if room > 0:
            return head + note + tail[:room], True
    return head + "\n\n……（文档已截断）", True


def _checked_full(item: dict, key: str, label: str) -> str:
    """取清单条目的内部全路径字段，并复核确实位于 skill_enhances 目录内。"""
    full = str(item.get(key) or "")
    if not full or not os.path.isfile(full) \
            or not os.path.realpath(full).startswith(os.path.realpath(_SKILL_ENHANCES_DIR)):
        raise RuntimeError(f"技能「{item['name']}」{label} 路径非法")
    return full


def _load_script_fn(full_path: str):
    """importlib 加载脚本技能，返回 run(text, ctx) 函数（每次请求重新加载，支持热改）。"""
    spec = importlib.util.spec_from_file_location(
        f"mrd_skill_enhance_{abs(hash(full_path))}", full_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"脚本加载失败：{full_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fn = getattr(mod, "run", None)
    if not callable(fn):
        raise ValueError("脚本缺少 run(text, ctx) 函数")
    return fn


def run_context(item: dict, description: str, ctx: dict) -> str:
    """执行技能的 context_script（build_context(description, ctx) -> str），超时/异常即抛错。

    检索型技能（如 fight-video-create-skill）在 LLM 调用前运行，返回值拼接进
    system 指令，让单轮增强也能使用需要预检索的技能资料。
    """
    full = _checked_full(item, "_context", "context_script")
    spec = importlib.util.spec_from_file_location(
        f"mrd_skill_enhance_ctx_{abs(hash(full))}", full)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"context_script 加载失败：{full}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fn = getattr(mod, "build_context", None)
    if not callable(fn):
        raise ValueError("context_script 缺少 build_context(description, ctx) 函数")
    # 透传技能标识与包目录：通用桥接适配器（_route_bridge）据此定位包内检索 CLI
    call_ctx = {
        **ctx,
        "skill_id": item["id"],
        "skill_name": item["name"],
        "skill_root": str(item.get("_pkg") or ""),
    }
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fn, description, call_ctx)
        try:
            return str(future.result(timeout=CONTEXT_TIMEOUT))
        except concurrent.futures.TimeoutError as exc:
            raise RuntimeError(
                f"技能「{item['name']}」检索超时（>{CONTEXT_TIMEOUT:.0f}s）") from exc


def run_scripts(scripts: list[dict], text: str, ctx: dict) -> tuple[str, list[str]]:
    """按选择顺序链式执行脚本技能；单个超时/异常即中断并抛错（消息透传前端）。"""
    applied: list[str] = []
    for item in scripts:
        full = _checked_full(item, "_script", "script")
        fn = _load_script_fn(full)
        call_ctx = {**ctx, "skill_id": item["id"], "skill_name": item["name"]}
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(fn, text, call_ctx)
            try:
                out = future.result(timeout=ENHANCE_SCRIPT_TIMEOUT)
            except concurrent.futures.TimeoutError as exc:
                raise RuntimeError(
                    f"脚本技能「{item['name']}」执行超时（>{ENHANCE_SCRIPT_TIMEOUT:.0f}s）") from exc
        text = str(out)
        applied.append(item["id"])
    return text, applied


def build_ctx(description: str, extra: dict | None = None) -> dict:
    """构造传给脚本技能的 ctx（与 spa_server prompt_enhance 语义一致）。"""
    base = {"description": str(description or "")}
    base.update(extra or {})
    return base
