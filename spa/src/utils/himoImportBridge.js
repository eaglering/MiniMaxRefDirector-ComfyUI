// ===== 导入流程 ↔ Himo 会话桥 =====
// 分镜导入全程绑定一个 Himo 会话（kind="import"）：
// - 打开导入弹窗时确保存在导入专用会话（已有未关闭的则复用）
// - 流水线日志同步写入该会话（system 提示消息，只放关键节点）
// - 用户在 Himo 中关闭该会话时（closeSession），执行原有"关闭会话"功能
//   （closeStepSessions：关闭大纲之后步骤新建的站点会话）——站点会话删除
//   按 createdSessions 记录的站点归属执行，与当前 llm.mode 解耦
import { useHimo } from "../stores/himo.js";
import { closeStepSessions } from "./deepseekImport.js";

// 运行时上下文：由 DeepseekImportDialog 在打开时注入（弹窗持有导入 state）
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
// mode + modeLocked：LLM 固定为阶段一显式选定的模式（"" = 跟随全局，不锁定）。
export function ensureImportSession({ mode = "", modeLocked = false } = {}) {
  const himo = useHimo();
  return himo.createSession({
    title: "分镜导入",
    kind: "import",
    isImport: true,
    mode,
    modeLocked,
  });
}

// 注册导入会话的关闭回调：关闭 Himo 会话 → 原有关闭会话功能（closeStepSessions）
export function registerImportClose(sessionId) {
  const himo = useHimo();
  himo.registerCallbacks(sessionId, {
    async onClose(report) {
      const state = ctx.getState?.();
      if (state?.site && Array.isArray(state.createdSessions) && state.createdSessions.length) {
        await closeStepSessions(state, (level, msg) => {
          ctx.log?.(level, msg);
        });
      } else if (report?.length) {
        const ok = report.filter((r) => r.ok).length;
        ctx.log?.(
          ok === report.length ? "success" : "warn",
          `已按站点归属清理导入会话关联的站点会话（${ok}/${report.length} 成功）`
        );
      } else {
        ctx.log?.("info", "导入会话已关闭（无关联站点会话）");
      }
    },
  });
}
