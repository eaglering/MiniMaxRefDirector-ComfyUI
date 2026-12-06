// ===== Himo 任务会话封装：提示词增强 / 生成提示词统一走 Himo 对话精灵 =====
// 与 PromptPanel（分镜提示词增强 / 转H3）同模式：组装任务提示词作为 initialTask
// 新建会话（默认不自动发送，用户在会话顶部点击「发送」才发出），助手回复经
// onBringBack 回调写回来源字段；会话内可继续追问迭代。会话中途切换 LLM 会
// 重置任务回待发送区（himo store 处理），写回回调始终保留。
import { ElMessage } from "element-plus";
import { fetchSkillDocs, fetchSkillDoc, fetchSkillEnhances } from "../api/client.js";
import { useHimo } from "../stores/himo.js";
import { useWorkspace } from "../stores/workspace.js";
import { SUBJECT_TYPE_LABELS } from "../constants/subject.js";

// 与原 SubjectPromptDialog fillTemplate 同语义：命中替换，未提供清空
function fillTemplate(tpl, vars) {
  return String(tpl).replace(/\{\{(\w+)\}\}/g, (m, key) =>
    key in vars ? String(vars[key] ?? "") : ""
  );
}

// 增强技能参考块：全部 hasDoc 技能（名称 + 描述），与分镜增强保持一致
async function skillReferenceBlock() {
  try {
    const res = await fetchSkillEnhances();
    const list = (res?.skills || []).filter((s) => s.hasDoc);
    if (!list.length) return "";
    return "\n\n【增强技能参考】\n" +
      list.map((s) => `- ${s.name}${s.description ? `：${s.description}` : ""}`).join("\n");
  } catch (e) {
    console.error("[himoTasks] 增强技能池加载失败", e);
    return "";
  }
}

function openTaskSession({ title, kind, prompt, system, onBringBack }) {
  const himo = useHimo();
  const session = himo.createSession({
    title,
    kind,
    bringBack: true,
    initialTask: system ? { prompt, system } : { prompt },
  });
  himo.drawerVisible = true;
  himo.registerCallbacks(session.id, { onBringBack });
  return session;
}

/**
 * 提示词增强 → Himo 新会话（kind="enhance"，带回写回原字段）。
 * @param {object} opts { title, text, instruction?, emptyHint?, onBringBack }
 */
export async function startEnhanceSession({ title, text, instruction = "", emptyHint = "", onBringBack }) {
  const src = String(text || "").trim();
  if (!src) {
    ElMessage.warning(emptyHint || "请先输入提示词");
    return null;
  }
  const ws = useWorkspace();
  const gp = (ws.globalPrompt || "").trim();
  const skillBlock = await skillReferenceBlock();
  const prompt =
    (instruction ||
      "请增强优化下面的提示词：修复语病、补全画面细节，直接输出增强后的完整提示词原文（不要解释、不要 JSON）。") +
    (gp ? `\n\n【全局提示词（须遵守）】\n${gp}` : "") +
    skillBlock +
    `\n\n【待增强提示词】\n${src}`;
  return openTaskSession({ title, kind: "enhance", prompt, system: "", onBringBack });
}

/**
 * 生成提示词 → Himo 新会话（kind="h3"，带回写回原字段）。
 * 技能文档模板（docCategory 分类首个文档，{{description}} 等变量填充）作为
 * system 指令；描述作为用户消息。无分类 / 无文档时退化为按描述直接生成。
 * @param {object} opts { title, description, docCategory?, subject?, emptyHint?, onBringBack }
 */
export async function startGenerateSession({
  title, description, docCategory = "", subject = null, emptyHint = "", onBringBack,
}) {
  const desc = String(description || "").trim();
  if (!desc) {
    ElMessage.warning(emptyHint || "请先输入描述");
    return null;
  }
  let system = "";
  if (docCategory) {
    try {
      const res = await fetchSkillDocs(docCategory);
      const docs = res?.docs || [];
      if (docs.length) {
        const dr = await fetchSkillDoc({ id: docs[0].id });
        if (dr?.success && dr?.doc?.content) {
          system = fillTemplate(dr.doc.content, {
            description: desc,
            retention: subject?.retention || "",
            type: SUBJECT_TYPE_LABELS[subject?.type] || subject?.type || "",
            duration: "",
          });
        }
      }
    } catch (e) {
      console.error("[himoTasks] 技能文档加载失败", e);
    }
  }
  const ws = useWorkspace();
  const gp = (ws.globalPrompt || "").trim();
  const prompt = desc + (gp ? `\n\n【全局提示词（全片约束，生成时请参考）】\n${gp}` : "");
  return openTaskSession({ title, kind: "h3", prompt, system, onBringBack });
}
