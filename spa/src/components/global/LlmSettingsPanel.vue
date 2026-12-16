<script setup>
// 全局参数 · LLM 设置面板（自 GlobalParams 迁移 + 豆包/千问网页桥接模式）
// 桥接三模式共用 CDP 端点配置：后端 Playwright（lib/webchat_cdp.py）附加用户
// 真实 Chrome（--remote-debugging-port=9222），不再依赖浏览器扩展。
import { computed, onMounted, onUnmounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { useWorkspace } from "../../stores/workspace.js";
import { fetchLlmFiles, fetchConfig, saveConfig } from "../../api/client.js";
import {
  setCdpEndpoint,
  webchatListBrowsers,
  webchatLaunch,
  webchatTestConnection,
  llamaServerStart,
  llamaServerStop,
  llamaServerStatus,
  llamaServerLog,
  strataServerStart,
  strataServerStop,
  strataServerStatus,
  strataServerLog,
  ollamaServerStart,
  ollamaServerStop,
  ollamaServerStatus,
  ollamaServerLog,
  stopAllServices,
  LLM_MODES,
} from "../../utils/llm.js";

const ws = useWorkspace();

// 桥接站点元数据（CDP 端点共用，站点仅决定目标网页与文案）
const BRIDGE_SITES = {
  "deepseek-proxy": {
    name: "DeepSeek",
    web: "https://chat.deepseek.com/",
    hint: "deepseek-proxy 由后端 Playwright 经 CDP 调用 chat.deepseek.com 网页会话（无需浏览器扩展）。选择浏览器后点「启动浏览器并打开 DeepSeek」即可：后端自动以调试参数拉起浏览器、打开站点网页（独立用户目录，首次需登录站点，之后 cookies 保留）。",
  },
  "doubao-proxy": {
    name: "豆包",
    web: "https://www.doubao.com/chat/",
    hint: "doubao-proxy 由后端 Playwright 经 CDP 调用豆包网页会话（会话地址 https://www.doubao.com/chat/）。点「启动浏览器并打开豆包」自动拉起并登录豆包网页后即可使用。",
  },
  "qianwen-proxy": {
    name: "千问",
    web: "https://www.qianwen.com/chat/",
    hint: "qianwen-proxy 由后端 Playwright 经 CDP 调用千问网页会话（会话地址 https://www.qianwen.com/chat/）。点「启动浏览器并打开千问」自动拉起并登录千问网页后即可使用。",
  },
};

// 兼容旧配置值 qwen-proxy / llama-cpp（llama-cpp 已由外部 llama-server 取代）
const NORMALIZED_MODE = (mode) =>
  mode === "qwen-proxy" ? "qianwen-proxy" : mode === "llama-cpp" ? "llama-server" : mode;

// 选择 Strata 模型文件时自动派生请求用的 model id，用户无需手输
function onStrataModelChange() {
  const path = String(ws.llm.strata_model_path || "");
  const name = path.split(/[\\/]/).pop() || "";
  ws.llm.strata_model = name.replace(/\.strata$/i, "");
  dirty();
}

// 本地引擎结构化选项（全部通过下拉选择，用户不输入原始命令行参数）
const LLAMA_CTX_OPTIONS = [
  { value: "4k", label: "4K（4096）" },
  { value: "8k", label: "8K（8192，默认）" },
  { value: "16k", label: "16K（16384）" },
  { value: "32k", label: "32K（32768）" },
  { value: "64k", label: "64K（65536）" },
  { value: "128k", label: "128K（131072）" },
  { value: "256k", label: "256K（262144）" },
];
const LLAMA_NGL_OPTIONS = [
  { value: "0", label: "0（纯 CPU）" },
  { value: "8", label: "8 层" },
  { value: "16", label: "16 层" },
  { value: "32", label: "32 层" },
  { value: "999", label: "999（全部进 GPU，默认）" },
];
const LLAMA_THREAD_OPTIONS = [
  { value: "0", label: "自动（默认）" },
  { value: "2", label: "2 线程" },
  { value: "4", label: "4 线程" },
  { value: "8", label: "8 线程" },
  { value: "16", label: "16 线程" },
];
const STRATA_CONTEXT_OPTIONS = ["32k", "64k", "128k", "256k", "512k", "1m"];
const STRATA_KV_OPTIONS = ["int8", "q4_0", "k8v4", "fp16"];
// PLE 表与权重配套使用的 n-gram 数据：q4 约 11.5GB，q8 约 21.8GB
const STRATA_PLE_OPTIONS = [
  { value: "q4", label: "q4（11.5GB，默认）" },
  { value: "q8", label: "q8（21.8GB，更精确）" },
];
const STRATA_PARALLEL_OPTIONS = [1, 2, 4, 8];
const STRATA_VISION_OPTIONS = ["off", "on", "cpu", "gpu"];
const STRATA_MTP_OPTIONS = ["on", "off"];
const STRATA_TUNE_OPTIONS = ["skip", "quick", "thorough"];

const ggufFiles = ref([]);
const mmprojFiles = ref([]);
const strataFiles = ref([]);
const providers = ref([]);
const browsers = ref([]); // [{id,name,installed,path}]
const launching = ref(false);
const bridgeSyncing = ref(false);
const bridgeStatus = ref(null); // { connected, endpoint, error? } | null

// llama-server 启停状态（启动中轮询 /health；停止后停表）
const lsBusy = ref(false); // start/stop 请求进行中
const lsStatus = ref(null); // { running, loading, pid, endpoint, model, ... }
const lsLog = ref(""); // 日志尾部（失败时展示）
const lsTimer = ref(null);

async function refreshLsStatus() {
  try {
    const res = await llamaServerStatus();
    lsStatus.value = res.success !== false ? res : null;
  } catch { /* ignore */ }
}

function stopLsTimer() {
  if (lsTimer.value) { clearInterval(lsTimer.value); lsTimer.value = null; }
}

async function startLlamaServer() {
  if (lsBusy.value) return;
  lsBusy.value = true;
  lsLog.value = "";
  try {
    const res = await llamaServerStart({
      path: lsCfgPath.value || ws.llm.llama_server_path || "",
      ggufPath: ws.llm.gguf_path,
      mmprojPath: ws.llm.mmproj_path,
      port: Number(lsCfgPort.value) || 0,
      config: { ...ws.llm },
    });
    lsStatus.value = res;
    ElMessage.success(`llama-server 已就绪：${res.model || ""}（${res.endpoint || ""}）`);
  } catch (e) {
    const msg = e.message || String(e);
    ElMessage.error(msg.split("\n")[0]);
    try {
      const logRes = await llamaServerLog(40);
      lsLog.value = logRes.log || "";
    } catch { /* ignore */ }
    await refreshLsStatus();
  } finally {
    lsBusy.value = false;
    // 启动失败/加载中持续轮询状态直至终态
    stopLsTimer();
    lsTimer.value = setInterval(async () => {
      await refreshLsStatus();
      const st = lsStatus.value;
      if (!st || (!st.loading && !st.running)) stopLsTimer();
    }, 2000);
  }
}

async function stopLlamaServer() {
  if (lsBusy.value) return;
  lsBusy.value = true;
  try {
    await llamaServerStop();
    lsStatus.value = null;
    ElMessage.success("llama-server 已停止（显存已释放）");
  } catch (e) {
    ElMessage.error(e.message || String(e));
  } finally {
    lsBusy.value = false;
    stopLsTimer();
    await refreshLsStatus();
  }
}

// strata 引擎启停状态（与 llama-server 同架构；外部运行的实例直接复用不接管）
const ssBusy = ref(false);
const ssStatus = ref(null); // { running, loading, pid, endpoint, model, ... }
const ssLog = ref("");
const ssTimer = ref(null);

async function refreshSsStatus() {
  try {
    const res = await strataServerStatus();
    ssStatus.value = res.success !== false ? res : null;
  } catch { /* ignore */ }
}

function stopSsTimer() {
  if (ssTimer.value) { clearInterval(ssTimer.value); ssTimer.value = null; }
}

async function startStrata() {
  if (ssBusy.value) return;
  ssBusy.value = true;
  ssLog.value = "";
  try {
    const res = await strataServerStart({
      path: ssCfgPath.value || "",
      port: Number(ssCfgPort.value) || 0,
      config: { ...ws.llm },
    });
    ssStatus.value = res;
    ElMessage.success(`Strata 已就绪：${res.model || "default"}（${res.endpoint || ""}）`);
  } catch (e) {
    const msg = e.message || String(e);
    ElMessage.error(msg.split("\n")[0]);
    try {
      const logRes = await strataServerLog(40);
      ssLog.value = logRes.log || "";
    } catch { /* ignore */ }
    await refreshSsStatus();
  } finally {
    ssBusy.value = false;
    stopSsTimer();
    ssTimer.value = setInterval(async () => {
      await refreshSsStatus();
      const st = ssStatus.value;
      if (!st || (!st.loading && !st.running)) stopSsTimer();
    }, 2000);
  }
}

async function stopStrata() {
  if (ssBusy.value) return;
  ssBusy.value = true;
  try {
    await strataServerStop();
    ssStatus.value = null;
    ElMessage.success("Strata 已停止（当前端口上的 Strata 进程树已回收）");
  } catch (e) {
    ElMessage.error(e.message || String(e));
  } finally {
    ssBusy.value = false;
    stopSsTimer();
    await refreshSsStatus();
  }
}

// ollama 引擎启停状态（配置路径后按需拉起；外部 Ollama App 直接复用不接管）
const omBusy = ref(false);
const omStatus = ref(null);
const omLog = ref("");
const omTimer = ref(null);
const omCfgPath = ref("");
const omCfgPort = ref(11434);

async function refreshOmStatus() {
  try {
    const res = await ollamaServerStatus();
    omStatus.value = res.success !== false ? res : null;
  } catch { /* ignore */ }
}

function stopOmTimer() {
  if (omTimer.value) { clearInterval(omTimer.value); omTimer.value = null; }
}

async function startOllama() {
  if (omBusy.value) return;
  omBusy.value = true;
  omLog.value = "";
  try {
    const res = await ollamaServerStart({ path: omCfgPath.value, port: Number(omCfgPort.value) || 0 });
    omStatus.value = res;
    ElMessage.success(`Ollama 已就绪：${res.endpoint || ""}`);
  } catch (e) {
    const msg = e.message || String(e);
    ElMessage.error(msg.split("\n")[0]);
    try {
      const logRes = await ollamaServerLog(40);
      omLog.value = logRes.log || "";
    } catch { /* ignore */ }
    await refreshOmStatus();
  } finally {
    omBusy.value = false;
    stopOmTimer();
    omTimer.value = setInterval(async () => {
      await refreshOmStatus();
      const st = omStatus.value;
      if (!st || (!st.loading && !st.running)) stopOmTimer();
    }, 2000);
  }
}

async function stopOllama() {
  if (omBusy.value) return;
  omBusy.value = true;
  try {
    await ollamaServerStop();
    omStatus.value = null;
    ElMessage.success("Ollama 已停止");
  } catch (e) {
    ElMessage.error(e.message || String(e));
  } finally {
    omBusy.value = false;
    stopOmTimer();
    await refreshOmStatus();
  }
}

async function handleStopAll() {
  try {
    const res = await stopAllServices();
    const result = res?.result || {};
    const n = ["llama_server", "strata", "ollama"]
      .filter((k) => result[k]?.stopped).length;
    ElMessage.success(n ? `已关闭 ${n} 个本地服务` : "当前无运行中的托管服务");
    lsStatus.value = null;
    ssStatus.value = null;
    omStatus.value = null;
  } catch (e) {
    ElMessage.error(e.message || String(e));
  }
}

onMounted(async () => {
  try {
    const res = await fetchLlmFiles();
    if (res.success) {
      ggufFiles.value = res.gguf || [];
      mmprojFiles.value = res.mmproj || [];
      strataFiles.value = res.strata || [];
    }
  } catch { /* ignore */ }
  try {
    const res = await fetchConfig();
    if (res.success && res.config) {
      const services = res.config.services || {};
      providers.value = Object.values(services)
        .filter((s) => s && s.id)
        .map((s) => ({ id: s.id, name: s.name || s.id }));
      // llama-server 进程配置（API 管理器维护，只读展示）
      const ls = res.config.llama_server || {};
      lsCfgPath.value = ls.path || "";
      lsCfgPort.value = Number(ls.port) || 8321;
      // strata 进程配置（API 管理器维护，只读展示）
      const st = res.config.strata || {};
      ssCfgPath.value = st.path || "";
      ssCfgPort.value = Number(st.port) || 8080;
      // ollama 进程配置（API 管理器维护，只读展示）
      const om = res.config.ollama || {};
      omCfgPath.value = om.path || "";
      omCfgPort.value = Number(om.port) || 11434;
      // LLM 设置全局默认：节点内空缺字段回落 spa_llm（跨工作流保存）
      const spa = res.config.spa_llm || {};
      for (const [k, v] of Object.entries(spa)) {
        if (v && !ws.llm[k]) ws.llm[k] = v;
      }
      // 本地引擎下拉默认值（旧存档没有这些字段时补齐）
      const defaults = {
        llama_ctx: "8k", llama_ngl: "999", llama_threads: "0",
        strata_context: "256k", strata_kv: "int8", strata_ple: "q4",
        strata_parallel: 1, strata_vision: "off", strata_mtp: "on", strata_tune: "skip",
      };
      for (const [k, v] of Object.entries(defaults)) {
        if (ws.llm[k] === undefined || ws.llm[k] === null || ws.llm[k] === "") ws.llm[k] = v;
      }
    }
  } catch { /* ignore */ }
  try {
    browsers.value = await webchatListBrowsers();
  } catch { /* ignore：探测失败时仍可选「自定义路径」 */ }
  // 进入面板即同步 CDP 端点给 llm.js 全局默认
  setCdpEndpoint(ws.llm.cdp_endpoint);
  // 旧存档模式名归一化（llama-cpp → llama-server）
  if (ws.llm.mode === "llama-cpp") {
    ws.llm.mode = "llama-server";
    ws.markDirty();
  }
  if (ws.llm.mode === "llama-server") await refreshLsStatus();
  if (ws.llm.mode === "strata") await refreshSsStatus();
  if (ws.llm.mode === "ollama") await refreshOmStatus();
});

onUnmounted(() => {
  stopLsTimer();
  stopSsTimer();
  stopOmTimer();
});

const bridgeSite = computed(() => BRIDGE_SITES[NORMALIZED_MODE(ws.llm.mode)] || null);
const isBridgeMode = computed(() => !!bridgeSite.value);

// API 管理器中的 llama-server 配置（路径/端口在 ComfyUI 设置里维护，此处只读展示）
const lsCfgPath = ref("");
const lsCfgPort = ref(8321);
// API 管理器中的 strata 配置（路径/端口在 ComfyUI 设置里维护，此处只读展示）
const ssCfgPath = ref("");
const ssCfgPort = ref(8080);

// LLM 设置全局持久化（api_config.json 的 spa_llm 段）：节点内已设置的字段优先，
// 空缺字段回落全局默认；修改后防抖写回，跨工作流/刷新不丢失，无需每次重选。
let saveTimer = null;
async function persistLlmConfig() {
  try {
    const res = await fetchConfig();
    if (!res?.success) return;
    const config = res.config || {};
    config.spa_llm = {
      mode: ws.llm.mode || "",
      gguf_path: ws.llm.gguf_path || "",
      mmproj_path: ws.llm.mmproj_path || "",
      llama_ctx: ws.llm.llama_ctx || "8k",
      llama_ngl: String(ws.llm.llama_ngl ?? "999"),
      llama_threads: String(ws.llm.llama_threads ?? "0"),
      llama_extra_args: ws.llm.llama_extra_args || "",
      provider: ws.llm.provider || "",
      api_key: ws.llm.api_key || "",
      ollama_model: ws.llm.ollama_model || "",
      ollama_base_url: ws.llm.ollama_base_url || "",
      strata_model_path: ws.llm.strata_model_path || "",
      strata_context: ws.llm.strata_context || "256k",
      strata_kv: ws.llm.strata_kv || "int8",
      strata_ple: ws.llm.strata_ple || "q4",
      strata_parallel: String(ws.llm.strata_parallel || 1),
      strata_vision: ws.llm.strata_vision || "off",
      strata_mtp: ws.llm.strata_mtp || "on",
      strata_tune: ws.llm.strata_tune || "skip",
      strata_model: ws.llm.strata_model || "",
      strata_extra_args: ws.llm.strata_extra_args || "",
      cdp_endpoint: ws.llm.cdp_endpoint || "",
      browser: ws.llm.browser || "",
      browser_path: ws.llm.browser === "custom" ? (ws.llm.browser_path || "") : "",
    };
    await saveConfig(config);
  } catch { /* 持久化失败不打扰用户（节点内存档仍会保存） */ }
}

function dirty() {
  ws.markDirty();
  if (isBridgeMode.value) setCdpEndpoint(ws.llm.cdp_endpoint);
  clearTimeout(saveTimer);
  saveTimer = setTimeout(persistLlmConfig, 800);
}

// 一键启动调试浏览器并打开当前桥接站点（幂等；用户目录 = 项目 resources/userdata/browser）
async function launchBrowser() {
  launching.value = true;
  try {
    setCdpEndpoint(ws.llm.cdp_endpoint);
    const res = await webchatLaunch({
      browser: ws.llm.browser === "custom" ? "" : ws.llm.browser,
      browserPath: ws.llm.browser === "custom" ? ws.llm.browser_path : "",
      site: ws.llm.mode,
      cdpEndpoint: ws.llm.cdp_endpoint,
    });
    if (res.endpoint && res.endpoint !== ws.llm.cdp_endpoint) {
      ws.llm.cdp_endpoint = res.endpoint;
      ws.markDirty();
      setCdpEndpoint(res.endpoint);
    }
    if (res.connected) {
      ElMessage.success(res.launched ? "浏览器已启动，CDP 已连接（独立用户目录，首次需登录站点）" : "调试浏览器已在运行，无需重复启动");
    } else {
      ElMessage.error((res.error || "启动失败").split("\n")[0]);
    }
    await testConnection();
  } catch (e) {
    ElMessage.error(e.message || String(e));
  } finally {
    launching.value = false;
  }
}

// 测试 CDP 连接（真实连接一次，失败时返回后端给出的启动参数提示）
async function testConnection() {
  bridgeSyncing.value = true;
  try {
    const ep = (ws.llm.cdp_endpoint || "").trim();
    const st = await webchatTestConnection(ep);
    bridgeStatus.value = st;
    if (st.connected) {
      ElMessage.success(`CDP 已连接：${st.endpoint}`);
    } else {
      ElMessage.error((st.error || "无法连接浏览器调试端口").split("\n")[0]);
    }
  } catch (e) {
    bridgeStatus.value = { connected: false, error: e.message || String(e) };
    ElMessage.error(e.message || String(e));
  } finally {
    bridgeSyncing.value = false;
  }
}
</script>

<template>
  <section class="mrd-card mrd-section">
    <h3 class="mrd-section-title">
      <el-icon><component :is="'MagicStick'" /></el-icon>LLM 设置
      <el-button
        size="small" plain class="mrd-stop-all-btn"
        title="关闭本插件启动过的全部本地服务（llama-server / strata / ollama），外部服务不受影响"
        @click="handleStopAll"
      >停止全部服务</el-button>
    </h3>
    <el-radio-group v-model="ws.llm.mode" class="mrd-llm-modes" @change="dirty">
      <el-radio-button v-for="m in LLM_MODES" :key="m.value" :value="m.value">{{ m.label }}</el-radio-button>
    </el-radio-group>

    <div class="mrd-llm-form">
      <!-- llama-server（外部 llama.cpp HTTP 服务端，替代进程内 llama-cpp-python） -->
      <template v-if="ws.llm.mode === 'llama-server'">
        <el-alert type="info" :closable="false" show-icon class="mrd-bridge-hint">
          <template #title>
            可执行文件与端口在 ComfyUI 设置 → MiniMaxRefDirector → API 管理器（llama-server 页）中配置并保存，
            此处自动使用；模型与主要运行参数在下方选择，其他参数可用自定义启动参数补充。
            生成时若未运行会自动拉起，空闲 5 分钟自动停止；工作流采样前也会自动停止以释放显存。
            当前：{{ lsCfgPath || "（API 管理器中未配置路径）" }} · 端口 {{ lsCfgPort }}
          </template>
        </el-alert>
        <div class="mrd-field">
          <label>GGUF 模型（models/llm）</label>
          <el-select v-model="ws.llm.gguf_path" filterable clearable placeholder="选择 GGUF 文件" @change="dirty">
            <el-option v-for="f in ggufFiles" :key="f" :label="f" :value="f" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>mmproj 视觉投影器（传图分析需要）</label>
          <el-select v-model="ws.llm.mmproj_path" filterable clearable placeholder="选择 mmproj 文件（可空）" @change="dirty">
            <el-option v-for="f in mmprojFiles" :key="f" :label="f" :value="f" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>上下文长度（-c，越长占用内存越多）</label>
          <el-select v-model="ws.llm.llama_ctx" placeholder="选择上下文长度" @change="dirty">
            <el-option v-for="o in LLAMA_CTX_OPTIONS" :key="o.value" :label="o.label" :value="o.value" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>GPU 层数（-ngl）</label>
          <el-select v-model="ws.llm.llama_ngl" placeholder="选择 GPU 层数" @change="dirty">
            <el-option v-for="o in LLAMA_NGL_OPTIONS" :key="o.value" :label="o.label" :value="o.value" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>CPU 线程数（-t）</label>
          <el-select v-model="ws.llm.llama_threads" placeholder="选择线程数" @change="dirty">
            <el-option v-for="o in LLAMA_THREAD_OPTIONS" :key="o.value" :label="o.label" :value="o.value" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>自定义启动参数</label>
          <el-input
            v-model="ws.llm.llama_extra_args"
            type="textarea"
            :rows="2"
            spellcheck="false"
            placeholder="一行一个参数，例如：--flash-attn on"
            @input="dirty"
          />
          <small class="mrd-field-hint">追加到自动生成的 llama-server 命令末尾；支持空格、引号和换行分隔。</small>
        </div>
        <p v-if="!ggufFiles.length" class="mrd-field-hint">未在 models/llm 下发现 GGUF 文件，请先把模型放入该目录。</p>
        <div class="mrd-field">
          <label>
            服务控制&nbsp;&nbsp;-&nbsp;&nbsp; 
            <small class="mrd-ls-status">
              <template v-if="lsStatus?.running">运行中：{{ lsStatus.model }}（{{ lsStatus.endpoint }}）</template>
              <template v-else-if="lsStatus?.loading">模型加载中…</template>
              <template v-else>已停止</template>
            </small>
          </label>
          <div class="mrd-ds-row">
            <el-button type="primary" :loading="lsBusy" :disabled="lsStatus?.running" @click="startLlamaServer">启动</el-button>
            <el-button type="danger" plain :loading="lsBusy" :disabled="!lsStatus?.running && !lsStatus?.loading" @click="stopLlamaServer">停止</el-button>
          </div>
          <pre v-if="lsLog" class="mrd-ls-log">{{ lsLog }}</pre>
        </div>
      </template>

      <!-- strata（Niko1221/Strata 本地推理引擎，OpenAI 兼容 API；与 llama-server 同架构） -->
      <template v-else-if="ws.llm.mode === 'strata'">
        <el-alert type="info" :closable="false" show-icon class="mrd-bridge-hint">
          <template #title>
            可执行文件与端口在 ComfyUI 设置 → MiniMaxRefDirector → API 管理器（strata 页）中配置；
            模型与主要 launch 参数都在下方用下拉框选择，运行时由代码自动生成 launch 命令；
            其他参数可在自定义启动参数中补充。Strata 已在外部运行时会直接复用。
            当前：{{ ssCfgPath || "（外部运行 / API 管理器中未配置路径）" }} · 端口 {{ ssCfgPort }}
          </template>
        </el-alert>
        <div class="mrd-field">
          <label>模型文件（models/llm/*.strata）</label>
          <el-select v-model="ws.llm.strata_model_path" filterable clearable placeholder="选择 Strata 模型文件" @change="onStrataModelChange">
            <el-option v-for="f in strataFiles" :key="f" :label="f.split('/').pop()" :value="f" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>模型名（自动派生，无需输入）</label>
          <el-input :model-value="ws.llm.strata_model || '（选择模型后自动填充）'" readonly />
        </div>
        <div class="mrd-field">
          <label>上下文长度</label>
          <el-select v-model="ws.llm.strata_context" placeholder="选择上下文长度" @change="dirty">
            <el-option v-for="v in STRATA_CONTEXT_OPTIONS" :key="v" :label="v" :value="v" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>KV 缓存格式</label>
          <el-select v-model="ws.llm.strata_kv" placeholder="选择 KV 格式" @change="dirty">
            <el-option v-for="v in STRATA_KV_OPTIONS" :key="v" :label="v" :value="v" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>PLE 表（需与模型同目录）</label>
          <el-select v-model="ws.llm.strata_ple" placeholder="选择 PLE 表" @change="dirty">
            <el-option v-for="o in STRATA_PLE_OPTIONS" :key="o.value" :label="o.label" :value="o.value" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>并发数</label>
          <el-select v-model="ws.llm.strata_parallel" placeholder="选择并发数" @change="dirty">
            <el-option v-for="v in STRATA_PARALLEL_OPTIONS" :key="v" :label="String(v)" :value="v" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>视觉能力</label>
          <el-select v-model="ws.llm.strata_vision" placeholder="选择视觉模式" @change="dirty">
            <el-option v-for="v in STRATA_VISION_OPTIONS" :key="v" :label="v" :value="v" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>MTP 草稿</label>
          <el-select v-model="ws.llm.strata_mtp" placeholder="选择 MTP" @change="dirty">
            <el-option v-for="v in STRATA_MTP_OPTIONS" :key="v" :label="v" :value="v" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>调优</label>
          <el-select v-model="ws.llm.strata_tune" placeholder="选择调优模式" @change="dirty">
            <el-option v-for="v in STRATA_TUNE_OPTIONS" :key="v" :label="v" :value="v" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>自定义启动参数</label>
          <el-input
            v-model="ws.llm.strata_extra_args"
            type="textarea"
            :rows="2"
            spellcheck="false"
            placeholder="一行一个参数，例如：--some-flag value"
            @input="dirty"
          />
          <small class="mrd-field-hint">追加到自动生成的 strata launch 命令末尾；支持空格、引号和换行分隔。</small>
        </div>
        <p v-if="!strataFiles.length" class="mrd-field-hint">未在 models/llm 下发现 .strata 文件，请先把模型放入该目录。</p>
        <div class="mrd-field">
          <label>
            服务控制&nbsp;&nbsp;-&nbsp;&nbsp;
            <small class="mrd-ls-status">
              <template v-if="ssStatus?.running">
                运行中：{{ ssStatus.model || "default" }}（{{ ssStatus.endpoint }}）
                <span v-if="ssStatus.context"> · 实际 {{ ssStatus.context }} tokens</span>
                <span v-if="ssStatus.context_mismatch" class="mrd-ss-warn">
                  · 配置 {{ ssStatus.configured_context || "未设置" }} 未生效
                </span>
              </template>
              <template v-else-if="ssStatus?.loading">模型加载中…</template>
              <template v-else>已停止</template>
            </small>
          </label>
          <div class="mrd-ds-row">
            <el-button type="primary" :loading="ssBusy" :disabled="ssStatus?.running" @click="startStrata">启动</el-button>
            <el-button type="danger" plain :loading="ssBusy" :disabled="!ssStatus?.running && !ssStatus?.loading" @click="stopStrata">停止</el-button>
          </div>
          <p v-if="ssStatus?.warning" class="mrd-field-hint mrd-ss-warn">{{ ssStatus.warning }}</p>
          <pre v-if="ssLog" class="mrd-ls-log">{{ ssLog }}</pre>
        </div>
      </template>

      <!-- api -->
      <template v-else-if="ws.llm.mode === 'api'">
        <el-alert type="info" :closable="false" show-icon class="mrd-bridge-hint">
          <template #title>
            服务商的接入点、模型列表与 API Key 在 ComfyUI 设置 → MiniMaxRefDirector → API 管理器 中配置（保存后全局生效）；
            此处的服务商选择与 API Key 为本工作流覆盖项，修改后会自动保存。
          </template>
        </el-alert>
        <div class="mrd-field">
          <label>服务商</label>
          <el-select v-model="ws.llm.provider" filterable allow-create placeholder="如 glm / kimi / qwen / doubao" @change="dirty">
            <el-option v-for="p in providers" :key="p.id" :label="`${p.name} (${p.id})`" :value="p.id" />
          </el-select>
        </div>
        <div class="mrd-field">
          <label>API Key（留空回落 API 管理器配置）</label>
          <el-input v-model="ws.llm.api_key" type="password" show-password placeholder="可选" @change="dirty" />
        </div>
      </template>

      <!-- ollama -->
      <template v-else-if="ws.llm.mode === 'ollama'">
        <el-alert type="info" :closable="false" show-icon class="mrd-bridge-hint">
          <template #title>
            可执行文件路径与端口在 ComfyUI 设置 → MiniMaxRefDirector → API 管理器（ollama 页）中配置；
            未运行时按需自动拉起（定时轮询 /api/tags 直到就绪，无硬超时），外部已运行的 Ollama App 直接复用。
            模型标签与服务地址修改后会自动保存。
            当前：{{ omCfgPath || "（外部运行 / API 管理器中未配置路径）" }} · 端口 {{ omCfgPort }}
          </template>
        </el-alert>
        <div class="mrd-field">
          <label>模型标签</label>
          <el-input v-model="ws.llm.ollama_model" placeholder="如 qwen2.5vl:7b（留空回落配置）" @change="dirty" />
        </div>
        <div class="mrd-field">
          <label>服务地址（留空用下方托管的 Ollama / 默认）</label>
          <el-input v-model="ws.llm.ollama_base_url" placeholder="留空用本地 Ollama；或 http://host:11434/api/chat" @change="dirty" />
        </div>
        <div class="mrd-field">
          <label>
            服务控制&nbsp;&nbsp;-&nbsp;&nbsp;
            <small class="mrd-ls-status">
              <template v-if="omStatus?.running">运行中：{{ omStatus.endpoint }}</template>
              <template v-else-if="omStatus?.loading">启动中…</template>
              <template v-else>已停止 / 外部运行</template>
            </small>
          </label>
          <div class="mrd-ds-row">
            <el-button type="primary" :loading="omBusy" :disabled="omStatus?.running" @click="startOllama">启动</el-button>
            <el-button type="danger" plain :loading="omBusy" :disabled="!omStatus?.running && !omStatus?.loading" @click="stopOllama">停止</el-button>
          </div>
          <pre v-if="omLog" class="mrd-ls-log">{{ omLog }}</pre>
        </div>
      </template>

      <!-- 网页桥接三模式（DeepSeek / 豆包 / 千问）：CDP 附加用户真实浏览器 -->
      <template v-else-if="isBridgeMode">
        <el-alert type="info" :closable="false" show-icon class="mrd-bridge-hint">
          <template #title>{{ bridgeSite.hint }}</template>
        </el-alert>
        <div class="mrd-field">
          <label>浏览器</label>
          <div class="mrd-ds-row">
            <el-select v-model="ws.llm.browser" placeholder="选择浏览器" @change="dirty">
              <el-option
                v-for="b in browsers"
                :key="b.id"
                :label="b.name + (b.installed ? '' : '（未检测到）')"
                :value="b.id"
                :disabled="!b.installed"
              />
              <el-option label="自定义路径…" value="custom" />
            </el-select>
            <el-button :loading="launching" type="primary" plain @click="launchBrowser">
              启动浏览器并打开{{ bridgeSite.name }}
            </el-button>
          </div>
          <el-input
            v-if="ws.llm.browser === 'custom'"
            v-model="ws.llm.browser_path"
            placeholder="浏览器可执行文件完整路径，如 C:\Program Files\...\chrome.exe"
            @change="dirty"
          />
          <p class="mrd-field-hint">
            启动使用独立用户目录（项目 resources\userdata\browser），首次在里面登录站点后 cookies 会保留，
            之后无需重复登录；按钮可重复点击，已在运行时不会重复拉起。
          </p>
        </div>
        <div class="mrd-field">
          <label>调试端口（CDP）</label>
          <div class="mrd-ds-row">
            <el-input v-model="ws.llm.cdp_endpoint" placeholder="http://127.0.0.1:9222" @change="dirty">
              <template #prefix><el-icon><component :is="'Link'" /></el-icon></template>
            </el-input>
            <el-button :loading="bridgeSyncing" @click="testConnection">测试连接</el-button>
          </div>
          <p v-if="bridgeStatus" class="mrd-field-hint">
            CDP 状态：
            <span :class="bridgeStatus.connected ? 'mrd-ds-ok' : 'mrd-ds-bad'">
              {{ bridgeStatus.connected ? "已连接" : "未连接" }}
            </span>
            （H3 生成 / 翻译 / 分镜导入经此通道调用网页模型）
          </p>
        </div>

      </template>
    </div>
  </section>
</template>

<style scoped>
.mrd-section { padding: 18px 22px; }
.mrd-section-title {
  margin: 0 0 16px;
  font-size: 15px;
  font-weight: 600;
  color: #edeff5;
  display: flex;
  align-items: center;
  gap: 8px;
}
.mrd-section-title :deep(.el-icon) { color: #a78bfa; }
.mrd-stop-all-btn { margin-left: auto; }
.mrd-field { display: flex; flex-direction: column; gap: 6px; }
.mrd-field > label { font-size: 12px; color: #a9b1c3; }
.mrd-field-hint { font-size: 11.5px; color: #6b7488; margin: 2px 0 0; }
.mrd-llm-modes { margin-bottom: 16px; }
.mrd-llm-form { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 14px 18px; align-items: start; }
.mrd-bridge-hint { grid-column: 1 / -1; }
.mrd-ds-row { display: flex; gap: 8px; align-items: center; }
.mrd-ls-status { color: #6b7488; }
.mrd-ss-warn { color: #e6a23c; }
.mrd-ls-log { max-height: 140px; overflow: auto; font-size: 10.5px; line-height: 14px; color: #f87171; background: rgba(248,113,113,0.06); border: 1px dashed rgba(248,113,113,0.35); border-radius: 4px; padding: 6px 8px; margin: 8px 0 0; white-space: pre-wrap; word-break: break-all; }
.mrd-ds-row .el-input { flex: 1; }
.mrd-ds-row .el-button { flex: none; }
.mrd-ds-ok { color: #4ade80; }
.mrd-ds-bad { color: #f87171; }
</style>
