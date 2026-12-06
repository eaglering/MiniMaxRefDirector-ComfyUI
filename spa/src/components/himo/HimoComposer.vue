<script setup>
// 输入区：左下角 Auto（LLM 设置切换，只作用当前会话）+ skills（技能选择），
// 右下角"全局提示词"勾选 + 发送按钮
import { computed, onMounted, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { fetchSkillEnhances } from "../../api/client.js";
import { useHimo } from "../../stores/himo.js";
import { useWorkspace } from "../../stores/workspace.js";
import { isProxyMode, scriptSkillsAllowed } from "../../utils/himoChannel.js";
import { Calendar, Cpu } from "@element-plus/icons-vue";

const props = defineProps({
  session: { type: Object, default: null },
});

const himo = useHimo();
const ws = useWorkspace();

const input = ref("");
const sending = computed(() => !!props.session?.busy);

// ---- Auto：LLM 模式切换（当前会话生效） ----
const LLM_MODES = [
  { mode: "deepseek-proxy", label: "DeepSeek 网页" },
  { mode: "doubao-proxy", label: "豆包 网页" },
  { mode: "qianwen-proxy", label: "千问 网页" },
  { mode: "llama-server", label: "llama-server" },
  { mode: "strata", label: "Strata" },
  { mode: "ollama", label: "Ollama" },
  { mode: "api", label: "API" },
];
const autoPopover = ref(null);
const currentMode = computed(() => (props.session ? himo.effectiveMode(props.session) : ws.llm.mode));

async function pickMode(item) {
  if (!props.session) return;
  if (item.mode === currentMode.value) return;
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
  autoPopover.value?.hide();
  await himo.switchLlm(props.session.id, item.mode);
}

// ---- skills：本会话可用技能（带 script 的仅 llama-server / ollama 可选） ----
const skills = ref([]);
const skillPopover = ref(null);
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
  const cur = new Set(selectedIds.value);
  if (cur.has(s.id)) cur.delete(s.id);
  else cur.add(s.id);
  selectedIds.value = [...cur];
}

// ---- 发送 ----
async function send() {
  if (!props.session || sending.value) return;
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  await himo.sendMessage(props.session.id, text);
}

function onKeydown(e) {
  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
    e.preventDefault();
    send();
  }
}
</script>

<template>
  <div class="mrd-himo-composer">
    <div class="mrd-himo-cfgline">
      <el-checkbox
        v-if="session"
        v-model="session.useGlobalPrompt"
        size="small"
        title="增强类任务注入全局提示词"
        @change="ws.markDirty()"
      >全局提示词</el-checkbox>
    </div>
    <div class="mrd-himo-input-area">
      <el-input
        v-model="input"
        type="textarea"
        class="mrd-himo-input"
        :placeholder="session ? '输入消息…（Ctrl+Enter 发送）' : '先新增或选择一个会话'"
        :disabled="!session"
        rows="3"
        @keydown="onKeydown"
      />
      <div class="mrd-himo-bar">
        <div class="mrd-himo-bar-left">
          <el-popover ref="autoPopover" trigger="click" width="190" popper-class="mrd-himo-pop">
            <template #reference>
              <el-button size="small" :icon="Cpu" title="LLM 设置（仅当前会话生效）" :disabled="!session">
                {{ himo.effectiveModeLabel(session) }}
              </el-button>
              <!-- <span class="mrd-himo-mode-tag" :class="{ proxy: isProxyMode(currentMode) }"></span> -->
              <!-- <span class="mrd-himo-cfg-hint">
                技能 {{ session.skills?.length || "全部" }}<template v-if="session.mustUseSkills"> · 必须使用</template>
              </span> -->
            </template>
            <div class="mrd-himo-llmlist">
              <button
                v-for="m in LLM_MODES"
                :key="m.mode"
                type="button"
                class="mrd-himo-llmitem"
                :class="{ active: m.mode === currentMode }"
                @click="pickMode(m)"
              >
                {{ m.label }}
                <span v-if="m.mode === currentMode" class="mrd-himo-llmcur">当前</span>
              </button>
            </div>
          </el-popover>
          <el-popover ref="skillPopover" trigger="click" width="280" popper-class="mrd-himo-pop">
            <template #reference>
              <el-button title="选择可用技能" :disabled="!session">
                <el-icon :size="15"><Grid /></el-icon>
              </el-button>
            </template>
            <div class="mrd-himo-skilllist">
              <div v-if="!skills.length" class="mrd-himo-skill-empty">技能池为空</div>
              <button
                v-for="s in skills"
                :key="s.id"
                type="button"
                class="mrd-himo-skillitem"
                :class="{ selected: selectedIds.includes(s.id), disabled: skillDisabled(s) }"
                @click="toggleSkill(s)"
              >
                <span class="mrd-himo-skillname">{{ s.name }}</span>
                <span v-if="s.hasScript" class="mrd-himo-skilltag">script</span>
                <span v-if="s.hasDoc" class="mrd-himo-skilltag md">md</span>
              </button>
            </div>
          </el-popover>
        </div>
        <div class="mrd-himo-bar-right">
          <button
            type="button"
            class="mrd-himo-send"
            :disabled="!session || sending || !input.trim()"
            @click="send"
          >
            <el-icon :size="15"><Promotion /></el-icon>
            发送
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mrd-himo-composer { display: flex; flex-direction: column; gap: 6px; margin: 10px 12px 12px; padding: 4px; background: #242629; border-radius: 10px; }
.mrd-himo-cfgline { display: flex; align-items: center; gap: 6px; padding: 0 8px; }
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
}
.mrd-himo-input:focus { border-color: #6c5ce7; box-shadow: 0 0 8px rgba(108, 92, 231, 0.25); }
.mrd-himo-bar { display: flex; align-items: center; justify-content: space-between; padding: 6px; }
.mrd-himo-bar-left { display: flex; gap: 8px; }
.mrd-himo-round {
  width: 30px;
  height: 30px;
  border-radius: 50%;
  border: 1px solid #2a3042;
  background: #151821;
  color: #a9b1c3;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: border-color 0.18s ease, color 0.18s ease;
}
.mrd-himo-round:hover:not(:disabled) { border-color: #6c5ce7; color: #cfc7ff; }
.mrd-himo-round:disabled { opacity: 0.4; cursor: not-allowed; }
.mrd-himo-bar-right { display: flex; align-items: center; gap: 10px; }
.mrd-himo-send {
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 6px 14px;
  border: none;
  border-radius: 10px;
  background: linear-gradient(135deg, #6c5ce7, #4d6bfe);
  color: #fff;
  font-size: 12.5px;
  font-family: inherit;
  cursor: pointer;
  transition: opacity 0.18s ease, box-shadow 0.18s ease;
}
.mrd-himo-send:hover:not(:disabled) { box-shadow: 0 0 12px rgba(108, 92, 231, 0.5); }
.mrd-himo-send:disabled { opacity: 0.45; cursor: not-allowed; }
.mrd-himo-llmlist, .mrd-himo-skilllist { display: flex; flex-direction: column; gap: 4px; }
.mrd-himo-llmitem {
  display: flex;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  padding: 6px 10px;
  border: none;
  border-radius: 7px;
  background: none;
  color: #cbd5e1;
  font-size: 12px;
  cursor: pointer;
  text-align: left;
}
.mrd-himo-llmitem:hover { background: rgba(108, 92, 231, 0.12); }
.mrd-himo-llmitem.active { color: #cfc7ff; background: rgba(108, 92, 231, 0.18); }
.mrd-himo-llmcur { font-size: 10px; color: #a78bfa; }
.mrd-himo-skillitem {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 6px 10px;
  border: none;
  border-radius: 7px;
  background: none;
  color: #cbd5e1;
  font-size: 12px;
  cursor: pointer;
  text-align: left;
}
.mrd-himo-skillitem:hover { background: rgba(108, 92, 231, 0.12); }
.mrd-himo-skillitem.selected { background: rgba(108, 92, 231, 0.18); color: #cfc7ff; }
.mrd-himo-skillitem.disabled { opacity: 0.45; cursor: not-allowed; }
.mrd-himo-skillname { flex: 1; min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.mrd-himo-skilltag {
  flex: none;
  font-size: 9.5px;
  padding: 0 5px;
  border-radius: 6px;
  color: #facc15;
  border: 1px solid rgba(250, 204, 21, 0.4);
}
.mrd-himo-skilltag.md { color: #a78bfa; border-color: rgba(167, 139, 250, 0.4); }
.mrd-himo-skill-empty { font-size: 12px; color: #4b5366; text-align: center; padding: 10px; }
</style>
