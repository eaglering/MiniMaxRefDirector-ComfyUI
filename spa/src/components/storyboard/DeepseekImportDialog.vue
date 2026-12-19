<script setup>
// 分镜导入入口弹窗（阶段一）：选站点会话或填故事正文。
// 「下一步」dropdown 选择 LLM 后 → 配置 importController（步骤执行逻辑全局单例）、
// 绑定 Himo 导入会话（kind="import"，LLM 锁定为所选模式），打开 Himo 聊天抽屉——
// 步骤任务列表现展示在聊天输入框上方（HimoTaskList），能力与原逐步执行一致。
// 阶段一：选择桥接站点会话 —— 三站统一会话列表（后端 /spa/webchat/sessions：
//   DeepSeek 站内 API；豆包/千问扫描页面侧栏）；侧栏扫描失败时可手动粘贴
//   会话链接 / ID 兜底（可留空，导入时自动新建大纲会话）。
//   另支持「故事正文」模式：正文保存在本地并建立故事索引，后续步骤按引用读取。
import { computed, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useWorkspace } from "../../stores/workspace.js";
import {
  PROXY_SITES,
  SITE_LABELS,
  setCdpEndpoint,
  deepseekDiag,
  deepseekListSessions,
  webchatSessionContent,
  LLM_MODES,
} from "../../utils/llm.js";
import { configureImport } from "../../utils/importController.js";
import { IMPORT_STEPS } from "../../utils/deepseekImport.js";

const props = defineProps({
  modelValue: { type: Boolean, default: false },
});
const emit = defineEmits(["update:modelValue", "sync"]);

const ws = useWorkspace();
const cdpEndpoint = computed(() => (ws.llm.cdp_endpoint || "").trim());

// ---- 站点判定：跟随全局 LLM 设置（LLM 在「下一步」dropdown 中选择） ----
const site = computed(() => PROXY_SITES[ws.llm.mode] || "");
const siteLabel = computed(() => SITE_LABELS[site.value] || site.value || "");
const isBridgeSite = computed(() => !!site.value);
// 本地引擎（llama-server / Strata）没有站点会话，入口走「故事正文」流程
const isLocalEngine = computed(() => ["llama-server", "strata"].includes(ws.llm.mode));

// ---- 会话选择 ----
const sessions = ref([]);
const loading = ref(false);
const loadError = ref("");
const keyword = ref("");
const selectedId = ref("");
// 手动兜底：粘贴会话链接（如 https://www.doubao.com/chat/xxx）或会话 ID
const manualInput = ref("");
const manualId = computed(() => {
  const raw = String(manualInput.value || "").trim();
  if (!raw) return "";
  const m = raw.match(/\/chat\/([0-9A-Za-z_-]+)/i) || raw.match(/\/a\/chat\/s\/([0-9A-Za-z_-]+)/i);
  if (m) return m[1];
  // 允许直接粘贴纯 ID
  return /^[0-9A-Za-z_-]{6,}$/.test(raw) ? raw : "";
});

// 故事正文模式：粘贴 / 读取整本书并建立本地故事索引；填了正文时会话选择被忽略。
const storyText = ref("");;
const sceneStyleOverview = ref("");
const compactImport = ref(true);
const chunkSize = ref(4000);
// 过程推演扩写后单镜 prompt 约 1125 字（15s）+ 首尾帧 ≈ 2600 tokens/镜；
// 每批 3 镜约 8000 tokens；默认 32768 为长镜头与其它步骤留足兜底，避免 JSON 截断。
const shotsPerBatch = ref(3);
const maxTokens = ref(32768);
const CHUNK_OPTIONS = [1500, 3000, 4000, 6000, 8000];
const SHOT_BATCH_OPTIONS = [1, 2, 3, 4];
const MAX_TOKEN_OPTIONS = [8192, 16384, 32768];
const storyFileRef = ref(null);
const storyChunkCount = computed(() => {
  const t = storyText.value.trim();
  return t ? Math.max(1, Math.ceil(t.length / Number(chunkSize.value || 4000))) : 0;
});

function onStoryFile(e) {
  const f = e.target.files && e.target.files[0];
  if (!f) return;
  const reader = new FileReader();
  reader.onload = () => {
    storyText.value = String(reader.result || "").replace(/\r\n/g, "\n").trim();
    ElMessage.success(`已读取「${f.name}」（${storyText.value.length} 字）`);
  };
  reader.onerror = () => ElMessage.error("文件读取失败，请改用粘贴方式");
  reader.readAsText(f, "utf-8");
  e.target.value = "";
}

const filtered = computed(() => {
  const k = keyword.value.trim().toLowerCase();
  if (!k) return sessions.value;
  return sessions.value.filter((s) => (s.title || "").toLowerCase().includes(k));
});

async function loadSessions() {
  if (!isBridgeSite.value) return;
  setCdpEndpoint(cdpEndpoint.value);
  loading.value = true;
  loadError.value = "";
  try {
    sessions.value = await deepseekListSessions("", site.value, cdpEndpoint.value);
  } catch (e) {
    // 失败时同步清空残留列表：上次加载的结果不代表当前真实状态（如会话已被
    // 用户在站点里删光），保留会误导选择；错误提示由 loadError 呈现
    sessions.value = [];
    loadError.value = e.message || String(e);
  } finally {
    loading.value = false;
  }
}

// 页面自检：CDP 连接状态 + 站点标签页里输入框/发送按钮是否可定位（DOM 改版排查）
const diagLoading = ref(false);
async function runDiag() {
  if (!isBridgeSite.value) {
    ElMessage.warning("当前所选 LLM 不支持网页桥接导入");
    return;
  }
  diagLoading.value = true;
  try {
    const d = await deepseekDiag("", cdpEndpoint.value);
    const lines = [];
    if (!d.connected) {
      lines.push(`CDP 连接：未连接${d.error ? `<br/>原因：${d.error}` : ""}`);
    } else {
      const entry = (d.sites || []).find((s) => s.id === site.value) || {};
      lines.push(`CDP 连接：已连接（${d.endpoint}）`);
      lines.push(`${siteLabel.value} 标签页：${entry.tabs ?? 0} 个`);
      const probes = entry.probes || [];
      if (!probes.length) {
        lines.push("该站点暂无打开的标签页（请先在调试 Chrome 中打开并登录站点网页）");
      }
      for (const p of probes) {
        if (p.error) {
          lines.push(`标签页探针失败：${p.error}`);
          continue;
        }
        lines.push(
          `页面：${(p.url || "").slice(0, 60)}<br/>` +
          `输入框：${p.inputFound ? `已找到（${p.inputKind || "?"}）` : "未找到"} · ` +
          `发送按钮：${p.sendButtonFound ? "已找到" : "未找到"} · ` +
          `回复区文本块：${p.assistantBlocks ?? 0} 个`
        );
        if (p.inputCandidates && p.inputCandidates.length) {
          lines.push(
            "输入框候选：" +
              p.inputCandidates
                .map((c) => `${c.tag}#${c.id || "-"}(${c.size})`)
                .join("、")
          );
        }
      }
    }
    await ElMessageBox.alert(lines.join("<br/>"), `${siteLabel.value} 页面自检`, {
      dangerouslyUseHTMLString: true,
      confirmButtonText: "知道了",
    });
  } catch (e) {
    ElMessage.error(e.message || String(e));
  } finally {
    diagLoading.value = false;
  }
}

// 任务列表由入口推入 configureImport（key / label / hint / 可选技能文档）。
// docs 为技能文档标题，由控制器在配置阶段从技能文档库解析为可选项。
// storyboard 同时提供「分镜设计 + 分镜扩写」，可在任务行技能按钮中多选叠加。
const TASK_DOC_TITLES = {
  outline: ["故事大纲提取"],
  storyboard: ["分镜设计", "分镜扩写"],
  subjects: ["主体设定（外貌/服装/道具一致性）"],
  firstframe: ["通用生图提示词（写实/风格化）"],
  audio: ["音频设计指南（配音 / 音效 / 音乐）"],
};
function buildTaskList() {
  // 「故事导入」由 importController 在提示词非空时自动完成并插入「提示词导入」
  // 完成态任务，这里只推送原始步骤定义（大纲步骤会被控制器自动移除）
  return IMPORT_STEPS.map((s) => ({ ...s, docs: TASK_DOC_TITLES[s.key] || [] }));
}

// 下一步（dropdown 选择 LLM 后新建 Himo 导入对话，LLM 锁定不可变更）：
// proxy 且选定了会话且未填正文 → 先拉取整个会话内容（走故事正文流程）
const pulling = ref(false);
const canGoRun = computed(() => isBridgeSite.value || !!storyText.value.trim());
async function goRun(mode) {
  if (!canGoRun.value || pulling.value) return;
  const selMode = typeof mode === "string" ? mode : "";
  if (isBridgeSite.value && !storyText.value.trim()) {
    const cid = selectedId.value || manualId.value;
    if (cid) {
      pulling.value = true;
      try {
        const r = await webchatSessionContent({
          site: site.value,
          chatId: cid,
          cdpEndpoint: cdpEndpoint.value,
        });
        if (!r.ok || !r.content.trim()) {
          throw new Error(r.error || "未能读取到会话内容");
        }
        storyText.value = r.content.trim();
        ElMessage.success(`已拉取会话内容（${storyText.value.length} 字），将按故事正文流程导入`);
      } catch (e) {
        try {
          await ElMessageBox.confirm(
            `拉取会话内容失败：${e.message || e}。仍要继续？（可稍后在故事正文框手动粘贴内容）`,
            "拉取失败",
            { type: "warning", confirmButtonText: "继续", cancelButtonText: "返回" }
          );
        } catch {
          return;
        }
      } finally {
        pulling.value = false;
      }
    }
  }
  // 场景与风格概述固定到 workspace，并随导入配置传给扩写 / 分镜设计
  ws.sceneStyleOverview = String(sceneStyleOverview.value || "").trim();
  ws.markDirty();
  await ws.saveNow().catch(() => {});
  // 配置导入控制器（站点 / LLM 快照 / 所选会话 / 故事正文）
  const effMode = selMode || ws.llm.mode;
  configureImport({
    site: site.value,
    mode: effMode,
    llm: { ...ws.llm, mode: effMode },
    sessionId: selectedId.value || manualId.value,
    prompt: storyText.value,
    sceneStyleOverview: ws.sceneStyleOverview,
    cdpEndpoint: cdpEndpoint.value,
    taskList: buildTaskList(),
    useGlobalPrompt: false,
    compactImport: compactImport.value,
    chunkSize: Number(chunkSize.value || 4000),
    maxShotsPerBatch: Number(shotsPerBatch.value || 6),
    maxTokens: Number(maxTokens.value || 8192),
  });
  emit("update:modelValue", false);
}

function relTime(ts) {
  if (!ts) return "";
  const t = typeof ts === "number" ? (ts < 1e12 ? ts * 1000 : ts) : Date.parse(ts);
  if (!t || isNaN(t)) return "";
  const diff = Date.now() - t;
  const m = Math.floor(diff / 60000);
  if (m < 1) return "刚刚";
  if (m < 60) return `${m} 分钟前`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} 小时前`;
  const d = Math.floor(h / 24);
  if (d < 30) return `${d} 天前`;
  return new Date(t).toLocaleDateString();
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      selectedId.value = "";
      keyword.value = "";
      manualInput.value = "";
      storyText.value = "";
      sceneStyleOverview.value = ws.sceneStyleOverview || "";
      sessions.value = [];
      loadError.value = "";
      if (isBridgeSite.value) loadSessions();
    }
  }
);

function close() {
  emit("update:modelValue", false);
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="isBridgeSite ? `${siteLabel} 导入 · 选择会话` : `${isLocalEngine ? 'LLM' : (siteLabel || '分镜')} 导入 · 故事正文`"
    :width="isBridgeSite ? 1040 : 560"
    append-to-body
    :close-on-click-modal="false"
    class="mrd-dsi-dialog"
    @update:model-value="v => (v ? null : close())"
  >
    <div class="mrd-dsi-select">
      <div class="mrd-dsi-select" :class="{ 'mrd-dsi-cols': isBridgeSite }">
        <!-- 左列：选择会话（仅 web-proxy） -->
        <div v-if="isBridgeSite" class="mrd-dsi-col-left">
          <div class="mrd-dsi-toolbar">
            <el-input v-model="keyword" placeholder="搜索会话标题…" clearable :prefix-icon="'Search'" class="mrd-dsi-search" />
            <el-button :icon="'Refresh'" :loading="loading" @click="loadSessions">刷新</el-button>
          </div>

          <el-alert
            v-if="loadError"
            type="error"
            :closable="false"
            show-icon
            :title="loadError"
            class="mrd-dsi-alert"
          />
          <el-alert
            v-else
            type="info"
            :closable="false"
            show-icon
            class="mrd-dsi-alert"
            title="选择包含你创作构想的会话，或直接在右侧粘贴故事正文。第一步为「分镜规划」，由智能体分析故事并生成可微调的规划表，随后再逐批设计分镜。建议控制导入频率。"
          />

          <!-- 三站统一会话列表（后端拉取：DeepSeek 站内 API；豆包/千问扫描侧栏） -->
          <div class="mrd-dsi-list">
            <template v-if="loading">
              <div v-for="i in 6" :key="i" class="mrd-dsi-skeleton" />
            </template>
            <template v-else-if="filtered.length">
              <button
                v-for="s in filtered"
                :key="s.id"
                type="button"
                class="mrd-dsi-session"
                :class="{ selected: s.id === selectedId }"
                @click="selectedId = s.id"
              >
                <span class="mrd-dsi-session-title">{{ s.title || "（无标题会话）" }}</span>
                <span class="mrd-dsi-session-time">{{ relTime(s.updatedAt) }}</span>
              </button>
            </template>
            <el-empty v-else :description="loadError ? '会话列表加载失败' : '没有匹配的会话'" :image-size="72" />
          </div>

          <!-- 手动兜底：列表为空或扫描失败时粘贴会话链接 / ID -->
          <div class="mrd-dsi-manual">
            <el-input
              v-model="manualInput"
              :placeholder="`或手动粘贴 ${siteLabel} 会话链接 / ID（可选，留空且未选列表 = 自动新建会话）`"
              clearable
            />
            <div v-if="manualInput && !manualId" class="mrd-dsi-manual-err">
              无法从输入中识别会话 ID：请粘贴形如 /chat/&lt;id&gt; 的链接或直接填会话 ID
            </div>
          </div>
        </div>

        <!-- 右列：故事正文（web-proxy 时与左列并排；非 proxy 时独占整行） -->
        <div class="mrd-dsi-col-right">
          <el-alert
            v-if="!isBridgeSite"
            type="info"
            :closable="false"
            show-icon
            title="当前选择服务端 LLM 模式（llama-server / Strata / API / Ollama）：在下方粘贴或读入故事正文，导入后由「分镜规划」分析并逐批设计分镜。"
            class="mrd-dsi-alert"
          />
          <!-- 故事正文模式：正文保存在本地并按步骤构建最小上下文包 -->
          <div class="mrd-dsi-story">
            <div class="mrd-dsi-style-block">
              <div class="mrd-dsi-story-head">
                <span class="mrd-dsi-story-title">场景与风格概述（可选，固定全片视觉基调）</span>
                <span class="mrd-dsi-story-hint">仅约束扩写与分镜设计的场景风格；不会写入故事正文、台词或旁白。</span>
              </div>
              <el-input
                v-model="sceneStyleOverview"
                type="textarea"
                size="small"
                :rows="3"
                placeholder="影视级 3D 写实 CG，UE5 渲染，电影景深，柔和环境光影，细腻材质，画面内无任何文字、标识、标语；风格统一，冷紫法则之力、圣光金、暗影暗红、森林青绿配色体系；优先人物面部特写，大场面远景作为衬托，杜绝过度浮夸特效。"
              />
            </div>
            <div class="mrd-dsi-story-head">
              <span class="mrd-dsi-story-title">故事正文{{ isBridgeSite ? "（可选）" : "（必填）" }}</span>
              <span class="mrd-dsi-story-hint">
                {{ isBridgeSite
                  ? "填入后建立本地故事索引，分镜规划 / 设计 / 主体 / 音频 / H3 按引用读取原文片段；不填正文时仍从所选会话拉取全文。"
                  : "服务端 LLM 模式：正文保存在本地，后续步骤按最小上下文包调用模型。" }}
              </span>
            </div>
            <el-input
              v-model="storyText"
              type="textarea"
              size="small"
              :rows="16"
              :placeholder="`粘贴整本故事书全文，或点下方按钮读取 txt / md 文件…`"
            />
            <div class="mrd-dsi-story-actions">
              <input
                ref="storyFileRef"
                type="file"
                accept=".txt,.md,.markdown,text/plain"
                style="display: none"
                @change="onStoryFile"
              />
              <div class="mrd-dsi-story-bar">
                <el-button size="small" @click="storyFileRef?.click()">读取 txt / md</el-button>
                <el-button v-if="storyText" size="small" text type="danger" @click="storyText = ''">清空</el-button>
                <span class="mrd-dsi-story-meta" title="策略3：分镜数与分批由智能体规划，无需手选">分镜数/分批：智能体自动规划</span>
                <el-select v-model="maxTokens" size="small" class="mrd-dsi-story-control" title="单次输出上限（仅服务端 LLM 生效）">
                  <el-option v-for="n in MAX_TOKEN_OPTIONS" :key="n" :value="n" :label="`${n} tokens`" />
                </el-select>
              </div>
              <div class="mrd-dsi-story-meta">
                {{ storyText.length }} 字<template v-if="storyChunkCount"> · 预计索引 {{ storyChunkCount }} 片</template>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="mrd-dsi-footer">
        <el-button v-if="isBridgeSite" class="mrd-dsi-diag" :loading="diagLoading" @click="runDiag">页面自检</el-button>
        <el-button @click="close">取消</el-button>
        <!-- 下一步：dropdown 选择 LLM（选定后新建 Himo 导入对话并锁定该 LLM） -->
        <el-dropdown split-button type="primary" trigger="click" :disabled="!canGoRun || pulling" @click="goRun()" @command="goRun">
          <span>下一步</span>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item
                v-for="m in LLM_MODES"
                :key="m.value"
                :command="m.value"
                divided
              >{{ m.label }}</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>
    </div>
  </el-dialog>
</template>

<style scoped>
.mrd-dsi-select { display: flex; flex-direction: column; gap: 12px; }
.mrd-dsi-select.mrd-dsi-cols { flex-direction: row; align-items: stretch; gap: 14px; }
.mrd-dsi-col-left, .mrd-dsi-col-right { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.mrd-dsi-cols .mrd-dsi-col-left { flex: 0 0 44%; }
.mrd-dsi-cols .mrd-dsi-col-right { flex: 1 1 56%; }
.mrd-dsi-cols .mrd-dsi-story { flex: 1; }
.mrd-dsi-toolbar { display: flex; gap: 8px; }
.mrd-dsi-search { flex: 1; }
.mrd-dsi-alert { border-radius: 8px; }
.mrd-dsi-manual { display: flex; flex-direction: column; gap: 6px; }
.mrd-dsi-manual-err { font-size: 11px; color: #f87171; }
.mrd-dsi-story {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px;
  border: 1px dashed #2c3242;
  border-radius: 10px;
  background: #13161f;
}
.mrd-dsi-story-head { display: flex; flex-direction: column; gap: 2px; padding-top: 8px; border-top: 1px dashed #2c3242; }
.mrd-dsi-story-title { font-size: 12px; font-weight: 600; color: #cbd5e1; }
.mrd-dsi-story-hint { font-size: 11px; color: #8a93a6; line-height: 1.5; }
.mrd-dsi-style-block { display: flex; flex-direction: column; gap: 6px; }
.mrd-dsi-story-actions { display: flex; flex-direction: column; gap: 8px; }
.mrd-dsi-story-control { width: 104px; }
.mrd-dsi-story-bar { display: flex; align-items: center; gap: 8px; }
.mrd-dsi-story-meta { font-size: 11px; color: #8a93a6; margin-left: auto; }
.mrd-dsi-list {
  max-height: 320px;
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 4px;
  border: 1px solid #222736;
  border-radius: 10px;
  background: #151821;
}
.mrd-dsi-skeleton {
  height: 44px;
  border-radius: 8px;
  background: linear-gradient(90deg, #1a1e29 25%, #232838 50%, #1a1e29 75%);
  background-size: 200% 100%;
  animation: mrd-dsi-shimmer 1.2s infinite;
}
@keyframes mrd-dsi-shimmer {
  0% { background-position: 200% 0; }
  100% { background-position: -200% 0; }
}
.mrd-dsi-session {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  text-align: left;
  padding: 10px 12px;
  border: 1px solid transparent;
  border-radius: 8px;
  background: none;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease, transform 0.15s ease;
}
.mrd-dsi-session:hover { background: rgba(108, 92, 231, 0.08); transform: translateX(2px); }
.mrd-dsi-session.selected {
  border-color: #6c5ce7;
  background: rgba(108, 92, 231, 0.12);
  box-shadow: 0 0 0 1px rgba(108, 92, 231, 0.45);
}
.mrd-dsi-session-title {
  flex: 1;
  min-width: 0;
  font-size: 12.5px;
  color: #e8eaf0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.mrd-dsi-session.selected .mrd-dsi-session-title { color: #fff; }
.mrd-dsi-session-time { flex: none; font-size: 11px; color: #6b7488; }
.mrd-dsi-footer { display: flex; justify-content: flex-end; gap: 8px; }
.mrd-dsi-diag { margin-right: auto; }
</style>
