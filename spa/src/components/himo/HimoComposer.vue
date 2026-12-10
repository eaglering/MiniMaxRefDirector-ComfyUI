<script setup>
// 输入区：左下角 Auto（LLM 设置切换，只作用当前会话）+ skills（技能选择），
// 右下角"全局提示词"勾选 + 发送按钮
import { computed, onMounted, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { fetchSkillEnhances } from "../../api/client.js";
import { useHimo } from "../../stores/himo.js";
import { useWorkspace } from "../../stores/workspace.js";
import { isProxyMode, scriptSkillsAllowed } from "../../utils/himoChannel.js";
import { LLM_MODES } from "../../utils/llm.js";
import { Back, Calendar, CaretBottom, Cpu, Grid, Promotion } from "@element-plus/icons-vue";

const props = defineProps({
  session: { type: Object, default: null },
});

const himo = useHimo();
const ws = useWorkspace();

const input = ref("");
const sending = computed(() => !!props.session?.busy);

// 待发送任务预填：新建的功能入口会话（增强/生成）把 initialTask.prompt 原样
// 放进输入框（不加任何包裹提示词），用户点击「发送」才发给 LLM
watch(
  () => props.session?.id,
  () => {
    const s = props.session;
    input.value = (s?.initialTask?.prompt && !s.taskSent) ? String(s.initialTask.prompt) : "";
  },
  { immediate: true }
);
// 任务发出后：输入框若仍是任务原文则清空（用户改过则保留其编辑内容）
watch(
  () => props.session?.taskSent,
  (v) => {
    const s = props.session;
    if (v && s && input.value.trim()
      && input.value.trim() === String(s.initialTask?.prompt || "").trim()) {
      input.value = "";
    }
  }
);

// 技能必选且未选择：发送置灰
const skillRequiredMissing = computed(() =>
  !!(props.session?.mustUseSkills && !(props.session?.skills || []).length)
);

const currentMode = computed(() => (props.session ? himo.effectiveMode(props.session) : ws.llm.mode));

async function pickMode(mode) {
  if (!props.session) return;
  const item = LLM_MODES.find((m) => m.value === mode);
  if (!item || mode === currentMode.value) return;
  const ids = Object.keys(props.session.chatIds || {}).length;
  try {
    if (ids) {
      await ElMessageBox.confirm(
        `切换 LLM 后将删除本会话关联的 ${ids} 个站点会话（按各自站点归属），` +
          "会话任务回到待发送区，由你点击「发送」后在新 LLM 上重新执行。继续？",
        "切换 LLM",
        { type: "warning", confirmButtonText: "切换并重开任务", cancelButtonText: "取消" }
      );
    }
  } catch {
    return;
  }
  await himo.switchLlm(props.session.id, mode);
}

// ---- skills：本会话可用技能（带 script 的仅 llama-server / ollama 可选，el-dropdown） ----
const skills = ref([]);
onMounted(async () => {
  try {
    const res = await fetchSkillEnhances();
    if (Array.isArray(res?.skills)) skills.value = res.skills;
  } catch (e) {
    console.error("[Himo] 技能池加载失败", e);
  }
});

function skillDisabled(s) {
  return !!(s.hasScript && props.session && !scriptSkillsAllowed(himo.effectiveMode(props.session)));
}

const selectedIds = computed({
  get: () => (props.session ? props.session.skills || [] : []),
  set: (v) => {
    if (!props.session) return;
    props.session.skills = [...v];
    ws.markDirty();
  },
});

function toggleSkill(s) {
  if (!props.session) return;
  if (skillDisabled(s)) {
    ElMessage.info("带脚本的技能仅 llama-server / Strata / Ollama 模式支持");
    return;
  }
  // 单选：再次点击已选技能取消选择
  const cur = selectedIds.value;
  selectedIds.value = cur.includes(s.id) ? [] : [s.id];
}

// dropdown command → 技能条目
function onSkillCommand(id) {
  const s = skills.value.find((x) => x.id === id);
  if (s) toggleSkill(s);
}

// 当前选中技能名（按钮展示）
const selectedSkillName = computed(() => {
  const id = selectedIds.value[0];
  return skills.value.find((x) => x.id === id)?.name || "";
});

// ---- 带回结果：把最后一条助手回复写回来源字段（增强/生成会话） ----
function bringBackResult() {
  if (!props.session) return;
  if (himo.bringBack(props.session.id)) {
    ElMessage.success("已把最后回复带回原提示词框");
  } else {
    ElMessage.info("暂无可带回的回复");
  }
}

// ---- 发送 ----
async function send() {
  if (!props.session || sending.value) return;
  if (skillRequiredMissing.value) {
    ElMessage.warning("本会话技能必选：请先选择一个技能");
    return;
  }
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  await himo.sendMessage(props.session.id, text);
}

function onKeydown(e) {
  if (e.key !== "Enter" || e.shiftKey || e.isComposing) return;
  e.preventDefault();
  send();
}
</script>

<template>
  <div class="mrd-himo-composer">
    <div class="mrd-himo-cfgline">
      <el-checkbox
        v-if="session?.useGlobalPrompt"
        v-model="session.useGlobalPrompt"
        size="small"
        title="增强类任务注入全局提示词"
        @change="ws.markDirty()"
        label="全局提示词"
        border
      />
      <!-- 带回结果（增强/生成会话，未使用时展示）：与全局提示词同级 -->
      <el-button
        v-if="session?.bringBack && !session?.bringBackUsed"
        class="mrd-himo-bringback-btn"
        size="small"
        :icon="Back"
        plain
        title="把最后一条助手回复带回原提示词框"
        @click="bringBackResult"
      >
        带回结果
      </el-button>
    </div>
    <div class="mrd-himo-input-area">
      <el-input
        v-model="input"
        type="textarea"
        class="mrd-himo-input"
        :placeholder="session ? '输入消息…（Enter 发送，Shift+Enter 换行）' : '先新增或选择一个会话'"
        :disabled="!session"
        rows="3"
        @keydown="onKeydown"
      />
      <div class="mrd-himo-bar">
        <div class="mrd-himo-bar-left">
          <el-dropdown
            trigger="click"
            :disabled="!session || !!session.modeLocked"
            @command="pickMode"
          >
            <button
              class="mrd-himo-bar-btn"
              :title="session?.modeLocked ? '该会话已固定 LLM，不可切换' : 'LLM 设置（仅当前会话生效）'"
              :disabled="!session || !!session.modeLocked"
            >
              <el-icon :size="10"><Cpu /></el-icon>
              <span>{{ himo.effectiveModeLabel(session) }}
                <template v-if="session?.modeLocked"> 🔒</template>
                <template v-else><el-icon><CaretBottom /></el-icon></template>
              </span>
            </button>
            <template #dropdown>
              <el-dropdown-menu class="mrd-himo-ddmenu">
                <el-dropdown-item
                  v-for="m in LLM_MODES"
                  :key="m.value"
                  :command="m.value"
                  :class="{ 'mrd-himo-skillitem': true, selected: m.value === currentMode }"
                >
                  {{ m.label }}
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-dropdown
            trigger="click"
            :disabled="!session"
            @command="onSkillCommand"
          >
            <button class="mrd-himo-bar-btn" title="选择技能（单选）" :disabled="!session">
              <el-icon :size="10"><Grid /></el-icon>
              <span>{{ selectedSkillName || "技能" }}<el-icon><CaretBottom /></el-icon></span>
            </button>
            <template #dropdown>
              <el-dropdown-menu class="mrd-himo-ddmenu">
                <div v-if="!skills.length" class="mrd-himo-skill-empty">技能池为空</div>
                <el-dropdown-item
                  v-for="s in skills"
                  :key="s.id"
                  :command="s.id"
                  :class="{ 'mrd-himo-skillitem': true, selected: selectedIds.includes(s.id) }"
                  :disabled="skillDisabled(s)"
                >
                  <span class="mrd-himo-skillname">{{ s.name }}</span>
                  <span v-if="s.hasScript" class="mrd-himo-skilltag">script</span>
                  <span v-if="s.hasDoc" class="mrd-himo-skilltag md">md</span>
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
        <div class="mrd-himo-bar-right">
          <el-button
            size="small"
            type="primary"
            :loading="sending"
            :icon="Promotion"
            :disabled="!session || sending || !input.trim() || skillRequiredMissing"
            :title="skillRequiredMissing ? '技能必选：请先选择一个技能' : ''"
            @click="send"
          ></el-button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mrd-himo-composer { display: flex; flex-direction: column; gap: 6px; margin: 0 12px 12px; padding: 4px; background: #242629; border-radius: 10px; }
.mrd-himo-cfgline { display: flex; align-items: center; gap: 10px; padding: 0 6px; }
.mrd-himo-mode-tag {
  font-size: 10.5px;
  padding: 1px 8px;
  border-radius: 8px;
  color: #6b7488;
  border: 1px solid #2a3042;
}
.mrd-himo-mode-tag.proxy { color: #a78bfa; border-color: rgba(167, 139, 250, 0.5); }
.mrd-himo-cfg-hint { font-size: 10.5px; color: #4b5366; }
.mrd-himo-input-area { display: flex; flex-direction: column; gap: 6px; background: #151821; border-radius: 10px; overflow: hidden; }
.mrd-himo-input :deep(textarea) {
  background-color: transparent;
  border: none;
  box-shadow: none;
  font-size: 12px;
}
.mrd-himo-input:focus { border-color: #6c5ce7; box-shadow: 0 0 8px rgba(108, 92, 231, 0.25); }
.mrd-himo-bar { display: flex; align-items: center; justify-content: space-between; padding: 6px; }
.mrd-himo-bar-left { display: flex; gap: 8px; }
.mrd-himo-bar-btn {
  display: flex;
  align-items: center;
  gap: 5px;
  max-width: 120px;
  border: 1px solid #2a3042;
  border-radius: 4px;
  background: #151821;
  color: #a9b1c3;
  font-size: 11px;
  transition: border-color 0.18s ease, color 0.18s ease;
  line-height: 1;
  padding: 4px 6px;
}
.mrd-himo-bar-btn span {
  white-space: nowrap;
  text-overflow: ellipsis;
  overflow: hidden;
}
.mrd-himo-skillbtn:hover:not(:disabled) { border-color: #6c5ce7; color: #cfc7ff; }
.mrd-himo-skillbtn.on { border-color: #6c5ce7; color: #cfc7ff; background: rgba(108, 92, 231, 0.12); }
.mrd-himo-skillbtn:disabled { opacity: 0.4; cursor: not-allowed; }
.mrd-himo-skillbtn-name {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.mrd-himo-bar-right { display: flex; align-items: center; gap: 10px; }
</style>

<style>
.mrd-himo-ddmenu .el-dropdown-menu__item.mrd-himo-skillitem.selected { background: rgba(108, 92, 231, 0.18); color: #cfc7ff; }
.mrd-himo-skillname { flex: 1; font-size: 11px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.mrd-himo-skilltag {
  flex: none;
  font-size: 9.5px;
  padding: 3px 5px;
  margin-left: 10px;
  margin-right: -10px;
  border-radius: 6px;
  color: #facc15;
  border: 1px solid rgba(250, 204, 21, 0.4);
  line-height: 1;
}
.mrd-himo-skilltag.md { color: #a78bfa; border-color: rgba(167, 139, 250, 0.4); }
.mrd-himo-ddmenu .mrd-himo-skill-empty { font-size: 11px; color: #4b5366; text-align: center; padding: 10px; }
</style>
