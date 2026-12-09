<script setup>
// 新增会话配置：会话标题 / LLM（可选，选定后该会话锁定不可切换）/
// 可用 skills（默认全部，script 类按模式置灰）/ 是否必须使用 skills
import { computed, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { fetchSkillEnhances } from "../../api/client.js";
import { useHimo } from "../../stores/himo.js";
import { scriptSkillsAllowed } from "../../utils/himoChannel.js";
import { LLM_MODES } from "../../utils/llm.js";

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  title: { type: String, default: "新增会话" },
});
const emit = defineEmits(["update:modelValue"]);

const himo = useHimo();

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit("update:modelValue", v),
});

const state = ref({ title: "", llmMode: "", mustUseSkills: false, selected: [] });
const skills = ref([]);

// script 技能可用性按「会话生效模式」判定：选定了 LLM 用选定值，否则当前全局
const effMode = computed(() =>
  state.value.llmMode || himo.effectiveMode(himo.activeSession) || "deepseek-proxy"
);

onMounted(async () => {
  try {
    const res = await fetchSkillEnhances();
    if (Array.isArray(res?.skills)) skills.value = res.skills;
  } catch (e) {
    console.error("[Himo] 技能池加载失败", e);
  }
});

watch(visible, (v) => {
  if (v) state.value = { title: "", llmMode: "", mustUseSkills: false, selected: [] };
});

function skillDisabled(s) {
  return !!(s.hasScript && !scriptSkillsAllowed(effMode.value));
}

function toggle(s) {
  if (skillDisabled(s)) {
    ElMessage.info("带脚本的技能仅 llama-server / Strata / Ollama 模式支持");
    return;
  }
  // 单选：再次点击已选技能取消选择
  state.value.selected = state.value.selected.includes(s.id) ? [] : [s.id];
}

// 开启「技能必选」且未选择时：默认选中第一个可选技能
watch(() => state.value.mustUseSkills, (v) => {
  if (!v || state.value.selected.length) return;
  const first = skills.value.find((s) => !skillDisabled(s));
  if (first) state.value.selected = [first.id];
});

function confirm() {
  himo.createSession({
    title: state.value.title.trim() || "新会话",
    skills: state.value.selected,
    mustUseSkills: state.value.mustUseSkills,
    // 显式选定 LLM：会话锁定该设置，聊天中不可切换；留空 = 跟随全局
    mode: state.value.llmMode,
    modeLocked: !!state.value.llmMode,
  });
  visible.value = false;
}
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="title"
    width="420px"
    append-to-body
    :close-on-click-modal="false"
  >
    <div class="mrd-himo-ns">
      <div class="mrd-himo-ns-field">
        <div class="mrd-himo-ns-label">会话标题</div>
        <el-input v-model="state.title" placeholder="例如：故事分镜讨论" maxlength="30" />
      </div>
      <div class="mrd-himo-ns-field">
        <div class="mrd-himo-ns-label">
          LLM 设置
          <span class="mrd-himo-ns-hint">选定后该会话锁定此 LLM（不可在聊天中切换）；默认跟随全局设置</span>
        </div>
        <el-select v-model="state.llmMode" placeholder="跟随全局设置" clearable>
          <el-option
            v-for="m in LLM_MODES"
            :key="m.value"
            :label="m.label"
            :value="m.value"
          />
        </el-select>
      </div>
      <div class="mrd-himo-ns-field">
        <div class="mrd-himo-ns-label">
          可用技能
          <span class="mrd-himo-ns-hint">不选 = 全部可用（带 script 的仅 llama-server / Strata / Ollama 支持）</span>
        </div>
        <div class="mrd-himo-ns-skills">
          <div v-if="!skills.length" class="mrd-himo-ns-empty">技能池为空</div>
          <button
            v-for="s in skills"
            :key="s.id"
            type="button"
            class="mrd-himo-ns-skill"
            :class="{ selected: state.selected.includes(s.id), disabled: skillDisabled(s) }"
            @click="toggle(s)"
          >
            {{ s.name }}
            <span v-if="s.hasScript" class="mrd-himo-ns-tag">script</span>
          </button>
        </div>
      </div>
      <div class="mrd-himo-ns-field row">
        <span>必须使用 skills</span>
        <el-switch v-model="state.mustUseSkills" />
      </div>
      <div v-if="state.mustUseSkills" class="mrd-himo-ns-tip">
        开启后必须选择一个技能才能发送（未选择时自动选中第一个可选技能）
      </div>
    </div>
    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" @click="confirm">创建</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mrd-himo-ns { display: flex; flex-direction: column; gap: 14px; }
.mrd-himo-ns-field.row { display: flex; align-items: center; justify-content: space-between; font-size: 13px; color: #cbd5e1; }
.mrd-himo-ns-label { font-size: 12.5px; color: #9aa3b2; margin-bottom: 6px; }
.mrd-himo-ns-hint { font-size: 11px; color: #4b5366; margin-left: 6px; }
.mrd-himo-ns-skills {
  max-height: 180px;
  overflow: auto;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 8px;
  border: 1px solid #262c3d;
  border-radius: 8px;
  background: #13161f;
}
.mrd-himo-ns-skill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 4px 10px;
  border: 1px solid #2a3042;
  border-radius: 14px;
  background: none;
  color: #9aa3b2;
  font-size: 11.5px;
  cursor: pointer;
  transition: border-color 0.15s ease, color 0.15s ease;
}
.mrd-himo-ns-skill:hover { border-color: #6c5ce7; color: #cfc7ff; }
.mrd-himo-ns-skill.selected { border-color: #6c5ce7; color: #cfc7ff; background: rgba(108, 92, 231, 0.15); }
.mrd-himo-ns-skill.disabled { opacity: 0.45; cursor: not-allowed; }
.mrd-himo-ns-tag {
  font-size: 9.5px;
  padding: 0 4px;
  border-radius: 6px;
  color: #facc15;
  border: 1px solid rgba(250, 204, 21, 0.4);
}
.mrd-himo-ns-empty { width: 100%; text-align: center; color: #4b5366; font-size: 12px; padding: 8px; }
.mrd-himo-ns-tip { font-size: 11px; color: #8a93a6; }
</style>
