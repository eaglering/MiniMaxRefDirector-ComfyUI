// ===== 网页分镜导入流水线（手动逐步模式；站点无关）=====
// 不提供一键全自动导入：每个步骤（故事大纲/故事导入 → 分镜设计 → 主体设计 →
// 首帧图提示词 → 音频设计）由用户逐步「执行」。
// 两种输入模式：
// - 会话模式（选定已有会话）：步骤一在所选会话内提取大纲 JSON，其余步骤
//   在分镜设计新建的会话内依据大纲摘要追问；
// - 正文模式（粘贴故事正文 / 读取 txt-md）：步骤一为「故事导入」——自动新建
//   会话分片注入全文即完成（不提取大纲），后续步骤（分镜 / 主体 / 音频）全部
//   在导入会话内依据故事全文与上下文继续。
// - 「执行」= 在桥接站点的网页会话内生成该步骤结果，缓存到 ImportState；
//   成功后由 DeepseekImportDialog 自动写入 workspace（大纲仅缓存不写入）。
// - 某步返回内容无法解析为 JSON 时：完整原文打印到浏览器控制台（F12 可查），
//   步骤置为失败，由用户确认后手动重新「执行」——不自动追问重发。
// 是否删除本次新建会话改为「清理会话」独立操作（三站均支持，默认不自动删除）。
// 全部经后端 Playwright CDP 桥接（deepseek / doubao / qianwen），不使用 llama-cpp。
//
// skills 词库为本项目 resources/skill_flows（后端 /spa/skill_library）。

import { fetchSkillDoc, fetchSkillLibrary } from "../api/client.js";
import {
  buildWebChatH3System,
  deepseekCompleteInSession,
  deepseekCompleteNewSession,
  deepseekDeleteSession,
  generateText,
  normalizeH3Json,
  parseH3Lenient,
  parseJsonBlock,
  webchatLastReply,
} from "./llm.js";
import {
  STORY_CHUNK_SIZE,
  CONTEXT_LIMITS,
  applyPlanEdits,
  assignBeatSources,
  attachBibleIds,
  buildAudioPacket,
  buildBeatPlanPacket,
  buildFirstframePacket,
  buildShotH3Packet,
  buildStoryboardPacketFromPlan,
  buildSubjectPacket,
  contextCharCount,
  normalizeStoryboardShots,
  prepareStoryContext,
  splitStoryChunks as splitStoryChunksImpl,
  validateBeatPlan,
} from "./storyContext.js";

// 导入步骤（与 DeepseekImportDialog 的步骤卡片一一对应）
export const IMPORT_STEPS = [
  { key: "outline", label: "故事大纲", hint: "在所选会话内提取故事大纲（仅缓存，作为后续步骤输入）" },
  { key: "plan", label: "分镜规划", hint: "智能体分批分析故事，拆出事件镜并生成可微调的规划表（策略3）" },
  { key: "storyboard", label: "分镜设计", hint: "按规划表逐批生成分镜列表与全片全局提示词" },
  { key: "subjects", label: "主体设计", hint: "生成角色 / 场景主体条目" },
  { key: "firstframe", label: "首帧图提示词", hint: "补齐缺失镜头的首/尾帧提示词（需先执行分镜设计）" },
  { key: "audio", label: "音频设计", hint: "生成音频条目" },
  { key: "h3", label: "批量转H3提示词", hint: "把分镜逐镜转为 H3 提示词（使用网页 H3 技能文档，不注入 skill_notes）" },
];

// 取消令牌：dialog 的「取消」按钮置 token.cancelled = true（并调 deepseekCancel）
export function createImportToken() {
  return { cancelled: false };
}

function checkCancelled(token) {
  if (token && token.cancelled) throw new Error("导入已取消");
}

// 技能文档读取：DB（全局参数 → 技能文档，可编辑）优先，缺失回落文件库
// （resources/skill_flows）。内置 key 与 resources/skill_flows 目录同名（story-design 等）。
async function loadSkill(name) {
  try {
    const res = await fetchSkillDoc({ key: name });
    if (res.success && res.doc?.content) return res.doc.content;
  } catch { /* DB 未就绪或文档不存在 → 回落文件库 */ }
  const res = await fetchSkillLibrary(name);
  if (!res.success || !res.prompt) {
    throw new Error(res.error || `skill 词库缺失：${name}（技能文档与 resources/skill_flows/${name}/prompt.md 均不存在）`);
  }
  return res.prompt;
}

// {{key}} 占位符替换：命中的替换，未提供的清空
function fillTemplate(tpl, vars) {
  return String(tpl).replace(/\{\{(\w+)\}\}/g, (m, key) =>
    key in vars ? String(vars[key] ?? "") : ""
  );
}

function shotListDigest(segments) {
  return (segments || [])
    .map((s, i) => `${i + 1}. [${s.duration_seconds || "?"}s] ${(s.prompt || "").slice(0, 80)}`)
    .join("\n");
}

function storyDigest(outline) {
  const parts = [];
  if (outline.title) parts.push(`剧名：${outline.title}`);
  if (outline.logline) parts.push(`梗概：${outline.logline}`);
  if (outline.story) parts.push(`剧情：\n${outline.story}`);
  return parts.join("\n");
}

// 大纲中的出场主体清单 → 主体设计的参考输入
function castDigest(outline) {
  const list = Array.isArray(outline.subjects) ? outline.subjects : [];
  if (!list.length) return "（大纲未列出主体，请从剧情中自行归纳）";
  return list
    .map((s) => `- ${s.name || "(未命名)"}（${s.type || "Character"}）：${(s.description || "").slice(0, 80)}`)
    .join("\n");
}

function head(text, n = 60) {
  return String(text || "").replace(/\s+/g, " ").slice(0, n);
}

// 拟人节奏助手：连续多轮自动化请求之间随机等待，降低站点风控触发率
// （豆包实测：高频连发约 4 条后开始静默吞消息）
const sleepMs = (ms) => new Promise((r) => setTimeout(r, ms));
const humanGap = (minS, maxS) => sleepMs((minS + Math.random() * (maxS - minS)) * 1000);
// 单次生成预算放宽到 480s：容纳后端"疑似风控 → 冷却 45-75s → 自动重试一次"
// 单次网页生成的前端超时：必须大于后端最坏耗时（timeout_s 上限 600s 触发不到，
// 但风控冷却重试的预算是 timeout_s + 180s ≈ 660s）。前端先超时断连会让后端
// 白跑一整轮，浏览器侧只会看到连接被掐断（ERR_EMPTY_RESPONSE）。
const LONG_TIMEOUT_MS = 720_000;

// 疑似站点风控的错误特征（与后端 _RISK_ERROR_WORDS 保持一致）：
// 发送被静默拒绝（发送未生效）或发送后长时间无回复流（未检测到）。
// 此类失败时弹窗提供「拉取会话最后回复」补救选项。
const RISK_HINTS = ["未检测到", "发送未生效"];

// 解析 JSON；失败时把完整原文打印到浏览器控制台（方便调试），抛错终止——
// 不自动追问重发，由用户在导入弹窗手动决定是否重新「执行」。
function parseJsonOrFail(text, { onLog, what = "DeepSeek" }) {
  try {
    return parseJsonBlock(text);
  } catch (e) {
    // 完整原文进控制台（导入弹窗日志只放摘要，避免超长）
    console.log(
      `[MRD 导入] ${what} 原始回复（${String(text || "").length} 字，可复制此行下方内容排查）：\n`,
      text
    );
    onLog &&
      onLog(
        "warn",
        `${what}的回复无法解析为 JSON（${e.message}）。完整原文已打印到浏览器控制台（F12），` +
          `确认内容后可手动重新「执行」（开头：「${head(text)}…」）`
      );
    throw new Error(
      `${what}返回内容无法解析为 JSON（${e.message}）。完整原文已打印到浏览器控制台，请检查后手动重新执行`
    );
  }
}

// 单次会话内生成并解析 JSON；compactImport 使用独立上下文包
async function genJsonInSession(state, chatId, prompt, what = "网页会话", onLog = null, stepKey = "") {
  if (state.compactImport && state.storyImported) {
    const resp = await askCompactJson(state, { prompt, what, onLog, stepKey });
    return resp.json;
  }
  let text;
  if (state.site) {
    mirrorUser(state, prompt);
    text = await deepseekCompleteInSession("", {
      prompt, chatId, expectJson: true, site: state.site,
      system: withExtraSystem(state, "", prompt), cdpEndpoint: state.cdp,
      timeoutMs: LONG_TIMEOUT_MS,
    });
    mirrorAssistant(state, text);
  } else {
    text = await serverComplete(state, { prompt, withHistory: true });
  }
  return parseJsonOrFail(text, { what, onLog });
}

/**
 * 创建导入步骤共享状态。
 * @param {object} opts
 *   - cdpEndpoint: string          CDP 端点（后端 Playwright 附加用户 Chrome；空 = 后端默认）
 *   - site: string                 桥接站点（deepseek / doubao / qwen）
 *   - sessionId: string            用户选定的会话 id（会话模式的大纲提取用；空 = 自动新建）
 *   - storyText: string            故事正文（正文模式：自动新建会话分片注入全文即完成
 *                                  故事导入，忽略 sessionId，避免污染原会话；后续步骤
 *                                  在导入会话内依据全文继续）
 *   - timelineDigest: string       当前时间线摘要
 *   - frameRate: number            帧率
 *   - existingSubjects: array      现有主体
 */
export function createImportState(opts = {}) {
  return {
    cdp: String(opts.cdpEndpoint || "").trim(),
    // 桥接站点（deepseek/doubao/qwen）；空 = 非 proxy 模式（llama-server/api/ollama，
    // 走服务端 LLM + 本地上下文拼接，无站点会话）
    site: String(opts.site || ""),
    llm: opts.llm || {},   // 非 proxy 模式的 LLM 配置快照（generateText 用）
    sessionId: String(opts.sessionId || ""),
    storyText: String(opts.storyText || "").trim(),
    compactImport: opts.compactImport !== false,
    chunkSize: Math.max(500, Number(Number(opts.chunkSize) || 0) || STORY_CHUNK_SIZE),
    maxShotsPerBatch: Math.max(1, Number(Number(opts.maxShotsPerBatch) || 0) || 3),
    maxTokens: Math.max(0, Number(Number(opts.maxTokens) || 0) || 32768),
    storyChunks: [],
    storyBible: null,
    contextStats: null,
    stepChatIds: {},
    lastContextChars: 0,
    timelineDigest: opts.timelineDigest || "（当前时间线为空）",
    frameRate: opts.frameRate || 24,
    existingSubjects: opts.existingSubjects || [],
    createdSessions: [],   // 本次导入新建的会话 id（「清理会话」按钮统一删除）
    storyboardChatId: "",  // 分镜设计新建/复用的会话（后续步骤复用）
    storyImported: false,  // 正文模式：故事已导入（分镜等后续步骤复用导入会话）
    // 分镜逐批执行：成功批次缓存（batch_index → shots）+ 失败批次，用于断点续跑/重试
    storyboardDone: {},
    storyboardFailures: [], // [{batch_index, label, error}]
    // 分镜设计前置扩写：仅勾选「分镜扩写」时启用；文档与设计文档分开注入，避免重复扩写
    expandSelected: false,
    expandDoc: "",
    expandedDone: {},      // batch_index → 扩写后的批次原文（断点续跑缓存）
    dialogueIntensity: 70, // 分镜扩写对话强度 0-100（70 = 偏多，避免 web 模型输出零对白）
    // 策略3：智能分镜规划状态
    planChatId: "",        // 规划阶段当前会话
    planReady: false,      // 规划表是否已确认（storyboard 前置条件）
    beatPlan: [],          // [{index, source_ref, event, suggested_duration}]
    planBatches: [],       // [{batch_index, beat_indices, source_text, context_chars}]
    planCursor: 0,         // 已规划到的原文游标
    planSessionChars: 0,   // 当前会话累计字符（双保险本地阈值）
    planChunkIndex: 0,     // 下一段待规划的 chunk 序号（失败后用于断点恢复，不重复已产出片段）
    planSourceText: "",    // 本次规划对应的正文+分片大小指纹（任一变化则从头规划）
    planRespChatId: "",    // 上一次规划回复所在会话（补取回复后沿用）
    planSessionsUsed: 0,   // 已换会话次数（断点续跑累计）
    planMeta: null,        // {total_beats, total_batches, sessions_used, version}
    localMessages: [],     // 非 proxy 模式：本地上下文（模拟会话历史）
    mirror: null,          // 发送/回复镜像（importController 注入：写入 Himo 会话）
    systemExtra: "",       // 当前步骤所选技能的 md 文档（任务列表技能按钮选择）
    outline: null,
    shots: [],
    globalPrompt: "",     // 分镜设计产出的全片级正向提示词（场景环境/风格设计等）
    characters: [],
    audios: [],
  };
}

// ---------------- 传输层：proxy 走网页桥接；非 proxy 走服务端 LLM ----------------
// compactImport 模式按步骤发送独立上下文包；旧模式保留本地会话历史拼装。

// 步骤技能文档并入 system；按文档分块去重（整块去重会误杀多选中的其他技能）
function withExtraSystem(state, system, promptText = "") {
  const raw = String(state.systemExtra || "").trim();
  if (!raw) return system;
  const base = String(system || "").trim();
  const prompt = String(promptText || "");
  // 每篇技能文档以【技能文档：…】开头，逐块独立判重，保留未重复的技能
  const blocks = raw.split(/(?=【技能文档：)/).map((s) => s.trim()).filter(Boolean);
  const kept = blocks.filter((block) => {
    const probe = block.slice(0, Math.min(block.length, 400));
    if (prompt && probe && prompt.includes(probe)) return false;
    if (base && (base.includes(block) || block.includes(base))) return false;
    return true;
  });
  if (!kept.length) return base;
  const extra = kept.join("\n\n");
  return base ? `${base}\n\n${extra}` : extra;
}

// 镜像发送/回复到 Himo 导入会话（对话可追溯：用户消息 + 助手正文回复）
function mirrorUser(state, text) {
  try { state.mirror?.user?.(text); } catch { /* 镜像失败不阻塞导入 */ }
}
function mirrorAssistant(state, text) {
  try { state.mirror?.assistant?.(text); } catch { /* 同上 */ }
}

function serverLlmOptions(state) {
  const llm = { ...(state.llm || {}) };
  const maxTokens = Number(state.maxTokens || llm.maxTokens || 0);
  if (maxTokens > 0) llm.maxTokens = maxTokens;
  return llm;
}

async function serverComplete(state, { system = "", prompt = "", withHistory = false }) {
  const history = withHistory
    ? (state.localMessages || [])
        .map((m) => `${m.role === "user" ? "用户" : "助手"}：${m.text}`)
        .join("\n\n")
    : "";
  const full = history ? `${history}\n\n用户：${prompt}` : prompt;
  const text = await generateText(serverLlmOptions(state), { system: withExtraSystem(state, system, full), prompt: full });
  mirrorUser(state, prompt);
  mirrorAssistant(state, text);
  if (withHistory) {
    state.localMessages.push({ role: "user", text: prompt });
    state.localMessages.push({ role: "assistant", text });
  }
  return String(text || "");
}

// 新会话发送（proxy 返回 { text, chatId }；服务端 chatId 恒空）
async function transportNew(state, { system = "", prompt = "", expectJson = false, keepSession = false }) {
  if (state.site) {
    mirrorUser(state, prompt);
    const r = await deepseekCompleteNewSession("", {
      site: state.site, system: withExtraSystem(state, system, prompt), prompt, expectJson,
      cdpEndpoint: state.cdp, timeoutMs: LONG_TIMEOUT_MS, keepSession,
    });
    mirrorAssistant(state, r.text);
    return r;
  }
  return { text: await serverComplete(state, { system, prompt }), chatId: "" };
}

// 会话内追问（proxy 复用 state.sessionId；服务端带本地历史）
async function transportIn(state, { system = "", prompt = "", expectJson = false }) {
  if (state.site) {
    mirrorUser(state, prompt);
    const text = await deepseekCompleteInSession("", {
      site: state.site, system: withExtraSystem(state, system, prompt), prompt, chatId: state.sessionId, expectJson,
      cdpEndpoint: state.cdp, timeoutMs: LONG_TIMEOUT_MS,
    });
    mirrorAssistant(state, text);
    return text;
  }
  return serverComplete(state, { system, prompt, withHistory: true });
}

async function askCompact(state, {
  system = "", prompt = "", expectJson = false, chatId = "", onLog = null, what = "", stepKey = "",
} = {}) {
  const packet = String(prompt || "");
  state.lastContextChars = contextCharCount(packet);
  if (onLog && what) onLog("info", `${what}：上下文包 ${state.lastContextChars} 字`);
  if (!state.site) {
    return { text: await serverComplete(state, { system, prompt: packet }), chatId: "" };
  }
  if (chatId) {
    mirrorUser(state, packet);
    const text = await deepseekCompleteInSession("", {
      site: state.site, system: withExtraSystem(state, system, packet), prompt: packet, chatId,
      expectJson, cdpEndpoint: state.cdp, timeoutMs: LONG_TIMEOUT_MS,
    });
    mirrorAssistant(state, text);
    return { text: String(text || ""), chatId };
  }
  mirrorUser(state, packet);
  let resp;
  try {
    resp = await deepseekCompleteNewSession("", {
      site: state.site, system: withExtraSystem(state, system, packet), prompt: packet,
      expectJson, cdpEndpoint: state.cdp, timeoutMs: LONG_TIMEOUT_MS, keepSession: true,
    });
  } catch (e) {
    // 超时/风控失败时后端仍可能带回会话 id；记下来供「获取回复并重试」补救读取
    const failedChatId = String(e?.chatId || "");
    if (failedChatId) {
      if (!state.createdSessions.includes(failedChatId)) state.createdSessions.push(failedChatId);
      if (stepKey) state.stepChatIds[stepKey] = failedChatId;
      e.chatId = failedChatId;
    }
    throw e;
  }
  mirrorAssistant(state, resp.text);
  const nextChatId = String(resp.chatId || "");
  if (nextChatId) {
    if (!state.createdSessions.includes(nextChatId)) state.createdSessions.push(nextChatId);
    if (stepKey) state.stepChatIds[stepKey] = nextChatId;
  }
  return { text: String(resp.text || ""), chatId: nextChatId };
}

async function askCompactJson(state, options) {
  const resp = await askCompact(state, { ...options, expectJson: true });
  return {
    ...resp,
    json: parseJsonOrFail(resp.text, { what: options.what || "LLM", onLog: options.onLog }),
  };
}

export { STORY_CHUNK_SIZE };

export function splitStoryChunks(text, size = STORY_CHUNK_SIZE) {
  return splitStoryChunksImpl(text, size);
}

/** 规划阶段实际分片大小：跟随导入弹窗的「故事分片字数」，但不超过硬上限 */
export function effectivePlanChunkSize(state) {
  const configured = Math.max(500, Number(state?.chunkSize) || STORY_CHUNK_SIZE);
  return Math.min(configured, CONTEXT_LIMITS.planChunkChars);
}

/** 规划断点续跑：还有多少片未产出（供「获取回复并重试」自动续跑判断） */
export function planPendingChunks(state) {
  if (!state?.storyText) return 0;
  const total = splitStoryChunksImpl(String(state.storyText), effectivePlanChunkSize(state)).length;
  const done = Number(state.planChunkIndex) || 0;
  return Math.max(0, total - done);
}

/** 规划正文指纹：正文或分片大小任一变化，断点都从头开始 */
function planSourceKey(state, text) {
  return `${effectivePlanChunkSize(state)}\u0000${String(text || "")}`;
}

/**
 * 本地强制分批：不信任模型返回的 batches（web-proxy 常把全部 beat 塞进一批）。
 * 规则：沿用模型给的分组顺序，本地按「每批最多 N 镜 / 原文字符预算」再切细；
 * 模型漏掉的 beat 自动补成单镜批，重复的只保留首次出现。
 */
function enforcePlanBatches(sliced, plan, state) {
  const beatById = new Map();
  (Array.isArray(sliced) ? sliced : []).forEach((b, i) => {
    beatById.set(Number(b?.index) || i + 1, { ...(b || {}), local_order: i });
  });
  const maxShots = Math.max(1, Number(state?.maxShotsPerBatch) || 3);
  const maxChars = Math.max(1000, Number(CONTEXT_LIMITS.maxContextChars) || 8000);
  const raw = Array.isArray(plan?.batches) ? plan.batches : [];
  const groups = [];
  const covered = new Set();

  for (const bt of raw) {
    const ids = [];
    for (const rawId of Array.isArray(bt?.beat_indices) ? bt.beat_indices : []) {
      const id = Number(rawId);
      if (!beatById.has(id) || covered.has(id)) continue;
      ids.push(id);
      covered.add(id);
    }
    if (!ids.length) continue;
    let cur = [];
    let chars = 0;
    const flush = (keepSummary) => {
      if (!cur.length) return;
      groups.push({ ids: cur.slice(), summary: keepSummary ? String(bt?.summary || "") : "" });
      cur = [];
      chars = 0;
    };
    for (const id of ids) {
      const len = String(beatById.get(id)?.source_text || "").length;
      if (cur.length >= maxShots || (cur.length && chars + len > maxChars)) flush(false);
      cur.push(id);
      chars += len;
    }
    flush(true);
  }

  // 模型漏掉的 beat：按原文顺序补单镜批，保证每个 beat 恰好出现一次
  const ordered = [...beatById.keys()].sort((a, b) => beatById.get(a).local_order - beatById.get(b).local_order);
  for (const id of ordered) {
    if (covered.has(id)) continue;
    groups.push({ ids: [id], summary: "" });
    covered.add(id);
  }

  return groups.map((g, i) => {
    const ids = g.ids.filter((id) => beatById.has(id));
    const summary = String(g.summary || "").slice(0, 120)
      || ids.map((id) => String(beatById.get(id)?.event || "").trim()).filter(Boolean).slice(0, 2).join("；").slice(0, 120);
    const contextChars = ids.reduce((n, id) => n + String(beatById.get(id)?.source_text || "").length, 0);
    return {
      batch_index: i + 1,
      beat_indices: ids,
      summary,
      source_text: "",
      context_chars: contextChars,
    };
  });
}

// ---- 策略3：智能分镜规划执行器（规划是唯一入口，无按字数分片降级） ----

/**
 * 步骤 · 分镜规划（策略3）：分批把故事喂给智能体，产出可微调的规划表。
 * 双保险换会话：本地字符阈值 + LLM need_new_session 信号。
 */
export async function runBeatPlanning(state, { token = null, onLog = () => {} } = {}) {
  const text = String(state.storyText || "").trim();
  if (!text) throw new Error("故事正文为空，无法规划");

  let tpl = "";
  try {
    const r = await fetchSkillDoc({ key: "storyboard-plan" });
    if (r?.success && r?.doc?.content) tpl = r.doc.content;
  } catch { /* DB 未就绪，回退内联模板 */ }
  if (!tpl) {
    tpl = "# 分镜规划师\n把故事拆成事件镜并分批，只输出 JSON：\n{{input}}\n"
        + "输出 {beat_plan:[{index,source_ref,event,suggested_duration}],"
        + "batches:[{batch_index,beat_indices,summary,source_text,context_chars}],need_new_session,next_cursor}";
  }

  const planChunkSize = effectivePlanChunkSize(state);
  const chunks = splitStoryChunksImpl(text, planChunkSize);
  const sourceKey = planSourceKey(state, text);
  onLog("info", `分镜规划：全文 ${text.length} 字按 ${planChunkSize} 字切成 ${chunks.length} 片（web-proxy / 本地 LLM 同规则）`);
  // 断点恢复：上次因「未检测到回复流」失败但站点已有产出时，补取回复后从失败片段续跑，
  // 不重复发送已产出片段；正文或分片大小变化则从零开始。
  const canResume = Number(state.planChunkIndex) > 0
    && state.planSourceText === sourceKey
    && state.planChunkIndex < chunks.length;
  if (!canResume) {
    state.planChatId = "";
    state.beatPlan = [];
    state.planBatches = [];
    state.planCursor = 0;
    state.planSessionChars = 0;
    state.planChunkIndex = 0;
    state.planSessionsUsed = 0;
    state.planRespChatId = "";
  }
  state.planSourceText = sourceKey;
  let sessionsUsed = Number(state.planSessionsUsed) || 0;
  let beatIndex = Array.isArray(state.beatPlan) ? state.beatPlan.length : 0;

  for (let i = Number(state.planChunkIndex) || 0; i < chunks.length; i += 1) {
    checkCancelled(token);
    state.planChunkIndex = i; // 失败时记录当前片段，供「获取回复并重试」续跑
    const chunk = { index: i + 1, text: chunks[i] };
    // 双保险①：本地字符阈值，超预算强制开新会话
    if (state.planSessionChars + chunk.text.length > CONTEXT_LIMITS.sessionCharBudget) {
      state.planChatId = "";
      state.planSessionChars = 0;
    }
    const packet = buildBeatPlanPacket(state, chunk, state.planCursor);
    // P1 文案同步：source_text 由本地按 source_ref 精确切分，不再让 LLM 摘录整段原文（那是重复源头）
    const input = packet + "\n\n请为每个 beat 标注准确的 source_ref（本片段内的段落序号）；batches 只需给出 beat_indices 与简短 summary（前情+本批接续点），source_text 留空由系统按引用自动切分。";
    const prompt = fillTemplate(tpl, { input, description: "", retention: "", type: "", duration: "" });

    let plan = null;
    let respText = "";
    let respChatId = "";
    for (let attempt = 0; attempt < 2 && !plan; attempt += 1) {
      const resp = await askCompact(state, {
        prompt, chatId: state.planChatId, expectJson: true,
        onLog, what: `分镜规划 片段${i + 1}/${chunks.length}`, stepKey: "plan",
      });
      respText = String(resp.text || "");
      respChatId = String(resp.chatId || "");
      try {
        plan = validateBeatPlan(parseJsonOrFail(respText, { what: "分镜规划", onLog }));
      } catch (e) {
        plan = null;
        onLog("warn", `片段 ${i + 1}/${chunks.length} 第 ${attempt + 1} 次规划结果无法解析（${e?.message || e}）${attempt < 1 ? "，重试…" : ""}`);
      }
    }
    if (!plan) {
      throw new Error(`片段 ${i + 1}/${chunks.length} 连续 2 次规划返回均无法解析为有效规划表，请重试「分镜规划」（不降级为按字数分片）`);
    }

    // P0：按 source_ref 顺序把本片段原文切成每镜独占片段，不信任 LLM 填的 source_text
    const sliced = assignBeatSources(chunk.text, plan.beat_plan);
    // 本地强制分批：web-proxy 模型常把所有 beat 塞进一批，不能照单全收
    const modelBatchCount = Array.isArray(plan.batches) ? plan.batches.length : 0;
    const forcedBatches = enforcePlanBatches(sliced, plan, state);
    if (forcedBatches.length > modelBatchCount) {
      onLog("warn", `模型只给出 ${modelBatchCount} 批，本地按每批最多 ${state.maxShotsPerBatch} 镜拆成 ${forcedBatches.length} 批（web-proxy 同样分批执行）`);
    }
    // 重编号 beat / batch，避免跨片段重复；每镜附带自己的原文片段
    const beatMap = {};
    for (const b of sliced) {
      beatIndex += 1;
      beatMap[b.index] = beatIndex;
      state.beatPlan.push({ ...b, index: beatIndex });
    }
    for (const bt of forcedBatches) {
      const beat_indices = bt.beat_indices.map((idx) => beatMap[idx]).filter(Boolean);
      // 每个 beat 的原文按序号单独列出，不再按字符串去重 —— 相同的短句也可能属于不同镜头
      const parts = [];
      beat_indices.forEach((bi, j) => {
        const beat = state.beatPlan.find((x) => x.index === bi);
        const s = String(beat?.source_text || "").trim();
        if (s) parts.push(`【情节点 ${j + 1}】（规划事件仅供参考：${beat?.event || "无"}）\n${s}`);
      });
      const source_text = parts.join("\n\n");
      const summary = String(bt.summary || "").slice(0, 120)
        || beat_indices.map((n) => state.beatPlan.find((x) => x.index === n)?.event)
          .filter(Boolean).join("；").slice(0, 120);
      state.planBatches.push({
        batch_index: state.planBatches.length + 1,
        beat_indices,
        summary,
        source_text,
        context_chars: source_text.length,
      });
    }
    state.planCursor = plan.next_cursor || state.planCursor + chunk.text.length;
    state.planSessionChars += chunk.text.length + respText.length;

    // 双保险②：LLM 信号；否则沿用当前会话
    if (plan.need_new_session || !respChatId) {
      state.planChatId = "";
      state.planSessionChars = 0;
      sessionsUsed += 1;
    } else {
      state.planChatId = respChatId;
    }
    state.planChunkIndex = i + 1;
    state.planSessionsUsed = sessionsUsed;
    state.planRespChatId = respChatId;
    onLog("success", `片段${i + 1}/${chunks.length} 规划完成：新增 ${plan.beat_plan.length} 镜`);
  }

  state.planChunkIndex = chunks.length;
  state.planSessionsUsed = sessionsUsed;
  state.planMeta = {
    total_beats: state.beatPlan.length,
    total_batches: state.planBatches.length,
    sessions_used: sessionsUsed + (state.planChatId ? 1 : 0),
    version: 1,
  };
  state.planReady = false; // 需用户确认微调后才置 true
  onLog("success", `分镜规划完成：共 ${state.planMeta.total_beats} 镜 / ${state.planMeta.total_batches} 批 / ${state.planMeta.sessions_used} 会话，请在规划表确认后执行分镜设计`);
  return state.planMeta;
}

/** 供 UI 调用：应用用户微调并确认规划 */
export function confirmBeatPlan(state, edited) {
  if (edited) applyPlanEdits(state, edited);
  // 每次确认规划表都重置分镜续跑缓存：确认是重新执行分镜的入口，
  // 避免按 batch_index 复用修复前生成的重复镜头
  state.storyboardDone = {};
  state.expandedDone = {};
  state.storyboardFailures = [];
  if (!state.planBatches?.length) throw new Error("规划表为空，请先执行分镜规划");
  state.planReady = true;
  return state.planMeta;
}

/**
 * 步骤 1 · 故事导入：compactImport 建立本地故事索引；旧模式注入模型会话。
 */
export async function runStoryImport(state, storyText, { token = null, onLog = () => {} }) {
  if (state.compactImport) {
    const prepared = prepareStoryContext(storyText, splitStoryChunks(storyText, state.chunkSize));
    if (!prepared.storyChunks.length) throw new Error("故事正文为空，无法导入");
    checkCancelled(token);
    state.storyText = prepared.storyText;
    state.storyChunks = prepared.storyChunks;
    state.storyBible = prepared.storyBible;
    state.contextStats = prepared.contextStats;
    const s = prepared.contextStats;
    onLog(
      "info",
      `本地建立故事索引：全文 ${s.chars} 字，按 ${state.chunkSize} 字切片 ${s.chunks} 片，` +
      `情节点 ${s.beats} 条，候选主体 ${s.characters} 个，台词 ${s.dialogues} 条；` +
      `下一步执行「分镜规划」，由智能体决定分镜数与分批；输出上限 ${state.maxTokens || "默认"} tokens`
    );
    finishStoryImport(state, prepared.storyText, "", onLog, "本地故事索引");
    return null;
  }
  const chunks = splitStoryChunks(storyText, state.chunkSize);
  if (!chunks.length) throw new Error("故事正文为空，无法导入");
  const total = chunks.length;
  if (!state.site) {
    onLog("info", `服务端模式：整篇故事（${storyText.length} 字）一次性导入…`);
    await serverComplete(state, {
      prompt:
        `我给你一篇完整故事的全文。请通读并记住全部内容，不要分析、不要总结；` +
        `后续我会基于全文给出分镜 / 主体 / 音频等任务指令。\n\n【故事全文】\n${storyText}`,
      withHistory: true,
    });
    finishStoryImport(state, storyText, "", onLog);
    return null;
  }
  const estMin = Math.round((total * 12 + 30) / 60);
  onLog("info", `故事导入：自动新建会话，全文 ${storyText.length} 字将分 ${total} 条消息注入（预计 ${estMin} 分钟左右）…`);

  // 首片：新会话发出，从返回 chatId 建立会话
  const firstPrompt =
    `我接下来会分 ${total} 条消息发送一部完整故事的全文。` +
    `每收到一条只回复「已收到」三个字，不要分析、不要总结、不要展开；` +
    `等我明确说全文发送完毕并给出任务指令后，再开始正式任务。\n\n` +
    `【第 1/${total} 部分】\n${chunks[0]}`;
  mirrorUser(state, firstPrompt);
  const firstResp = await deepseekCompleteNewSession("", {
    prompt: firstPrompt,
    expectJson: false,
    site: state.site,
    cdpEndpoint: state.cdp,
    timeoutMs: LONG_TIMEOUT_MS,
    keepSession: true,
  });
  mirrorAssistant(state, firstResp.text);
  if (!firstResp.chatId) {
    throw new Error("已发送第 1 条正文，但未能取得新会话 id（无法继续导入，请重试）");
  }
  const chatId = firstResp.chatId;
  state.sessionId = chatId;
  if (!state.createdSessions.includes(chatId)) state.createdSessions.push(chatId);
  onLog("info", `已新建故事会话 ${chatId.slice(0, 8)}…（1/${total} 条已发送）`);

  // 第 2..N 片：同会话逐条追问（片间随机等待，避免高频触发站点风控）
  for (let i = 1; i < total; i++) {
    checkCancelled(token);
    const gap = 3 + Math.floor(Math.random() * 6); // 3-9s 拟人间隔
    onLog("info", `等待 ${gap}s 后发送第 ${i + 1} 条正文…`);
    await humanGap(3, 9);
    const chunkPrompt = `【第 ${i + 1}/${total} 部分】\n${chunks[i]}\n（收到后只回复「已收到」，继续等待）`;
    mirrorUser(state, chunkPrompt);
    const reply = await deepseekCompleteInSession("", {
      prompt: chunkPrompt,
      chatId,
      expectJson: false,
      site: state.site,
      cdpEndpoint: state.cdp,
      timeoutMs: LONG_TIMEOUT_MS,
    });
    mirrorAssistant(state, reply);
    const brief = String(reply || "").replace(/\s+/g, "");
    if (brief.length > 30) {
      onLog("warn", `第 ${i + 1} 条正文后模型回复了较长内容（未只回「已收到」），已继续导入`);
    }
    onLog("info", `已发送 ${i + 1}/${total} 条正文`);
  }

  checkCancelled(token);
  // 收尾消息：告知全文发送完毕，等待后续任务指令（不产出任何 JSON）
  await humanGap(3, 6);
  const finalPrompt = `以上 ${total} 条消息就是完整故事全文，现已全部发送完毕。` +
    `请只回复「已收到」，不要分析、不要总结；后续任务指令马上发出。`;
  mirrorUser(state, finalPrompt);
  const finalReply = await deepseekCompleteInSession("", {
    prompt: finalPrompt,
    chatId,
    expectJson: false,
    site: state.site,
    cdpEndpoint: state.cdp,
    timeoutMs: LONG_TIMEOUT_MS,
  });
  mirrorAssistant(state, finalReply);

  // 导入成功：标记模式；本会话即后续分镜 / 主体 / 音频步骤的上下文载体。
  // 重复执行导入会重建会话：重置分镜会话指针与已产出结果，提示后续步骤需重跑
  finishStoryImport(state, storyText, chatId, onLog);
  return null;
}

// 故事导入完成：标记正文模式并重置已产出结果
function finishStoryImport(state, storyText, chatId, onLog, whereLabel = "") {
  const reimport = !!(state.storyboardChatId || state.shots.length || state.characters.length || state.audios.length);
  state.storyImported = true;
  state.outline = null;
  state.stepChatIds = {};
  if (reimport) {
    onLog("warn", "故事已重新导入：原分镜 / 主体 / 音频结果已失效，后续步骤需重新执行");
    state.storyboardChatId = "";
    state.shots = [];
    state.globalPrompt = "";
    state.characters = [];
    state.audios = [];
  }
  const where = whereLabel || (chatId ? `会话 ${chatId.slice(0, 8)}…` : "上下文");
  onLog("success", `故事导入完成：全文 ${storyText.length} 字已写入${where}（后续步骤将按索引继续）`);
}

/**
 * 步骤 1：故事大纲 / 故事导入 —— 两种输入模式：
 * - 正文模式（填了故事正文）：自动新建会话，分片注入全文即完成（不提取大纲，
 *   不污染原会话；后续步骤在本会话内依据全文继续）；
 * - 会话模式：在用户选定会话内提取大纲 JSON（利用会话完整上下文）；
 *   未选定会话（豆包/千问手动模式可留空）时自动新建会话并记录到 createdSessions。
 * 会话模式结果仅缓存到 state.outline，不写入导演台。
 */
export async function runOutlineStep(state, { token = null, onLog = () => {} } = {}) {
  checkCancelled(token);
  const storyText = String(state.storyText || "").trim();
  if (storyText) {
    return runStoryImport(state, storyText, { token, onLog });
  }
  onLog("info", "在所选会话内提取故事大纲（网页生成通常 30-90s）…");
  const storyTpl = await loadSkill("story-design");
  const outlinePrompt = fillTemplate(storyTpl, {
    input:
      "（提取指令）请通读本会话上方的全部对话内容，按你的任务要求提取用户想拍的故事。" +
      "以用户表达的内容为准；对话中未被用户采纳的方案不要写入。" +
      "特别注意：对话中的台词、字幕、音效/环境音、运镜等制作要素必须逐场原样保留，" +
      "台词保留原句全文与说话人，一句都不许丢；无台词的场次显式写「无台词」。",
  });
  if (!state.sessionId) {
    // 手动模式未填会话：自动新建大纲会话（后续步骤在同会话/分镜会话内追问）
    const resp = await transportNew(state, {
      prompt: outlinePrompt,
      expectJson: true,
      keepSession: true,
    });
    if (state.site && !resp.chatId) {
      throw new Error("大纲已生成，但未能从页面取得新会话 id（无法继续后续步骤，请重试）");
    }
    if (resp.chatId) {
      state.sessionId = resp.chatId;
      state.createdSessions.push(resp.chatId);
      onLog("info", `已自动新建大纲会话 ${resp.chatId.slice(0, 8)}…`);
    }
    const outline = parseJsonOrFail(resp.text, { what: "故事大纲", onLog });
    return finishOutline(state, outline, onLog);
  }
  const outlineText = await transportIn(state, {
    prompt: outlinePrompt,
    expectJson: true,
  });
  const outline = parseJsonOrFail(outlineText, { what: "故事大纲", onLog });
  return finishOutline(state, outline, onLog);
}

function finishOutline(state, outline, onLog) {
  if (!outline || !outline.story) throw new Error("故事大纲提取失败：返回 JSON 缺少 story 字段");
  state.outline = outline;
  onLog(
    "success",
    `大纲完成：${outline.title || "(未命名)"} · 场景 ${(outline.scenes || []).length} 处 · 主体 ${(outline.subjects || []).length} 个`
  );
  return outline;
}

/** 对话强度（0-100）→ 覆盖扩写技能「密度由戏定」的明确指令；50 = 技能默认框架 */
function dialogueIntensityInstruction(level) {
  const v = Math.min(100, Math.max(0, Number(level) || 0));
  const band = v <= 20 ? "极简" : v <= 40 ? "克制" : v <= 60 ? "均衡（技能默认：密度由戏定）" : v <= 80 ? "偏多" : "密集";
  const detail = v <= 20
    ? "只保留原文已有的台词，一律不主动补对白/心声；空镜与动作镜用呼吸、脚步、环境音承担表演。"
    : v <= 40
      ? "仅在原文已有对戏且情绪/信息明显需要时补 1 句点睛台词或极短心声；动作、赶路、环境镜不补。"
      : v <= 60
        ? "按技能文档第四节框架自行判断：对峙/嘴仗说满，危机/动作留点睛短句，转场克制。"
        : v <= 80
          ? "有两人以上交流的镜头至少写 2–3 句来回（施压→回应→反应），单人镜可补一两句极短心声；赶路/纯环境镜仍不硬凑。"
          : "对戏镜头写回合制短句交锋，15 秒台词总量控制在 60–95 字；动作/危机镜也至少留 1–2 句点睛台词或心声，沉默只作有功能的一拍。";
  return `【对话强度覆盖：${band}（${v}/100）】\n${detail}\n此项优先于技能文档「对话密度决策框架」的参考量，但台词质量规则照旧：原文台词逐字保留、态度+信息+潜台词、泄露顺序、听者反应、不得新增角色/改剧情、相邻镜不复读。字数下限不因对话强度降低。`;
}

/** 通用扩写调用：只注入扩写文档，返回与输入同序的 prompt 数组；失败返回 [] */
async function expandSegmentsWithSkill(state, segments, expandTpl, { onLog, token, what, extraInstruction = "", failHint = "降级使用原文" }) {
  if (!segments.length) return [];
  const llmState = { ...state, systemExtra: "" }; // 屏蔽设计文档，避免指令冲突
  const adapter = [
    "下面是待扩写的 segments。请严格按「分镜扩写」技能文档，把每个 segment.prompt 从静态描写扩写成正在发生的过程；原文已有的台词/字幕/音效/环境音逐字保留，其余五个字段一律保持原值。",
    extraInstruction,
    "【输入】",
    "```json",
    JSON.stringify({ segments }, null, 2),
    "```",
    "只输出一个 JSON 代码块，结构与输入相同（每个 segment 仍只含五个字段），按原顺序返回。",
  ].filter(Boolean).join("\n");
  const system = `【技能文档：分镜扩写】\n${expandTpl}`;

  let expanded = null;
  let lastErr = "";
  for (let attempt = 0; attempt < 3 && !expanded; attempt += 1) {
    checkCancelled(token);
    try {
      const resp = await askCompactJson(llmState, { system, prompt: adapter, what, onLog, stepKey: "expand" });
      const segs = Array.isArray(resp.json?.segments) ? resp.json.segments : null;
      if (segs && segs.length === segments.length) {
        expanded = segs.map((s, i) => String(s?.prompt || segments[i].prompt).trim());
      } else {
        lastErr = `扩写返回 ${segs ? segs.length : 0} 段，期望 ${segments.length} 段`;
      }
    } catch (e) {
      lastErr = e?.message || String(e);
    }
    if (!expanded && attempt < 2) {
      onLog("warn", `${what} 第 ${attempt + 1} 次失败（${lastErr}），重试…`);
      await humanGap(2, 5);
    }
  }
  if (!expanded) {
    onLog("warn", `${what} 失败（${lastErr}），${failHint}`);
    return [];
  }
  return expanded;
}

/** 前置扩写：复用「分镜扩写」文档，把批次原文按情节点扩写成过程性描述 */
async function expandBatchSource(state, batch, expandTpl, { onLog, token, what }) {
  const beatIndices = Array.isArray(batch?.beat_indices) ? batch.beat_indices : [];
  const beats = beatIndices.map((n) => (state.beatPlan || []).find((b) => Number(b.index) === Number(n)));
  const segments = beats.map((b) => ({
    prompt: String(b?.source_text || b?.event || "").trim(),
    duration_seconds: Math.min(15, Math.max(5, Number(b?.suggested_duration) || 10)),
    guide_strength: 22,
    first_frame_prompt: "",
    last_frame_prompt: "",
  })).filter((s) => s.prompt);
  if (!segments.length) return "";

  const prompts = await expandSegmentsWithSkill(state, segments, expandTpl, {
    onLog, token, what,
    extraInstruction: [
      `【本批故事摘要（仅供承接定位，不得据此新增剧情）】\n${String(batch?.summary || "").slice(0, 120)}`,
      "【台词补写授权】原文/规划摘要未提供台词时，只要角色身份与当下情境允许，按对话强度补写 `<#角色名:...>` / `<#旁白:...>`；补写台词属于表演层，不算新增剧情/角色/场景。",
      dialogueIntensityInstruction(state.dialogueIntensity),
    ].join("\n"),
    failHint: "本批降级使用原始批次文本",
  });
  if (!prompts.length) return "";
  return beats.map((b, j) => `【情节点 ${j + 1}】（规划事件仅供参考：${b?.event || "无"}）\n${prompts[j]}`).join("\n\n");
}

/** 兜底修复：设计后若提示词短于 duration_seconds×75，用扩写技能补回字数 */
async function repairShortShotPrompts(state, shots, expandTpl, { onLog, token, what }) {
  const floor = (s) => Math.max(1, Number(s?.duration_seconds) || 10) * 75;
  const idxs = shots.map((_, i) => i).filter((i) => String(shots[i]?.prompt || "").length < floor(shots[i]));
  if (!idxs.length) return 0;
  const segments = idxs.map((i) => {
    const s = shots[i];
    return {
      prompt: String(s.prompt || ""),
      duration_seconds: Math.min(20, Math.max(3, Number(s.duration_seconds) || 10)),
      guide_strength: Number(s.guide_strength) || 22,
      first_frame_prompt: String(s.first_frame_prompt || ""),
      last_frame_prompt: String(s.last_frame_prompt || ""),
    };
  });
  const prompts = await expandSegmentsWithSkill(state, segments, expandTpl, {
    onLog, token, what,
    extraInstruction: [
      `【硬性目标】每个 prompt 必须达到 duration_seconds × 75 个中文字符（15 秒 ≥1125 字）；当前 ${idxs.length} 个镜头不达标，请按扩写技能补全过程细节直到达标。`,
      "【台词保真与补写】原 prompt 中所有 `<#角色名:...>` / `<#旁白:...>` 声音标记逐字保留，不得删除、改写或退回成“开口说话”的叙述；若本镜有 2 人及以上互动或情绪转折，按对话强度至少补 1 句台词/心声/旁白，不得以“不新增剧情/角色/场景”为由拒绝补写。新增台词只能来自画内角色当下情境，不得新增故事事实、场景或道具，不得改变剧情走向。",
      dialogueIntensityInstruction(state.dialogueIntensity),
    ].join("\n"),
    failHint: "保留原提示词，不再修复",
  });
  if (!prompts.length) return 0;
  idxs.forEach((i, k) => { shots[i] = { ...shots[i], prompt: prompts[k] }; });
  return idxs.length;
}

/** 零台词补救：整批没有任何 <#...> 声音标记时，局部补写台词/心声/旁白 */
async function repairMissingDialogue(state, shots, expandTpl, { onLog, token, what }) {
  const level = Number(state?.dialogueIntensity) || 0;
  if (level <= 20) return 0;
  const hasVoice = shots.some((s) => /<#([^>]+)>/.test(String(s?.prompt || "")));
  if (hasVoice) return 0;
  const segments = shots.map((s) => ({
    prompt: String(s?.prompt || ""),
    duration_seconds: Math.min(20, Math.max(3, Number(s?.duration_seconds) || 10)),
    guide_strength: Number(s?.guide_strength) || 22,
    first_frame_prompt: String(s?.first_frame_prompt || ""),
    last_frame_prompt: String(s?.last_frame_prompt || ""),
  }));
  const prompts = await expandSegmentsWithSkill(state, segments, expandTpl, {
    onLog, token, what,
    extraInstruction: [
      "【局部补台词】本批所有镜头均缺少 <#...> 声音标记。每项只输出修改后的 prompt：保留原有文字、动作链、环境音、首尾帧约束与所有可见细节，不得改写、压缩、删除任何现有句子；仅在角色可见动作/表情之后插入 1–2 句 `<#角色名:...>` 台词、心声或 `<#旁白:...>`，每句短、口语、带态度与信息。2 人及以上互动必须写 2–3 句短回合。不得新增角色/场景/道具、不得改变剧情走向。",
      "【硬底线】本批最终每个 segment.prompt 至少包含 1 个 `<#角色名:...>` 或 `<#旁白:...>` 标记；没有声音标记视为不合格。",
      dialogueIntensityInstruction(level),
    ].join("\n"),
    failHint: "保留原提示词，不再补台词",
  });
  if (!prompts.length) return 0;
  let fixed = 0;
  shots.forEach((s, i) => {
    if (prompts[i] && /<#([^>]+)>/.test(prompts[i])) {
      s.prompt = prompts[i];
      fixed += 1;
    }
  });
  return fixed;
}

async function runStoryboardCompact(state, { token, onLog, onBatchSync = null, retryIndices = [] }) {
  if (!state.storyText) throw new Error("请先执行「分镜规划」步骤");
  // 策略3：分镜规划是唯一入口，必须先执行并确认规划表，不降级为按字数分片
  if (!state.planReady || !Array.isArray(state.planBatches) || !state.planBatches.length) {
    throw new Error("请先执行「分镜规划」并在规划表中确认，再执行分镜设计（本方案不再按固定字数分片）");
  }
  checkCancelled(token);
  const sbTpl = await loadSkill("storyboard-design");
  const packets = state.planBatches.map((bt) => buildStoryboardPacketFromPlan(state, bt));
  // 断点续跑：每批成功结果按 batch_index 缓存，重跑/重试时复用，避免重复请求与重复写入
  if (!state.storyboardDone || typeof state.storyboardDone !== "object" || Array.isArray(state.storyboardDone)) {
    state.storyboardDone = {};
  }
  if (!state.expandedDone || typeof state.expandedDone !== "object" || Array.isArray(state.expandedDone)) {
    state.expandedDone = {};
  }
  const done = state.storyboardDone;
  const expanded = state.expandedDone;
  const force = new Set((Array.isArray(retryIndices) ? retryIndices : []).map(Number));
  // 勾选「分镜扩写」时先逐批扩写原文，再做分镜设计；未勾选保持原流程
  const useExpand = !!state.expandSelected;
  let expandTpl = "";
  if (useExpand) {
    expandTpl = String(state.expandDoc || "").trim();
    if (!expandTpl) {
      try { expandTpl = await loadSkill("storyboard-expand"); }
      catch (e) { onLog("warn", `未找到「分镜扩写」技能文档（${e?.message || e}），本步按原流程设计`); }
    }
    if (expandTpl) onLog("info", "已启用前置扩写：用「分镜扩写」逐批扩写原文后再做分镜设计");
  }
  const collected = [];
  const failures = [];
  let globalPrompt = String(state.globalPrompt || "");
  onLog("info", `分镜设计：按规划表 ${packets.length} 批生成（每批镜头数由规划决定）${force.size ? `，重试 ${force.size} 批` : ""}…`);

  for (let i = 0; i < packets.length; i += 1) {
    checkCancelled(token);
    const packet = packets[i];
    const key = String(packet.chunkIndex);
    // 已成功的批次直接复用，不重复请求、不重复写入导演台
    if (!force.has(packet.chunkIndex) && Array.isArray(done[key])) {
      collected.push(...done[key]);
      continue;
    }
    if (i > 0) await humanGap(2, 5);
    if (useExpand && expandTpl && !expanded[key]) {
      expanded[key] = await expandBatchSource(state, state.planBatches[i], expandTpl, {
        onLog, token, what: `${packet.label} 前置扩写`,
      });
    }
    if (expanded[key]) {
      packet.prompt = buildStoryboardPacketFromPlan(state, state.planBatches[i], expanded[key], {
        expandEnabled: true,
        dialogueIntensity: state.dialogueIntensity,
      }).prompt;
    }
    const prompt = fillTemplate(sbTpl, {
      input: packet.prompt,
      timeline_digest: state.timelineDigest,
      frame_rate: state.frameRate,
    });
    // 批级重试：单批 JSON 解析失败 / 缺 segments 时最多重试 3 次，不中断整批任务
    let shots = null;
    let resp = null;
    let lastErr = "";
    for (let attempt = 0; attempt < 3 && !shots; attempt += 1) {
      try {
        resp = await askCompactJson(state, {
          prompt,
          what: `分镜设计 ${packet.label}`,
          onLog,
          stepKey: "storyboard",
        });
        shots = Array.isArray(resp.json?.segments) && resp.json.segments.length
          ? resp.json.segments
          : (Array.isArray(resp.json) ? resp.json : null);
        if (!shots) lastErr = "返回 JSON 缺少 segments 数组";
      } catch (e) {
        lastErr = e?.message || String(e);
      }
      if (!shots && attempt < 2) {
        onLog("warn", `${packet.label} 第 ${attempt + 1} 次失败（${lastErr}），重试…`);
        await humanGap(2, 5);
      }
    }
    if (!shots) {
      // fail-soft：记录失败批次并继续后续批次，不让一批拖垮整次任务
      failures.push({ batch_index: packet.chunkIndex, label: packet.label, error: lastErr });
      delete done[key];
      state.storyboardFailures = failures.slice();
      onLog("error", `${packet.label} 分镜失败（已重试 3 次）：${lastErr}`);
      continue;
    }
    const normalized = normalizeStoryboardShots(shots, packet.chunkIndex);
    if (useExpand && expandTpl) {
      const fixed = await repairShortShotPrompts(state, normalized, expandTpl, {
        onLog, token, what: `${packet.label} 字数兜底修复`,
      });
      if (fixed) onLog("warn", `${packet.label} 有 ${fixed} 个镜头提示词短于下限，已用扩写技能补齐`);
      const fixedVoice = await repairMissingDialogue(state, normalized, expandTpl, {
        onLog, token, what: `${packet.label} 零台词补救`,
      });
      if (fixedVoice) onLog("warn", `${packet.label} 原结果无声音标记，已补写 ${fixedVoice} 个镜头的台词/心声/旁白`);
    }
    done[key] = normalized;
    collected.push(...normalized);
    state.shots = collected.slice();
    if (resp.chatId) state.storyboardChatId = resp.chatId;
    const gp = String(resp.json?.global_prompt || "").trim();
    if (gp && !globalPrompt.includes(gp)) globalPrompt = globalPrompt ? `${globalPrompt}\n${gp}` : gp;
    state.globalPrompt = globalPrompt;
    state.storyboardFailures = failures.slice();
    // 逐批即时写入导演台：只追加本批新镜头
    if (onBatchSync && normalized.length) onBatchSync(normalized, gp);
    onLog("success", `${packet.label} 分镜完成：${shots.length} 个镜头（累计 ${collected.length}）`);
  }
  state.shots = collected;
  state.globalPrompt = globalPrompt;
  state.storyboardFailures = failures.slice();
  if (!collected.length) throw new Error("分镜提取失败：没有生成任何镜头");
  if (failures.length) {
    onLog("warn", `分镜部分完成：${collected.length} 个镜头，${failures.length} 批失败（可点「重试失败批次」继续）`);
  } else {
    if (globalPrompt) onLog("success", `全局提示词已生成（${globalPrompt.length} 字，写入导演台时自动带入）`);
    onLog("success", `分镜设计完成：${collected.length} 个镜头（后续步骤按引用继续）`);
  }
  return collected;
}

/**
 * 步骤 2：分镜设计：compactImport 按故事片段分批生成；旧模式在会话内依据全文生成。
 */
export async function runStoryboardStep(state, { token = null, onLog = () => {}, onBatchSync = null, retryIndices = [] } = {}) {
  if (state.storyImported) {
    if (state.compactImport) return runStoryboardCompact(state, { token, onLog, onBatchSync, retryIndices });
    if (state.site && !state.sessionId) throw new Error("请先执行「故事导入」步骤");
    checkCancelled(token);
    onLog("info", state.site
      ? "在故事会话内依据全文进行分镜设计（storyboard-design，通常 40-120s）…"
      : "服务端模式：依据已导入的故事全文进行分镜设计（storyboard-design，通常 40-120s）…");
    const sbTpl = await loadSkill("storyboard-design");
    const storyContext = state.site
      ? ""
      : `【故事全文】\n${state.storyText || ""}\n\n`;
    const sbPrompt = fillTemplate(sbTpl, {
      input:
        storyContext +
        "（分镜指令）请依据故事全文做分镜设计，不要遗漏主线与关键情节；" +
        "台词、字幕、音效/环境音、运镜等制作要素必须逐场原样保留，台词保留原句全文与说话人。",
      timeline_digest: state.timelineDigest,
      frame_rate: state.frameRate,
    });
    const sbText = await transportIn(state, { prompt: sbPrompt, expectJson: true });
    state.storyboardChatId = state.site ? state.sessionId : "";
    const sb = parseJsonOrFail(sbText, { what: "分镜设计", onLog });
    const shots = Array.isArray(sb.segments) && sb.segments.length
      ? sb.segments
      : (Array.isArray(sb) ? sb : null);
    if (!shots) throw new Error("分镜提取失败：返回 JSON 缺少 segments 数组");
    state.shots = shots;
    state.globalPrompt = String(sb.global_prompt || "").trim();
    if (state.globalPrompt) {
      onLog("success", `全局提示词已生成（${state.globalPrompt.length} 字，写入导演台时自动带入）`);
    }
    onLog("success", `分镜设计完成：${shots.length} 个镜头`);
    return shots;
  }
  if (!state.outline) throw new Error("请先执行「故事大纲」步骤");
  checkCancelled(token);
  onLog("info", "新建会话并进行分镜设计（storyboard-design，通常 40-120s）…");
  const sbTpl = await loadSkill("storyboard-design");
  const sbPrompt = fillTemplate(sbTpl, {
    input: storyDigest(state.outline),
    timeline_digest: state.timelineDigest,
    frame_rate: state.frameRate,
  });
  const sbResp = await transportNew(state, { prompt: sbPrompt, expectJson: true, keepSession: true });
  const chatId = sbResp.chatId;
  if (state.site && !chatId) {
    throw new Error("分镜设计已完成，但未能从页面取得新会话 id（无法继续后续步骤，请重试）");
  }
  if (chatId) onLog("success", `新会话 ${chatId.slice(0, 8)}… 已建立`);
  if (!state.storyboardChatId) {
    state.storyboardChatId = chatId;
    if (chatId && !state.createdSessions.includes(chatId)) state.createdSessions.push(chatId);
  }
  const sb = parseJsonOrFail(sbResp.text, { what: "分镜设计", onLog });
  const shots = Array.isArray(sb.segments) && sb.segments.length
    ? sb.segments
    : (Array.isArray(sb) ? sb : null);
  if (!shots) throw new Error("分镜提取失败：返回 JSON 缺少 segments 数组");
  state.shots = shots;
  state.globalPrompt = String(sb.global_prompt || "").trim();
  if (state.globalPrompt) {
    onLog("success", `全局提示词已生成（${state.globalPrompt.length} 字，写入导演台时自动带入）`);
  }
  onLog("success", `分镜设计完成：${shots.length} 个镜头`);
  return shots;
}

/**
 * 步骤 3：主体设计（character-design）。结果缓存到 state.characters。
 * 正文模式：在故事会话内依据全文与分镜结果设计（不再依赖大纲 JSON）。
 */
export async function runSubjectsStep(state, { token = null, onLog = () => {} } = {}) {
  if (state.storyImported && !state.shots.length) throw new Error("请先执行「分镜设计」步骤");
  if (!state.outline && !state.storyImported) throw new Error("请先执行「故事大纲」步骤");
  checkCancelled(token);
  onLog("info", "主体设计（character-design，通常 30-90s）…");
  const chatId = state.storyboardChatId || state.sessionId;
  const existingDigest = state.existingSubjects.length
    ? state.existingSubjects.map((s) => `- ${s.name || "(未命名)"}：${(s.description || "").slice(0, 80)}`).join("\n")
    : "（暂无已有主体）";
  const charTpl = await loadSkill("character-design");
  const charInput = state.compactImport && state.storyImported
    ? buildSubjectPacket(state)
    : state.storyImported
      ? "（主体指令）请依据故事与分镜，设计故事中需要出场的主体（角色 / 场景 / 物件），" +
        "并按任务要求输出 JSON。主体描述要贴合故事原文设定，不要虚构原文没有的特征。"
      : `${storyDigest(state.outline)}\n\n大纲列出的出场主体：\n${castDigest(state.outline)}`;
  const charPrompt = fillTemplate(charTpl, {
    input: charInput,
    characters: existingDigest,
    timeline_digest: shotListDigest(state.shots),
  });
  const charRes = await genJsonInSession(state, chatId, charPrompt, "主体设计", onLog, "subjects");
  state.characters = Array.isArray(charRes.subjects) ? charRes.subjects : [];
  attachBibleIds(state);
  onLog("success", `主体设计完成：${state.characters.length} 个主体`);
  return state.characters;
}

/**
 * 步骤 4：首帧图提示词（firstframe-design，补齐缺失的镜头）。
 * 结果直接更新 state.shots（同步时按 index 回写已有分镜）。
 */
export async function runFirstframeStep(state, { token = null, onLog = () => {} } = {}) {
  if (!state.shots.length) throw new Error("请先执行「分镜设计」步骤");
  checkCancelled(token);
  const missing = state.shots
    .map((s, i) => ({ i, s }))
    .filter(({ s }) => !(s.first_frame_prompt && String(s.first_frame_prompt).trim()));
  if (!missing.length) {
    onLog("success", "分镜表已包含首/尾帧提示词");
    return [];
  }
  onLog("info", `补齐 ${missing.length} 个镜头的首/尾帧图提示词…`);
  const chatId = state.storyboardChatId || state.sessionId;
  const ffTpl = await loadSkill("firstframe-design");
  const ffPrompt = fillTemplate(ffTpl, {
    input: state.compactImport && state.storyImported
      ? buildFirstframePacket(state, missing)
      : missing
        .map(({ i, s }) => `镜头 ${i + 1}：${(s.prompt || "").slice(0, 160)}`)
        .join("\n"),
  });
  const ff = await genJsonInSession(state, chatId, ffPrompt, "首帧图提示词", onLog, "firstframe");
  const fills = Array.isArray(ff.segments) ? ff.segments : [];
  const updated = [];
  for (const f of fills) {
    const idx = (f.index || 0) - 1;
    if (state.shots[idx]) {
      if (f.first_frame_prompt) state.shots[idx].first_frame_prompt = f.first_frame_prompt;
      if (f.last_frame_prompt) state.shots[idx].last_frame_prompt = f.last_frame_prompt;
      updated.push({ index: idx + 1, first: !!f.first_frame_prompt, last: !!f.last_frame_prompt });
    }
  }
  const still = state.shots.filter((s) => !s.first_frame_prompt).length;
  if (still) {
    onLog("warn", `${still} 个镜头仍缺首帧提示词（同步后可在分镜中手动补充）`);
  } else {
    onLog("success", "首/尾帧图提示词补齐完成");
  }
  return updated;
}

/**
 * 步骤 5：音频设计（audio-design）。结果缓存到 state.audios。
 * 正文模式：在故事会话内依据全文与分镜结果设计（不再依赖大纲 JSON）。
 */
export async function runAudioStep(state, { token = null, onLog = () => {} } = {}) {
  if (state.storyImported && !state.shots.length) throw new Error("请先执行「分镜设计」步骤");
  if (!state.outline && !state.storyImported) throw new Error("请先执行「故事大纲」步骤");
  checkCancelled(token);
  onLog("info", "音频设计（audio-design）…");
  const chatId = state.storyboardChatId || state.sessionId;
  const audioTpl = await loadSkill("audio-design");
  const audioInput = state.compactImport && state.storyImported
    ? buildAudioPacket(state)
    : state.storyImported
      ? "（音频指令）请依据故事与分镜设计音频条目（台词 / 配音 / 音效 / 环境音等），并按任务要求输出 JSON。" +
        "台词与音效要以故事原文为准，不要虚构原文没有的内容。"
      : storyDigest(state.outline);
  const audioPrompt = fillTemplate(audioTpl, {
    input: audioInput,
    timeline_digest: shotListDigest(state.shots),
  });
  const audioRes = await genJsonInSession(state, chatId, audioPrompt, "音频设计", onLog, "audio");
  state.audios = Array.isArray(audioRes.subjects) ? audioRes.subjects : [];
  attachBibleIds(state);
  onLog("success", `音频设计完成：${state.audios.length} 条`);
  return state.audios;
}

/**
 * 补救：站点已有输入/输出，但本次调用因风控 / 锁占用 / 前端超时失败时，
 * 不重复发送，直接把「最后一次助手回复」按步骤解析并写回 state。
 * 由 HimoTaskList 的「获取最后一次输出」按钮调用。
 */
export function applyLastReply(state, stepKey, text, onLog = () => {}) {
  const raw = String(text || "").trim();
  if (!raw) throw new Error("最后一次回复为空");
  const key = String(stepKey || "");

  if (key === "plan") {
    // 站点已有规划输出但本次未检测到回复流：只把最后回复按当前失败片段落盘，不重新发送
    const plan = validateBeatPlan(parseJsonOrFail(raw, { what: "分镜规划", onLog }));
    if (!plan) throw new Error("分镜规划补救失败：最后回复不是有效规划表");
    const text = String(state.storyText || "");
    const chunks = splitStoryChunksImpl(text, effectivePlanChunkSize(state));
    const at = Math.min(Math.max(0, Number(state.planChunkIndex) || 0), Math.max(0, chunks.length - 1));
    if (!chunks[at]) throw new Error("分镜规划补救失败：未找到对应的故事片段");
    state.planSourceText = planSourceKey(state, text);
    const chunk = { index: at + 1, text: chunks[at] };

    const sliced = assignBeatSources(chunk.text, plan.beat_plan);
    // 补救读取也要本地强制分批，保持与正常规划一致
    const forcedBatches = enforcePlanBatches(sliced, plan, state);
    if (forcedBatches.length > (Array.isArray(plan.batches) ? plan.batches.length : 0)) {
      onLog("warn", `最后回复只给出 ${Array.isArray(plan.batches) ? plan.batches.length : 0} 批，本地已拆成 ${forcedBatches.length} 批`);
    }
    const beatMap = {};
    for (const b of sliced) {
      const idx = (Array.isArray(state.beatPlan) ? state.beatPlan.length : 0) + 1;
      beatMap[b.index] = idx;
      state.beatPlan.push({ ...b, index: idx });
    }
    for (const bt of forcedBatches) {
      const beat_indices = bt.beat_indices.map((idx) => beatMap[idx]).filter(Boolean);
      if (!beat_indices.length) continue;
      const parts = [];
      beat_indices.forEach((bi, j) => {
        const beat = state.beatPlan.find((x) => x.index === bi);
        const s = String(beat?.source_text || "").trim();
        if (s) parts.push(`【情节点 ${j + 1}】（规划事件仅供参考：${beat?.event || "无"}）\n${s}`);
      });
      const source_text = parts.join("\n\n");
      const summary = String(bt.summary || "").slice(0, 120)
        || beat_indices.map((n) => state.beatPlan.find((x) => x.index === n)?.event)
          .filter(Boolean).join("；").slice(0, 120);
      state.planBatches.push({
        batch_index: state.planBatches.length + 1,
        beat_indices,
        summary,
        source_text,
        context_chars: source_text.length,
      });
    }
    state.planCursor = plan.next_cursor || state.planCursor + chunk.text.length;
    state.planSessionChars += chunk.text.length + raw.length;
    if (plan.need_new_session) {
      state.planChatId = "";
      state.planSessionChars = 0;
      state.planSessionsUsed = (Number(state.planSessionsUsed) || 0) + 1;
    } else {
      state.planChatId = state.planRespChatId || state.planChatId || "";
    }
    state.planChunkIndex = at + 1;
    if (state.planChunkIndex >= chunks.length) {
      state.planMeta = {
        total_beats: state.beatPlan.length,
        total_batches: state.planBatches.length,
        sessions_used: (Number(state.planSessionsUsed) || 0) + (state.planChatId ? 1 : 0),
        version: 1,
      };
      state.planReady = false;
      onLog("success", `已从最后回复恢复分镜规划：${state.planMeta.total_beats} 镜 / ${state.planMeta.total_batches} 批（未重复发送）`);
    } else {
      onLog("warn", `已从最后回复恢复第 ${at + 1}/${chunks.length} 片规划，自动继续剩余片段（不重复发送）`);
    }
    return state.planMeta;
  }

  if (key === "outline") {
    const outline = parseJsonOrFail(raw, { what: "故事大纲", onLog });
    return finishOutline(state, outline, onLog);
  }

  if (key === "storyboard") {
    const sb = parseJsonOrFail(raw, { what: "分镜设计", onLog });
    const shots = Array.isArray(sb.segments) && sb.segments.length
      ? sb.segments
      : (Array.isArray(sb) ? sb : null);
    if (!shots) throw new Error("分镜补救失败：最后回复缺少 segments 数组");
    state.shots = shots;
    state.globalPrompt = String(sb.global_prompt || "").trim();
    if (!state.storyboardChatId) state.storyboardChatId = String(state.sessionId || "");
    if (state.storyboardChatId && !state.createdSessions.includes(state.storyboardChatId)) {
      state.createdSessions.push(state.storyboardChatId);
    }
    onLog("success", `已从最后回复恢复分镜设计：${shots.length} 个镜头（未重复发送）`);
    return shots;
  }

  if (key === "subjects") {
    const res = parseJsonOrFail(raw, { what: "主体设计", onLog });
    state.characters = Array.isArray(res.subjects) ? res.subjects : [];
    onLog("success", `已从最后回复恢复主体设计：${state.characters.length} 个主体（未重复发送）`);
    return state.characters;
  }

  if (key === "firstframe") {
    const res = parseJsonOrFail(raw, { what: "首帧图提示词", onLog });
    const fills = Array.isArray(res.segments) ? res.segments : [];
    const updated = [];
    for (const f of fills) {
      const idx = (f.index || 0) - 1;
      if (!state.shots[idx]) continue;
      if (f.first_frame_prompt) state.shots[idx].first_frame_prompt = f.first_frame_prompt;
      if (f.last_frame_prompt) state.shots[idx].last_frame_prompt = f.last_frame_prompt;
      updated.push({ index: idx + 1, first: !!f.first_frame_prompt, last: !!f.last_frame_prompt });
    }
    onLog("success", `已从最后回复恢复首/尾帧提示词：${updated.length} 个镜头（未重复发送）`);
    return updated;
  }

  if (key === "audio") {
    const res = parseJsonOrFail(raw, { what: "音频设计", onLog });
    state.audios = Array.isArray(res.subjects) ? res.subjects : [];
    onLog("success", `已从最后回复恢复音频设计：${state.audios.length} 条（未重复发送）`);
    return state.audios;
  }

  throw new Error(`「${key}」暂不支持从最后回复自动恢复，请手动确认后重试`);
}

/**
 * 步骤 6：批量分镜转 H3 提示词（使用 h3-writing-guide 技能文档；不注入 skill_notes）。
 * 会话轮换策略：新开会话 → 随机咨询 1-2 个分镜 → 关闭该会话 → 再开新会话，
 * 循环直到全部转换（降低单会话高频连发触发站点风控的概率）。
 * 调用失败时先直接读取站点最后回复（页面有产出但不代表调用成功）；仍拿不到
 * 或解析失败 / 缺字段 / 疑似串轮时，在任务列表内联显示「跳过 / 拉取最后回复 /
 * 重试」三个按钮，重试必须用户逐次确认。
 * 结果写回 state.shots[i].h3。
 */
export async function runH3Step(
  state,
  { token = null, onLog = () => {}, askH3Fail = null } = {}
) {
  if (!Array.isArray(state.shots) || !state.shots.length) {
    throw new Error("请先执行「分镜设计」步骤");
  }
  const total = state.shots.length;
  // 网页 H3 技能文档整批只拉取一次（60s 缓存），注入每镜的 system
  const system = await buildWebChatH3System();
  onLog("info", state.compactImport
    ? `批量转换 ${total} 个镜头为 H3 提示词（每镜独立上下文包：当前镜头 + 引用主体/音频/原文）…`
    : `批量转换 ${total} 个镜头为 H3 提示词（始终新开会话，不复用分镜/故事会话 → 随机 1-2 镜 → 关闭会话 → 轮换）…`);
  // 会话轮换状态：chatId 为空表示下次发送要开新会话
  let chatId = "";
  let usedInSession = 0;
  let sessionQuota = 1 + Math.floor(Math.random() * 2); // 本会话计划 1-2 镜
  // 关闭当前会话；删除失败则保留 id 到 createdSessions，供「清理会话」重试
  // （服务端模式无站点会话，恒为 no-op）
  const closeSession = async () => {
    if (!state.site || !chatId) return;
    const cid = chatId;
    chatId = "";
    usedInSession = 0;
    sessionQuota = 1 + Math.floor(Math.random() * 2);
    try {
      await deepseekDeleteSession("", cid, state.site, state.cdp);
      state.createdSessions = state.createdSessions.filter((x) => x !== cid);
      onLog("info", `已关闭会话 ${cid.slice(0, 8)}…`);
    } catch (e) {
      if (!state.createdSessions.includes(cid)) state.createdSessions.push(cid);
      onLog("warn", `关闭会话 ${cid.slice(0, 8)}… 失败（稍后可用「清理会话」重试）：${e.message || e}`);
    }
  };
  // 发送一镜：proxy 按配额轮换会话；服务端按无历史小包调用
  const askShot = async (prompt) => {
    checkCancelled(token);
    if (state.site && chatId) {
      mirrorUser(state, prompt);
      const text = await deepseekCompleteInSession("", {
        site: state.site,
        system,
        prompt,
        chatId,
        expectJson: true,
        cdpEndpoint: state.cdp,
        timeoutMs: LONG_TIMEOUT_MS,
      });
      mirrorAssistant(state, text);
      usedInSession += 1;
      return text;
    }
    if (!state.site) {
      state.lastContextChars = contextCharCount(prompt);
      return serverComplete(state, { system, prompt });
    }
    mirrorUser(state, prompt);
    const resp = await deepseekCompleteNewSession("", {
      site: state.site,
      system,
      prompt,
      expectJson: true,
      cdpEndpoint: state.cdp,
      timeoutMs: LONG_TIMEOUT_MS,
      keepSession: true,
    });
    mirrorAssistant(state, resp.text);
    if (!resp.chatId) {
      throw new Error("已发送但未能取得新会话 id（无法继续会话轮换）");
    }
    chatId = resp.chatId;
    if (!state.createdSessions.includes(chatId)) state.createdSessions.push(chatId);
    usedInSession = 1;
    onLog("info", `已开新会话 ${chatId.slice(0, 8)}…（本会话计划 ${sessionQuota} 镜）`);
    return resp.text;
  };
  // 纠正追问提示（仅在用户点「重试」后发送）
  const H3_RETRY_NOTE =
    "\n\n上一次的回复不是合法的 H3 JSON（或缺 summary / detailed_description 字段，" +
    "或是上一次提问的残留内容）。请针对本次 Shot description 重新输出：只输出一个 JSON 对象，" +
    "键为 summary / detailed_description / overall_soundscape / non_diegetic_music，" +
    "不要任何解释文字、不要 Markdown 围栏之外的内容。";
  const toH3 = (obj) =>
    // 标签格式清洗：模型偶发输出「<@ 张三>」「<#李四：你好 >」等畸形标签，
    // 不清洗会破坏主体绑定与 chip 渲染（parseH3Lenient 内已清洗，此处幂等兜底）
    normalizeH3Json({
      summary: String(obj.summary || ""),
      detailed_description: String(obj.detailed_description || ""),
      overall_soundscape: String(obj.overall_soundscape || ""),
      non_diegetic_music: String(obj.non_diegetic_music || ""),
    });
  // 宽松解析与单镜转换共用同一入口（llm.js parseH3Lenient）：
  // 常规提取 → 去尾逗号 → 全角标点修复，成功后统一做标签清洗
  const parseLenient = parseH3Lenient;
  const failed = [];
  for (let i = 0; i < total; i++) {
    checkCancelled(token);
    // 会话轮换：上一镜已用满本会话配额（随机 1-2 镜）→ 关闭当前会话，本镜开新会话。
    // 放在循环开头，覆盖成功 / 跳过 / 失败等所有 continue 路径
    if (chatId && usedInSession >= sessionQuota) {
      const gap = 3 + Math.floor(Math.random() * 4);
      onLog("info", `会话已用满 ${sessionQuota} 镜，等待 ${gap}s 后关闭并开新会话…`);
      await humanGap(3, 7);
      await closeSession();
    }
    // 镜间随机等待 4-10s（拟人节奏）：会话轮换已分散单会话连发压力，
    // 间隔相应缩短；被吞的镜头由后端风控冷却重试兜底
    if (i > 0) {
      const gap = 4 + Math.floor(Math.random() * 7);
      onLog("info", `等待 ${gap}s 后处理镜头 ${i + 1}…`);
      await humanGap(4, 10);
    }
    const shot = state.shots[i];
    const sec = Number(shot.duration_seconds) > 0 ? Number(shot.duration_seconds) : 5;
    const prompt = state.compactImport
      ? buildShotH3Packet(state, i)
      : `Duration: ${sec}s.\nShot description:\n${shot.prompt || ""}`;
    if (state.compactImport) state.lastContextChars = contextCharCount(prompt);
    let reply = "";
    try {
      reply = await askShot(prompt);
    } catch (e) {
      const isRisk = !!e?.risk || RISK_HINTS.some((w) => String(e?.message || "").includes(w));
      let reason = isRisk
        ? `疑似站点风控（发送未生效 / 未检测到回复）：${e?.message || e}`
        : `发送失败：${e?.message || e}`;
      console.log(`[MRD 导入] 镜头 ${i + 1} ${reason}`);
      // 调用失败 ≠ 站点没有产出：先直接读取最后回复，不重发、不弹风控提示。
      // 只有在确实拉不到时才进入内联「跳过 / 拉取最后回复 / 重试」决策。
      if (state.site && chatId) {
        onLog("info", `镜头 ${i + 1} 调用未取到回复，先读取站点最后回复（不重新发送）…`);
        try {
          const r = await webchatLastReply({ site: state.site, chatId, cdpEndpoint: state.cdp });
          if (r.ok && String(r.text || "").trim()) {
            reply = r.text;
            onLog("info", `镜头 ${i + 1} 已读取站点最后回复（${reply.length} 字），直接解析`);
          } else {
            onLog("warn", `镜头 ${i + 1} 读取最后回复失败：${r.error || "会话无回复"}`);
          }
        } catch (e2) {
          onLog("warn", `镜头 ${i + 1} 读取最后回复异常：${e2?.message || e2}`);
        }
      }
      if (!reply) {
        if (!askH3Fail) {
          failed.push(`#${i + 1} ${reason}`);
          onLog("warn", `镜头 ${i + 1} ${reason}`);
          continue;
        }
        let decided = false;
        while (!decided) {
          const decision = await askH3Fail({
            shotIndex: i + 1,
            total,
            reason,
            prompt,
            reply: "",
            canPull: isRisk,
          });
          if (decision === "pull") {
            onLog("info", "拉取会话最后回复（不发送任何消息）…");
            const r = await webchatLastReply({
              site: state.site,
              chatId,
              cdpEndpoint: state.cdp,
            });
            if (r.ok && String(r.text || "").trim()) {
              reply = r.text;
              decided = true; // 拿到回复 → 进入解析决策循环（串轮检测拦截陈旧内容）
            } else {
              reason = r.ok ? "拉取完成，但会话中没有回复内容" : `拉取失败：${r.error}`;
              onLog("warn", `镜头 ${i + 1} ${reason}`);
            }
          } else if (decision === "retry") {
            try {
              reply = await askShot(prompt);
              decided = true;
            } catch (e2) {
              reason = `重试仍失败：${e2?.message || e2}`;
              onLog("warn", `镜头 ${i + 1} ${reason}`);
            }
          } else {
            // skip
            failed.push(`#${i + 1} 已跳过（${reason}）`);
            onLog("warn", `镜头 ${i + 1} 已跳过`);
            decided = true;
          }
        }
        if (!reply) continue;
      }
    }
    // 解析 + 用户决策循环：任何重发都必须经用户确认（防风控封号）
    const prev = i > 0 ? state.shots[i - 1]?.h3 : null;
    let obj = null;
    for (;;) {
      obj = parseLenient(reply);
      const dup =
        obj && prev &&
        String(obj.detailed_description || "").trim() === prev.detailed_description;
      const badFields =
        obj && !(String(obj.summary || "").trim() && String(obj.detailed_description || "").trim());
      if (obj && !dup && !badFields) break;
      const reason = !obj
        ? "回复无法解析为 H3 JSON"
        : dup
          ? "结果与上一镜完全相同（疑似串轮残留）"
          : "H3 JSON 缺少 summary / detailed_description 字段";
      console.log(`[MRD 导入] 镜头 ${i + 1} ${reason}：\n`, reply);
      if (!askH3Fail) {
        // 无对话框环境：不自动追问，保守记失败
        failed.push(`#${i + 1} ${reason}`);
        onLog("warn", `镜头 ${i + 1} ${reason}（完整原文已打印到浏览器控制台）`);
        obj = null;
        break;
      }
      const decision = await askH3Fail({
        shotIndex: i + 1,
        total,
        reason,
        prompt,
        reply,
      });
      if (decision === "pull") {
        onLog("info", `镜头 ${i + 1} 拉取会话最后回复（不发送任何消息）…`);
        const r = await webchatLastReply({ site: state.site, chatId, cdpEndpoint: state.cdp });
        if (r.ok && String(r.text || "").trim()) {
          reply = r.text;
          continue; // 重新走宽松解析 + 串轮检测
        }
        reason = r.ok ? "拉取完成，但会话中没有回复内容" : `拉取失败：${r.error}`;
        onLog("warn", `镜头 ${i + 1} ${reason}`);
      }
      if (decision === "retry") {
        try {
          reply = await askShot(prompt + H3_RETRY_NOTE);
        } catch (e) {
          onLog("warn", `镜头 ${i + 1} 重试发送失败：${e.message || e}`);
        }
        continue;
      }
      // skip / 关闭对话框
      failed.push(`#${i + 1} 已跳过（${reason}）`);
      obj = null;
      break;
    }
    if (!obj) continue;
    shot.h3 = toH3(obj);
    onLog("info", `镜头 ${i + 1}/${total} 已转换`);
  }
  // 批量结束：关闭最后一个会话（无残留会话时为 no-op）
  await closeSession();
  const ok = state.shots.filter((s) => s.h3).length;
  if (!ok) throw new Error(`全部镜头转换失败（${failed.length} 个，详见控制台与日志）`);
  if (failed.length) onLog("warn", `${failed.length} 个镜头未转换：${failed.join("；")}`);
  onLog("success", `批量 H3 转换完成：${ok}/${total} 个镜头`);
  return state.shots.filter((s) => s.h3);
}

/**
 * 组装某一步骤的同步载荷（交由调用方写入 workspace）。
 * type: storyboard | subjects | firstframe | audio | h3
 */
export function buildSyncPayload(state, stepKey) {
  switch (stepKey) {
    case "storyboard":
      return {
        type: "storyboard",
        segments: state.shots.map((s) => ({ ...s })),
        global_prompt: String(state.globalPrompt || ""),
      };
    case "subjects":
      return {
        type: "subjects",
        characters: state.characters,
        scenes: Array.isArray(state.outline?.scenes) ? state.outline.scenes : [],
      };
    case "firstframe":
      return {
        type: "firstframe",
        frames: state.shots
          .map((s, i) => ({
            index: i + 1,
            first_frame_prompt: s.first_frame_prompt || "",
            last_frame_prompt: s.last_frame_prompt || "",
          }))
          .filter((f) => f.first_frame_prompt || f.last_frame_prompt),
      };
    case "audio":
      return { type: "audio", audios: state.audios };
    case "h3":
      return {
        type: "h3",
        items: state.shots
          .map((s, i) => ({ index: i + 1, h3: s.h3 }))
          .filter((it) => it.h3 && typeof it.h3 === "object"),
      };
    default:
      return null; // outline 仅缓存，无同步载荷
  }
}

/**
 * 清理本次导入新建的会话（「清理会话」独立按钮；删除失败只告警）。
 * @returns {Promise<number>} 成功删除的会话数
 */
export async function cleanupImportSessions(state, onLog = () => {}) {
  let removed = 0;
  const deleted = new Set();
  for (const cid of state.createdSessions) {
    try {
      await deepseekDeleteSession("", cid, state.site, state.cdp);
      deleted.add(cid);
      removed += 1;
    } catch (e) {
      onLog("warn", `删除会话 ${String(cid).slice(0, 8)}… 失败：${e.message || e}`);
    }
  }
  state.createdSessions = state.createdSessions.filter((cid) => !deleted.has(cid));
  if (removed) onLog("success", `已清理本次新建的 ${removed} 个会话`);
  return removed;
}

/**
 * 「结束会话」：只关闭「故事大纲」之后步骤新建的会话（大纲会话保留）。
 * createdSessions 里第一个自动新建的通常就是大纲会话（state.sessionId）；
 * 用户自选会话时大纲不在其中，则全部关闭。
 * @returns {Promise<{removed:number,total:number}>}
 */
export async function closeStepSessions(state, onLog = () => {}) {
  const keep = String(state.sessionId || "");
  const targets = (state.createdSessions || []).filter((cid) => cid && cid !== keep);
  let removed = 0;
  for (const cid of targets) {
    try {
      await deepseekDeleteSession("", cid, state.site, state.cdp);
      removed += 1;
      state.createdSessions = state.createdSessions.filter((x) => x !== cid);
    } catch (e) {
      onLog("warn", `关闭会话 ${String(cid).slice(0, 8)}… 失败：${e.message || e}`);
    }
  }
  if (removed) onLog("success", `已关闭大纲之后新建的 ${removed} 个会话（大纲会话保留）`);
  return { removed, total: targets.length };
}

/**
 * 关闭 Himo 导入会话时调用：把本次导入关联的站点会话全部关闭，
 * 包括来源会话（state.sessionId，可能是 web-proxy 选定的会话或导入时新建的会话）
 * 与后续步骤新建的会话。skipIds 用于避免与 Himo 会话自身已关闭的来源重复删除。
 */
export async function closeAllImportSessions(state, onLog = () => {}, skipIds = []) {
  if (!state?.site) return { removed: 0, total: 0 };
  const skip = new Set((skipIds || []).map(String).filter(Boolean));
  const targets = [];
  const add = (cid) => {
    const id = String(cid || "");
    if (id && !skip.has(id) && !targets.includes(id)) targets.push(id);
  };
  add(state.sessionId);
  for (const cid of state.createdSessions || []) add(cid);
  let removed = 0;
  for (const cid of targets) {
    try {
      await deepseekDeleteSession("", cid, state.site, state.cdp);
      removed += 1;
      state.createdSessions = (state.createdSessions || []).filter((x) => x !== cid);
      if (state.sessionId === cid) state.sessionId = "";
    } catch (e) {
      onLog("warn", `关闭站点会话 ${String(cid).slice(0, 8)}… 失败：${e.message || e}`);
    }
  }
  if (removed) onLog("success", `已关闭本次导入关联的 ${removed} 个站点会话（含来源会话）`);
  return { removed, total: targets.length };
}
