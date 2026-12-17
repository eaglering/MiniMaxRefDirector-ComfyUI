<script setup>
// 输入区：左下角 Auto（LLM 设置切换，只作用当前会话）+ skills（技能选择），
// 右下角"全局提示词"勾选 + 发送按钮
import { computed, nextTick, onMounted, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { fetchSkillEnhances } from "../../api/client.js";
import { useHimo } from "../../stores/himo.js";
import { useWorkspace } from "../../stores/workspace.js";
import { isProxyMode, scriptSkillsAllowed } from "../../utils/himoChannel.js";
import { LLM_MODES } from "../../utils/llm.js";
import { Calendar, CaretBottom, Cpu, Grid, Promotion } from "@element-plus/icons-vue";

const props = defineProps({
  session: { type: Object, default: null },
});

const himo = useHimo();
const ws = useWorkspace();

const input = ref("");
const sending = computed(() => !!props.session?.busy);
// 本地消息过长也预判为不可用（刷新后站点历史不可见，避免再次发出必然失败的请求）
const contextTooLarge = computed(() => {
  const msgs = props.session?.messages || [];
  let total = 0;
  for (const m of msgs) total += String(m?.fullText || m?.text || "").length;
  return total > 200000;
});
const inputDisabled = computed(() => !props.session || sending.value || !!props.session.sendBlocked || contextTooLarge.value);
const blockReason = computed(() => {
  if (props.session?.sendBlocked) return props.session.sendBlockReason || "会话上下文已超出模型上限";
  if (contextTooLarge.value) return "本会话消息过长，可能超出模型上下文，请新建会话";
  return "";
});
let switchingSession = false; // 切会话恢复草稿时，避免 watchdog 把值写回旧会话

// 输入内容按会话持久化：切 tab 后草稿保存在 session.draft，切回来继续展示
watch(input, (v) => {
  if (switchingSession || !props.session) return;
  props.session.draft = v;
  ws.markDirty();
});

// 待发送任务预填：新建的功能入口会话（增强/生成）把 initialTask.prompt 原样
// 放进输入框（不加任何包裹提示词），用户点击「发送」才发给 LLM
watch(
  () => props.session?.id,
  () => {
    switchingSession = true;
    const s = props.session;
    input.value = (s?.initialTask?.prompt && !s.taskSent)
      ? String(s.initialTask.prompt)
      : String(s?.draft || "");
    nextTick(() => { switchingSession = false; });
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
  // 多选：点击切换；再次点击已选技能则取消该项
  const cur = selectedIds.value;
  selectedIds.value = cur.includes(s.id)
    ? cur.filter((id) => id !== s.id)
    : [...cur, s.id];
}

// dropdown command → 技能条目
function onSkillCommand(id) {
  const s = skills.value.find((x) => x.id === id);
  if (s) toggleSkill(s);
}

// 当前选中技能名（按钮展示）：多个时显示首个 + 数量
const selectedSkillName = computed(() => {
  const ids = selectedIds.value;
  if (!ids.length) return "";
  const names = ids.map((id) => skills.value.find((x) => x.id === id)?.name).filter(Boolean);
  if (!names.length) return ids[0];
  return names.length === 1 ? names[0] : `${names[0]} +${names.length - 1}`;
});

// ---- 发送 ----
async function send() {
  if (!props.session || sending.value || inputDisabled.value) return;
  if (skillRequiredMissing.value) {
    ElMessage.warning("本会话技能必选：请先选择一个技能");
    return;
  }
  const text = input.value.trim();
  if (!text && !selectedIds.value.length) {
    ElMessage.info("请输入消息，或先选择至少一个技能");
    return;
  }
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
    </div>
    <el-alert
      v-if="blockReason"
      type="warning" :closable="false" show-icon class="mrd-himo-block-alert"
      title="该会话已禁用发送"
      :description="`${blockReason}。请点右上「+」新建会话。`"
    />
    <div class="mrd-himo-input-area">
      <el-input
        v-model="input"
        type="textarea"
        class="mrd-himo-input"
        :placeholder="blockReason ? '会话上下文超限，输入已禁用；请新建会话' : (session ? '输入消息…（选技能后可直接发送；Enter 发送，Shift+Enter 换行）' : '先新增或选择一个会话')"
        :disabled="inputDisabled"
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
            <button class="mrd-himo-bar-btn" title="选择技能（可多选）" :disabled="!session">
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
                  <el-checkbox :checked="selectedIds.includes(s.id)"></el-checkbox>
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
            :disabled="!session || sending || inputDisabled || (!input.trim() && !selectedIds.length) || skillRequiredMissing"
            :title="blockReason ? '会话上下文超限，发送已禁用' : (skillRequiredMissing ? '技能必选：请先选择一个技能' : '输入消息，或仅选择技能后发送')"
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
.mrd-himo-block-alert { padding: 4px 8px; }
.mrd-himo-block-alert :deep(.el-alert__description) { font-size: 11px; }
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
.mrd-himo-skillname { flex: 1; font-size: 11px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; margin-left: 8px; }
.mrd-himo-skilltag {
  flex: none;
  font-size: 9.5px;
  padding: 3px 5px;
  margin-left: 10px;
  border-radius: 6px;
  color: #facc15;
  border: 1px solid rgba(250, 204, 21, 0.4);
  line-height: 1;
}
.mrd-himo-skilltag.md { color: #a78bfa; border-color: rgba(167, 139, 250, 0.4); }
.mrd-himo-ddmenu .mrd-himo-skill-empty { font-size: 11px; color: #4b5366; text-align: center; padding: 10px; }
</style>
