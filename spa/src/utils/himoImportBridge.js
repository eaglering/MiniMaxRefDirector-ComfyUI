// ===== 导入流程 ↔ Himo 会话桥 =====
// 分镜导入全程绑定一个 Himo 会话（kind="import"，每次新建）：
// - 导入弹窗「下一步」时创建 Himo 会话，并记录来源 web-proxy 会话
//   （site + chatId，来自所选/手填会话；服务端 LLM 无远端会话）
// - 流水线关键日志同步写入该会话
// - 关闭 Himo 会话时：先由 Himo store 删除会话自身记录的远端 chatIds
//   （含来源会话），再由本桥关闭本次导入创建的其余站点会话
import { useHimo } from "../stores/himo.js";
import { closeAllImportSessions } from "./deepseekImport.js";
import { deleteChatIds } from "./himoChannel.js";

// 运行时上下文：由 importController.configureImport 注入（持有导入 state）
let ctx = { getState: null, log: null };

export function setImportContext({ getState = null, log = null } = {}) {
  ctx = { getState, log };
}

// 流水线关键日志 → 导入 Himo 会话（system 提示消息）
export function logImport(level, msg) {
  try {
    ctx.log?.(level, msg);
  } catch { /* 会话不可用时静默 */ }
}

// 导入弹窗「下一步」时总是新建一个 Himo 导入会话：
// 每次导入使用独立会话，避免复用上一轮的故事上下文导致串轮 / 会话污染。
// sourceSite/sourceChatId：来自 web-proxy 的来源会话，关闭 Himo 时同步关闭。
export function ensureImportSession({
  mode = "", modeLocked = false, sourceSite = "", sourceChatId = "",
} = {}) {
  const himo = useHimo();
  return himo.createSession({
    title: "分镜导入",
    kind: "import",
    isImport: true,
    mode,
    modeLocked,
    sourceSite: String(sourceSite || ""),
    sourceChatId: String(sourceChatId || ""),
  });
}

// 注册导入会话的关闭回调：Himo 关闭时兜底关闭来源会话 + 本次导入创建的会话。
export function registerImportClose(sessionId, source = {}) {
  const himo = useHimo();
  himo.registerCallbacks(sessionId, {
    async onClose(report, session) {
      const log = (level, msg) => {
        try { ctx.log?.(level, msg); } catch { /* 会话不可用时静默 */ }
      };
      const state = ctx.getState?.();
      // Himo store 关闭时已删除 session.chatIds + sourceChatId；这里兜底兼容
      // 旧会话（未记录 source 字段）与删除失败的场景。
      const site = String(source.site || session?.sourceSite || "");
      const chatId = String(source.chatId || session?.sourceChatId || "");
      const closed = new Set();
      for (const r of report || []) {
        if (r?.ok && r?.chatId) closed.add(String(r.chatId));
      }
      if (site && chatId && !closed.has(chatId)) {
        const results = await deleteChatIds({ [site]: chatId });
        const ok = results.some((r) => r.ok);
        log(
          ok ? "success" : "warn",
          ok
            ? `已关闭 Himo 会话关联的来源会话 ${String(chatId).slice(0, 8)}…（${site}）`
            : `关闭来源会话 ${String(chatId).slice(0, 8)}… 失败（${site}，可稍后重试）`
        );
        if (ok) closed.add(chatId);
      }
      if (state?.site) {
        await closeAllImportSessions(state, log, [...closed]);
      } else {
        log("info", "无远端全文会话可关闭，已保留本地故事索引；Himo 会话已归档");
      }
    },
  });
}
