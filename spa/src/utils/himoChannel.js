// ===== Himo 对话通道层：proxy 走网页桥接（webchat CDP），非 proxy 走服务端 LLM =====
// 会话 id 归属规则（用户需求，必须遵守）：
// - 会话按 LLM 模式/站点分别记录站点会话 id：session.chatIds = { siteKey: chatId }
//   （siteKey = deepseek / doubao / qwen；非 proxy 模式无站点会话，不记录）
// - 同一站点已有 chatId → 同会话追问；没有 → 新开站点会话并记录
// - 关闭/删除会话时：按 chatIds 记录的站点逐条删除，绝不使用当前 llm.mode 去关
//   旧会话——防止中途换站后关错/关不掉
import {
  PROXY_SITES,
  SITE_LABELS,
  generateText,
  setCdpEndpoint,
  deepseekCompleteNewSession,
  deepseekCompleteInSession,
  deepseekDeleteSession,
} from "./llm.js";
import { useWorkspace } from "../stores/workspace.js";

// 前端超时放宽到 720s：容纳后端"疑似风控 → 冷却 45-75s → 自动重试一次"
const HIMO_TIMEOUT_MS = 720_000;

export function isProxyMode(mode) {
  return !!PROXY_SITES[String(mode || "")];
}

export function siteKeyOf(mode) {
  const m = String(mode || "");
  return PROXY_SITES[m] || m || "server";
}

export function siteLabelOf(mode) {
  const m = String(mode || "");
  return SITE_LABELS[PROXY_SITES[m]]
    || (m === "api" ? "API" : m === "ollama" ? "Ollama"
      : m === "llama-server" ? "llama-server" : m === "strata" ? "Strata" : m);
}

// 带 script 的技能仅 llama-server / ollama / strata 支持执行（其余模式过滤）
export function scriptSkillsAllowed(mode) {
  const m = String(mode || "");
  return m === "llama-server" || m === "ollama" || m === "strata";
}

// proxy 单轮对话：有站点会话则追问，无则新开并返回 chatId（调用方写回 chatIds）
async function proxyAsk({ site, system, prompt, expectJson, chatId }) {
  const ws = useWorkspace();
  const cdp = (ws.llm.cdp_endpoint || "").trim();
  setCdpEndpoint(cdp);
  if (chatId) {
    const text = await deepseekCompleteInSession("", {
      site,
      system,
      prompt,
      chatId,
      expectJson,
      cdpEndpoint: cdp,
      timeoutMs: HIMO_TIMEOUT_MS,
    });
    return { text: String(text || ""), chatId };
  }
  const resp = await deepseekCompleteNewSession("", {
    site,
    system,
    prompt,
    expectJson,
    cdpEndpoint: cdp,
    timeoutMs: HIMO_TIMEOUT_MS,
    keepSession: true, // Himo 会话由用户显式关闭，后端不要用完即删
  });
  return { text: String(resp.text || ""), chatId: String(resp.chatId || "") };
}

// 服务端单轮对话：history=false 时只发送当前上下文包
async function serverAsk({ system, prompt, messages, mode, history = true }) {
  const ws = useWorkspace();
  let full = String(prompt || "");
  if (history) {
    const list = (messages || []).filter((m) => m.role === "user" || m.role === "assistant");
    const last = list[list.length - 1];
    if (last && last.role === "user" && String(last.text || "") === String(prompt || "")) {
      list.pop();
    }
    const joined = list
      .map((m) => `${m.role === "user" ? "用户" : "助手"}：${String(m.text || "")}`)
      .join("\n\n");
    if (joined) full = `${joined}\n\n用户：${prompt}`;
  }
  // 会话级模式覆盖：以会话生效模式构造 LLM 配置（其余配置项沿用全局）
  const opts = { ...ws.llm, mode };
  const text = await generateText(opts, { system: String(system || ""), prompt: full });
  return { text: String(text || ""), chatId: "" };
}

/**
 * Himo 发送一轮对话。
 * @param {object} session Himo 会话（含 chatIds / messages）
 * @param {object} opts { prompt, system?, expectJson?, mode? }
 *   mode：会话生效的 LLM 模式（session.mode 优先，空 = 跟随全局 ws.llm.mode）
 * @returns {Promise<{text, site, mode}>} proxy 模式下返回新/旧 chatId 所在站点，
 *          调用方负责把 chatId 写入 session.chatIds[site]
 */
export async function himoAsk(session, {
  prompt, system = "", expectJson = false, mode = "", compact = false, newSession = false,
} = {}) {
  const ws = useWorkspace();
  const effMode = String(mode || ws.llm.mode || "deepseek-proxy");
  if (isProxyMode(effMode)) {
    const site = PROXY_SITES[effMode];
    const r = await proxyAsk({
      site,
      system,
      prompt,
      expectJson,
      chatId: newSession ? "" : String(session.chatIds?.[site] || ""),
    });
    return { text: r.text, chatId: r.chatId, site, mode: effMode };
  }
  const r = await serverAsk({
    system, prompt, messages: session.messages, mode: effMode, history: !compact,
  });
  return { text: r.text, chatId: "", site: "", mode: effMode };
}

/**
 * 按 chatIds 记录的站点逐条删除站点会话（关闭/删除/切换 LLM 共用）。
 * 站点归属以记录时的 siteKey 为准，与当前 llm.mode 解耦。
 * @returns {Promise<Array<{site, chatId, ok, error?}>>}
 */
export async function deleteChatIds(chatIds = {}) {
  const ws = useWorkspace();
  const cdp = (ws.llm.cdp_endpoint || "").trim();
  const out = [];
  for (const [site, cid] of Object.entries(chatIds || {})) {
    if (!cid) continue;
    try {
      await deepseekDeleteSession("", cid, site, cdp);
      out.push({ site, chatId: cid, ok: true });
    } catch (e) {
      // 删除失败仅告警：保留 id 由调用方决定是否重试（不阻塞关闭流程）
      out.push({ site, chatId: cid, ok: false, error: e?.message || String(e) });
    }
  }
  return out;
}
