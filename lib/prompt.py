
import json
import os
import re
import logging

import folder_paths
import torch
from PIL import Image

from .image import load_image_tensor
from .llm import (
    generate_prompt_with_api,
    generate_prompt_with_deepseek_proxy,
    generate_prompt_with_llama,
    generate_prompt_with_ollama,
    generate_prompt_with_strata,
    normalize_max_tokens,
)
from .path import resolve_input_path
from .skill_notes import render_skill_notes
from . import skill_db
from .utils import find_index, parse_generated_json

# ── 浏览器桥接站点映射 ─────────────────────────────────────────────────────
# vlm_mode "deepseek-proxy" / "doubao-proxy" / "qianwen-proxy"（别名 qwen-proxy）
# 共用同一网页会话 CDP 通道（lib/webchat_cdp.py，Playwright 附加真实 Chrome），
# 仅站点适配器不同；历史实现为浏览器扩展 WS 桥接（lib/deepseek_bridge.py）。
_PROXY_SITE_MODES = {
    "deepseek-proxy": "deepseek",
    "doubao-proxy": "doubao",
    "qianwen-proxy": "qwen",
    "qwen-proxy": "qwen",
}


def _proxy_site(vlm_mode: str) -> str | None:
    """vlm_mode 为浏览器桥接模式时返回站点（deepseek/doubao/qwen），否则 None。"""
    return _PROXY_SITE_MODES.get(str(vlm_mode or ""))

try:
    from comfy_api.latest import VideoFromFile
except ImportError:  # pragma: no cover
    from comfy_api.latest._input_impl import VideoFromFile

log = logging.getLogger(__name__)

def _save_frame_tensor(frame, out_path: str) -> None:
    """把 H3 解码出的一帧 [H, W, C] float 张量保存为 PNG。"""
    arr = (frame.clamp(0.0, 1.0) * 255.0).round().to(torch.uint8).cpu().numpy()
    Image.fromarray(arr).save(out_path)

def _extract_video_frames(video_path: str, video_start: int, video_duration: int):
    """从视频文件中提取首帧和尾帧图片路径。

    首帧位置 = video_start，尾帧位置 = video_start + video_duration（越界时取最后一帧）。
    返回 (首帧路径, 尾帧路径)；任一提取/保存失败时对应路径返回 ""。
    """
    try:
        abs_path = resolve_input_path(video_path)
        if not abs_path:
            log.warning(f"[MiniMaxRefDirector] video file not found: {video_path!r}")
            return "", ""
        frames = VideoFromFile(abs_path).get_components().images  # [N, H, W, C]
    except Exception as exc:
        log.warning(f"[MiniMaxRefDirector] failed to load video {video_path!r}: {exc}")
        return "", ""

    total = frames.shape[0]
    if total <= 0:
        return "", ""

    first_idx = max(0, min(int(video_start or 0), total - 1))
    last_idx = max(0, min(int(video_start or 0) + int(video_duration or 0), total - 1))

    try:
        out_dir = os.path.join(folder_paths.get_temp_directory(), "minimaxrefdirector")
        os.makedirs(out_dir, exist_ok=True)
        stem = os.path.splitext(os.path.basename(abs_path))[0]
        first_path = os.path.join(out_dir, f"{stem}_first.png")
        last_path = os.path.join(out_dir, f"{stem}_last.png")
        _save_frame_tensor(frames[first_idx], first_path)
        if last_idx == first_idx:
            last_path = ""
        else:
            _save_frame_tensor(frames[last_idx], last_path)
        return first_path, last_path
    except Exception as exc:
        log.warning(f"[MiniMaxRefDirector] failed to save extracted frames from {video_path!r}: {exc}")
        return "", ""

# 图像分析
def image_analysis(gguf_path: str, mmproj_path: str, prompt: str, 
                   image_path:str = "", seed: int = 42):
    image = load_image_tensor(image_path) if image_path else None
    return generate_prompt_with_llama(image=image, gguf_path=gguf_path, mmproj_path=mmproj_path, prompt=prompt, seed=seed)


# ── H3 skills 模板 ──────────────────────────────────────────────
# 模板统一放在 resources/skill_flows/h3-prompt-builder/（历史位于 prompt/，已整合）：
#   prompt.md                       历史旧导演台主模板（depreciate；已内置四字段写作指南）
#   h3-writing-guide.md             原独立写作指南（正文已并入 prompt.md，保留文件兼容旧调用）
#   prompt_translate_to_en.md       中→英翻译 skill（_translate_h3_prompt_to_en 加载）
#   minimaxh3_official_ref2v_prompt_writing.txt  官方原版六段式指南（存档，运行时不读取）
_H3_SKILLS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "resources", "skill_flows", "h3-prompt-builder",
)
_H3_SKILLS_TEMPLATE_PATH = os.path.join(_H3_SKILLS_DIR, "h3-writing-guide.md")
# 提示词翻译为英文的 skill 模板（非英文语言生成后调用）
_TRANSLATE_TO_EN_TEMPLATE_PATH = os.path.join(_H3_SKILLS_DIR, "prompt_translate_to_en.md")
# 音频关系 -> retention_analysis 文案模板（{n} 为 Audio 编号）
_AUDIO_RELATION_TEXT = {
    "fully_copy": "{n} is reused 1:1 as the target video's complete final audio track.",
    "partially_copy": "Only part of the timeline or selected audio layers of {n} are copied.",
    "reference": "the target speaker follows {n}'s voice timbre and measured delivery without copying the original signal.",
    "weak_reference": "Only broad similarity in category or atmosphere from {n} is retained.",
}

# ── 技能注入（lib/skill_notes.py）───────────────────────────────────────────
# 技能定义在 SQLite（类别 render_mode 决定注入方式）；指令块渲染只有一份实现，
# 服务端三种模式与三种网页桥接共用，本文件不再内置任何类别专用规则。
def _load_h3_skills_template(lang: str = "en") -> str:
    """加载四字段写作指南（兼容旧调用；历史主模板已内置该指南）。

    网页通道统一使用 h3-writing-guide 技能文档；本函数仅为旧服务端路径保留。
    """
    return _load_skill_doc("h3-writing-guide", _H3_SKILLS_TEMPLATE_PATH)


def _build_h3_prompt(skills: str, prompt: str, has_image: bool, duration_seconds: float = 0, lang: str = "en", skill_notes: str = "") -> str:
    """用通用模板（resources/skill_flows/h3-prompt-builder/prompt.md）组装 H3 生成提示词。

    - skills：兼容参数；历史主模板已内置写作指南，传值仅作兜底
    - skill_notes：分镜技能注入块（lib/skill_notes.py 按 DB 类别 render_mode 渲染；
      服务端与桥接共用同一份）
    - 模板与注入块均不申明触发词写法：camera motion 等触发词由用户写在全局提示词中
    """
    image_note = ""
    if has_image:
        image_note = (
            "- If a reference image is provided, analyze what is visible in it "
            "(scene, characters, lighting, atmosphere) and merge it with the "
            "user's input into \"detailed_description\". The image is not a "
            "first frame and must not be output as its own field.\n"
        )

    duration_note = ""
    if duration_seconds and duration_seconds > 0:
        duration_note = (
            "The target video's total duration is %.2f seconds. Plan the shot cut "
            "timestamps against this total: the cut timestamps must be strictly "
            "increasing, each one must lie inside the total duration, and the shots "
            "must jointly cover the full duration with every shot getting a "
            "reasonable, non-trivial share (avoid extremely short shots such as a "
            "2-second shot inside an 8-second video, and avoid one shot dominating "
            "almost the whole duration unless the action truly requires it). "
        ) % (float(duration_seconds))

    # 输出语言指令放在 prompt 末尾（模型注意力最强的位置），
    # 避免被模板中大量英文正文/示例带偏语言。
    # lang="auto"：跟随输入语言——检测输入中的中文字符占比，中文→中文模板
    # （与网页通道 WEB_CHAT_H3_SYSTEM 的语言跟随策略一致）
    if lang == "auto":
        zh_chars = len(re.findall(r"[\u4e00-\u9fff]", prompt or ""))
        lang = "zh" if zh_chars >= 10 else "en"
    if lang == "zh":
        lang_note = (
            "## Output Language\n"
            "IMPORTANT: All four JSON field values MUST be written entirely in Chinese "
            "(中文) with Chinese punctuation `，` `。` `？` `！`. Do NOT output English "
            "descriptions, even if the user's input is in English. Only the fixed "
            "structural markers ([Shot N], At MM:SS.mmm, <@...>, <#...>), the four "
            "field names, character names, and scene-visible text/dialogue may keep "
            "their original language.\n"
        )
    else:
        lang_note = (
            "## Output Language\n"
            "IMPORTANT: All four JSON field values MUST be written entirely in English. "
            "Only the fixed structural markers ([Shot N], At MM:SS.mmm, <@...>, "
            "<#...>), the four field names, character names, and scene-visible "
            "text/dialogue may keep their original language.\n"
        )

    notes = str(skill_notes or "").strip()

    return (
        _load_h3_builder_template()
        .replace("{{skills_guide}}", skills.strip())
        .replace("{{skill_notes}}", notes or "（本镜头未选择技能，按用户输入自由创作）")
        .replace("{{image_note}}", image_note)
        .replace("{{lang_note}}", lang_note)
        .replace("{{duration_note}}", duration_note)
        .replace("{{user_input}}", prompt)
    )


_H3_BUILDER_TEMPLATE_PATH = os.path.join(_H3_SKILLS_DIR, "prompt.md")

# 模板缺失时的最小兜底（内容与 resources 模板保持同样占位语义）
_H3_BUILDER_FALLBACK = """You are an expert video prompt writer.

## Skills Guide
{{skills_guide}}

## Selected Skills (skill_notes)
{{skill_notes}}

## Output Format
Output ONLY a JSON object with exactly these keys: "summary", "detailed_description",
"overall_soundscape", "non_diegetic_music". Fragments wrapped as `<!...>` are technical
keywords: keep the inner text verbatim and never translate or rewrite them.
Tag format is strict: no whitespace right after `<@` / `<#` / `<!` or before `>`, and
the name/content separator must be a half-width colon `:` (never the full-width `：`).
{{image_note}}{{lang_note}}

## User Input Prompt
{{duration_note}}{{user_input}}

Output ONLY the JSON object.
"""


def _load_skill_doc(key: str, fallback_path: str = "") -> str:
    """内置 H3 模板统一读取：DB（技能文档面板，用户可编辑）优先，文件回落。

    - key 为 skill_docs.builtin_key（h3-prompt-builder / h3-writing-guide /
      h3-translate-to-en），DB 无该行或读取失败时回落 resources/skill_flows 文件，
      保证流水线不断链。
    """
    try:
        doc = skill_db.get_doc(key=key)
        content = str(doc.get("content") or "")
        if content.strip():
            return content
    except Exception:
        pass
    if fallback_path:
        with open(fallback_path, "r", encoding="utf-8-sig") as f:
            return f.read()
    return ""


def _load_h3_builder_template() -> str:
    """加载 H3 主模板（骨架 + 占位符）。"""
    tpl = _load_skill_doc("h3-prompt-builder", _H3_BUILDER_TEMPLATE_PATH)
    if tpl.strip():
        return tpl
    log.warning(
        "[MiniMaxRefDirector] h3-prompt-builder template missing (db + %s)，使用内置兜底",
        _H3_BUILDER_TEMPLATE_PATH)
    return _H3_BUILDER_FALLBACK


# 生成h3提示词
_H3_DEFAULT_OPTIONS: dict = {
    "gguf_path": "",
    "mmproj_path": "",
    "provider": "GLM",        # vlm_mode="api" 时的服务商
    "api_key": "",            # vlm_mode="api" 时的 key 覆盖
    "ollama_model": "",       # vlm_mode="ollama" 时的模型名（空则回落 API 管理器 / "llava"）
    "ollama_base_url": "",    # vlm_mode="ollama" 时的端点（空则默认 http://localhost:11434/api/chat）
    "strata_model": "",       # vlm_mode="strata" 时的模型名（空则用 /v1/models 探测值 / "default"）
    "max_tokens": 4096,       # 单次输出上限
}


# 翻译时禁止改写的片段：<@主体名>、<#主体名:对白>、<d>[语言]对白</d>，
# 以及双引号（含全角引号）包裹的内容。
# 对白是视频实际发声内容、主体名可能含中文，均必须保持原语言。
# 引号保护：半角 "..." 与全角 \u201c...\u201d \u2018...\u2019。
# 注意：不含半角单引号 '...'，避免与英文撇号（don't / it's）冲突。
# （旧版还保护 <!技术词> 标记，随技能词典保护机制移除而删除。）
_PROTECTED_FRAGMENT_RE = re.compile(
    r"<@[^>]*>|<#[^>]*>|<d>.*?</d>|\"[^\"]*\"|\u201c.*?\u201d|\u2018.*?\u2019",
    re.DOTALL,
)
# 占位符使用 PUA 私有区字符（U+E000 与 U+F8FF）+ 序号，几乎不可能出现在正常文本或模型输出中
_PH_PREFIX = "\ue000"
_PH_SUFFIX = "\uf8ff"


def _mask_protected(text: str) -> tuple[str, dict[str, str]]:
    """把禁止改写的片段替换为唯一占位符，返回 (掩码文本, {占位符: 原文})。"""
    if not text:
        return text, {}
    placeholders: dict[str, str] = {}

    def _repl(m: re.Match) -> str:
        token = f"{_PH_PREFIX}{len(placeholders)}{_PH_SUFFIX}"
        placeholders[token] = m.group(0)
        return token

    return _PROTECTED_FRAGMENT_RE.sub(_repl, text), placeholders


def unmask_protected_text(text: str, placeholders: dict[str, str]) -> str:
    """将占位符还原为原始片段（原样还原，不做任何改写）。"""
    for token, original in placeholders.items():
        text = text.replace(token, original)
    return text


# 兼容旧调用名
_unmask_protected = unmask_protected_text


def _llama_paths(options: dict) -> tuple[str, str]:
    """llama 模式的本地模型路径（opts 缺 gguf_path / mmproj_path 时返回空串，
    由调用方判断并回退——config 未接 Subject 节点或 VLM 设置未保存时 opts 为空）。"""
    o = options if isinstance(options, dict) else {}
    return str(o.get("gguf_path") or ""), str(o.get("mmproj_path") or "")


def _translate_text_to_en(text: str, vlm_mode: str, options: dict, seed: int, glossary: dict | None = None) -> str:
    """将整段视频提示词文本翻译为英文。

    调用方负责将禁止改写的片段（技术词/主体名/对白）掩码为占位符（如 MASKED_0），
    翻译后还原；本函数在指令中提示模型原样保留占位符 token。翻译失败回退原文，
    不抛出异常、不中断流程。
    glossary: 术语型（term）技能的中文名 → name_en 对照，注入翻译指令保证
    「大远景」等词汇译为标准英文；空字典时不追加该小节。
    不做任何触发词申明：运镜触发词写法由用户写在全局提示词中，技术词靠掩码保真。
    """
    try:
        terms = ""
        if isinstance(glossary, dict) and glossary:
            terms = (
                "\n- Terminology (canonical mapping): translate these source names to the "
                "exact English term; do not paraphrase or generalize them.\n"
                + "\n".join(f"  - {zh} -> {en}" for zh, en in glossary.items() if str(zh).strip())
                + "\n"
            )
        full_prompt = (
            "You are a professional video prompt translator. Translate the following "
            "video prompt text into fluent, natural English.\n\n"
            "Rules:\n"
            "- Keep fixed structural markers unchanged: [Shot N], At MM:SS.mmm, "
            "<@...>, <#...>, <d>...</d>.\n"
            "- Keep every section label line and its section exactly as-is: "
            "subject_definitions:, summary:, retention_analysis:, detailed_description:, "
            "overall_soundscape:, non_diegetic_music:. Never drop, merge, reorder, "
            "or rephrase any section heading or section.\n"
            "- Keep every placeholder token such as MASKED_0 exactly as-is, at the "
            "same position and in the same order. Never translate, delete, or reorder them.\n"
            "- If a fragment is still wrapped as <!...> (protected technical keyword), "
            "keep the inner text verbatim and output it WITHOUT the wrapper.\n"
            "- Output only the translated text, with no extra commentary.\n"
            + terms
            + "\n## Text to translate\n\n"
            + text
            + "\n\nTranslated text:"
        )
        if vlm_mode == "api":
            generated = generate_prompt_with_api(
                image=None, prompt=full_prompt,
                provider=options.get("provider", "GLM"),
                api_key=options.get("api_key", ""), seed=seed,
            )
        elif vlm_mode in ("llama-cpp", "llama-server", "llama-cpp-server"):
            gguf_path, mmproj_path = _llama_paths(options)
            if not gguf_path:
                log.warning(
                    "[MiniMaxRefDirector] llama 模式缺少本地模型路径（gguf_path 为空），"
                    "跳过翻译保留原文。请检查 Subject 节点的 config 输入是否连接，"
                    "以及 VLM 设置是否已保存。"
                )
                return text
            generated = generate_prompt_with_llama(
                image=None, prompt=full_prompt,
                gguf_path=gguf_path, mmproj_path=mmproj_path, seed=seed,
            )
        elif vlm_mode == "ollama":
            generated = generate_prompt_with_ollama(
                image=None, prompt=full_prompt,
                model=options.get("ollama_model", ""),
                base_url=options.get("ollama_base_url", ""),
                api_key=options.get("api_key", "ollama"),
                seed=seed,
            )
        elif vlm_mode == "strata":
            generated = generate_prompt_with_strata(
                image=None, prompt=full_prompt,
                model=options.get("strata_model", ""),
                seed=seed,
            )
        elif _proxy_site(vlm_mode):
            generated = generate_prompt_with_deepseek_proxy(
                prompt=full_prompt, seed=seed, site=_proxy_site(vlm_mode),
            )
        else:
            return text
        result = str(generated).strip()
        # 模型偶尔把整段输出包在引号里，去掉首尾成对引号
        if len(result) >= 2 and result[0] == result[-1] and result[0] in ('"', "'"):
            result = result[1:-1].strip()
        return result or text
    except Exception as exc:
        log.warning(f"[MiniMaxRefDirector] failed to translate prompt text to English: {exc}")
        return text


def _translate_h3_prompt_to_en(json_data: dict, vlm_mode: str, options: dict, seed: int, glossary: dict | None = None) -> dict:
    """将四字段提示词翻译为英文（预留接口；当前编码链路由 director.py 调用文本翻译）。

    读取 prompt_translate_to_en.md 组装翻译 skill，复用 llm.py 的生成函数
    （image=None 纯文本模式）。翻译保留 [Shot N] / At MM:SS.mmm / <@...> / <#...>
    等固定标签，字段名不变；角色名与对白内容保持原语言。实现上先对
    <@...> / <#...> / <d>...</d> 做占位符掩码，翻译后原样还原。
    glossary 为术语型技能的中英对照（写入模板 {{GLOSSARY}}）。
    """
    try:
        # 掩码保护片段：翻译前替换为 PUA 占位符，翻译后还原
        protected: dict[str, str] = {}
        masked: dict[str, str] = {}
        for key, value in json_data.items():
            if isinstance(value, str) and value.strip():
                m_text, ph = _mask_protected(value)
                masked[key] = m_text
                protected.update(ph)
            else:
                masked[key] = value
        input_json = json.dumps(masked, ensure_ascii=False, indent=2)
        skill = _load_skill_doc("h3-translate-to-en", _TRANSLATE_TO_EN_TEMPLATE_PATH)
        terms = ""
        if isinstance(glossary, dict) and glossary:
            terms = "\n".join(
                f"- {zh} -> `{en}`" for zh, en in glossary.items() if str(zh).strip())
        full_prompt = (skill
                       .replace("{{GLOSSARY}}", terms or "(none — use standard cinematography English)")
                       .replace("{{INPUT_JSON}}", input_json))
        if vlm_mode == "api":
            generate_text = generate_prompt_with_api(
                image=None, prompt=full_prompt, provider=options.get("provider", "GLM"),
                api_key=options.get("api_key", ""), seed=seed,
            )
        elif vlm_mode in ("llama-cpp", "llama-server", "llama-cpp-server"):
            gguf_path, mmproj_path = _llama_paths(options)
            if not gguf_path:
                log.warning(
                    "[MiniMaxRefDirector] llama 模式缺少本地模型路径（gguf_path 为空），"
                    "跳过翻译保留原文。请检查 Subject 节点的 config 输入是否连接，"
                    "以及 VLM 设置是否已保存。"
                )
                return json_data
            generate_text = generate_prompt_with_llama(
                image=None, prompt=full_prompt, gguf_path=gguf_path,
                mmproj_path=mmproj_path, seed=seed,
            )
        elif vlm_mode == "ollama":
            generate_text = generate_prompt_with_ollama(
                image=None, prompt=full_prompt,
                model=options.get("ollama_model", ""),
                base_url=options.get("ollama_base_url", ""),
                api_key=options.get("api_key", "ollama"),
                seed=seed,
            )
        elif vlm_mode == "strata":
            generate_text = generate_prompt_with_strata(
                image=None, prompt=full_prompt,
                model=options.get("strata_model", ""),
                seed=seed,
            )
        elif _proxy_site(vlm_mode):
            generate_text = generate_prompt_with_deepseek_proxy(
                prompt=full_prompt, seed=seed, site=_proxy_site(vlm_mode),
            )
        else:
            return json_data
        translated = parse_generated_json(generate_text)
        # 逐字段回填：翻译结果缺字段或为空时保留原字段；
        # 若模型删改/丢失了掩码占位符（对白或主体名被污染），该字段整体回退原文
        out = dict(json_data)
        for key in ("summary", "detailed_description", "overall_soundscape", "non_diegetic_music"):
            if isinstance(translated.get(key), str) and translated[key].strip():
                missing = [
                    token for token in protected
                    if token in masked.get(key, "") and token not in translated[key]
                ]
                if missing:
                    continue
                out[key] = _unmask_protected(translated[key], protected)
        return out
    except Exception as exc:
        log.warning(f"[MiniMaxRefDirector] prompt translation to EN failed, falling back to original: {exc}")
        return json_data


# ── H3 标签规范化 ────────────────────────────────────────────────
# 模型偶发把标签写成「<! 微表情：强忍悲戚 >」：括号内首尾带空格、分隔冒号
# 误用全角「：」。主体绑定（_H3_DIALOGUE_RE 只认半角 ":"）与前端 chip 渲染
# 都依赖规范格式，生成后统一清洗一次（只动标签骨架，不改标签内正文文字）。
_H3_TAG_NORM_RE = re.compile(r"<([@#!])\s*([^>\n]*?)\s*>")

def normalize_h3_tags(text: str) -> str:
    """清洗 H3 标签格式：去括号内首尾空格、全角「：」统一为半角 ":"。"""
    def _repl(m: "re.Match[str]") -> str:
        mark, inner = m.group(1), m.group(2)
        idx = min((p for p in (inner.find(":"), inner.find("：")) if p >= 0), default=-1)
        if mark != "@" and idx >= 0:
            return f"<{mark}{inner[:idx].strip()}:{inner[idx + 1:].strip()}>"
        return f"<{mark}{inner}>"
    return _H3_TAG_NORM_RE.sub(_repl, str(text or ""))

def _normalize_h3_json(json_data: dict) -> dict:
    """对 H3 四字段的全部标签做格式清洗（其余文字原样保留）。"""
    for key in ("summary", "detailed_description", "overall_soundscape", "non_diegetic_music"):
        v = json_data.get(key)
        if isinstance(v, str):
            json_data[key] = normalize_h3_tags(v)
    return json_data


def generate_h3_prompt(prompt: str="", image_path: str="", seed: int=42, vlm_mode: str="llama-cpp", options: dict | None = None, duration_seconds: float = 0, lang: str = "en", skill_notes: str = "", selections: dict | None = None) -> dict:
    """Generate an H3 full-reference prompt JSON.

    options 是一个配置字典（未提供的键使用 _H3_DEFAULT_OPTIONS 默认值），
    避免调用参数不断膨胀。支持的键：
      - gguf_path / mmproj_path: llama-server 模式下由外部服务进程加载（设置面板
        启动时指定），请求参数仅在服务未启动时报错提示中使用
      - image_path: 参考图路径（提供时与用户输入合并进 detailed_description）
      - seed: 采样种子
      - vlm_mode: "llama-cpp"（默认值名，实际为外部 llama-server HTTP 服务；
        新代码可用 "llama-server"，server.py 归一化）/ "api"（云端 OpenAI 兼容接口）/
        "ollama"（本地 Ollama 服务）/ "deepseek-proxy"（DeepSeek 网页会话，经
        浏览器扩展 WS 桥接；纯文本，不支持参考图）
      - provider: vlm_mode="api" 时的服务商（走 API 管理器配置）
      - api_key: vlm_mode="api"/"ollama" 时的 key 覆盖（可留空，回落配置/环境变量；
        Ollama 无需真实 key，任意非空占位符即可）
      - ollama_model: vlm_mode="ollama" 时的模型名（空则回落 API 管理器 ollama 服务 / "llava"）
      - ollama_base_url: vlm_mode="ollama" 时的端点（空则默认 http://localhost:11434/api/chat）
      - clip_type: CLIP 模型类型（"minimax" / "qwen3vl" / "gemma"）
      - lang: "zh" 加载中文模板，其余语言加载英文模板；同时在 prompt 末尾
        追加对应的输出语言强制指令（弥补模板正文以英文为主导致模型语言漂移的问题）

    The output JSON includes summary / detailed_description /
    overall_soundscape / non_diegetic_music (a provided reference image is
    merged into detailed_description, not treated as a first frame). Character
    names are wrapped as <@名字> and dialogue as <#名字:[Language]对话> directly
    by the model, with a language tag such as [Chinese] or [English] before the
    dialogue text. No mapping is returned. 输出语言由所选 skills 模板决定：
    lang="zh" 中文模板强制中文，其余语言英文模板强制英文。

    skill_notes: 已渲染好的技能注入块（lib/skill_notes.py 输出，推荐由调用方传入）
    selections:  {类别名: [技能 key]}（类别名 = skill_categories.name），仅当
    skill_notes 为空时按 DB render_mode 现渲染
    """
    opts = {**_H3_DEFAULT_OPTIONS, **(options or {})}
    # 首帧图路径来自函数参数 image_path（server.py 传入），options 中不包含该键
    image = load_image_tensor(image_path) if image_path else None
    skills = _load_h3_skills_template(lang)
    notes = str(skill_notes or "").strip()
    if not notes and isinstance(selections, dict) and selections:
        notes = render_skill_notes(selections, lang="en" if lang == "en" else "zh")["notes"]
    full_prompt = _build_h3_prompt(
        skills, prompt, image is not None, duration_seconds, lang,
        skill_notes=notes,
    )
    if notes:
        _head = "\n".join(notes.splitlines()[:4])
        log.info(
            "[MiniMaxRefDirector] skill_notes injected (%d chars):\n%s", len(notes), _head)
    if vlm_mode == "api":
        generate_text = generate_prompt_with_api(
            image=image, prompt=full_prompt, provider=opts.get("provider", "GLM"),
            api_key=opts.get("api_key", ""), seed=seed,
        )
        json_data = parse_generated_json(generate_text)
    elif vlm_mode == "llama-cpp":
        generate_text = generate_prompt_with_llama(
            image=image, prompt=full_prompt, gguf_path=opts["gguf_path"],
            mmproj_path=opts["mmproj_path"], seed=seed,
        )
        json_data = parse_generated_json(generate_text)
    elif vlm_mode == "ollama":
        generate_text = generate_prompt_with_ollama(
            image=image, prompt=full_prompt,
            model=opts.get("ollama_model", ""),
            base_url=opts.get("ollama_base_url", ""),
            api_key=opts.get("api_key", "ollama"),
            seed=seed,
        )
        json_data = parse_generated_json(generate_text)
    elif vlm_mode == "strata":
        generate_text = generate_prompt_with_strata(
            image=image, prompt=full_prompt,
            model=opts.get("strata_model", ""),
            seed=seed,
        )
        json_data = parse_generated_json(generate_text)
    elif _proxy_site(vlm_mode):
        if image is not None:
            raise ValueError(
                f"{vlm_mode} 不支持参考图（网页会话无法传图）：请改用 api / "
                "ollama / llama-server 模式，或移除参考图后重试"
            )
        generate_text = generate_prompt_with_deepseek_proxy(
            prompt=full_prompt, seed=seed, site=_proxy_site(vlm_mode),
        )
        json_data = parse_generated_json(generate_text)
    else:
        raise ValueError(f"Unsupported vlm_mode: {vlm_mode}")
    return _normalize_h3_json(json_data)


def generate_text(prompt: str = "", system: str = "", image_path: str = "", seed: int = 42,
                  vlm_mode: str = "llama-cpp", options: dict | None = None) -> str:
    """纯文本生成（技能文档「生成提示词」等场景；与 H3 四字段 JSON 约束解耦）。

    - system：技能文档/参考资料，只作为执行依据，不直接输出；prompt：用户请求。
      两段显式分区并加执行规则，避免模型把技能文档当成结果复述。
    - vlm_mode：api / ollama / llama-cpp（外部 llama-server）/ *-proxy 网页会话，
      复用 generate_prompt_with_* 的超时与错误语义；返回原始文本，解析交给调用方。
    """
    opts = {**_H3_DEFAULT_OPTIONS, **(options or {})}
    max_tokens = normalize_max_tokens(opts.get("max_tokens"))
    image = load_image_tensor(image_path) if image_path else None
    system = str(system or "").strip()
    body = str(prompt or "").strip()
    if not body:
        raise ValueError("prompt is empty")
    if system:
        full_prompt = (
            "【执行规则】\n"
            "下面的「参考资料/技能规范」仅作为完成任务的依据，不是要输出的内容。\n"
            "- 严格参考其中的规则，完成最后的【用户请求】。\n"
            "- 只输出最终成稿/结果，不要复述、摘录、总结或解释参考资料本身。\n"
            "- 若参考资料与用户当前要求冲突，以用户当前要求为准。\n"
            "Use the reference only as instructions/context. Output the final answer only; "
            "do NOT quote, summarize or explain the reference itself.\n\n"
            f"【参考资料/技能规范】\n{system}\n\n"
            "---\n\n"
            f"【用户请求】\n{body}"
        )
    else:
        full_prompt = body
    if vlm_mode == "api":
        return generate_prompt_with_api(
            image=image, prompt=full_prompt, provider=opts.get("provider", "GLM"),
            api_key=opts.get("api_key", ""), seed=seed, max_tokens=max_tokens,
        )
    if vlm_mode == "llama-cpp":
        return generate_prompt_with_llama(
            image=image, prompt=full_prompt, gguf_path=opts["gguf_path"],
            mmproj_path=opts["mmproj_path"], seed=seed, max_tokens=max_tokens,
        )
    if vlm_mode == "ollama":
        return generate_prompt_with_ollama(
            image=image, prompt=full_prompt,
            model=opts.get("ollama_model", ""),
            base_url=opts.get("ollama_base_url", ""),
            api_key=opts.get("api_key", "ollama"),
            seed=seed, max_tokens=max_tokens,
        )
    if vlm_mode == "strata":
        return generate_prompt_with_strata(
            image=image, prompt=full_prompt,
            model=opts.get("strata_model", ""),
            seed=seed, max_tokens=max_tokens,
        )
    if _proxy_site(vlm_mode):
        if image is not None:
            raise ValueError(
                f"{vlm_mode} 不支持参考图（网页会话无法传图）：请改用 api / "
                "ollama / llama-server 模式，或移除参考图后重试"
            )
        return generate_prompt_with_deepseek_proxy(
            prompt=full_prompt, seed=seed, site=_proxy_site(vlm_mode),
        )
    raise ValueError(f"Unsupported vlm_mode: {vlm_mode}")


# ── H3 主体绑定 ──────────────────────────────────────────────────
# 匹配 <@角色名称> 与 <#角色名称:对话内容> 占位符
_H3_NAME_RE = re.compile(r"<@([^>]+)>")
_H3_DIALOGUE_RE = re.compile(r"<#([^>:]+):([^>]+)>")
# 匹配 [Shot N] 分镜标记
_SHOT_MARK_RE = re.compile(r"\[Shot (\d+)\]")

def _shift_shots(text: str, delta: int = 1) -> str:
    """将文本中的 [Shot N] 编号整体偏移 delta（默认 +1），用于首帧 reference 分镜插入后重编号。"""
    if not text:
        return text
    return _SHOT_MARK_RE.sub(lambda m: f"[Shot {int(m.group(1)) + delta}]", text)

def _extract_h3_dialogue_mentions(text_list: list[str]) -> dict:
    """Extract <#name:dialogue> mentions from all H3 prompt fields.

    Returns {name: {"<#name:dialogue>":dialogue, ...}}.
    """
    dialogues: dict[str, dict[str, str]] = {}
    for text in text_list:
        for m in _H3_DIALOGUE_RE.finditer(text):
            name = m.group(1).strip()
            if name:
                dialogue = m.group(2).strip()
                dialogues.setdefault(name, {})[m.group(0).strip()] = dialogue
    return dialogues

def _extract_h3_name_mentions(text_list: list[str]) -> dict:
    """Extract <@name> mentions from all H3 prompt fields.

    Returns {name: "<@name>"}
    """
    names: dict[str, str] = {}
    for text in text_list:
        for m in _H3_NAME_RE.finditer(text):
            name = m.group(1).strip()
            if name:
                names[name] = m.group(0).strip()
    return names

def _extract_shot_mentions(detailed_description: str) -> dict:
    """按 [Shot N] 分段，统计每个主体名（<@name> / <#name:...>）出现的镜头编号。

    Returns {name: [shot_nums]}，镜头编号去重保序；未出现在任何镜头中的名字不在结果里。
    """
    shots: dict[str, list[int]] = {}
    current: int | None = None
    token_re = re.compile(r"\[Shot (\d+)\]|<@([^>]+)>|<#([^>:]+):")
    for m in token_re.finditer(detailed_description or ""):
        if m.group(1) is not None:
            current = int(m.group(1))
            continue
        name = (m.group(2) or m.group(3) or "").strip()
        if not name or current is None:
            continue
        lst = shots.setdefault(name, [])
        if current not in lst:
            lst.append(current)
    return shots


def _assign_speaker_ids(detailed_description: str) -> dict:
    """按 <#name:dialogue> 首次出现位置顺序分配 S1、S2…，返回 {name: "Sx"}。"""
    ids: dict[str, str] = {}
    for m in _H3_DIALOGUE_RE.finditer(detailed_description or ""):
        name = m.group(1).strip()
        if name and name not in ids:
            ids[name] = f"S{len(ids) + 1}"
    return ids


def _fmt_appears_in(shots: list[int]) -> str:
    """(appears in [Shot 1], [Shot 3])；无镜头时 (appears in [])。"""
    if not shots:
        return "(appears in [])"
    return "(appears in " + ", ".join(f"[Shot {n}]" for n in shots) + ")"


def _retention_line(label: str, relationship: str, retention: str, shots: list[int]) -> str:
    """retention_analysis 主体行：<Subject 1> (appears in [Shot 1], [Shot 3]): marker - text。

    relationship 为空（引用/未使用）时 marker 用 reference；shots 为空时写 (appears in [])。
    """
    marker = (relationship or "").strip() or "reference"
    suffix = f" - {retention}" if (retention or "").strip() else ""
    return f"{label} {_fmt_appears_in(shots)}: {marker}{suffix}"


def _normalize_h3_prompt_json(v) -> dict:
    """将 H3 prompt JSON 统一规范化为 dict。

    h3PromptJson 统一为 JSON 对象（dict 或 JSON 字符串）；空串 /
    解析失败 / 非 dict 按空 dict 兜底。旧纯文本展示格式不再解析。
    """
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v.strip():
        try:
            parsed = json.loads(v)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}
    return {}


def build_h3_subject_bindings(
    subject_data: dict,
    prompt_json: dict,
    timeline_segment: dict|None = None,
    seg_audio: list[dict] = [],
) -> dict:
    """Match <@name> / <#name:dialogue> placeholders against subject data and build H3 bindings.

    Args:
        subject_data: JSON string or dict with {"subjects": [{name, description,
            imageFile, audioRef?, audioFile?, videoFile?, type?, relationship?, retention?}]}.
            type: "Subject" (default) | "Picture" | "Video" | "Audio".
            relationship: visual marker, one of fully_preserved (default) /
                partially_preserved / attribute_transfer / weak_reference.
            retention: retention description.
        prompt_json: H3 output JSON (dict 或 JSON 字符串) with summary /
            detailed_description / overall_soundscape / non_diegetic_music.
        timeline_segment: current timeline segment dict; its "additionSubject"
            list (subject names added in the editor but not mentioned in the
            prompt) is bound in addition. Its "retention" mapping
            ({name: retention text}) takes precedence over the subject-defined
            retention in retention_analysis (segment-level override).

    Returns:
        {
            "subjects": [...],             # 绑定后的主体对象
            "subject_definitions": str,     # <Subject 1> 描述 / <Audio 1> is the voice-timbre reference... / <Picture N> is the last frame...
            "retention_analysis": str,     # <Subject 1>: fully_preserved / <Audio 1>: reference - ...
            "unmatched_mentions": [...],   # 被 @ 提及 / 添加但未在主体中定义的名字
            "images": [...],               # 图片文件路径列表（主体图片 + 尾帧）
            "audios": [...],               # 音频文件路径列表
            "videos": [...],               # 视频文件路径列表
        }
    """
    # 统一 h3PromptJson 为 dict：director.py 直接传 timeline 段的原始值
    # （工作流反序列化后为 dict，或 JSON 字符串），解析失败按空 dict 兜底。
    prompt_json = _normalize_h3_prompt_json(prompt_json)
    subjects_in = (subject_data or {}).get("subjects", []) or []
    # 段级 retention 覆盖映射：编辑器中针对该 segment 手动覆盖的 retention
    # （{name: 文本}）。绑定生成 retention_analysis 时优先取覆盖值，其次回落
    # 主体自身定义的 retention。非 dict / 空值按空映射兜底，兼容旧段数据。
    seg_retentions = (timeline_segment or {}).get("retention", {}) or {}
    if not isinstance(seg_retentions, dict):
        seg_retentions = {}

    def _retention_for(_name: str, _subj: dict) -> str:
        """返回该主体的生效 retention：段级覆盖值优先（strip 后非空才生效），
        否则回落主体自身定义的 retention。"""
        _override = seg_retentions.get(_name, "")
        if isinstance(_override, str) and _override.strip():
            return _override.strip()
        return (_subj.get("retention", "") or "").strip()
    # 用户提交了有效 audiosegment（type=Audio 且 audioFile 非空）时，音频素材仅作
    # 参考绑定（mapping）供前端使用：不写入 subject_definitions / retention_analysis，
    # 也不放入 audios 资源数组（音频由 Combine 节点 clip_audio 通道直接传递）。
    suppress_audio = len(seg_audio) > 0
    names = _extract_h3_name_mentions([
        prompt_json.get("summary", ""),
        prompt_json.get("detailed_description", ""),
        prompt_json.get("overall_soundscape", ""),
        prompt_json.get("non_diegetic_music", ""),
    ])
    dialogues = _extract_h3_dialogue_mentions([
        prompt_json.get("detailed_description", ""),
    ])
    detailed_desc = prompt_json.get("detailed_description", "")
    shot_mentions = _extract_shot_mentions(detailed_desc)
    speaker_ids = _assign_speaker_ids(detailed_desc)
    subject_definitions = []
    retention_analysis = []
    subject_definitions_text = []
    retention_analysis_text = []
    images: list[str] = []
    audios: list[str] = []
    videos: list[str] = []
    unmatched: dict[str, list[str]] = {}
    seen: set[str] = set()
    subjects_out: list[dict] = []
    mapping: dict[str, str] = {}
    s_index = 1   # Subject 抽象对象全局编号

    def _bind_media(subj: dict, d_type: str, name: str) -> str | None:
        """绑定媒体资源主体（Picture→images / Audio→audios / Video→videos）。

        缺失时记录 unmatched 并返回 None。Subject 为抽象对象，不持有媒体资源，返回空串。
        """
        f = ""
        if d_type == "Picture":
            f = subj.get("imageFile", "")
            if not f:
                unmatched.setdefault(name, []).append(f"{name} has no imageFile")
                return None
            images.append(f)
        elif d_type == "Audio":
            f = subj.get("audioFile", "")
            if not f:
                unmatched.setdefault(name, []).append(f"{name} has no audioFile")
                return None
            audios.append(f)
        elif d_type == "Video":
            f = subj.get("videoFile", "")
            if not f:
                unmatched.setdefault(name, []).append(f"{name} has no videoFile")
                return None
            videos.append(f)
        return f

    def _next_label(d_type: str) -> str:
        """按官方规则编号：Picture/Audio/Video 各自独立编号（= 对应资源列表位置）。

        调用前资源须已加入对应列表（len = 编号），Subject 抽象对象全局递增。
        """
        nonlocal s_index
        if d_type == "Picture":
            return f"<Picture {len(images)}>"
        if d_type == "Audio":
            return f"<Audio {len(audios)}>"
        if d_type == "Video":
            return f"<Video {len(videos)}>"
        label = f"<Subject {s_index}>"
        s_index += 1
        return label

    def _extract_h3_subject_mentions(_input: str):
        nonlocal s_index
        _names = _extract_h3_name_mentions([_input])
        for _name, _pattern in _names.items():
            if _name in seen or _name in unmatched:
                continue
            idx = find_index(subjects_in, func=lambda x, y=_name: x.get("name") == y)
            if idx == -1:
                unmatched.setdefault(_name, []).append(f"{_name} not found in subjects")
                mapping[_pattern] = _name
                continue
            _subj = subjects_in[idx]
            _dType = _subj.get("type", "") or "Subject"
            _description = _subj.get("description", "")
            _relationship = _subj.get("relationship", "")
            _retention = _retention_for(_name, _subj)
            if _bind_media(_subj, _dType, _name) is None:
                mapping[_pattern] = _name
                continue
            _label = _next_label(_dType)
            # 是否写入 definitions / retention 取决于被引用主体的 relationship 是否有值
            if _relationship:
                subject_definitions.append(f"{_label} {_description}")
                subject_definitions_text.append(f"{_pattern} {_description}")
                retention_analysis.append(
                    _retention_line(_label, _relationship, _retention, shot_mentions.get(_name, []))
                )
                retention_analysis_text.append(
                    _retention_line(_pattern, _relationship, _retention, shot_mentions.get(_name, []))
                )
            seen.add(_name)
            subjects_out.append(_subj)
            mapping[_pattern] = _label
            # 递归处理描述中的提及
            if _description:
                _extract_h3_subject_mentions(_description)

    for name, dat in dialogues.items():
        for k, v in dat.items():
            # 判断是否存在汉字
            language = "Chinese" if any('\u4e00' <= char <= '\u9fff' for char in v) else "English"
            mapping[k] = f"<d>[{language}]{v}</d>"
        if name in seen or name in unmatched.keys():
            continue
        idx = find_index(subjects_in, func=lambda x, y=name: x.get("name") == y)
        if idx == -1:
            unmatched.setdefault(name, []).append(f"{name} not found in subjects")
            mapping[f"<@{name}>"] = name
            continue
        subj = subjects_in[idx]
        description = subj.get("description", "")
        relationship = subj.get("relationship", "")
        retention = _retention_for(name, subj)
        audio_ref = (subj.get("audioRef", "") or "").strip()
        # 对话说话者一定是主体（Subject）：抽象对象，无媒体资源可绑定，直接编号
        label = _next_label("Subject")
        subject_definitions.append(f"{label} {description}")
        subject_definitions_text.append(f"<@{name}> {description}")
        retention_analysis.append(
            _retention_line(label, relationship, retention, shot_mentions.get(name, []))
        )
        retention_analysis_text.append(
            _retention_line(f"<@{name}>", relationship, retention, shot_mentions.get(name, []))
        )
        seen.add(name)
        subjects_out.append(subj)
        mapping[f"<@{name}>"] = label
        # 递归处理描述中的 <@提及>（在 seen 之后调用，防止 <@自身> 自引用无限递归）
        if description:
            _extract_h3_subject_mentions(description)

        # 音频关联（仅 Subject 支持）：引用 / 定义双模式。
        # 判断依据为 audioRef 指向的 Audio 主体 relationship：空 → 引用（voice-timbre 模板）；
        # 非空 → 定义（用 Audio 主体 description 独立定义）。
        if audio_ref and not suppress_audio:
            if audio_ref in seen or audio_ref in unmatched.keys():
                continue
            a_idx = find_index(subjects_in, func=lambda x, y=audio_ref: x.get("name") == y)
            if a_idx == -1:
                unmatched.setdefault(name, []).append(f"{name}'s audioRef '{audio_ref}' not found")
                continue
            audio_subj = subjects_in[a_idx]
            audio_file = audio_subj.get("audioFile", "")
            if not audio_file:
                unmatched.setdefault(audio_ref, []).append(f"{audio_ref} has no audioFile")
                continue
            audio_relationship = (audio_subj.get("relationship", "") or "").strip()
            audio_description = audio_subj.get("description", "")
            audios.append(audio_file)
            audio_label = _next_label("Audio")
            seen.add(audio_ref)
            mapping[f"<@{audio_ref}>"] = audio_label
            subjects_out.append(audio_subj)
            # 递归处理 Audio 描述中的 <@提及>（在 seen 之后调用，防止自引用无限递归）
            if audio_description:
                _extract_h3_subject_mentions(audio_description)
            # 引用模式：voice-timbre reference，绑定目标说话者 (Sx)
            speaker = speaker_ids.get(name, "")
            speaker_suffix = f" ({speaker})" if speaker else ""

            if not audio_relationship or not audio_description.strip():
                # 引用模式：voice-timbre reference，绑定目标说话者 (Sx)。
                # 定义模式缺少 description 时也回退到引用模式，避免输出只有标签的残缺行（如 "<Audio 1> "）。
                subject_definitions.append(
                    f"{audio_label} is the voice-timbre reference for {label}{speaker_suffix}."
                )
                subject_definitions_text.append(
                    f"<@{audio_ref}> is the voice-timbre reference for <@{name}>{speaker_suffix}."
                )
                text = _AUDIO_RELATION_TEXT["reference"]
                retention_analysis.append(f"{audio_label}: reference - {text.format(n=audio_label)}")
                retention_analysis_text.append(f"<@{audio_ref}>: reference - {text.format(n=f"<@{audio_ref}>")}")
            else:
                # 定义模式：用 Audio 主体 description 独立定义
                audio_description_text = audio_description.replace(f"<@{name}>", f"<@{name}>{speaker_suffix}")
                subject_definitions.append(f"{audio_label} {audio_description_text}")
                subject_definitions_text.append(f"<@{audio_ref}> {audio_description_text}")
                text = _AUDIO_RELATION_TEXT.get(audio_relationship, _AUDIO_RELATION_TEXT["reference"])
                retention_descritpion = _retention_for(audio_ref, audio_subj)
                retention_descritpion_text = f" - {retention_descritpion}" if retention_descritpion else f" - {text.format(n=audio_label)}"
                retention_analysis.append(f"{audio_label}: {audio_relationship}{retention_descritpion_text}")
                retention_analysis_text.append(f"<@{audio_ref}>: {audio_relationship}{retention_descritpion_text}")

    for name, pattern in names.items():
        if name in seen or name in unmatched:
            continue
        idx = find_index(subjects_in, func=lambda x, y=name: x.get("name") == y)
        if idx == -1:
            unmatched.setdefault(name, []).append(f"{name} not found in subjects")
            mapping[pattern] = name
            continue
        subj = subjects_in[idx]
        description = subj.get("description", "")
        relationship = subj.get("relationship", "")
        d_type = subj.get("type", "") or "Subject"
        if _bind_media(subj, d_type, name) is None:
            mapping[pattern] = name
            continue
        label = _next_label(d_type)
        if relationship:
            subject_definitions.append(f"{label} {description}")
            subject_definitions_text.append(f"<@{name}> {description}")
            retention = _retention_for(name, subj)
            retention_analysis.append(
                _retention_line(label, relationship, retention, shot_mentions.get(name, []))
            )
            retention_analysis_text.append(
                _retention_line(f"<@{name}>", relationship, retention, shot_mentions.get(name, []))
            )
        seen.add(name)
        subjects_out.append(subj)
        mapping[pattern] = label
        # 递归处理描述中的 <@提及>（在 seen 之后调用，防止自引用无限递归）
        if description:
            _extract_h3_subject_mentions(description)

    for name in (timeline_segment or {}).get("additionSubject", []) or []:
        if name in seen or name in unmatched:
            continue
        idx = find_index(subjects_in, func=lambda x, y=name: x.get("name") == y)
        if idx == -1:
            unmatched.setdefault(name, []).append(f"{name} not found in subjects")
            mapping[f"<@{name}>"] = name
            continue
        subj = subjects_in[idx]
        description = subj.get("description", "")
        relationship = subj.get("relationship", "")
        d_type = subj.get("type", "") or "Subject"
        if _bind_media(subj, d_type, name) is None:
            mapping[f"<@{name}>"] = name
            continue
        label = _next_label(d_type)
        if relationship:
            subject_definitions.append(f"{label} {description}")
            subject_definitions_text.append(f"<@{name}> {description}")
            # additionSubject 未在 prompt 中提及，shot_mentions 为空 → (appears in []): reference
            retention = _retention_for(name, subj)
            retention_analysis.append(
                _retention_line(label, relationship, retention, shot_mentions.get(name, []))
            )
            retention_analysis_text.append(
                _retention_line(f"<@{name}>", relationship, retention, shot_mentions.get(name, []))
            )
        seen.add(name)
        subjects_out.append(subj)
        # 递归处理描述中的 <@提及>（在 seen 之后调用，防止自引用无限递归）
        if description:
            _extract_h3_subject_mentions(description)

    data = {
        "subjects": subjects_out,
        "subject_definitions": "\n".join(subject_definitions_text),
        "subject_definitions_final": "\n".join(subject_definitions),
        "retention_analysis": "\n".join(retention_analysis_text),
        "retention_analysis_final": "\n".join(retention_analysis),
        "summary": prompt_json.get("summary", ""),
        "detailed_description": prompt_json.get("detailed_description", ""), 
        "overall_soundscape": prompt_json.get("overall_soundscape", ""),
        "non_diegetic_music": prompt_json.get("non_diegetic_music", ""),
        "unmatched_mentions": unmatched,
        "images": images,
        "audios": audios,
        "videos": videos,
        "mapping": mapping,
        "speaker_ids": speaker_ids,
    }

    return data


def build_h3_prompt(
    global_prompt: str,
    subject_data: dict,
    prompt_json: dict,
    previous_timeline_segment: dict|None = None,
    timeline_segment: dict = {},
    next_timeline_segment: dict|None = None,
    seg_audio: list[dict] = [],
    frame_rate: float = 24,
    seg_videos: list[str] = [],
) -> dict:
    prompt_res = build_h3_subject_bindings(subject_data=subject_data, prompt_json=prompt_json, 
                                           timeline_segment=timeline_segment, seg_audio=seg_audio)
    prompt_videos = list(prompt_res.get("videos") or [])
    for video_path in (seg_videos or []):
        value = str(video_path or "").strip()
        if value and value not in prompt_videos:
            prompt_videos.append(value)

    summary = prompt_res.get("summary", "")
    subject_definitions = prompt_res.get("subject_definitions", "")
    retention_analysis = prompt_res.get("retention_analysis", "")
    detailed_description = prompt_res.get("detailed_description", "")
    images = prompt_res.get("images", [])
    speaker_ids = prompt_res.get("speaker_ids", {})
    # Picture 编号 = 图片在 images 列表中的位置（<Picture N> 对应 images[N-1]）
    index = len(images) + 1
    # 尾帧图片对应的 <Picture N> 标签（视频段尾帧 / autoEndFrame 段），追加到详细描述末尾作为结束锚点
    last_frame_pic = ""
    prev_image_file = ""
    prev_type = "image"
    prev_source = ""

    if timeline_segment.get("type", "text") == "video":
        video_path = timeline_segment.get("imageFile", "")
        video_start = timeline_segment.get("trimStart", 1)
        video_duration = timeline_segment.get("length", 1)
        # 视频段：获取 mp4 的首帧和尾帧图片路径（首帧位置=video_start，尾帧位置=video_start+video_duration）
        video_first_frame_path, video_last_frame_path = _extract_video_frames(video_path, video_start, video_duration)
        if video_first_frame_path:
            prev_image_file = video_first_frame_path
        if video_last_frame_path:
            label = f"<Picture {index}>"
            last_frame_pic = label
            subject_definitions = subject_definitions + f"\n{label} is the last frame of the target video."
            retention_analysis = retention_analysis + f"\n{label}(last frame of the target video): fully_preserved."
            index += 1
            images.append(video_last_frame_path)
    else:
        if timeline_segment.get("type", "text") == "image":
            prev_image_file = timeline_segment.get("imageFile")
        elif int(timeline_segment.get("guideStrength", 22)) > 0:
            # 当前分镜显式上传的「首帧引导视频」优先：由 Guide 解码其尾帧作为
            # 本分镜首帧 motion context，不再依赖上一分镜生成结果（含第一镜）。
            first_frame_video = timeline_segment.get("firstFrameVideo")
            if isinstance(first_frame_video, str) and first_frame_video.strip():
                prev_image_file = first_frame_video.strip()
                prev_type = "video"
                prev_source = "firstFrameVideo"
            elif previous_timeline_segment is not None:
                if previous_timeline_segment.get("type") == "video" and previous_timeline_segment.get("imageFile"):
                    prev_image_file = previous_timeline_segment.get("imageFile", "")
                    prev_type = "video"
                    video_start = previous_timeline_segment.get("trimStart", 1)
                    video_duration = previous_timeline_segment.get("length", 1)
                    try:
                        from .video import cut_video_window_with_ffmpeg
                        prev_image_file = cut_video_window_with_ffmpeg(prev_image_file, video_start, video_duration)
                    except Exception as exc:  # noqa: BLE001
                        log.warning(f"[MiniMaxRefDirector] cut prev video window error for {prev_image_file!r}: {exc}")
                    log.warning(
                        "[MiniMaxRefDirector] prev video window cut unavailable for "
                        f"{prev_image_file!r} [{video_start}, {video_start}+{video_duration})."
                    )
                elif previous_timeline_segment.get("type", "text") == "image" and previous_timeline_segment.get("imageFile", ""):
                    prev_image_file = previous_timeline_segment.get("imageFile", "")

        # 段级显式尾帧图（SPA 分镜参数「尾帧图」lastFrameFile）：优先于
        # autoEndFrame 推导，直接作为结束锚点 <Picture N>（容错：仅接受非空字符串）。
        _explicit_last_frame = timeline_segment.get("lastFrameFile")
        if isinstance(_explicit_last_frame, str) and _explicit_last_frame.strip():
            label = f"<Picture {index}>"
            last_frame_pic = label
            subject_definitions = subject_definitions + f"\n{label} is the last frame of the target video."
            retention_analysis = retention_analysis + f"\n{label} (last frame of the target video): fully_preserved."
            index += 1
            images.append(_explicit_last_frame.strip())
        elif timeline_segment.get("autoEndFrame", False) and next_timeline_segment is not None:
            if next_timeline_segment.get("type", "text") == "video" and next_timeline_segment.get("imageFile", ""):
                    video_path = next_timeline_segment.get("imageFile", "")
                    video_start = next_timeline_segment.get("trimStart", 1)
                    video_duration = next_timeline_segment.get("length", 1)
                    # 视频段：获取 mp4 的首帧和尾帧图片路径（首帧位置=video_start，尾帧位置=video_start+video_duration）
                    video_first_frame_path, video_last_frame_path = _extract_video_frames(video_path, video_start, video_duration)
                    if video_first_frame_path:
                        label = f"<Picture {index}>"
                        last_frame_pic = label
                        subject_definitions = subject_definitions + f"\n{label} is the last frame of the target video."
                        retention_analysis = retention_analysis + f"\n{label} (last frame of the target video): fully_preserved."
                        index += 1
                        images.append(video_first_frame_path)
            elif next_timeline_segment.get("type", "text") == "image" and next_timeline_segment.get("imageFile", ""):
                label = f"<Picture {index}>"
                last_frame_pic = label
                subject_definitions = subject_definitions + f"\n{label} is the last frame of the target video."
                retention_analysis = retention_analysis + f"\n{label} (last frame of the target video): fully_preserved."
                index += 1
                images.append(next_timeline_segment.get("imageFile"))

    mapping = prompt_res.get("mapping", {})
    subject_definitions = _replace_mapping(subject_definitions, mapping)
    summary = _replace_mapping(summary, mapping)
    retention_analysis = _replace_mapping(retention_analysis, mapping)
    detailed_description = _replace_mapping(detailed_description, mapping, speaker_ids=speaker_ids)

    # 尾帧作为结束锚点：追加到最后一个分镜上；详细描述不含分镜时先给内容补 [Shot 1] 开头
    if last_frame_pic:
        shot_numbers = [int(n) for n in _SHOT_MARK_RE.findall(detailed_description)]
        if shot_numbers:
            max_shot = max(shot_numbers)
            detailed_description = detailed_description + f"\n[Shot {max_shot + 1}] without a cut and the final composition settles precisely into {last_frame_pic}."
        else:
            if detailed_description:
                detailed_description = "[Shot 1] " + detailed_description
                detailed_description = detailed_description + f"\n[Shot 2] without a cut and the final composition settles precisely into {last_frame_pic}."
            else:
                detailed_description = f"[Shot 1] without a cut and the final composition settles precisely into {last_frame_pic}."
    
    overall_soundscape = prompt_res.get("overall_soundscape", "") or "N/A"
    overall_soundscape = _replace_mapping(overall_soundscape, mapping)

    non_diegetic_music = prompt_res.get("non_diegetic_music", "") or "N/A"
    non_diegetic_music = _replace_mapping(non_diegetic_music, mapping)


    prompt = "subject_definitions:\n" + subject_definitions + "\n"
    if summary:
        prompt += "summary:\n" + summary + "\n"
    prompt += "retention_analysis:\n" + retention_analysis + "\n"
    # 每镜头「自定义全局提示词」开关（segment.h3NoGlobalPrompt，默认关闭）：
    # 开启后 detailed_description 不再拼接 global_prompt，完全由镜头自身描述驱动
    if timeline_segment.get("h3NoGlobalPrompt"):
        prompt += "detailed_description:\n" + detailed_description + "\n"
    else:
        prompt += "detailed_description:\n" + global_prompt + "\n" + detailed_description + "\n"
    prompt += "overall_soundscape:\n" + overall_soundscape + "\n"
    prompt += "non_diegetic_music:\n" + non_diegetic_music
    return {
        "subjects": prompt_res["subjects"],
        "prompt": prompt,
        "images": prompt_res["images"],
        "audios": prompt_res["audios"],
        "videos": prompt_videos,
        "prevImageFile": prev_image_file,
        "prevType": prev_type,
        "prevSource": prev_source,
    }
def _replace_mapping(input: str, mapping: dict, speaker_ids: dict = None) -> str:
        for k, v in mapping.items():
            label = v
            if speaker_ids and k.startswith("<@") and k.endswith(">"):
                name = k[2:-1]
                speaker_id = speaker_ids.get(name, "")
                if speaker_id:
                    label = f"{v} ({speaker_id})"
            input = input.replace(k, label)
        return input
