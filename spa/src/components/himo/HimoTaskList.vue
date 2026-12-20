<script setup>
// Himo 任务列表（timeline，字体 11px）：输入框上方，任务定义全部由调用方经
// configureImport({ taskList }) 推入（key / label / hint / docs 或 docCategory）。
// - 每个 task 行内技能按钮：按 task.multiple 多选/单选（默认多选；配置阶段从技能文档库解析），
//   执行时所选文档 md 模板按勾选顺序拼成 system 注入该步骤；任务之间互不影响
// - 导入步骤（分镜导入）与生成提示词步骤共用同一 timeline 渲染
// - 收起/展开（Task List x/y）；完成划线；全部完成显示 all tasks completed
// - 发送内容与回复已镜像进会话（回复取自站点正文块，不含思考）
import { computed, ref } from "vue";
import { CaretBottom, CaretRight } from "@element-plus/icons-vue";
import BeatPlanTable from "./BeatPlanTable.vue";
import {
  importConfig, stepState, taskDocs, taskSelectedDocs, selectTaskDoc,
  getTaskDialogueIntensity, setTaskDialogueIntensity,
  runningStep, runError, autoRunning, elapsed, stageText, debugTail, logs,
  lastAttempt, recoveringLast, recoverLastOutput,
  storyboardFailures, retryStoryboard, planPending, openPlanTable,
  writebackMissing, resumeInterrupted,
  canRun, runHint, runStep, runAllSteps, cancelRun, cleanupSessions,
  stepBadge, hhmmss,
  h3Fail, h3FailDecide,
} from "../../utils/importController.js";

const props = defineProps({
  session: { type: Object, default: null },
});

const collapsed = ref(false);

// ---- 步骤：完全来自 configureImport 推入的 taskList ----
const steps = computed(() => (importConfig.taskList || []).map((task) => {
  const st = stepState[task.key] || {};
  return {
    key: task.key,
    label: task.label,
    hint: st.summary || runHint(task) || task.hint || "",
    status: st.status || "idle",
    badge: stepBadge(st),
    canRun: canRun(task) && !autoRunning.value,
    run: () => runStep(task),
    task,
  };
}));
const doneCount = computed(() => steps.value.filter((s) => s.status === "done").length);
const hasInterrupted = computed(() => steps.value.some((s) => s.status === "interrupted"));
const showBatch = computed(() => props.session?.kind === "import");
const canRecoverLast = computed(() =>
  !!lastAttempt.value?.recoverable && !runningStep.value && !autoRunning.value
);

// ---- 每个 task 的技能按钮：按 task.multiple 决定多选/单选（默认多选） ----
function isMultiple(key) {
  const task = (importConfig.taskList || []).find((t) => t?.key === key);
  return task ? task.multiple !== false : true;
}
function docsOf(key) {
  return taskDocs[key] || [];
}
function selectedDocs(key) {
  return Array.isArray(taskSelectedDocs[key]) ? taskSelectedDocs[key] : [];
}
function isSelected(key, id) {
  return selectedDocs(key).map(String).includes(String(id));
}
function skillLabel(key) {
  const ids = selectedDocs(key);
  if (!ids.length) return "技能";
  if (ids.length > 1) return `技能 · ${ids.length}`;
  const doc = docsOf(key).find((d) => String(d.id) === String(ids[0]));
  return doc ? (doc.title || doc.name || doc.id) : "技能";
}
function hasExpandSkill(key) {
  return docsOf(key).some((d) => String(d.title || d.name || d.id || "").includes("分镜扩写") && isSelected(key, d.id));
}
function intensityLabel(v) {
  return v <= 20 ? "极简" : v <= 40 ? "克制" : v <= 60 ? "均衡" : v <= 80 ? "偏多" : "密集";
}
</script>

<template>
  <div v-if="session && (session.kind === 'import' || session.kind === 'generate') && steps.length" class="mrd-himo-tasks">
    <!-- 头部：收起/展开 + Task List x/y + （导入）批量操作 -->
    <div class="mrd-himo-tasks-head">
      <button type="button" class="mrd-himo-tasks-toggle" @click="collapsed = !collapsed">
        <el-icon :size="12">
          <CaretBottom v-if="!collapsed" />
          <CaretRight v-else />
        </el-icon>
        <span class="mrd-himo-tasks-title">Task List {{ doneCount }}/{{ steps.length }}</span>
      </button>
      <div v-if="showBatch" class="mrd-himo-tasks-btns">
        <el-button
          v-if="runningStep || autoRunning"
          class="mrd-himo-task-run"
          size="small"
          type="danger"
          plain
          @click="cancelRun"
        >取消执行</el-button>
        <!-- <el-button size="small" :disabled="!!runningStep || autoRunning" @click="cleanupSessions">清理会话</el-button> -->
        <el-button
          class="mrd-himo-task-run"
          size="small"
          type="danger"
          :disabled="!!runningStep || autoRunning"
          title="依次自动执行全部步骤（步骤间随机等待，模拟人为节奏）"
          @click="runAllSteps"
        >一键导入</el-button>
      </div>
    </div>

    <!-- 刷新后恢复：任务态已还原，但进行中的请求已断开，改为可续跑的中断态 -->
    <el-alert
      v-if="!collapsed && hasInterrupted"
      type="warning"
      :closable="false"
      show-icon
      title="任务在页面刷新时中断"
      class="mrd-himo-tasks-alert"
    >
      <template #default>
        <div class="mrd-himo-task-fail-reason">已恢复步骤、日志与规划表；已成功的批次不会重复生成。</div>
        <div class="mrd-himo-task-fail-actions">
          <el-button
            size="small" type="warning" plain
            :disabled="!!runningStep || autoRunning"
            @click="resumeInterrupted"
          >继续执行</el-button>
        </div>
      </template>
    </el-alert>
    <el-alert
      v-if="!collapsed && writebackMissing"
      type="info"
      :closable="false"
      show-icon
      title="带回目标暂不可用"
      class="mrd-himo-tasks-alert"
    >
      <template #default>
        <div class="mrd-himo-task-fail-reason">请从原主体/镜头卡片重新打开该任务，以启用结果带回。</div>
      </template>
    </el-alert>

    <!-- timeline 步骤（字体 11px；完成划线；每个 task 行内技能文档多选按钮） -->
    <div v-if="!collapsed" class="mrd-himo-timeline">
      <div
        v-for="(st, idx) in steps"
        :key="st.key"
        class="mrd-himo-task"
        :class="{ running: st.status === 'running', done: st.status === 'done', error: st.status === 'error' }"
        :title="st.hint"
      >
        <div class="mrd-himo-task-dot">
          <span :class="st.badge.cls"></span>
        </div>
        <span class="mrd-himo-task-body">
          <span class="mrd-himo-task-label" :class="{ striked: st.status === 'done' }">{{ st.label }}</span>
          <span class="mrd-himo-task-sub" :class="{ striked: st.status === 'done' }">{{ st.hint }}</span>
        </span>
        <template v-if="st.canRun && st.status !== 'done'">
          <!-- 技能按钮：multiple=false 时单选，其余多选；分镜规划由内置文档驱动，不展示技能按钮 -->
          <el-dropdown v-if="st.key !== 'plan' && ['idle', 'error'].includes(st.status)" trigger="click" popper-class="mrd-himo-pop mrd-himo-pop-skill">
            <el-button
              class="mrd-himo-task-run"
              :title="isMultiple(st.key) ? '选择本任务技能文档（可多选，按顺序注入）' : '选择本任务技能文档（单选）'"
              link
            >
              <span>{{ skillLabel(st.key) }}<el-icon><CaretBottom /></el-icon></span>
            </el-button>
            <template #dropdown>
              <el-dropdown-menu class="mrd-himo-ddmenu">
                <div class="mrd-himo-skill-multi" @click.stop>
                  <div v-if="!docsOf(st.key).length" class="mrd-himo-skill-empty">该任务暂无可选技能文档</div>
                  <label v-for="d in docsOf(st.key)" :key="d.id" class="mrd-himo-doc-row">
                    <input
                      :type="isMultiple(st.key) ? 'checkbox' : 'radio'"
                      :name="`task-doc-${st.key}`"
                      :checked="isSelected(st.key, d.id)"
                      @change="selectTaskDoc(st.key, d.id)"
                    />
                    <span>{{ d.title || d.name || d.id }}</span>
                  </label>
                  <div
                    v-if="st.key === 'storyboard' && hasExpandSkill(st.key)"
                    class="mrd-himo-dialogue-setting"
                    @click.stop
                  >
                    <div class="mrd-himo-dialogue-head">
                      <span>对话强度</span>
                      <span>{{ getTaskDialogueIntensity(st.key) }} · {{ intensityLabel(getTaskDialogueIntensity(st.key)) }}</span>
                    </div>
                    <el-slider
                      :model-value="getTaskDialogueIntensity(st.key)"
                      :min="0" :max="100" :step="5"
                      @input="(v) => setTaskDialogueIntensity(st.key, v)"
                      @change="(v) => setTaskDialogueIntensity(st.key, v)"
                    />
                  </div>
                </div>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <!-- <span class="mrd-himo-task-badge" :class="st.badge.cls">{{ st.badge.text }}</span> -->
          <el-button type="primary" link class="mrd-himo-task-run" :loading="st.status === 'running'" :disabled="!st.canRun" @click="st.run()">执行</el-button>
        </template>
        <!-- 规划已生成但尚未确认：plan 步骤完成后 status=done，必须放在上面的 v-if 之外 -->
        <el-button
          v-if="st.key === 'plan' && planPending && !runningStep && !autoRunning"
          type="warning" link class="mrd-himo-task-run"
          title="重新打开规划表微调并确认（稍后再说后可从这里继续）"
          @click="openPlanTable"
        >处理规划表</el-button>
      </div>
    </div>

    <!-- 导入：用时 / 阶段 / 错误 / 日志 -->
    <template v-if="showBatch && !collapsed">
      <div v-if="runningStep" class="mrd-himo-tasks-elapsed">
        已用时 {{ elapsed }}s<template v-if="stageText"> · {{ stageText }}</template>
      </div>
      <el-alert v-if="runError" type="error" :closable="false" show-icon :title="runError" class="mrd-himo-tasks-alert">
        <template #default>
          <div v-if="canRecoverLast" class="mrd-himo-task-fail-actions">
            <el-button
              size="small" type="primary" plain
              :loading="recoveringLast"
              title="站点可能已产出回复：只读取最后一次回复并续跑，不重复发送已产出内容"
              @click="recoverLastOutput"
            >获取回复并重试</el-button>
          </div>
        </template>
      </el-alert>
      <el-alert
        v-if="storyboardFailures.length && !runError"
        type="warning"
        :closable="false"
        show-icon
        class="mrd-himo-tasks-alert"
        title="分镜部分批次失败，其余已写入导演台"
      >
        <template #default>
          <div class="mrd-himo-task-fail-reason">
            失败批次：{{ storyboardFailures.map((f) => f.label || f.batch_index).join('、') }}
          </div>
          <div class="mrd-himo-task-fail-actions">
            <el-button
              size="small" type="warning" plain
              :disabled="!!runningStep || autoRunning"
              @click="retryStoryboard"
            >重试失败批次（{{ storyboardFailures.length }}）</el-button>
          </div>
        </template>
      </el-alert>
      <details v-if="logs.length" class="mrd-himo-tasks-log">
        <summary>执行日志（{{ logs.length }} 条，已同步到对话）</summary>
        <div class="mrd-himo-tasks-logbody">
          <div v-for="(l, i) in logs" :key="i" class="mrd-himo-tasks-logline" :class="`lv-${l.level}`">
            <span class="mrd-himo-tasks-logtime">{{ l.time }}</span>
            <span class="mrd-himo-tasks-logmsg">{{ l.msg }}</span>
            <el-button
              v-if="l.level === 'error' && canRecoverLast && l.msg === lastAttempt.error"
              class="mrd-himo-task-recover"
              size="small"
              link
              type="primary"
              :loading="recoveringLast"
              title="站点已有输出时，只读取最后一次回复并解析，不重新发送请求"
              @click="recoverLastOutput"
            >获取最后一次输出</el-button>
          </div>
        </div>
      </details>
      <details v-if="debugTail.length" class="mrd-himo-tasks-log">
        <summary>后台事件流水（最近 {{ debugTail.length }} 条）</summary>
        <div class="mrd-himo-tasks-logbody">
          <div v-for="(e, i) in debugTail" :key="i" class="mrd-himo-tasks-logline">
            <span class="mrd-himo-tasks-logtime">{{ hhmmss(e.at) }}</span>
            <span class="mrd-himo-tasks-logmsg">{{ e.kind }}：{{ e.detail }}</span>
          </div>
        </div>
      </details>
    </template>

    <!-- 生成任务错误 / H3 单镜失败：内联决策，不再弹窗 -->
    <el-alert
      v-if="!collapsed && (h3Fail.info || (session.kind === 'generate' && runError))"
      type="error"
      :closable="false"
      show-icon
      :title="h3Fail.info ? `镜头 ${h3Fail.info.shotIndex}/${h3Fail.info.total} 处理失败` : runError"
      class="mrd-himo-tasks-alert"
    >
      <template v-if="h3Fail.info">
        <div class="mrd-himo-task-fail-reason">{{ h3Fail.info.reason }}</div>
        <div class="mrd-himo-task-fail-actions">
          <el-button size="small" @click="h3FailDecide('skip')">跳过</el-button>
          <el-button size="small" type="success" plain @click="h3FailDecide('pull')">拉取最后回复</el-button>
          <el-button size="small" type="warning" plain @click="h3FailDecide('retry')">重试</el-button>
        </div>
      </template>
    </el-alert>
    <BeatPlanTable />
  </div>
</template>

<style scoped>
.mrd-himo-tasks {
  flex: none;
  margin: 0 12px 8px;
  padding: 8px 10px;
  border: 1px solid #262c3d;
  border-radius: 10px;
  background: #13161f;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.mrd-himo-tasks-head { display: flex; align-items: center; gap: 8px; }
.mrd-himo-tasks-toggle {
  display: flex;
  align-items: center;
  gap: 5px;
  border: none;
  background: none;
  padding: 0;
  cursor: pointer;
  color: #a78bfa;
  font-family: inherit;
}
.mrd-himo-tasks-title { font-size: 11px; font-weight: 600; }
.mrd-himo-tasks-btns { display: flex; align-items: center; gap: 6px; margin-left: auto; }
.mrd-himo-timeline { display: flex; flex-direction: column; gap: 0; }
.mrd-himo-task {
  position: relative;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 5px 8px 5px 1px;
  font-size: 11px;
}
.mrd-himo-task::before {
  content: "";
  position: absolute;
  left: 12px;
  top: 0;
  bottom: 0;
  width: 1px;
  background: #2a3042;
}
.mrd-himo-task:first-child::before { top: 50%; }
.mrd-himo-task:last-child::before { bottom: 50%; }
.mrd-himo-task:hover { background: rgba(108, 92, 231, 0.06); }
.mrd-himo-task.running { background: rgba(108, 92, 231, 0.08); }
@keyframes breathe {
  0% {
      opacity: 0.4; /* 初始透明度 */
      box-shadow: 0 0 3px #0da358;
  }
  50% {
      opacity: 1; /* 最大透明度 */
      box-shadow: 0 0 8px #0da358;
  }
  100% {
      opacity: 0.4; /* 恢复初始透明度 */
      box-shadow: 0 0 3px #0da358;
  }
}
.mrd-himo-task-dot {
  padding: 4px;
  background: #151821;
  display: flex;
  z-index: 1;
}
.mrd-himo-task-dot span {
  position: relative;
  flex: none;
  width: 13px;
  height: 13px;
  border-radius: 50%;
  border: 1px solid #464b5a;
  background: #151821;
}
.mrd-himo-task-dot span.running { border-color: #0da358; background: #0da358; box-shadow: 0 0 6px rgba(108, 92, 231, 0.7); animation: breathe 2s ease-in-out infinite; }
.mrd-himo-task-dot span.done::after, .mrd-himo-task-dot span.synced::after {
  content: "✔";
  font-size: 12px;
  position: absolute;
  color: #464b5a;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
}
.mrd-himo-task-dot span.error { border-color: #f87171; }
.mrd-himo-task-dot span.error::after {
  content: "✖";
  position: absolute;
  font-size: 12px;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  color: #f87171;
}
.mrd-himo-task-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
  cursor: pointer;
}
.mrd-himo-task-label {
  font-size: 11px;
  font-weight: 600;
  color: #edeff5;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mrd-himo-task-label.striked { text-decoration: line-through; color: #6b7488; }
.mrd-himo-task-sub {
  font-size: 10.5px;
  color: #6d768b;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mrd-himo-task-sub.striked { text-decoration: line-through; color: #6b7488; }
.mrd-himo-task-skill { flex: none; max-width: 160px; }
.mrd-himo-task-badge {
  flex: none;
  padding: 1px 8px;
  border-radius: 9px;
  font-size: 10px;
  border: 1px solid #2a3042;
  color: #6b7488;
}
.mrd-himo-task-badge.running { color: #a78bfa; border-color: rgba(167, 139, 250, 0.5); background: rgba(167, 139, 250, 0.1); }
.mrd-himo-task-badge.done { color: #4ade80; border-color: rgba(74, 222, 128, 0.4); background: rgba(74, 222, 128, 0.08); }
.mrd-himo-task-badge.synced { color: #4ade80; border-color: #4ade80; background: rgba(74, 222, 128, 0.14); }
.mrd-himo-task-badge.error { color: #f87171; border-color: rgba(248, 113, 113, 0.4); background: rgba(248, 113, 113, 0.08); }
.mrd-himo-task-run { font-size: 10.5px; }
.mrd-himo-tasks-alldone {
  font-size: 11px;
  color: #4ade80;
  text-align: center;
  padding: 4px 0;
  border-top: 1px dashed rgba(74, 222, 128, 0.3);
}
.mrd-himo-tasks-elapsed { font-size: 11px; color: #6b7488; }
.mrd-himo-tasks-alert { border-radius: 8px; }
.mrd-himo-task-fail-reason { font-size: 11px; line-height: 1.5; word-break: break-all; }
.mrd-himo-task-fail-actions { display: flex; gap: 6px; margin-top: 8px; }
.mrd-himo-tasks-log {
  border: 1px solid #222736;
  border-radius: 8px;
  background: #10131b;
  font-family: "Cascadia Mono", Consolas, "Courier New", monospace;
  font-size: 11px;
}
.mrd-himo-tasks-log > summary {
  cursor: pointer;
  padding: 5px 9px;
  color: #8b93a7;
  user-select: none;
  font-family: inherit;
}
.mrd-himo-tasks-logbody { max-height: 140px; overflow: auto; padding: 0 9px 6px; }
.mrd-himo-tasks-logline { display: flex; gap: 8px; line-height: 1.55; }
.mrd-himo-tasks-logtime { flex: none; color: #4b5366; }
.mrd-himo-tasks-logmsg { color: #9aa3b2; word-break: break-all; flex: 1; }
.mrd-himo-task-recover { flex: none; margin-left: auto; font-size: 11px; height: auto; padding: 0; }
.lv-success .mrd-himo-tasks-logmsg { color: #4ade80; }
.lv-warn .mrd-himo-tasks-logmsg { color: #facc15; }
.lv-error .mrd-himo-tasks-logmsg { color: #f87171; }
.mrd-himo-tasks-h3block { margin-top: 10px; }
.mrd-himo-tasks-h3label { font-size: 12px; color: #8b93a7; margin-bottom: 4px; }
.mrd-himo-tasks-h3pre {
  margin: 0;
  max-height: 180px;
  overflow: auto;
  padding: 8px 10px;
  border-radius: 6px;
  background: rgba(127, 127, 127, 0.08);
  white-space: pre-wrap;
  word-break: break-word;
  font-family: "JetBrains Mono", Consolas, "Courier New", monospace;
  font-size: 11px;
  line-height: 1.55;
}
</style>

<style>
/* el-dropdown teleport 到 body：技能文档多选面板需全局样式 */
.mrd-himo-pop-skill .mrd-himo-ddmenu { padding: 6px 8px; min-width: 220px; max-width: 320px; }
.mrd-himo-skill-multi { display: flex; flex-direction: column; gap: 4px; max-height: 240px; overflow: auto; }
.mrd-himo-skill-empty { font-size: 11px; color: #6b7488; padding: 4px 2px; }
.mrd-himo-doc-row {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: #cbd5e1;
  padding: 3px 4px;
  border-radius: 4px;
  cursor: pointer;
}
.mrd-himo-doc-row:hover { background: rgba(108, 92, 231, 0.12); }
.mrd-himo-doc-row input { accent-color: #6c5ce7; margin: 0; }
.mrd-himo-dialogue-setting { min-width: 220px; padding: 6px 8px 2px; border-top: 1px solid rgba(148, 163, 184, 0.18); }
.mrd-himo-dialogue-head { display: flex; justify-content: space-between; font-size: 11px; color: #cbd5e1; margin-bottom: 2px; }
.mrd-himo-dialogue-head span:last-child { color: #a5b4fc; }
</style>
