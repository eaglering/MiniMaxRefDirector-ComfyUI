// ===== Himo 对话精灵 store：会话 CRUD / 消息流 / LLM 切换重启 / 生命周期 =====
// 持久化数据放 ws.himo（workspace 存档）；回调（onClose / onAssistant / 带回）
// 是运行时对象，不入持久化数据，由调用方（导入桥 / 提示词面板）注册到本 store，
// 会话关闭（closeSession）后清除。重新加载页面后回调自然失效。
import { defineStore } from "pinia";
import { computed, reactive, ref } from "vue";
import { genId } from "../utils/media.js";
import { useWorkspace } from "./workspace.js";
import { fetchSkillEnhanceContent, fetchSkillEnhances } from "../api/client.js";
import { himoAsk, deleteChatIds, isProxyMode, scriptSkillsAllowed, siteKeyOf, siteLabelOf } from "../utils/himoChannel.js";
import { LLM_MODES } from "../utils/llm.js";

function nowTime() {
  return new Date().toLocaleTimeString();
}

// 选中技能 md 内容缓存（key: `${sessionId}:${skillId}`；运行时缓存不落盘）
const skillMdCache = new Map();
const skillNotified = new Set();

// 多选技能 md → system 指令注入（无 doc 的纯 script 技能注入空串）
async function resolveSkillMd(session) {
  const ids = (Array.isArray(session?.skills) ? session.skills : [])
    .map((x) => String(x || "").trim())
    .filter(Boolean);
  if (!ids.length) return { md: "", name: "", truncated: false };
  const infos = await Promise.all(ids.map(async (sid) => {
    const key = `${session.id}:${sid}`;
    if (skillMdCache.has(key)) return skillMdCache.get(key);
    try {
      const res = await fetchSkillEnhanceContent(sid);
      const info = res?.success ? {
        md: String(res.content || ""),
        name: String(res.skill?.name || sid),
        truncated: !!res.truncated,
      } : { md: "", name: "", truncated: false };
      skillMdCache.set(key, info);
      return info;
    } catch (e) {
      console.warn("[Himo] 技能文档读取失败：", sid, e);
      return { md: "", name: "", truncated: false };
    }
  }));
  const usable = infos.filter((x) => x.md);
  if (!usable.length) return { md: "", name: ids.join("、"), truncated: false };
  const combined = usable
    .map((x) => `【增强技能：${x.name}】\n${x.md}`)
    .join("\n\n");
  return {
    md: combined,
    name: usable.map((x) => x.name).join("、"),
    truncated: usable.some((x) => x.truncated),
  };
}

// 上下文超限后永久禁用该会话输入（持久化到 session，刷新后仍禁用）
const CONTEXT_OVERFLOW_RE = /context window|exceeds the context|context_length_exceeded|requests are never truncated|上下文.{0,6}(超限|超出|过长)/i;
function markSendBlocked(session, err) {
  const msg = String(err?.message || err || "");
  if (!CONTEXT_OVERFLOW_RE.test(msg)) return false;
  session.sendBlocked = true;
  session.sendBlockReason = msg;
  return true; // 随后的 addMessage 会 markDirty 落盘
}

function newSessionData(config = {}) {
  return {
    id: genId(),
    title: String(config.title || "New Chat"),
    kind: String(config.kind || ""), // "" | import | h3 | enhance
    isImport: !!config.isImport,
    createdAt: Date.now(),
    // 可用技能 id 列表（fetchSkillEnhances 的 id）；空数组 = 不预注入，技能仍全部可选
    skills: Array.isArray(config.skills) ? config.skills.slice() : [],
    mustUseSkills: !!config.mustUseSkills,
    useGlobalPrompt: !!config.useGlobalPrompt,
    // 会话级 LLM 模式覆盖（"" = 跟随全局 ws.llm.mode；首次发送前可切换）
    mode: String(config.mode || ""),
    // LLM 锁定：显式指定或首次发送后锁定，聊天中不可再切换
    modeLocked: !!config.modeLocked,
    // 首次发送是否已自动命名/锁定（旧存档按是否存在用户消息回填）
    autoTitled: false,
    messages: [],
    chatIds: {}, // { siteKey: chatId } 站点会话 id 按站点归属记录
    // 来源会话（导入弹窗从 web-proxy 选定/拉取的站点会话；关闭 Himo 时同步关闭）
    sourceSite: String(config.sourceSite || ""),
    sourceChatId: String(config.sourceChatId || ""),
    // 初始任务配置（提示词生成 / 增强 / 导入由调用方传入；LLM 切换重启时重发）
    initialTask: config.initialTask ? { ...config.initialTask } : null,
    taskSent: false,
    draft: "", // 输入框草稿（按会话保存，切 tab 后回来继续编辑）
    taskSnapshot: null, // 任务列表/日志/规划表/执行进度的可序列化快照（刷新后恢复）
    sendBlocked: false, // 上下文超限后禁用发送（持久化，刷新后仍禁用）
    sendBlockReason: "", // 禁用原因
    // 带回按钮（提示词增强场景展示；点击把最后助手回复带回原提示词框）
    bringBack: !!config.bringBack,
    bringBackUsed: false,
    archived: false,
    busy: false,
  };
}

export const useHimo = defineStore("himo", () => {
  const ws = useWorkspace();

  // 抽屉可见性（运行时状态：提示词生成/增强/导入等场景直接打开抽屉）
  const drawerVisible = ref(false);

  // 运行时回调表：sessionId → { onClose, onAssistant, onBringBack }
  const callbacks = reactive({});

  // ---- 会话清单（直接读写 ws.himo，保持单一数据源） ----
  const sessions = computed(() => ws.himo.sessions);
  const activeId = computed({
    get: () => ws.himo.activeId,
    set: (v) => {
      ws.himo.activeId = String(v || "");
      ws.markDirty();
    },
  });
  const activeSession = computed(() => sessions.value.find((s) => s.id === activeId.value) || null);
  const openSessions = computed(() => sessions.value.filter((s) => !s.archived));
  const archivedSessions = computed(() => sessions.value.filter((s) => s.archived));

  function markDirty() {
    ws.markDirty();
  }

  function sessionOf(id) {
    return sessions.value.find((s) => s.id === id) || null;
  }

  function validMode(v) {
    const m = String(v || "");
    return LLM_MODES.some((x) => x.value === m) ? m : "";
  }
  function effectiveMode(session) {
    return validMode(session?.mode) || validMode(ws.llm.mode) || "deepseek-proxy";
  }

  function effectiveModeLabel(session) {
    return siteLabelOf(effectiveMode(session));
  }

  // ---- 运行时回调注册 ----
  function registerCallbacks(sessionId, cbs = {}) {
    callbacks[sessionId] = { ...(callbacks[sessionId] || {}), ...cbs };
  }
  function dropCallbacks(sessionId) {
    delete callbacks[sessionId];
  }

  // ---- 消息 ----
  function addMessage(session, role, text, extra = {}) {
    const msg = { id: genId(), role, text: String(text || ""), time: nowTime(), ...extra };
    session.messages.push(msg);
    markDirty();
    return msg;
  }

  function lastAssistantText(session) {
    for (let i = (session?.messages || []).length - 1; i >= 0; i--) {
      const m = session.messages[i];
      if (m.role === "assistant") return String(m.text || "");
    }
    return "";
  }

  // 首次发送：标题取首条消息前 16 字；LLM 固定为当前生效模式且之后不可切换。
  // 所有会话（手动新建 / 转H3 / 分镜导入等）统一走这里，按是否已有用户消息判断「首次」。
  function finalizeFirstSend(session, prompt) {
    const hasUserMessage = (session.messages || []).some((m) => m.role === "user");
    if (!hasUserMessage && !session.autoTitled) {
      const title = String(prompt || "").replace(/\s+/g, " ").trim();
      if (title) session.title = Array.from(title).slice(0, 16).join("");
      session.autoTitled = true;
    }
    if (!session.modeLocked) {
      session.mode = effectiveMode(session);
      session.modeLocked = true;
    }
    markDirty();
  }

  // 会话内一问一答（供初始任务 / 用户发送 / 任务执行共用）：
  // 发送的提示词以用户消息入列（对话可追溯），站点回复（正文，不含思考）入列；
  // 选中技能 md 注入 system。addUser=false 时不入列发送内容（特殊场景）。
  async function askOnce(session, prompt, {
    system = "", expectJson = false, addUser = true, compact = false, newSession = false,
  } = {}) {
    session.busy = true;
    markDirty();
    if (addUser) {
      finalizeFirstSend(session, prompt);
      addMessage(session, "user", prompt);
    }
    try {
      const skill = await resolveSkillMd(session);
      const skillMd = skill.md;
      const notifyKey = `${session.id}:${(session.skills || []).join(",")}`;
      if (skillMd && !skillNotified.has(notifyKey)) {
        skillNotified.add(notifyKey);
        addMessage(session, "system", `已注入增强技能：${skill.name}`);
      }
      const fullSystem = [system, skillMd]
        .filter((x) => String(x || "").trim())
        .join("\n\n");
      const r = await himoAsk(session, {
        prompt,
        system: fullSystem,
        expectJson,
        mode: effectiveMode(session),
        compact,
        newSession,
      });
      // proxy 模式：把站点会话 id 记到对应站点名下（同一站点后续追问复用）
      if (r.site && r.chatId) {
        session.chatIds = { ...(session.chatIds || {}), [r.site]: r.chatId };
        markDirty();
      }
      // 站点正文（blockSel 仅取正文块，不含 .ds-think-content 思考节点）
      const text = String(r.text || "");
      addMessage(session, "assistant", text);
      const cb = callbacks[session.id];
      if (cb?.onAssistant) {
        try {
          cb.onAssistant(text, session);
        } catch (e) {
          console.warn("[Himo] onAssistant 回调失败：", e);
        }
      }
      return r;
    } catch (e) {
      // 上下文超限：站点会话再追问必然失败，禁用本会话输入并提示新建会话
      if (markSendBlocked(session, e)) {
        addMessage(session, "system", "会话上下文已超出模型上限，输入已禁用。请新建会话，或切换 LLM 后重新发送。");
      }
      throw e;
    } finally {
      session.busy = false;
      markDirty();
    }
  }

  // ---- 会话创建（initialTask 不自动发送：任务提示词由 composer 预填进输入框，
  //      用户点击「发送」才发给 LLM） ----
  function createSession(config = {}) {
    const s = newSessionData(config);
    ws.himo.sessions.push(s);
    // 取响应式代理（sessionOf 走 sessions.value）：后续对会话的异步变更
    //（如必选技能默认选择）必须经代理 setter 才能触发 UI 更新
    const stored = sessionOf(s.id) || s;
    ws.himo.activeId = s.id;
    markDirty();
    // 技能必选的会话：默认选中第一个可用技能（优先带 md 文档的，可注入指令）
    if (stored.mustUseSkills && !(stored.skills || []).length) void ensureDefaultSkill(stored);
    return stored;
  }

  // 必选技能默认选择：技能池首个「当前模式下可选」技能（优先 hasDoc）
  async function ensureDefaultSkill(session) {
    try {
      const res = await fetchSkillEnhances();
      const list = (res?.skills || [])
        .filter((x) => !x.hasScript || scriptSkillsAllowed(effectiveMode(session)));
      if ((session.skills || []).length) return; // 用户已手动选择则不覆盖
      const first = list.find((x) => x.hasDoc) || list[0];
      if (first) {
        session.skills = [first.id];
        markDirty();
      }
    } catch (e) {
      console.error("[Himo] 必选技能默认选择失败：", e);
    }
  }

  // 初始任务：新建会话后由 composer 把任务提示词预填进输入框，用户点击「发送」
  // 触发（不是用户手输的第一条消息，也不是自动发出）
  async function sendInitialTask(session) {
    const task = session.initialTask;
    if (!task?.prompt || session.taskSent || session.busy) return;
    session.taskSent = true;
    markDirty();
    // 勾选「全局提示词」的会话：全局提示词作为 system 约束（与 sendMessage 一致）
    let system = String(task.system || "");
    if (session.useGlobalPrompt && (ws.globalPrompt || "").trim()) {
      system = `${system ? `${system}\n\n` : ""}【全局提示词】\n${ws.globalPrompt.trim()}`;
    }
    try {
      await askOnce(session, task.prompt, {
        system,
        expectJson: false,
      });
    } catch (e) {
      addMessage(session, "system", `初始任务发送失败：${e?.message || e}`);
    }
  }

  // 待发送任务：会话顶部「发送」按钮入口（sendMessage 内输入框发送共用底层）
  function sendPendingTask(sessionId) {
    const session = sessionOf(sessionId);
    if (!session || session.busy) return;
    void sendInitialTask(session);
  }

  // 用户发送（composer 输入）：空输入 + 已选技能 = 仅按所选技能执行
  async function sendMessage(sessionId, text) {
    const session = sessionOf(sessionId);
    if (!session || session.busy) return;
    let prompt = String(text || "").trim();
    const hasSkills = Array.isArray(session.skills) && session.skills.length > 0;
    if (!prompt && !hasSkills) return;
    // 待发送初始任务：空输入或输入与任务原文一致时，只发初始任务（技能随同注入）
    if (session.initialTask?.prompt && !session.taskSent) {
      const initial = String(session.initialTask.prompt).trim();
      if (!prompt || prompt === initial) {
        await sendInitialTask(session);
        return;
      }
      // 用户补充了新内容：先发初始任务，再发补充说明
      await sendInitialTask(session);
    }
    if (!prompt) {
      prompt = "请严格依据上方对话中的参考内容（如有）和所选技能文档执行，只输出最终结果，不要复述技能文档。";
    }
    let system = "";
    if (session.useGlobalPrompt && (ws.globalPrompt || "").trim()) {
      system = `【全局提示词】\n${ws.globalPrompt.trim()}`;
    }
    try {
      await askOnce(session, prompt, { system });
    } catch (e) {
      addMessage(session, "system", `发送失败：${e?.message || e}`);
    }
  }

  // ---- LLM 切换（Auto 图标，只作用于当前会话） ----
  // 跨通道上下文无法继承：删除旧站点会话（按记录时的站点）→ 新模式上以
  // initialTask 重开任务 → 回调全部保留（onAssistant/onClose/带回不迁移销毁）
  async function switchLlm(sessionId, newMode) {
    const session = sessionOf(sessionId);
    if (!session || session.busy || session.modeLocked) return;
    const prevMode = effectiveMode(session);
    const mode = String(newMode || "").trim();
    if (!mode || mode === prevMode) return;
    session.busy = true;
    markDirty();
    try {
      // 1) 删除旧 chatIds 与来源会话：逐条按创建时的站点执行（失败告警不阻塞）
      const ids = remoteChatIds(session);
      if (Object.keys(ids).length) {
        const results = await deleteChatIds(ids);
        const failed = results.filter((r) => !r.ok);
        for (const r of results.filter((r) => r.ok)) {
          addMessage(session, "system", `已关闭 ${siteKeyOf(r.site)} 会话 ${String(r.chatId).slice(0, 8)}…`);
        }
        if (failed.length) {
          addMessage(session, "system", `有 ${failed.length} 个站点会话关闭失败（保留 id，稍后可重试关闭会话）`);
        }
        session.chatIds = {};
        session.sourceChatId = "";
        markDirty();
      }
      // 2) 记录会话级模式（只影响本会话，不改全局设置）
      session.mode = mode;
      session.taskSent = false;
      // 换模型会新建站点会话，旧上下文已清空 → 解除上下文超限禁用
      session.sendBlocked = false;
      session.sendBlockReason = "";
      addMessage(session, "system", `已切换 LLM（${siteLabelOf(mode)}），会话任务已回到待发送区，点击「发送」重新执行`);
      markDirty();
      session.busy = false;
      // 3) 不自动重发：任务提示词回到会话顶部待发送区，由用户点击发送
    } finally {
      session.busy = false;
      markDirty();
    }
  }

  // 需要关闭的远端会话：本会话追问产生的 chatIds + 导入时选定的来源会话
  function remoteChatIds(session) {
    const ids = { ...(session.chatIds || {}) };
    if (session.sourceSite && session.sourceChatId) {
      ids[session.sourceSite] = session.sourceChatId;
    }
    return ids;
  }

  // ---- 关闭会话：删除站点会话 → 执行 onClose 回调 → 归档进历史 ----
  async function closeSession(sessionId) {
    const session = sessionOf(sessionId);
    if (!session) return;
    const ids = remoteChatIds(session);
    let report = [];
    if (Object.keys(ids).length) {
      report = await deleteChatIds(ids);
      session.chatIds = {};
      session.sourceChatId = "";
      session.taskSent = false;
    }
    const cb = callbacks[sessionId];
    if (cb?.onClose) {
      try {
        await cb.onClose(report, session);
      } catch (e) {
        console.warn("[Himo] onClose 回调失败：", e);
      }
    }
    dropCallbacks(sessionId);
    session.archived = true;
    session.busy = false;
    if (ws.himo.activeId === sessionId) {
      ws.himo.activeId = (sessions.value.find((s) => !s.archived) || {}).id || "";
    }
    markDirty();
    return report;
  }

  // ---- 历史会话：还原 / 删除 ----
  function restoreSession(sessionId) {
    const session = sessionOf(sessionId);
    if (!session) return;
    session.archived = false;
    ws.himo.activeId = sessionId;
    markDirty();
  }

  async function deleteSession(sessionId) {
    const session = sessionOf(sessionId);
    if (!session) return;
    const ids = remoteChatIds(session);
    if (Object.keys(ids).length) await deleteChatIds(ids);
    dropCallbacks(sessionId);
    ws.himo.sessions = ws.himo.sessions.filter((s) => s.id !== sessionId);
    if (ws.himo.activeId === sessionId) {
      ws.himo.activeId = (ws.himo.sessions.find((s) => !s.archived) || {}).id || "";
    }
    markDirty();
  }

  // 带回：把指定助手回复（不传则最后一条）交回调写回来源字段。
  // 每条回复后的带回图标会传入该条文本；自动任务仍走无参调用取最后回复。
  function bringBack(sessionId, text = null) {
    const session = sessionOf(sessionId);
    if (!session) return false;
    const cb = callbacks[sessionId];
    const content = text == null ? lastAssistantText(session) : String(text || "");
    if (!content || !cb?.onBringBack) return false;
    cb.onBringBack(content, session);
    session.bringBackUsed = true;
    markDirty();
    return true;
  }

  return {
    sessions, activeId, activeSession, openSessions, archivedSessions, callbacks, drawerVisible,
    sessionOf, effectiveMode, effectiveModeLabel,
    registerCallbacks, dropCallbacks,
    addMessage, lastAssistantText, askOnce,
    createSession, sendInitialTask, sendPendingTask, sendMessage,
    switchLlm, closeSession, restoreSession, deleteSession, bringBack,
    isProxyMode, siteKeyOf,
  };
});
