<script setup>
// 提示词区：el-splitter 可折叠拖拽分栏
// 左栏（纵向）：镜头技能（SQLite 技能词典，悬停显示描述，弹窗新增技能）/ 用户提示词
// 右栏：H3 提示词四段（detailed_description 右侧带「自定义全局提示词」开关）
import { computed, reactive, ref } from "vue";
import { ElMessage, ElNotification } from "element-plus";
import { useWorkspace } from "../../stores/workspace.js";
import { useHimo } from "../../stores/himo.js";
import { useSplitterMemory } from "../../utils/splitter.js";
import { buildWebChatH3System, parseH3Lenient } from "../../utils/llm.js";
import { addSkillDict, addSkillCategory, fetchSkillNotes } from "../../api/client.js";
import { framesToSeconds } from "../../utils/media.js";
import { REF_MENTION_TYPES, mergeSegmentSubjects } from "../../constants/subject.js";
import PromptEditor from "../common/PromptEditor.vue";
import { configureImport } from "../../utils/importController.js";
import { LLM_MODES } from "../../utils/llm.js";
import { ArrowDown, CaretBottom } from "@element-plus/icons-vue";

const props = defineProps({
  segment: { type: Object, required: true },
});
const ws = useWorkspace();
const himo = useHimo();

// ---- 生成提示词：Himo 任务列表（timeline）中执行（图片设计技能文档池） ----
// 依据本镜用户提示词生成分镜提示词，完成后自动写回原提示词框；
// 其余时间可在会话内正常聊天迭代（prompt_enhances 技能经聊天注入）。
function openPromptGen(mode) {
  const getPrompt = () => props.segment.prompt || "";
  if (!getPrompt().trim()) {
    ElMessage.warning("请先输入用户提示词");
    return;
  }
  configureImport({
    mode: String(mode || ""),
    prompt: getPrompt(),
    getPrompt,
    useGlobalPrompt: true,
    title: "生成提示词 · 分镜",
    kind: "generate",
    taskList: [{
      key: "generate",
      label: "生成提示词",
      hint: "依据本镜提示词生成分镜提示词（图片设计技能文档，单选）",
      docCategory: "图片设计",
      runner: "generate",
      emptyHint: "请先输入用户提示词",
    }],
    onBringBack(text) {
      props.segment.prompt = text;
      ws.markDirty();
      ElMessage.success("已写回分镜提示词");
    },
  });
}

// 分栏尺寸记忆（左右分栏 / 左栏内部纵向，拖拽后写 localStorage）
const hSplit = useSplitterMemory("mrd-prompt-split-h", [46, 54]);
const vSplit = useSplitterMemory("mrd-prompt-split-v", [40, 60]);

// 「转H3提示词」「提示词增强」已迁移到 Himo 对话精灵会话中完成（无本地 loading 态）

// 技能组：只来自 SQLite 技能词典（workspace.loadSkillDict），无内置回退
const groups = computed(() => ws.skillGroups);

// 提及候选：本分镜生效主体（全局 + 段级自定义副本按名合并）
const mentionCandidates = computed(() =>
  mergeSegmentSubjects(ws.subjects.subjects, props.segment.subjectsOverride)
);
const mentionTypes = computed(() => {
  const all = new Set();
  for (const arr of Object.values(REF_MENTION_TYPES)) arr.forEach((t) => all.add(t));
  return [...all];
});

// 技能选择统一存 seg.skills = { 类别名: [key] }（类别动态扩展，无固定字段）
function segSkills(categoryName) {
  return props.segment?.skills?.[categoryName] || [];
}

function toggleSkill(group, key) {
  const seg = props.segment;
  if (!seg.skills || typeof seg.skills !== "object") seg.skills = {};
  const cat = group.categoryName;
  const arr = seg.skills[cat] || (seg.skills[cat] = []);
  const idx = arr.indexOf(key);
  if (idx >= 0) arr.splice(idx, 1);
  else arr.push(key);
  if (!arr.length) delete seg.skills[cat];
  ws.markDirty();
}

// ---- 新增技能弹窗（按类别注入方式 render_mode 动态字段） ----
// 规则与后端 lib/skill_db.py _RENDER_MODE_RULES 对齐，新增类别无需改前端：
//   term 术语：中文名+英文写法（运镜 / 景别 / 镜头结构）
//   example 示例：名称+示例数组，每镜挑一句
//   descriptive 描述：名称+描述/短语（人物主体 / 打斗 / 特效）
//   block 片段：名称+整段内容（风格 / 效果预置）
const RENDER_MODE_RULES = {
  term: { needNameEn: true, needExamples: false, exLabel: "", exZh: false },
  example: { needNameEn: false, needExamples: true, exLabel: "中文示例", exZh: true },
  descriptive: { needNameEn: false, needExamples: false, exLabel: "参考短语", exZh: false },
  block: { needNameEn: false, needExamples: false, exLabel: "内容片段", exZh: false },
};
const RENDER_MODE_OPTIONS = [
  { value: "descriptive", label: "描述型（人物/打斗/特效等，自然融入）" },
  { value: "term", label: "术语型（中文名 + 英文对照）" },
  { value: "example", label: "示例型（每镜挑一句示例）" },
  { value: "block", label: "片段型（整段内容近似原样）" },
];
const addDialog = reactive({
  visible: false,
  categoryId: null,
  name: "",
  nameEn: "",
  desc: "",
  examples: "",
  newCategory: "",
  newCategoryMode: "descriptive",
  saving: false,
});

const addDialogRules = computed(() => {
  const cat = ws.skillDict.categories.find((c) => c.id === addDialog.categoryId);
  const mode = cat ? (cat.renderMode || "descriptive") : addDialog.newCategoryMode;
  return RENDER_MODE_RULES[mode] || RENDER_MODE_RULES.descriptive;
});

function openAddDialog(group) {
  addDialog.categoryId = group?.categoryId ?? null;
  addDialog.name = "";
  addDialog.nameEn = "";
  addDialog.desc = "";
  addDialog.examples = "";
  addDialog.newCategory = "";
  addDialog.newCategoryMode = group?.renderMode || "descriptive";
  addDialog.visible = true;
}

async function submitAddSkill() {
  if (addDialog.saving) return;
  if (!addDialog.name.trim()) {
    ElMessage.warning("名称为必填（中文名直接写入提示词）");
    return;
  }
  if (addDialogRules.value.needNameEn && !addDialog.nameEn.trim()) {
    ElMessage.warning("该类别必须填写英文写法（英文翻译阶段对照）");
    return;
  }
  if (addDialogRules.value.needExamples && !addDialog.examples.trim()) {
    ElMessage.warning(`该类别必须填写${addDialogRules.value.exLabel}（分号分隔）`);
    return;
  }
  addDialog.saving = true;
  try {
    let categoryId = addDialog.categoryId;
    const newCat = addDialog.newCategory.trim();
    if (newCat) {
      const catRes = await addSkillCategory({
        name: newCat,
        renderMode: addDialog.newCategoryMode,
      });
      if (!catRes.success) throw new Error(catRes.error || "新增类别失败");
      categoryId = catRes.id;
    }
    if (!categoryId) {
      ElMessage.warning("请选择类别");
      return;
    }
    const res = await addSkillDict({
      categoryId,
      name: addDialog.name.trim(),
      nameEn: addDialog.nameEn.trim(),
      desc: addDialog.desc.trim(),
      examples: addDialog.examples.trim(),
    });
    if (!res.success) throw new Error(res.error || "新增技能失败");
    await ws.loadSkillDict(true);
    addDialog.visible = false;
    ElMessage.success(`技能「${addDialog.name.trim()}」已入库`);
  } catch (e) {
    ElMessage.error(e.message || String(e));
  } finally {
    addDialog.saving = false;
  }
}

// ---- H3 提示词四段 ----
const H3_FIELDS = [
  { key: "summary", label: "summary", minHeight: 56 },
  { key: "detailed_description", label: "detailed_description", minHeight: 132 },
  { key: "overall_soundscape", label: "overall_soundscape", minHeight: 56 },
  { key: "non_diegetic_music", label: "non_diegetic_music", minHeight: 56 },
];

function ensureH3() {
  if (!props.segment.h3PromptJson || typeof props.segment.h3PromptJson !== "object") {
    props.segment.h3PromptJson = {
      summary: "",
      detailed_description: "",
      overall_soundscape: "",
      non_diegetic_music: "",
    };
  }
  return props.segment.h3PromptJson;
}

const h3 = computed(() => ensureH3());

// ---- 原生 → H3 生成（中 / 英）：在 Himo 新增会话中完成 ----
// 技能注入块由后端 /spa/skill_notes 统一渲染（服务端与三种网页桥接共用）；
// 分镜选择统一来自 seg.skills = { 类别名: [key] }，已删除的技能会被跳过并提示。
// 初始任务 = H3 系统指令（含写作指南）+ 镜头描述/技能块；会话内回复经
// parseH3Lenient 解析写回四字段，失败时在会话内追问。会话中途切换 LLM 会
// 重发初始任务重开（himo store 处理），写回回调始终保留。
async function generateH3(lang) {
  const seg = props.segment;
  if (!(seg.prompt || "").trim()) {
    ElMessage.warning("请先输入用户提示词");
    return;
  }
  try {
    const selections = ws.segmentSelections(seg);
    let skillNotes = "";
    let requiredTerms = [];
    if (Object.keys(selections).length) {
      const nr = await fetchSkillNotes(selections, lang);
      if (!nr.success) throw new Error(nr.error || "技能注入块渲染失败");
      skillNotes = nr.notes || "";
      // 所选技能必须出现：后端返回的必选关键词（术语中文名 / 英文对照）
      requiredTerms = Array.isArray(nr.required) ? nr.required : [];
      if (nr.warnings?.length) ElNotification.warning({
        message: nr.warnings.join("；"),
        duration: 0,
      });
    }
    const system = await buildWebChatH3System();
    const parts = [];
    const secs = framesToSeconds(seg.length, ws.widgets.frame_rate);
    if (secs) parts.push(`Duration: ${secs}s.`);
    // 技能注入块（后端唯一渲染源）
    if (skillNotes) parts.push(`Skill notes:\n${skillNotes}`);
    else if (Object.keys(selections).length) parts.push(`Selected skills: ${JSON.stringify(selections)}`);
    if (requiredTerms.length) parts.push(`Required skills (must appear verbatim in detailed_description): ${requiredTerms.join(", ")}`);
    parts.push(`Shot description (language: ${lang === "zh" ? "Chinese" : "English"}):\n${seg.prompt}`);
    const prompt =
      parts.join("\n\n") +
      "\n\n请把上面的镜头描述转换为 H3 提示词 JSON（只输出 JSON 对象本身）。";
    const session = himo.createSession({
      title: `转H3·${(seg.summary || "镜头").slice(0, 10)}`,
      kind: "h3",
      mustUseSkills: true, // 提示词生成场景：必须使用 skills
      initialTask: { prompt, system },
    });
    himo.drawerVisible = true;
    himo.registerCallbacks(session.id, {
      onAssistant(text) {
        const data = parseH3Lenient(text);
        if (!data) {
          himo.addMessage(session, "system",
            "未能从回复中解析出 H3 JSON：请让模型重新输出仅含 JSON 对象的回复（或手动复制字段填入右侧四栏）");
          return;
        }
        h3.value.summary = data.summary ?? h3.value.summary;
        h3.value.detailed_description = data.detailed_description ?? h3.value.detailed_description;
        h3.value.overall_soundscape = data.overall_soundscape ?? h3.value.overall_soundscape;
        h3.value.non_diegetic_music = data.non_diegetic_music ?? h3.value.non_diegetic_music;
        ws.markDirty();
        ElMessage.success(lang === "zh" ? "中文 H3 提示词已写回（可在会话内继续追问调整）" : "英文 H3 提示词已写回（可在会话内继续追问调整）");
      },
    });
  } catch (e) {
    ElMessage.error(`生成准备失败：${e.message || e}`);
  }
}
</script>

<template>
  <el-splitter class="mrd-prompt-panel" @resize-end="hSplit.onResizeEnd">
    <!-- 左栏：镜头技能 / 用户提示词（纵向分栏，可折叠拖拽） -->
    <el-splitter-panel :size="hSplit.sizes[0]" :min="28" collapsible>
      <el-splitter layout="vertical" @resize-end="vSplit.onResizeEnd">
        <el-splitter-panel :size="vSplit.sizes[0]" :min="12" collapsible>
          <div class="mrd-skills">
            <div class="mrd-skills-head">
              <span>镜头技能</span>
              <el-tooltip content="选中后随生成请求携带，由 LLM 分配到各 [Shot N]；不选 = 由模型自由决定" placement="bottom">
                <el-icon class="mrd-skills-help"><component :is="'QuestionFilled'" /></el-icon>
              </el-tooltip>
            </div>
            <el-scrollbar class="mrd-skills-scroll">
              <div v-if="!groups.length" class="mrd-skill-empty">
                {{ ws.skillDict.loading ? "技能词典加载中…" : "技能词典为空或加载失败（重启后端后重试）" }}
              </div>
              <div v-for="g in groups" :key="g.id" class="mrd-skill-group">
                <div class="mrd-skill-group-title">
                  {{ g.label }}
                  <span v-if="g.description" class="mrd-skill-group-desc">{{ g.description }}</span>
                </div>
                <div class="mrd-skill-pills">
                  <el-tooltip
                    v-for="it in g.items"
                    :key="it.key"
                    effect="dark"
                    placement="top"
                    :show-after="250"
                  >
                    <template #content>
                      <div class="mrd-skill-tip">
                        <div class="mrd-skill-tip-name">{{ it.label }}</div>
                        <div v-if="it.desc" class="mrd-skill-tip-desc">{{ it.desc }}</div>
                        <div v-if="it.nameEn" class="mrd-skill-tip-kw">英文：{{ it.nameEn }}</div>
                        <div v-if="it.examples && it.examples.length" class="mrd-skill-tip-ex">
                          例：{{ it.examples.join("；") }}
                        </div>
                      </div>
                    </template>
                    <button
                      class="mrd-skill-pill"
                      :class="{ on: segSkills(g.categoryName).includes(it.key) }"
                      @click="toggleSkill(g, it.key)"
                    >{{ it.label }}</button>
                  </el-tooltip>
                  <button class="mrd-skill-pill add" title="新增技能（入库到技能词典）" @click="openAddDialog(g)">＋</button>
                </div>
              </div>
            </el-scrollbar>
          </div>
        </el-splitter-panel>
        
        <el-splitter-panel :size="vSplit.sizes[1]" :min="30" collapsible>
          <div class="mrd-native-card">
            <div class="mrd-col-title">
              <div class="mrd-col-title-left">
                用户提示词
                <span class="mrd-col-hint">输入 @ 可引用主体</span>
              </div>
              <span class="mrd-button-group">
                <el-dropdown split-button size="small" trigger="click" @click="openPromptGen()" @command="openPromptGen">
                  <span>生成提示词</span>
                  <template #dropdown>
                    <el-dropdown-menu>
                      <el-dropdown-item v-for="m in LLM_MODES" :key="m.value" :command="m.value" divided>{{ m.label }}</el-dropdown-item>
                    </el-dropdown-menu>
                  </template>
                </el-dropdown>
                <el-button
                    size="small"
                    type="primary"
                    title="在 Himo 对话精灵会话中生成 H3 提示词"
                    :icon="'MagicStick'"
                    @click="generateH3('zh')"
                  >转H3提示词</el-button>
              </span>
            </div>
            <!-- 输入框下边框：左低右高，中间曲线连接（fill 与编辑器背景同色，视觉上是下边框本身） -->
            <el-scrollbar class="mrd-curve-shell">
              <PromptEditor
                :model-value="segment.prompt"
                :allow-hash="false"
                placeholder="原生分镜提示词（可中文，支持 <@主体> 标签）；生成时会自动翻译"
                :candidates="mentionCandidates"
                :allowed-types="mentionTypes"
                only-referencable
                @update:model-value="v => { segment.prompt = v; ws.markDirty(); }"
              />
            </el-scrollbar>
          </div>
        </el-splitter-panel>
      </el-splitter>
    </el-splitter-panel>

    <!-- 右栏：H3 提示词 -->
    <el-splitter-panel :size="hSplit.sizes[1]" :min="28" collapsible>
      <div class="mrd-h3-card">
      <div class="mrd-h3-head">
        <span class="mrd-col-title">H3 提示词</span>
        <span class="mrd-col-hint">输入 @ 或 # 可引用主体</span>
      </div>
      <el-scrollbar class="mrd-h3-scroll">
        <div class="mrd-h3-body">
          <div v-for="f in H3_FIELDS" :key="f.key" class="mrd-h3-section">
            <div class="mrd-h3-label-row">
              <label class="mrd-h3-label">{{ f.label }}</label>
              <el-tooltip
                v-if="f.key === 'detailed_description'"
                content="开启后该镜头生成与预览不再拼接全局提示词（detailed_description 完全由本镜头内容驱动）"
                placement="top"
              >
                <label class="mrd-h3-switch" :class="{ on: !!segment.h3NoGlobalPrompt }">
                  <el-switch
                    size="small"
                    :model-value="!!segment.h3NoGlobalPrompt"
                    @change="v => { segment.h3NoGlobalPrompt = !!v; ws.markDirty(); }"
                  />
                  自定义全局提示词
                </label>
              </el-tooltip>
            </div>
            <PromptEditor
              :model-value="h3[f.key]"
              :min-height="f.minHeight"
              :candidates="mentionCandidates"
              :allowed-types="mentionTypes"
              only-referencable
              @update:model-value="v => { h3[f.key] = v; ws.markDirty(); }"
            />
          </div>
        </div>
      </el-scrollbar>
      </div>
    </el-splitter-panel>
  </el-splitter>

  <!-- 新增技能弹窗 -->
  <el-dialog v-model="addDialog.visible" title="新增镜头技能" width="440px" append-to-body>
    <div class="mrd-add-skill-form">
      <div class="mrd-add-skill-row">
        <span class="mrd-add-skill-label">类别</span>
        <el-select v-model="addDialog.categoryId" placeholder="选择类别" style="flex:1">
          <el-option
            v-for="c in ws.skillDict.categories"
            :key="c.id"
            :label="c.name"
            :value="c.id"
          />
        </el-select>
      </div>
      <div class="mrd-add-skill-row">
        <span class="mrd-add-skill-label">新类别</span>
        <el-input v-model="addDialog.newCategory" size="small" placeholder="留空则使用上面选中的类别；填写则创建新类别" />
      </div>
      <template v-if="addDialog.newCategory.trim()">
        <div class="mrd-add-skill-row">
          <span class="mrd-add-skill-label">注入方式</span>
          <el-select v-model="addDialog.newCategoryMode" size="small" style="flex:1">
            <el-option v-for="m in RENDER_MODE_OPTIONS" :key="m.value" :label="m.label" :value="m.value" />
          </el-select>
        </div>
      </template>
      <div class="mrd-add-skill-row">
        <span class="mrd-add-skill-label">名称</span>
        <el-input v-model="addDialog.name" placeholder="中文名直接写入提示词，如「大远景」「轻叹」" />
      </div>
      <div class="mrd-add-skill-row">
        <span class="mrd-add-skill-label">英文写法</span>
        <el-input
          v-model="addDialog.nameEn"
          :placeholder="addDialogRules.needNameEn ? '必填：英文标准写法（如 extreme wide shot / two-shot）' : '可选：英文写法（供英文翻译阶段对照）'"
        />
      </div>
      <div class="mrd-add-skill-row">
        <span class="mrd-add-skill-label">描述</span>
        <el-input v-model="addDialog.desc" type="textarea" :rows="2" placeholder="悬停胶囊时展示的技能描述（可选）" />
      </div>
      <div v-if="addDialogRules.needExamples" class="mrd-add-skill-row">
        <span class="mrd-add-skill-label">示例</span>
        <el-input
          v-model="addDialog.examples"
          type="textarea"
          :rows="2"
          :placeholder="addDialogRules.needExamples
            ? (addDialogRules.exZh ? '必填：中文示例（分号分隔），如「长长地呼出一口气；轻叹一声」' : '必填：英文触发短语（分号分隔），如 slow push-in；dolly in')
            : '可选：英文触发短语（分号分隔）'"
        />
      </div>
    </div>
    <template #footer>
      <el-button @click="addDialog.visible = false">取消</el-button>
      <el-button type="primary" :loading="addDialog.saving" @click="submitAddSkill">保存到词典</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mrd-prompt-panel {
  flex: 1;
  height: 100%;
  min-width: 0;
  min-height: 0;
}
/* 分隔条暗色化：拖拽线 + 折叠箭头（左右分栏与左栏纵向分栏共用） */
.mrd-prompt-panel :deep(.el-splitter-bar__dragger:before) { background-color: #2a3042; }
.mrd-prompt-panel :deep(.el-splitter-bar__dragger:hover:not(.is-disabled):before),
.mrd-prompt-panel :deep(.el-splitter-bar__dragger-active:before) { background-color: #6c5ce7; }
.mrd-prompt-panel :deep(.el-splitter-bar__collapse-icon) {
  background: #2a3042;
  color: #a9b1c3;
}
.mrd-prompt-panel :deep(.el-splitter-bar__collapse-icon:hover) { background-color: #6c5ce7; }
.mrd-skills {
  height: 100%;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  background: #151821;
  padding: 10px 0;
  overflow: hidden;
}
.mrd-skills-head {
  display: flex; align-items: center; justify-content: space-between;
  font-size: 12px; font-weight: 600; color: #a9b1c3;
  margin-bottom: 8px; flex: none; padding: 0 10px;
}
.mrd-skills-head-gap { flex: 1; }
.mrd-batch-preview { font-size: 11px; color: #6b7488; }
.mrd-batch-preview b { color: #a9b1c3; }
.mrd-skills-help { color: #4b5266; cursor: help; }
.mrd-skills-scroll { flex: 1; min-height: 0; }
.mrd-skill-empty { font-size: 11px; color: #4b5366; padding: 8px 2px; }
.mrd-skill-group { margin-bottom: 10px; }
.mrd-skill-group-title { font-size: 11px; color: #6b7488; margin-bottom: 5px; 
  letter-spacing: 0.5px; padding: 0 10px; }
.mrd-skill-group-desc { font-size: 10px; color: #4b5366; margin-left: 6px; letter-spacing: 0; }
.mrd-skill-badge {
  margin-left: 5px; font-size: 10px; color: #f0b46a; letter-spacing: 0;
  border: 1px solid rgba(240, 180, 106, 0.4); border-radius: 8px; padding: 0 5px;
}
.mrd-skill-tip { max-width: 260px; line-height: 1.5; }
.mrd-skill-tip-name { font-weight: 600; color: #0f1831; }
.mrd-skill-tip-desc { color: #a4abb9; margin-top: 2px; }
.mrd-skill-tip-kw { color: #8f7ff0; margin-top: 2px; }
.mrd-skill-tip-ex { color: #77809a; margin-top: 2px; font-style: italic; }
.mrd-skill-pills { display: flex; flex-wrap: wrap; gap: 5px; padding: 5px 10px; }
.mrd-skill-pill {
  border: 1px solid #2a3042;
  background: #1c202b;
  color: #a9b1c3;
  border-radius: 999px;
  padding: 3px 10px;
  font-size: 11.5px;
  cursor: pointer;
  transition: all 0.15s ease;
}
.mrd-skill-pill:hover { border-color: #6c5ce7; color: #edeff5; transform: translateY(-1px); }
.mrd-skill-pill.on {
  background: linear-gradient(135deg, #6c5ce7, #4d6bfe);
  border-color: transparent;
  color: #fff;
  box-shadow: 0 2px 8px rgba(108, 92, 231, 0.4);
}
.mrd-skill-pill.add { padding: 3px 8px; color: #6b7488; }
.mrd-skill-custom { display: flex; gap: 4px; width: 100%; margin-top: 4px; }

.mrd-native-card {
  flex: 1;
  height: 100%;
  box-sizing: border-box;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: #151821;
  padding: 10px 0;
}
.mrd-col-title {
  font-size: 12px; font-weight: 600; color: #a9b1c3;
  display: flex; align-items: center; gap: 8px; padding: 0 10px;
}
.mrd-col-title-left { 
  flex: 1;
}
.mrd-button-group { display: flex; gap: 6px; align-items: center; }
.mrd-col-hint { font-size: 10.5px; font-weight: 400; color: #55607a; }
.mrd-curve-shell {
  flex: 1;
  min-height: 0;
}
/* 编辑器去掉下边框，由下方 SVG 曲线充当底边 */
.mrd-curve-shell :deep(.mrd-cm-host) {
  border: none;
  background: #10131b;
}
.mrd-curve-edge {
  flex: none;
  width: 100%;
  height: 22px;
  display: block;
  margin-top: -1px;
  pointer-events: none;
}
.mrd-curve-fill { fill: #151923; }
.mrd-curve-line {
  fill: none;
  stroke: #2a3042;
  stroke-width: 1;
  vector-effect: non-scaling-stroke;
  transition: stroke 0.15s ease;
}
.mrd-curve-shell:focus-within .mrd-curve-line { stroke: #6c5ce7; }
.mrd-native-foot {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-top: 2px;
}
.mrd-curve-caption { font-size: 10.5px; color: #55607a; }
.mrd-gen-actions { flex: none; display: flex; gap: 8px; }

/* 右列：H3 卡片 */
.mrd-h3-card {
  flex: 1;
  min-width: 0;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 6px;
  background: #151821;
  height: 100%;
}
.mrd-h3-head { flex: none; display: flex; align-items: baseline; gap: 8px; padding-top: 10px; }
.mrd-h3-scroll { flex: 1; min-height: 0; }
.mrd-h3-body { display: flex; flex-direction: column; padding-right: 4px; }
.mrd-h3-section {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-top: 4px;
  border-bottom: 1px dashed #222736;
}
.mrd-h3-section:last-child { border-bottom: none; padding-bottom: 4px; }
.mrd-h3-label-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding-left: 10px; }
.mrd-h3-switch {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 10.5px;
  color: #6b7488;
  cursor: pointer;
  user-select: none;
  transition: color 0.15s ease;
}
.mrd-h3-switch.on { color: #8f7ff0; }
/* 新增技能弹窗 */
.mrd-add-skill-form { display: flex; flex-direction: column; gap: 10px; }
.mrd-add-skill-row { display: flex; align-items: flex-start; gap: 10px; }
.mrd-add-skill-label {
  flex: none;
  width: 52px;
  padding-top: 6px;
  font-size: 12px;
  color: #a9b1c3;
  text-align: right;
}
.mrd-add-skill-hint { flex: 1; font-size: 11px; color: #6b7488; padding-top: 4px; line-height: 1.4; }
.mrd-h3-label {
  font-size: 11px;
  color: #6b7488;
  letter-spacing: 0.3px;
  font-family: ui-monospace, inherit;
}
/* H3 内嵌编辑器去边框，视觉上合并为一个整体 */
.mrd-h3-section :deep(.mrd-cm-host) {
  border: none;
  background: #10131b;
  border-radius: 4px;
}
.mrd-h3-section :deep(.mrd-cm-host:focus-within) { border: none; box-shadow: inset 0 0 0 1px rgba(108, 92, 231, 0.45); }
</style>
