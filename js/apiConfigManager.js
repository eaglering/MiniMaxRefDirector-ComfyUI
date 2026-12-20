import { app } from "../../scripts/app.js";
import { t } from "./i18n.js";

const API_PREFIX = "/minimax_ref/api";

export class APIConfigManager {
  constructor() {
    this.config = null;
    this.dialog = null;
    this.activeIdx = 0;
  }

  _toast(severity, summary, detail) {
    try {
      app.extensionManager?.toast?.add({
        severity,
        summary,
        detail: detail || "",
        life: 3000,
      });
    } catch {
      alert(`${summary}: ${detail || ""}`);
    }
  }

  async loadConfig() {
    const resp = await fetch(`${API_PREFIX}/config`);
    let data;
    try {
      data = await resp.json();
    } catch {
      throw new Error(t("Server responded with an error (HTTP {status})", { status: resp.status }));
    }
    if (!data.success) {
      throw new Error(data.error || t("Failed to load configuration"));
    }
    this.config = data.config;
  }

  async saveConfig() {
    const resp = await fetch(`${API_PREFIX}/config`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ config: this.config }),
    });
    const data = await resp.json();
    if (!data.success) {
      throw new Error(data.error || t("Failed to save"));
    }
  }

  open() {
    if (this.dialog) {
      this.closeDialog();
    }
    this.loadConfig()
      .then(() => this.render())
      .catch((e) => this._toast("error", t("Failed to load configuration"), e.message));
  }

  closeDialog() {
    if (this.dialog) {
      try {
        this.dialog.close();
      } catch {
        // ignore
      }
      this.dialog.remove();
      this.dialog = null;
    }
  }

  render() {
    const dialog = document.createElement("dialog");
    dialog.className = "minimax-api-manager-dialog";
    dialog.style.width = "720px";
    dialog.style.maxWidth = "92vw";
    dialog.style.maxHeight = "85vh";
    dialog.style.border = "1px solid #555";
    dialog.style.borderRadius = "8px";
    dialog.style.background = "#1e1e1e";
    dialog.style.color = "#eee";
    dialog.style.padding = "0";
    dialog.style.overflow = "hidden";

    // ---- header ----
    const header = document.createElement("div");
    header.style.display = "flex";
    header.style.alignItems = "center";
    header.style.justifyContent = "space-between";
    header.style.padding = "12px 16px";
    header.style.background = "#2a2a2a";
    header.style.borderBottom = "1px solid #444";

    const title = document.createElement("h2");
    title.textContent = t("MiniMax API Manager");
    title.style.margin = "0";
    title.style.fontSize = "16px";
    header.appendChild(title);

    const closeBtn = document.createElement("button");
    closeBtn.textContent = "✕";
    closeBtn.type = "button";
    closeBtn.style.background = "transparent";
    closeBtn.style.border = "none";
    closeBtn.style.color = "#aaa";
    closeBtn.style.fontSize = "18px";
    closeBtn.style.cursor = "pointer";
    closeBtn.onclick = () => this.closeDialog();
    header.appendChild(closeBtn);

    // ---- content ----
    const content = document.createElement("div");
    content.style.padding = "16px";
    content.style.overflowY = "auto";
    content.style.maxHeight = "calc(85vh - 120px)";

    const tabs = document.createElement("div");
    tabs.style.display = "flex";
    tabs.style.flexWrap = "wrap";
    tabs.style.gap = "8px";
    tabs.style.marginBottom = "16px";
    tabs.style.borderBottom = "1px solid #444";
    tabs.style.paddingBottom = "8px";

    const panel = document.createElement("div");

    const refreshTabs = () => {
      tabs.innerHTML = "";
      this.config.services.forEach((svc, idx) => {
        const tab = document.createElement("button");
        tab.textContent = svc.name || svc.id;
        tab.type = "button";
        tab.style.padding = "6px 12px";
        tab.style.cursor = "pointer";
        tab.style.border = "1px solid #555";
        tab.style.borderRadius = "4px";
        tab.style.background = idx === this.activeIdx ? "#3a86ff" : "#2a2a2a";
        tab.style.color = idx === this.activeIdx ? "#fff" : "#ddd";
        tab.onclick = () => {
          this.activeIdx = idx;
          refreshTabs();
          renderPanel();
        };
        tabs.appendChild(tab);
      });
      // llama-server 进程配置页（SPA 的 llama-server 模式从这里取路径/端口）
      const lsTab = document.createElement("button");
      lsTab.textContent = "llama-server";
      lsTab.type = "button";
      lsTab.style.padding = "6px 12px";
      lsTab.style.cursor = "pointer";
      lsTab.style.border = "1px solid #555";
      lsTab.style.borderRadius = "4px";
      const lsIdx = this.config.services.length;
      lsTab.style.background = this.activeIdx === lsIdx ? "#3a86ff" : "#2a2a2a";
      lsTab.style.color = this.activeIdx === lsIdx ? "#fff" : "#ddd";
      lsTab.onclick = () => {
        this.activeIdx = lsIdx;
        refreshTabs();
        renderPanel();
      };
      tabs.appendChild(lsTab);
      // strata 进程配置页（SPA 的 strata 模式从这里取路径/端口/附加参数）
      const stTab = document.createElement("button");
      stTab.textContent = "strata";
      stTab.type = "button";
      stTab.style.padding = "6px 12px";
      stTab.style.cursor = "pointer";
      stTab.style.border = "1px solid #555";
      stTab.style.borderRadius = "4px";
      const stIdx = this.config.services.length + 1;
      stTab.style.background = this.activeIdx === stIdx ? "#3a86ff" : "#2a2a2a";
      stTab.style.color = this.activeIdx === stIdx ? "#fff" : "#ddd";
      stTab.onclick = () => {
        this.activeIdx = stIdx;
        refreshTabs();
        renderPanel();
      };
      tabs.appendChild(stTab);
      // ollama 进程配置页（可执行文件路径 + 端口，按需拉起 ollama serve）
      const omTab = document.createElement("button");
      omTab.textContent = "ollama";
      omTab.type = "button";
      omTab.style.padding = "6px 12px";
      omTab.style.cursor = "pointer";
      omTab.style.border = "1px solid #555";
      omTab.style.borderRadius = "4px";
      const omIdx = this.config.services.length + 2;
      omTab.style.background = this.activeIdx === omIdx ? "#3a86ff" : "#2a2a2a";
      omTab.style.color = this.activeIdx === omIdx ? "#fff" : "#ddd";
      omTab.onclick = () => {
        this.activeIdx = omIdx;
        refreshTabs();
        renderPanel();
      };
      tabs.appendChild(omTab);
    };

    const renderPanel = () => {
      panel.innerHTML = "";
      // ollama 配置页：可执行文件路径 + 端口（按需拉起 ollama serve）
      if (this.activeIdx === this.config.services.length + 2) {
        const om = this.config.ollama || (this.config.ollama = { path: "", port: 11434 });
        panel.appendChild(
          this._row(
            "ollama.exe 路径",
            this._input(om.path, (v) => (om.path = v.trim()), false, "text",
              "如 D:\\Program Files\\Ollama\\ollama.exe（外部运行 Ollama App 可留空）")
          )
        );
        panel.appendChild(
          this._row("端口", this._input(om.port, (v) => (om.port = parseInt(v, 10) || 11434)))
        );
        const help = document.createElement("div");
        help.style.marginTop = "12px";
        help.style.fontSize = "12px";
        help.style.color = "#aaa";
        help.textContent =
          "Ollama 本地服务：himo / 生成任务使用 ollama 模式但未运行时，会按此路径与端口" +
          "自动拉起 ollama serve（定时轮询 /api/tags 直到就绪，无硬超时），启动后记录 PID，" +
          "工作流采样前与 ComfyUI 退出时自动关闭。外部已运行的 Ollama App 无需配置路径，插件直接复用。";
        panel.appendChild(help);
        return;
      }
      // strata 配置页：只维护启动入口与端口，启动参数统一在 SPA LLM 设置里选择
      if (this.activeIdx === this.config.services.length + 1) {
        const st = this.config.strata || (this.config.strata = { path: "", port: 8080 });
        panel.appendChild(
          this._row(
            "可执行文件 / 启动脚本路径",
            this._input(st.path, (v) => (st.path = v.trim()), false, "text",
              "如 D:\\Program Files\\strata\\bin\\strata.cmd（外部运行 Strata App 时可留空）")
          )
        );
        panel.appendChild(
          this._row("端口", this._input(st.port, (v) => (st.port = parseInt(v, 10) || 8080)))
        );
        const help = document.createElement("div");
        help.style.marginTop = "12px";
        help.style.fontSize = "12px";
        help.style.color = "#aaa";
        help.textContent =
          "Strata 本地推理引擎（Niko1221/Strata，OpenAI 兼容 API，默认端口 8080），下载地址：" +
          "https://github.com/Niko1221/Strata。" +
          "这里只填写启动脚本路径与端口；模型文件、上下文、KV、并发等参数全部在 " +
          "SPA「全局参数 → LLM 设置 → Strata」中用下拉框选择，运行时由代码自动生成 launch 命令。" +
          "Strata 已在外部运行时无需配置路径，插件直接复用该服务。";
        panel.appendChild(help);
        return;
      }
      // llama-server 配置页：可执行文件路径 + 端口（SPA llama-server 模式共用）
      if (this.activeIdx >= this.config.services.length) {
        const ls = this.config.llama_server || (this.config.llama_server = { path: "", port: 8321 });
        panel.appendChild(
          this._row(
            "可执行文件路径",
            this._input(ls.path, (v) => (ls.path = v.trim()), false, "text",
              "如 D:\\llama.cpp\\llama-server.exe")
          )
        );
        panel.appendChild(
          this._row("端口", this._input(ls.port, (v) => (ls.port = parseInt(v, 10) || 8321)))
        );
        const help = document.createElement("div");
        help.style.marginTop = "12px";
        help.style.fontSize = "12px";
        help.style.color = "#aaa";
        help.textContent =
          "llama.cpp 官方发布的 llama-server 二进制（CUDA 版自动走 GPU），下载地址：" +
          "https://github.com/ggml-org/llama.cpp/releases。" +
          "SPA「全局参数 → LLM 设置」选择 llama-server 模式时自动使用这里的路径与端口；" +
          "GGUF / mmproj、上下文、GPU 层数、线程数全部在 SPA 内用下拉框选择。" +
          "修改端口后需重启 llama-server 生效。";
        panel.appendChild(help);
        return;
      }
      const svc = this.config.services[this.activeIdx];
      if (!svc) return;

      panel.appendChild(
        this._row(
          t("Provider name"),
          this._input(svc.name, (v) => (svc.name = v))
        )
      );
      panel.appendChild(
        this._row(t("Base URL"), this._input(svc.base_url, null, true))
      );
      panel.appendChild(
        this._row(
          t("API Key"),
          this._input(svc.api_key || "", (v) => (svc.api_key = v), false, "password")
        )
      );
      panel.appendChild(
        this._row(
          t("Default LLM"),
          this._modelSelect(
            svc.llm_models,
            this.config.current.llm.service === svc.id
              ? this.config.current.llm.model
              : "",
            (v) => {
              this.config.current.llm = { service: svc.id, model: v };
            }
          )
        )
      );
      panel.appendChild(
        this._row(
          t("Default VLM"),
          this._modelSelect(
            svc.vlm_models,
            this.config.current.vlm.service === svc.id
              ? this.config.current.vlm.model
              : "",
            (v) => {
              this.config.current.vlm = { service: svc.id, model: v };
            }
          )
        )
      );

      const help = document.createElement("div");
      help.style.marginTop = "12px";
      help.style.fontSize = "12px";
      help.style.color = "#aaa";
      help.textContent = t("ApiKeyHint");
      panel.appendChild(help);
    };

    content.appendChild(tabs);
    content.appendChild(panel);

    // ---- footer ----
    const footer = document.createElement("div");
    footer.style.display = "flex";
    footer.style.justifyContent = "flex-end";
    footer.style.gap = "10px";
    footer.style.padding = "12px 16px";
    footer.style.background = "#2a2a2a";
    footer.style.borderTop = "1px solid #444";

    const cancelBtn = document.createElement("button");
    cancelBtn.textContent = t("Cancel");
    cancelBtn.type = "button";
    cancelBtn.className = "p-button p-component p-button-secondary";
    cancelBtn.style.cursor = "pointer";
    cancelBtn.onclick = () => this.closeDialog();
    footer.appendChild(cancelBtn);

    const saveBtn = document.createElement("button");
    saveBtn.textContent = t("Save");
    saveBtn.type = "button";
    saveBtn.className = "p-button p-component p-button-primary";
    saveBtn.style.cursor = "pointer";
    saveBtn.onclick = async () => {
      try {
        await this.saveConfig();
        this.closeDialog();
        this._toast("success", t("Saved successfully"), t("API configuration saved"));
      } catch (e) {
        this._toast("error", t("Failed to save"), e.message);
      }
    };
    footer.appendChild(saveBtn);

    dialog.appendChild(header);
    dialog.appendChild(content);
    dialog.appendChild(footer);

    document.body.appendChild(dialog);
    dialog.showModal();
    this.dialog = dialog;

    // 点击遮罩（backdrop）关闭
    dialog.addEventListener("click", (e) => {
      if (e.target === dialog) {
        this.closeDialog();
      }
    });

    refreshTabs();
    renderPanel();
  }

  _row(label, control) {
    const row = document.createElement("div");
    row.style.marginBottom = "12px";
    const lbl = document.createElement("label");
    lbl.textContent = label;
    lbl.style.display = "block";
    lbl.style.marginBottom = "4px";
    lbl.style.color = "#ddd";
    row.appendChild(lbl);
    row.appendChild(control);
    return row;
  }

  _input(value, onChange, readonly = false, type = "text", placeholder = "") {
    const input = document.createElement("input");
    input.type = type;
    input.value = value || "";
    input.readOnly = readonly;
    if (placeholder) input.placeholder = placeholder;
    input.style.width = "100%";
    input.style.padding = "6px";
    input.style.boxSizing = "border-box";
    input.style.background = readonly ? "#222" : "#1a1a1a";
    input.style.color = "#eee";
    input.style.border = "1px solid #555";
    input.style.borderRadius = "4px";
    if (onChange) input.onchange = (e) => onChange(e.target.value);
    return input;
  }

  _modelSelect(models, selected, onChange) {
    const select = document.createElement("select");
    select.style.width = "100%";
    select.style.padding = "6px";
    select.style.background = "#1a1a1a";
    select.style.color = "#eee";
    select.style.border = "1px solid #555";
    select.style.borderRadius = "4px";

    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = t("Select Model");
    select.appendChild(empty);

    (models || []).forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m;
      opt.textContent = m;
      if (m === selected) opt.selected = true;
      select.appendChild(opt);
    });

    select.onchange = (e) => onChange(e.target.value);
    return select;
  }
}
