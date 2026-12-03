<script setup>
// 技能市场页：卡片块展示 resources/skill_enhances/market.json 清单
// （id/名称/缩略图/描述/标签/网盘下载地址），支持检索 + 标签筛选。
// 分发模式：download 为网盘地址 → 用户自行下载 zip → 安装对话框上传安装
// （服务端解压到 skill_enhances/<id>/ 并注入 seed.json）。
// 另支持「导入自定义技能」：表单填写 seed.json 所需信息 + 选择 zip 自动安装。
import { computed, onMounted, reactive, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { fetchMarket, installMarketSkill, uninstallMarketSkill } from "../api/client.js";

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
</script>

<template>
  <div class="market-page">
    <!-- 顶部：搜索 + 标签筛选 + 导入 -->
    <div class="market-toolbar mrd-card">
      <el-input
        v-model="state.keyword"
        class="market-search"
        placeholder="搜索技能名称 / 描述 / 标签"
        clearable
        :prefix-icon="'Search'"
      />
      <div class="market-tags">
        <button
          v-for="t in allTags"
          :key="t"
          class="market-tag"
          :class="{ active: state.activeTags.includes(t) }"
          @click="toggleTag(t)"
        >{{ t }}</button>
        <span v-if="!allTags.length" class="market-tags-empty">暂无标签</span>
      </div>
      <div class="market-toolbar-right">
        <el-button size="small" type="primary" :icon="'Plus'" @click="openCustom">导入自定义技能</el-button>
        <el-button size="small" text :icon="'Refresh'" @click="reload">刷新</el-button>
      </div>
    </div>

    <!-- 卡片栅格 -->
    <div v-if="state.loading" class="market-loading" v-loading="true" element-loading-text="正在加载市场清单…" />
    <div v-else-if="!filteredSkills.length" class="market-empty">
      <el-icon :size="42"><Goods /></el-icon>
      <p>没有匹配的技能</p>
    </div>
    <div v-else class="market-grid">
      <div v-for="s in filteredSkills" :key="`${s.source}-${s.id}`" class="market-card mrd-card">
        <div class="market-thumb">
          <img v-if="s.thumbnail" :src="s.thumbnail" alt="" loading="lazy" @error="e => e.target.style.display = 'none'" />
          <div v-else class="market-thumb-fallback">
            <el-icon :size="34"><MagicStick /></el-icon>
          </div>
          <el-tag v-if="s.source === 'custom'" class="market-source-tag" size="small" type="warning" effect="dark">自定义</el-tag>
        </div>
        <div class="market-body">
          <div class="market-title-row">
            <span class="market-name" :title="s.name">{{ s.name }}</span>
            <el-tag v-if="s.installed" size="small" type="success" effect="dark" class="market-installed-tag">
              <el-icon :size="11" style="margin-right:3px"><Check /></el-icon>已安装
            </el-tag>
          </div>
          <p class="market-desc" :title="s.description">{{ s.description || "（无描述）" }}</p>
          <div class="market-chips">
            <span v-for="t in s.tags" :key="t" class="market-chip">{{ t }}</span>
            <span v-if="!(s.tags || []).length" class="market-chip market-chip--muted">无标签</span>
          </div>
        </div>
        <div class="market-footer">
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
.market-page { max-width: 1280px; margin: 0 auto; padding: 8px 6px 20px; }

/* 工具栏 */
.market-toolbar {
  display: flex; align-items: center; gap: 14px;
  padding: 10px 14px; margin-bottom: 14px; flex-wrap: wrap;
}
.market-search { width: 260px; }
.market-tags { display: flex; gap: 6px; flex-wrap: wrap; flex: 1; min-width: 120px; }
.market-tags-empty { font-size: 12px; color: var(--mrd-text-2); }
.market-tag {
  padding: 3px 12px; border-radius: 999px; font-size: 12px; cursor: pointer;
  background: var(--mrd-bg-3); border: 1px solid var(--mrd-border-soft); color: var(--mrd-text-1);
  transition: all 0.16s ease;
}
.market-tag:hover { color: var(--mrd-primary-soft); border-color: var(--mrd-primary); }
.market-tag.active {
  color: #fff; border-color: transparent;
  background: linear-gradient(135deg, var(--mrd-primary) 0%, var(--mrd-primary-2) 100%);
  box-shadow: 0 0 8px rgba(108, 92, 231, 0.5);
}
.market-toolbar-right { display: flex; gap: 8px; margin-left: auto; }

/* 加载/空态 */
.market-loading { height: 320px; border-radius: var(--mrd-radius); }
.market-empty {
  height: 320px; display: flex; flex-direction: column; align-items: center; justify-content: center;
  gap: 12px; color: var(--mrd-text-2); border: 1px dashed var(--mrd-border);
  border-radius: var(--mrd-radius);
}

/* 卡片栅格 */
.market-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 16px;
}
.market-card {
  display: flex; flex-direction: column; overflow: hidden;
}
.market-card:hover {
  transform: translateY(-3px);
  border-color: var(--mrd-primary);
  box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.03), 0 8px 24px rgba(0, 0, 0, 0.4),
    0 0 14px rgba(108, 92, 231, 0.25);
}
.market-thumb {
  position: relative; aspect-ratio: 16 / 10; flex: none;
  background: linear-gradient(135deg, #1a1f2e 0%, #232837 100%);
  border-bottom: 1px solid var(--mrd-border-soft);
}
.market-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.market-thumb-fallback {
  width: 100%; height: 100%; display: flex; align-items: center; justify-content: center;
  color: var(--mrd-primary-soft); opacity: 0.5;
}
.market-source-tag { position: absolute; top: 8px; right: 8px; }

.market-body { padding: 12px 14px 6px; flex: 1; min-height: 0; }
.market-title-row { display: flex; align-items: center; gap: 8px; }
.market-name {
  font-size: 15px; font-weight: 600; color: var(--mrd-text-0); flex: 1; min-width: 0;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.market-installed-tag { flex: none; }
.market-desc {
  margin: 8px 0 10px; font-size: 12.5px; line-height: 1.55; color: var(--mrd-text-1);
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
  overflow: hidden; min-height: 38px;
}
.market-chips { display: flex; gap: 6px; flex-wrap: wrap; }
.market-chip {
  font-size: 11px; padding: 1px 8px; border-radius: 999px;
  background: rgba(108, 92, 231, 0.14); color: #cfc7ff; border: 1px solid rgba(108, 92, 231, 0.3);
}
.market-chip--muted { background: var(--mrd-bg-3); color: var(--mrd-text-2); border-color: var(--mrd-border-soft); }

.market-footer { padding: 10px 14px 12px; display: flex; justify-content: flex-end; gap: 8px; }

/* 安装对话框 */
.install-step { margin-bottom: 16px; }
.install-step-label { font-size: 13px; color: var(--mrd-text-0); font-weight: 500; margin-bottom: 8px; }
.install-url-row { margin-bottom: 8px; }
.install-url {
  display: block; padding: 8px 10px; border-radius: 8px; font-size: 12px;
  background: var(--mrd-bg-3); border: 1px solid var(--mrd-border-soft);
  color: var(--mrd-primary-soft); word-break: break-all; font-family: Consolas, Menlo, monospace;
}
.install-url-actions { display: flex; gap: 8px; }
.install-pick {
  width: 100%; display: flex; align-items: center; justify-content: center; gap: 8px;
  padding: 14px 10px; border-radius: 8px; cursor: pointer;
  background: var(--mrd-bg-3); border: 1px dashed var(--mrd-border);
  color: var(--mrd-text-1); font-size: 13px;
  transition: all 0.16s ease;
}
.install-pick:hover { border-color: var(--mrd-primary); color: var(--mrd-primary-soft); }
.install-pick.picked {
  border-style: solid; border-color: var(--mrd-green); color: var(--mrd-green);
  background: rgba(34, 197, 94, 0.08);
}
.install-warn { margin-top: 4px; }
.custom-form :deep(.el-form-item) { margin-bottom: 12px; }
</style>
