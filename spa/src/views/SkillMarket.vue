<script setup>
// 技能市场页：块（卡片栅格）展示 resources/skill_enhances/market.json 清单
// （id/名称/缩略图/描述/标签/网盘下载地址），支持检索 + 标签筛选。
// 分发模式：download 为网盘地址 → 用户自行下载 zip → 安装对话框上传安装
// （服务端解压到 skill_enhances/<id>/ 并注入 seed.json）。
// 另支持「导入自定义技能」：表单填写 seed.json 所需信息 + 选择 zip 自动安装。
// 布局与生成记录页（Records.vue）一致：高度铺满、工具栏无卡片背景、网格滚动。
import { computed, onMounted, reactive, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { fetchMarket, installMarketSkill, uninstallMarketSkill, updateMarket } from "../api/client.js";

const state = reactive({
  skills: [],
  loading: false,
  keyword: "",
  activeTags: [],
});

const allTags = computed(() => {
  const set = new Set();
  for (const s of state.skills) for (const t of s.tags || []) set.add(t);
  return [...set];
});

const filteredSkills = computed(() => {
  const kw = state.keyword.trim().toLowerCase();
  const tags = state.activeTags;
  return state.skills.filter((s) => {
    const tagHit = !tags.length || (s.tags || []).some((t) => tags.includes(t));
    if (!tagHit) return false;
    if (!kw) return true;
    const hay = `${s.name} ${s.description} ${(s.tags || []).join(" ")}`.toLowerCase();
    return hay.includes(kw);
  });
});

async function reload() {
  state.loading = true;
  try {
    const res = await fetchMarket();
    if (!res.success) throw new Error(res.error || "市场清单加载失败");
    state.skills = res.skills || [];
  } catch (e) {
    state.skills = [];
    ElMessage.error(`市场清单加载失败：${e.message || e}`);
  } finally {
    state.loading = false;
  }
}
onMounted(reload);

function toggleTag(tag) {
  const i = state.activeTags.indexOf(tag);
  if (i >= 0) state.activeTags.splice(i, 1);
  else state.activeTags.push(tag);
}

// ---- 安装对话框（市场技能：网盘地址 + zip 上传）----
const installDlg = reactive({
  visible: false, skill: null, zipFile: null, installing: false,
});
const zipInput = ref(null);

function openInstall(skill) {
  installDlg.skill = skill;
  installDlg.zipFile = null;
  installDlg.visible = true;
  if (zipInput.value) zipInput.value.value = "";
}

function onZipChange(e) {
  const f = e.target.files && e.target.files[0];
  installDlg.zipFile = f && /\.zip$/i.test(f.name) ? f : null;
  if (f && !installDlg.zipFile) ElMessage.warning("请选择 .zip 压缩包");
}

function pickZip() {
  zipInput.value && zipInput.value.click();
}

async function copyDownload() {
  const urlText = installDlg.skill?.download || "";
  if (!urlText) return;
  try {
    await navigator.clipboard.writeText(urlText);
    ElMessage.success("网盘地址已复制");
  } catch {
    ElMessage.warning("复制失败，请手动选择地址复制");
  }
}

function openDownload() {
  const urlText = installDlg.skill?.download || "";
  if (urlText) window.open(urlText, "_blank", "noopener");
}

async function doInstall() {
  if (installDlg.installing) return;
  if (!installDlg.zipFile) { ElMessage.warning("请先选择已下载的技能 zip 包"); return; }
  installDlg.installing = true;
  try {
    const res = await installMarketSkill({
      file: installDlg.zipFile,
      id: installDlg.skill.id,
    });
    ElMessage.success(`技能「${res.skill?.name || installDlg.skill.name}」安装成功，可在主体卡片「提示词增强」中使用`);
    installDlg.visible = false;
    await reload();
  } catch (e) {
    ElMessage.error(`安装失败：${e.message || e}`);
  } finally {
    installDlg.installing = false;
  }
}

// ---- 自定义导入对话框 ----
const customDlg = reactive({
  visible: false, installing: false,
  id: "", name: "", description: "", tags: "", zipFile: null,
});
const customZipInput = ref(null);

function openCustom() {
  customDlg.id = "";
  customDlg.name = "";
  customDlg.description = "";
  customDlg.tags = "";
  customDlg.zipFile = null;
  customDlg.visible = true;
  if (customZipInput.value) customZipInput.value.value = "";
}

function onCustomZipChange(e) {
  const f = e.target.files && e.target.files[0];
  customDlg.zipFile = f && /\.zip$/i.test(f.name) ? f : null;
  if (f && !customDlg.zipFile) ElMessage.warning("请选择 .zip 压缩包");
  // zip 文件名缺省推导 id / 名称
  if (customDlg.zipFile && !customDlg.id) {
    const stem = customDlg.zipFile.name.replace(/\.zip$/i, "").replace(/[^A-Za-z0-9_-]+/g, "_").slice(0, 64);
    customDlg.id = stem;
  }
  if (customDlg.zipFile && !customDlg.name) {
    customDlg.name = customDlg.zipFile.name.replace(/\.zip$/i, "");
  }
}

function pickCustomZip() {
  customZipInput.value && customZipInput.value.click();
}

async function doCustomInstall() {
  if (customDlg.installing) return;
  if (!/^[A-Za-z0-9_-]{1,64}$/.test(customDlg.id.trim())) {
    ElMessage.warning("技能 id 只能包含字母/数字/下划线/连字符（1-64 位）");
    return;
  }
  if (!customDlg.name.trim()) { ElMessage.warning("请填写技能名称"); return; }
  if (!customDlg.zipFile) { ElMessage.warning("请选择技能 zip 包"); return; }
  customDlg.installing = true;
  try {
    const res = await installMarketSkill({
      file: customDlg.zipFile,
      id: customDlg.id.trim(),
      custom: true,
      name: customDlg.name.trim(),
      description: customDlg.description.trim(),
      tags: customDlg.tags.trim(),
    });
    ElMessage.success(`技能「${res.skill?.name || customDlg.name}」导入成功，可在主体卡片「提示词增强」中使用`);
    customDlg.visible = false;
    await reload();
  } catch (e) {
    ElMessage.error(`导入失败：${e.message || e}`);
  } finally {
    customDlg.installing = false;
  }
}

// ---- 卸载 ----
async function doUninstall(skill) {
  try {
    await ElMessageBox.confirm(
      `将删除技能包目录并从 seed.json 移除「${skill.name}」，该操作不可恢复。确定卸载？`,
      "卸载技能",
      { confirmButtonText: "卸载", cancelButtonText: "取消", type: "warning" },
    );
  } catch {
    return;
  }
  try {
    await uninstallMarketSkill(skill.id);
    ElMessage.success(`技能「${skill.name}」已卸载`);
    await reload();
  } catch (e) {
    ElMessage.error(`卸载失败：${e.message || e}`);
  }
}

// ---- 更新插件：下载远端最新 market.json 覆盖本地 ----
const updating = ref(false);

async function doUpdate() {
  if (updating.value) return;
  try {
    await ElMessageBox.confirm(
      "将从官方仓库下载最新市场清单（market.json）并覆盖本地文件，本地对市场清单的修改将丢失（旧文件自动备份为 market.json.bak）。确定更新？",
      "更新插件",
      { confirmButtonText: "下载并覆盖", cancelButtonText: "取消", type: "warning" },
    );
  } catch {
    return;
  }
  updating.value = true;
  try {
    const res = await updateMarket();
    const added = res.added || [];
    const removed = res.removed || [];
    const diff = [
      added.length ? `新增 ${added.length} 个：${added.join("、")}` : "",
      removed.length ? `移除 ${removed.length} 个：${removed.join("、")}` : "",
    ].filter(Boolean).join("；");
    ElMessage.success(
      `市场清单已更新（共 ${res.count || 0} 个技能）${diff ? "：" + diff : ""}`,
      { duration: diff ? 6000 : 3000 },
    );
    await reload();
  } catch (e) {
    ElMessage.error(`更新失败：${e.message || e}`);
  } finally {
    updating.value = false;
  }
}
</script>

<template>
  <div class="mrd-market">
    <!-- 工具栏：标题居左（搜索/标签筛选），操作居右；无卡片背景，宽度 100% -->
    <div class="mrd-market-toolbar">
      <div class="mrd-market-title">
        技能市场
        <span class="mrd-market-count">{{ filteredSkills.length }} 个</span>
      </div>
      <div class="mrd-market-tags">
        <button
          v-for="t in allTags"
          :key="t"
          class="mrd-market-tag"
          :class="{ active: state.activeTags.includes(t) }"
          @click="toggleTag(t)"
        >{{ t }}</button>
      </div>
      <el-input
        v-model="state.keyword"
        class="mrd-market-search"
        placeholder="搜索技能名称 / 描述 / 标签"
        clearable
        :prefix-icon="'Search'"
      />
      <div class="mrd-market-actions">
        <el-button size="small" type="primary" :icon="'Plus'" @click="openCustom">导入自定义技能</el-button>
        <el-button size="small" :icon="'Refresh'" :loading="updating" @click="doUpdate">更新插件</el-button>
      </div>
    </div>

    <!-- 卡片网格（与生成记录页一致：flex 滚动 + 整页宽度） -->
    <div v-if="state.loading" class="mrd-market-grid mrd-market-loading" v-loading="true" element-loading-text="正在加载市场清单…" />
    <div v-else-if="!filteredSkills.length" class="mrd-market-grid">
      <div class="mrd-market-empty">
        没有匹配的技能：可在 market.json 中登记技能，或点击右上角「导入自定义技能」
      </div>
    </div>
    <div v-else class="mrd-market-grid">
      <div v-for="s in filteredSkills" :key="`${s.source}-${s.id}`" class="mrd-market-card">
        <div class="mrd-market-thumb">
          <img v-if="s.thumbnail" :src="s.thumbnail" alt="" loading="lazy" @error="e => e.target.style.display = 'none'" />
          <div v-else class="mrd-market-thumb-fallback">
            <el-icon :size="34"><MagicStick /></el-icon>
          </div>
          <el-tag v-if="s.source === 'custom'" class="mrd-market-source-tag" size="small" type="warning" effect="dark">自定义</el-tag>
        </div>
        <div class="mrd-market-body">
          <div class="mrd-market-title-row">
            <span class="mrd-market-name" :title="s.name">{{ s.name }}</span>
            <el-tag v-if="s.installed" size="small" type="success" effect="dark" class="mrd-market-installed-tag">
              <el-icon :size="11" style="margin-right:3px"><Check /></el-icon>已安装
            </el-tag>
          </div>
          <p class="mrd-market-desc" :title="s.description">{{ s.description || "（无描述）" }}</p>
          <div class="mrd-market-chips">
            <span v-for="t in s.tags" :key="t" class="mrd-market-chip">{{ t }}</span>
            <span v-if="!(s.tags || []).length" class="mrd-market-chip mrd-market-chip--muted">无标签</span>
          </div>
        </div>
        <div class="mrd-market-footer">
          <template v-if="s.installed">
            <el-button size="small" type="danger" plain :icon="'Delete'" @click="doUninstall(s)">卸载</el-button>
          </template>
          <template v-else>
            <el-button size="small" type="primary" :icon="'Download'" @click="openInstall(s)">安装</el-button>
          </template>
        </div>
      </div>
    </div>

    <!-- 安装对话框：网盘地址 + zip 上传 -->
    <el-dialog
      v-model="installDlg.visible"
      :title="`安装技能 · ${installDlg.skill?.name || ''}`"
      width="520px"
      :close-on-click-modal="false"
    >
      <template v-if="installDlg.skill">
        <div class="install-step">
          <div class="install-step-label">① 前往网盘下载技能包（zip）</div>
          <div class="install-url-row">
            <code class="install-url">{{ installDlg.skill.download || "（该技能未提供网盘地址）" }}</code>
          </div>
          <div class="install-url-actions">
            <el-button size="small" :icon="'CopyDocument'" :disabled="!installDlg.skill.download" @click="copyDownload">复制地址</el-button>
            <el-button size="small" type="primary" plain :icon="'TopRight'" :disabled="!installDlg.skill.download" @click="openDownload">新标签页打开</el-button>
          </div>
        </div>
        <div class="install-step">
          <div class="install-step-label">② 选择已下载的 zip 并安装</div>
          <button class="install-pick" :class="{ picked: installDlg.zipFile }" type="button" @click="pickZip">
            <el-icon :size="16"><UploadFilled /></el-icon>
            <span>{{ installDlg.zipFile ? installDlg.zipFile.name : "点击选择 .zip 文件" }}</span>
          </button>
          <input ref="zipInput" type="file" accept=".zip" style="display:none" @change="onZipChange" />
        </div>
        <el-alert type="warning" :closable="false" show-icon class="install-warn">
          <template #title>安全提示</template>
          技能包内的 <b style="color:var(--mrd-amber)">.py 脚本将在本机执行</b>（生成结果后处理），md 文档将注入提示词。
          请仅安装可信来源的技能包。
        </el-alert>
      </template>
      <template #footer>
        <el-button @click="installDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="installDlg.installing" @click="doInstall">安装</el-button>
      </template>
    </el-dialog>

    <!-- 自定义导入对话框 -->
    <el-dialog v-model="customDlg.visible" title="导入自定义技能" width="520px" :close-on-click-modal="false">
      <el-form label-width="76px" label-position="left" class="custom-form">
        <el-form-item label="技能 id" required>
          <el-input v-model="customDlg.id" placeholder="字母/数字/下划线/连字符，如 my-skill" maxlength="64" />
        </el-form-item>
        <el-form-item label="名称" required>
          <el-input v-model="customDlg.name" placeholder="技能显示名称" maxlength="64" />
        </el-form-item>
        <el-form-item label="描述">
          <el-input v-model="customDlg.description" type="textarea" :rows="2" placeholder="一句话描述技能用途（可留空，回落包内 meta.json）" maxlength="300" />
        </el-form-item>
        <el-form-item label="标签">
          <el-input v-model="customDlg.tags" placeholder="逗号分隔，如 打斗,分镜" maxlength="120" />
        </el-form-item>
        <el-form-item label="技能包" required>
          <button class="install-pick" :class="{ picked: customDlg.zipFile }" type="button" @click="pickCustomZip">
            <el-icon :size="16"><UploadFilled /></el-icon>
            <span>{{ customDlg.zipFile ? customDlg.zipFile.name : "点击选择 .zip 文件" }}</span>
          </button>
          <input ref="customZipInput" type="file" accept=".zip" style="display:none" @change="onCustomZipChange" />
        </el-form-item>
      </el-form>
      <el-alert type="warning" :closable="false" show-icon class="install-warn">
        <template #title>安全提示</template>
        技能包内的 <b style="color:var(--mrd-amber)">.py 脚本将在本机执行</b>。doc/script 路径优先读包内
        meta.json，缺省自动扫描包内 md/py 生成。
      </el-alert>
      <template #footer>
        <el-button @click="customDlg.visible = false">取消</el-button>
        <el-button type="primary" :loading="customDlg.installing" @click="doCustomInstall">导入并安装</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
/* 布局与生成记录页（Records.vue）一致：高度铺满、整页宽度、无卡片工具栏 */
.mrd-market { height: 100%; display: flex; flex-direction: column; gap: 12px; position: relative; width: 100%; }

/* 工具栏：无背景无卡片，标题居左，搜索/标签/操作靠右铺满 100% 宽 */
.mrd-market-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex: none; flex-wrap: wrap; }
.mrd-market-title { font-size: 14px; font-weight: 600; color: #edeff5; display: flex; align-items: center; gap: 8px; flex: none; }
.mrd-market-count { font-size: 12px; font-weight: 400; color: #6b7488; }
.mrd-market-tags { display: flex; gap: 6px; flex-wrap: wrap; flex: 1; min-width: 80px; justify-content: flex-end; }
.mrd-market-tag {
  padding: 3px 12px; border-radius: 999px; font-size: 12px; cursor: pointer;
  background: transparent; border: 1px solid #262c3d; color: #a9b1c3;
  transition: all 0.16s ease;
}
.mrd-market-tag:hover { color: #9db6ff; border-color: #3a456b; }
.mrd-market-tag.active {
  color: #fff; border-color: transparent;
  background: #4f7cff;
  box-shadow: 0 0 8px rgba(79, 124, 255, 0.45);
}
.mrd-market-search { width: 260px; flex: none; }
.mrd-market-actions { display: flex; gap: 8px; flex: none; }

/* 卡片网格：flex 滚动 + 整页宽度（对齐生成记录网格） */
.mrd-market-grid {
  flex: 1; min-height: 0; overflow-y: auto;
  display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 12px;
  align-content: start; padding: 4px 4px 20px;
}
.mrd-market-loading { min-height: 320px; }
.mrd-market-empty {
  grid-column: 1 / -1; padding: 48px 0; text-align: center;
  color: #6b7488; font-size: 13px;
}

/* 卡片（对齐生成记录卡片配色） */
.mrd-market-card {
  position: relative;
  background: #141824; border: 1px solid #262c3d; border-radius: 10px;
  overflow: hidden; display: flex; flex-direction: column;
  transition: border-color 0.15s ease, transform 0.15s ease, box-shadow 0.15s ease;
}
.mrd-market-card:hover { border-color: #3a456b; transform: translateY(-1px); box-shadow: 0 6px 16px rgba(0, 0, 0, 0.35); }
.mrd-market-thumb {
  position: relative; aspect-ratio: 16 / 10; flex: none;
  background: #10131b; border-bottom: 1px solid #262c3d;
}
.mrd-market-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.mrd-market-thumb-fallback {
  width: 100%; height: 100%; display: flex; align-items: center; justify-content: center;
  color: #3d4459;
}
.mrd-market-source-tag { position: absolute; top: 8px; right: 8px; }

.mrd-market-body { padding: 10px 12px 6px; flex: 1; min-height: 0; }
.mrd-market-title-row { display: flex; align-items: center; gap: 8px; }
.mrd-market-name {
  font-size: 14px; font-weight: 600; color: #edeff5; flex: 1; min-width: 0;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.mrd-market-installed-tag { flex: none; }
.mrd-market-desc {
  margin: 8px 0 10px; font-size: 12px; line-height: 1.55; color: #a9b1c3;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; min-height: 37px;
}
.mrd-market-chips { display: flex; gap: 6px; flex-wrap: wrap; }
.mrd-market-chip {
  font-size: 11px; padding: 1px 8px; border-radius: 999px;
  background: rgba(79, 124, 255, 0.12); color: #9db6ff; border: 1px solid rgba(79, 124, 255, 0.28);
}
.mrd-market-chip--muted { background: transparent; color: #6b7488; border-color: #262c3d; }

.mrd-market-footer { padding: 8px 12px 10px; display: flex; justify-content: flex-end; gap: 8px; }

/* 安装对话框 */
.install-step { margin-bottom: 16px; }
.install-step-label { font-size: 13px; color: #edeff5; font-weight: 500; margin-bottom: 8px; }
.install-url-row { margin-bottom: 8px; }
.install-url {
  display: block; padding: 8px 10px; border-radius: 8px; font-size: 12px;
  background: #10131b; border: 1px solid #262c3d;
  color: #9db6ff; word-break: break-all; font-family: Consolas, Menlo, monospace;
}
.install-url-actions { display: flex; gap: 8px; }
.install-pick {
  width: 100%; display: flex; align-items: center; justify-content: center; gap: 8px;
  padding: 14px 10px; border-radius: 8px; cursor: pointer;
  background: #10131b; border: 1px dashed #262c3d;
  color: #a9b1c3; font-size: 13px;
  transition: all 0.16s ease;
}
.install-pick:hover { border-color: #4f7cff; color: #9db6ff; }
.install-pick.picked {
  border-style: solid; border-color: #7ee2a8; color: #7ee2a8;
  background: rgba(126, 226, 168, 0.08);
}
.install-warn { margin-top: 4px; }
.custom-form :deep(.el-form-item) { margin-bottom: 12px; }
</style>
