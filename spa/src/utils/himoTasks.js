// ===== Himo 任务会话封装：提示词增强 / 生成提示词统一走 Himo 对话精灵 =====
// 从功能入口（增强 / 生成）进入的会话：技能必选（store 自动选中第一个可用技能，
// 其 md 文档注入 system 指令）；待处理文本原样作为 initialTask，由 composer 预填
// 进输入框（不加任何包裹提示词），用户点击「发送」后才开始生成；会话内可继续
// 追问迭代，结果经 onBringBack 回调写回来源字段。全局提示词经 useGlobalPrompt
// 以 system 约束注入，不混入输入框文本。
import { ElMessage } from "element-plus";
import { fetchSkillDocs, fetchSkillDoc } from "../api/client.js";
import { useHimo } from "../stores/himo.js";
import { SUBJECT_TYPE_LABELS } from "../constants/subject.js";

// 与原 SubjectPromptDialog fillTemplate 同语义：命中替换，未提供清空
function fillTemplate(tpl, vars) {
  return String(tpl).replace(/\{\{(\w+)\}\}/g, (m, key) =>
    key in vars ? String(vars[key] ?? "") : ""
  );
}

function openTaskSession({ title, kind, prompt, system, onBringBack }) {
  const himo = useHimo();
  const session = himo.createSession({
    title,
    kind,
    mustUseSkills: true, // 功能入口会话：技能必选（无技能时发送按钮置灰）
    useGlobalPrompt: true, // 全局提示词作为 system 约束注入
    bringBack: true,
    initialTask: system ? { prompt, system } : { prompt },
  });
  himo.drawerVisible = true;
  himo.registerCallbacks(session.id, { onBringBack });
  return session;
}

/**
 * 提示词增强 → Himo 新会话（kind="enhance"，带回写回原字段）。
 * 待增强文本原样作为待发送提示词；增强指令由选中技能的 md 文档提供。
 * @param {object} opts { title, text, emptyHint?, onBringBack }
 */
export function startEnhanceSession({ title, text, emptyHint = "", onBringBack }) {
  const src = String(text || "").trim();
  if (!src) {
    ElMessage.warning(emptyHint || "请先输入提示词");
    return null;
  }
  return openTaskSession({ title, kind: "enhance", prompt: src, system: "", onBringBack });
}

/**
 * 生成提示词 → Himo 新会话（kind="h3"，带回写回原字段）。
 * 描述原样作为待发送提示词；docCategory 分类首个技能文档模板
 * （{{description}} 等变量填充）作为 system 指令。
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
  // 技能文档模板作为 system（无分类 / 无文档时退化为按描述直接生成）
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
  return openTaskSession({ title, kind: "h3", prompt: desc, system, onBringBack });
}
