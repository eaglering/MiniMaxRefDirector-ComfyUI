# MiniMaxRefDirector-ComfyUI


**v4.1.0** — 面向 MiniMax H3 Reference-to-Video 的「导演式」多段分镜工作流。

ComfyUI 自定义节点包：在时间线上编排多段镜头，用 VLM 自动撰写分镜提示词，绑定参考图 / 参考视频 / 参考音频，逐段生成视频并跨段衔接（motion context），最终按顺序合并输出。

---

## 特性

- **时间线导演（Timeline Editor）**：在 Director 节点内直接编排多段时间线，每段独立设置提示词、时长、镜头、参考素材，所见即所得。
- **VLM 智能提示词写作**：可选多种 VLM 服务（API 或本地 llama-cpp），根据画面描述自动生成分镜提示词；输出语言跟随你的输入（中文输入出中文，英文输入出英文）。
- **导演向快捷控件**：分镜编辑器一键多选运镜 / 景别 / 构图 / 微表情，随生成请求注入提示词；运镜支持时间线级全局默认与分段继承 / 覆盖，空选择即交由模型自由书写。
- **MiniMax H3 Reference-to-Video**：为 H3 视频生成提供 reference 条件（参考图 / 参考视频 / 参考音频）。
- **Hybrid Loader**：`fl2va`（高质量基底）+ `ref2va`（参考条件覆盖）混合加载，兼顾质量与参考跟随。
- **视频素材条**：
  - 生成视频自动回填到素材条；
  - 拖拽上传本地文件；
  - 多选后**按选中顺序**合并视频；
  - 多 Tab / 多工作流互不干扰（按节点隔离存储）。
- **API 配置面板**：在 ComfyUI Settings 中可视化配置多家服务商。

## 安装

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/<your-repo>/MiniMaxRefDirector-ComfyUI.git
cd MiniMaxRefDirector-ComfyUI
pip install -r requirements.txt   # av / soundfile / playwright，其余由 ComfyUI 自带
```

重启 ComfyUI 后即可在节点列表中看到本包全部节点。

> 提示：前端 JS 改动后需强制刷新浏览器（Ctrl+F5）；后端 Python 改动需重启 ComfyUI；`prompt/` 下的提示词模板每次调用时读取，即时生效。

## 节点

| 节点类名 | 功能 |
| --- | --- |
| `MiniMaxRefDirector` | 时间线导演：管理多段分镜时间线，汇总参考素材与全局配置，输出 `guide_data` |
| `MiniMaxRefGuide` | 分镜引导：在循环（如 Easy-Use forLoop）中逐段取出 `guide_data`，构建 H3 的 positive conditioning 与 latent |
| `MiniMaxRefSubject` | 主体分析：配置 VLM，分析/绑定视频中的主体，输出 subject 参考数据 |
| `MiniMaxRefJoinString` | 字符串拼接 / 模板占位符替换，用于组装提示词模板 |
| `MiniMaxRefMergeVideosFromPaths` | 按给定顺序合并多个视频文件（ffmpeg 拼接） |
| `MiniMaxRefSaveImage` | 保存图像到输出目录 |
| `MiniMaxRefSaveAudio` | 保存音频到输出目录 |
| `MiniMaxRefHybridLoader` | fl2va + ref2va 混合加载器：加载基底模型并叠加参考条件覆盖 |
| `MiniMaxRefPureVRAM` | 清理 VRAM / 卸载模型，防止长时间批量生成导致显存耗尽 |
| `MiniMaxRefDirectorSPA` | **导演台入口**：选择图中已有的 `MiniMaxRefDirector` 节点，新标签页打开 SPA 导演台（Vue3 + Element Plus 单文件页面），编辑结果写回该节点的 `timeline_data` |

## 导演台（SPA）

`MiniMaxRefDirectorSPA` 节点在新标签页打开独立的导演台页面，数据结构与 `timeline_data`
完全一致，旧工作流与 Director 节点现有面板不受影响。

- **打开方式**：添加 `MiniMax Ref Director` → `MiniMax Director SPA` 节点 → 下拉选择目标
  超级导演节点（图中仅一个时自动选中）→ 点「打开导演台」。
- **保存机制**：编辑后 500ms 防抖自动保存至服务端
  （`user/default/MiniMaxRefDirector/spa/state/{node_id}.json`），
  再经 WebSocket 回写目标节点 widget；刷新/重开标签页不丢数据。
- **四个菜单**：全局参数（基础设置 / LLM：llama-cpp·API·Ollama·DeepSeek 代理 / 全局提示词）、
  主体管理、分镜（三栏：分镜列表 + 提示词与技能 + 参数/预览）、视频生成记录（多选合并 / 无损合并）。
- **分镜级主体**：分镜预览中每个被引用的主体都可单独「自定义」（深拷贝该主体及其引用资源），
  仅对当前分镜生效；未自定义的主体继续跟随全局主体。

构建 SPA（前端源码在 `spa/`，产物 `js/spa/index.html` 已入仓，通常无需重新构建）：

```bash
cd spa
npm install
npm run build   # → ../js/spa/index.html（JS/CSS 全内联的单文件）
```

### 开发模式（热更新）

改前端不必每次手动构建，用 Vite dev server 联调：

```bash
cd spa
npm install
npm run dev     # http://127.0.0.1:5173
```

- 后端请求（`/minimax_ref`、`/view`、`/upload` 等）由 `vite.config.js` 的 `server.proxy`
  转发到 ComfyUI（默认 `http://127.0.0.1:8188`）。端口不同时：
  PowerShell `$env:COMFY_URL="http://127.0.0.1:8188"; npm run dev`，bash 用
  `COMFY_URL=... npm run dev` 前缀。
- 打开 `http://127.0.0.1:5173/?node_id=<节点ID>` 直接加载该节点状态；不带 `node_id` 时进入
  `dev` 沙盒（状态存 `state/dev.json`，不会影响真实节点）。顶栏的 `DEV` 标记表示当前是 dev 构建，
  旁边的「节点」标签可点击切换 node_id。
- 想从 ComfyUI 里一键打开 dev 页面（携带真实节点 ID），把 `js/spa-node.js` 顶部的
  `SPA_DEV_ORIGIN` 改为 `"http://127.0.0.1:5173/"` 后刷新 ComfyUI 页面即可。
- 功能调试完成后执行 `npm run build` 更新 `js/spa/index.html`（提交前必须重新构建，
  运行时不依赖 dev server）。

DeepSeek / 豆包 / 千问代理模式通过 CDP 附加用户真实浏览器（`--remote-debugging-port=9222`）完成网页会话自动化，无需安装任何浏览器扩展（LLM 设置面板可一键启动浏览器）。

## 使用流程

1. 打开示例工作流 `workflow/MinimaxH3 V3 示例.json`（或从节点列表手动搭建）。
2. 在 `MiniMaxRefDirector` 中打开时间线编辑器：添加素材（拖拽或上传）、编排分段、设置时长与镜头语言。
3. 在 `MiniMaxRefSubject` 中配置主体分析与 VLM（如需自动生成提示词）。
4. `MiniMaxRefGuide` 置于循环内，逐段取出 `guide_data` 构建 conditioning，送入 H3 采样器生成视频。
5. 生成结果自动回填 Director 素材条；多选素材后可**按选中顺序**合并，得到完整成片。

> 推荐搭配 [ComfyUI-H3-Motion-Context-MultiRef](https://github.com/NikoDemon80/ComfyUI-H3-Motion-Context-MultiRef) 使用，以实现跨段 motion context 衔接（相邻段尾部画面作为下一段参考）。v3.1.1 起仅依赖 MultiRef 变体，旧版 `ComfyUI-H3-Motion-Context` 需从 `custom_nodes` 中移除或改名为 `.disable`。

## 提示词模板

| 文件 | 说明 |
| --- | --- |
| `prompt/minimaxh3_custom_ref2v_prompt_writing.txt` | 自定义写作提示词：交给 VLM 按给定结构生成分镜 JSON |
| `prompt/minimaxh3_official_ref2v_prompt_writing.txt` | 官方写作提示词：使用官方推荐的提示词策略 |

模板为纯文本，可在不改代码的前提下调整提示词策略（**输出语言跟随用户输入**、标点跟随输出语言等规则已内建）。

## 主体绑定语义（前后端契约）

主体引用的**权威实现**是后端 `lib/prompt.py` 的 `build_h3_subject_bindings()`（运行时生成
`subject_definitions` / `retention_analysis` / `images` / `audios` / `videos`，亦由
`POST /minimax_ref/api/h3/build_subject_bindings` 暴露给旧导演台）。SPA 分镜预览
（`spa/src/components/storyboard/ShotPreview.vue`）用 JS 复刻同一语义以保持实时响应，
**两侧必须一致**；修改任一侧的绑定规则时，务必按下表逐条核对另一侧。

| # | 规则 | 权威实现（Python） | SPA 预览（JS） |
| --- | --- | --- | --- |
| 1 | 扫描字段仅限 H3 四字段（`summary` / `detailed_description` / `overall_soundscape` / `non_diegetic_music`），**不含段提示词原文**（运行时只解析 `prompt_json`） | `prompt.py` `build_h3_subject_bindings`（`_extract_h3_name_mentions` 调用处） | `mentionedNames` computed 的 `roots` |
| 2 | 标签语义：`<@名字>` 为引用；`<#名字:对白>` 为对白（该主体即"说话者"） | `_H3_NAME_RE` / `_H3_DIALOGUE_RE` | `NAME_TAGS_RE` / `dialogueSpeakers` |
| 3 | 递归展开：被引用主体 `description` 内的提及递归绑定（已见集合防自引用死循环） | `_extract_h3_subject_mentions` | `mentionedNames` 的递归处理 |
| 4 | `additionSubject` 手动添加的主体追加绑定 | 对应循环 | `mentionedNames` 规则 3 |
| 5 | **audioRef 仅对对白说话者绑定**：纯 `<@名字>` 引用（无对白）的主体不绑音频——`audios` 不会收录其参考音频 | `prompt.py` dialogues 循环内的音频绑定分支 | 参考音频卡仅对 `dialogueSpeakers` 名下的 Audio 子主体展示 |
| 6 | audioRef 绑定前置条件：指向的 Audio 主体 `audioFile` 非空，否则记入 `unmatched_mentions` | `prompt.py` `if not audio_file` 分支 | 参考音频卡要求 `audioFile` 非空 |
| 7 | **音频轨抑制（suppress_audio）**：音轨启用且本段帧范围内存在音频片段时，audioRef 不绑 `audios`（音频经 `master_audio` / `clip_audio` 直传），仅保留 mapping 供前端展示 | `prompt.py` `suppress_audio = len(seg_audio) > 0`；`lib/audio.py` `fill_audio_gaps`（范围内无真实音频段时返回 `[]`，静音填充段不算） | `segHasAudioTrack()`（音轨启用 + 本段 `startFrames`/`durationFrames` 与 `ws.timeline.audioSegments` 的 `start`/`length` 有重叠） |
| 8 | 段级主体合并：全局 `subject_data` 为底，`seg.subjectsOverride` 副本按 `name` 替换、新主体追加 | `director.py` 段级 override 合并 | `mergeSegmentSubjects`（override 副本优先） |

> 一致性快速验证方法：对同一段分镜，对比 SPA 分镜预览展示的引用卡集合与 `preview as text`
> 节点输出的 `guide_data.timeline_data[i].subjects` / `audios`——两者应完全一致。
> 段 1 有对白（`<#薇菈:...>`）→ `audios` 收录其参考音频；段 0/2/3 无对白 → `audios` 为空。

## API 配置

进入 ComfyUI **Settings** → 打开「API Manager / API 配置」面板：

- 选择服务商（智谱 GLM、Moonshot、通义 Qwen、豆包 Doubao、OpenAI 兼容等），填写 API Key。
- 节点侧 `api_provider` 下拉会自动同步已配置的服务商。
- VLM 模式可选：
  - **API**：走云端 VLM 服务；
  - **llama-cpp / transformers**：本地部署视觉模型（需自备模型文件）。

## 目录结构

```
MiniMaxRefDirector-ComfyUI/
├── __init__.py            # 节点注册
├── director.py            # 时间线导演节点
├── guide.py               # 分镜引导节点
├── subject.py             # 主体分析节点
├── server.py              # 后端 API（素材上传、视频合并、VLM 分析等）
├── api_config.py          # API 服务商配置
├── lib/                   # 辅助节点与核心逻辑（prompt / h3 / video / audio / image / llm / hybrid / utils）
├── js/                    # 前端 UI（时间线编辑器、素材条、API 配置面板等）
├── prompt/                # 提示词模板
├── workflow/              # 示例工作流
├── requirements.txt       # 依赖（av）
└── pyproject.toml
```

## 更新日志

### v4.1.0

- **Himo 会话创建简化**：新增会话不再弹窗，点击「+」直接创建 `New Chat` 会话并切换；创建时不再要求填写标题、预选技能或指定 LLM，技能保持可选，不选技能不注入文档。
- **Himo 会话自动命名与 LLM 锁定**：所有会话（手动新建、转 H3、分镜导入等）首次发送用户消息时，标题自动改为该消息前 16 个字；首次发送前仍可切换 LLM，首次发送后当前生效模式写入会话并锁定，聊天区与 store 层均禁止再切换。旧存档按是否已有用户消息兼容回填。
- **任务技能支持单选**：`configureImport` 的 `taskList` 项新增可选 `multiple` 字段（默认 `true`）；`multiple: false` 时任务技能 UI 渲染为 radio，仅保留一个选择，默认选中第一个技能文档；多选任务行为不变。
- **主体引用资源自动 @**：主体引用资源上传资源文件后，自动在主体描述末尾追加 `<@主体名称>`，名称为上传后生成的对应引用主体名称；重复引用不重复追加。
- **首帧引导视频尾帧参与生成**：分镜上传首帧引导视频且引导强度大于 0 时，优先解码该视频尾帧作为本分镜首帧 motion context，优先于上一分镜生成视频 `prev_tail`，第一分镜同样生效；未上传时保持原有跨段衔接行为。

### v4.0.2

- **主体卡「参考音频」Tab 化**：Subject 卡参考音频行改为双页签——「参考音频」（上传/播放/移除，行为不变）与「参考音频提示词」（编辑 `voicePrompt`，支持 `<@主体>` 引用高亮；新增「提示词增强」（PromptEnhanceDialog）与「生成提示词」（通用 SubjectPromptDialog，音频设计分类，初始描述优先已有提示词、回退主体描述）），样式对齐分镜参数首/尾帧 Tab。
- **分镜参数首/尾帧图 Tab 化**：分镜参数中首帧图/尾帧图改为「图 / 提示词」双页签——提示词页签内编辑 `firstFramePrompt` / `lastFramePrompt`（支持 `<@主体>` 引用高亮），并提供「提示词增强」与「生成提示词」按钮（复用 PromptEnhanceDialog 与通用 SubjectPromptDialog，`open({ description })` 按次覆盖初始描述）。
- **SubjectPromptDialog 通用化**：「生成提示词」弹窗支持外部传入标题 / 技能分类 / 字段文案 / 初始描述，`open({ description })` 按次覆盖；主体卡片旧用法（只传 subject）零改动兼容。
- **网页会话代理会话管理**：`complete()` 新建会话的删除由后台异步线程改回**同步执行**（返回时 chat_id 存亡状态确定）；新增 `keep_session` 参数全链路透传（`webchat_cdp.complete` → `/spa/webchat/complete` → `llm.js` → `deepseekImport.js`）——导入流程的长上下文会话（故事正文、大纲、分镜设计、H3 批量转换）传 `keepSession: true` 跳过"用完即删"，由「清理会话/结束会话」按钮统一清理；一次性生成/翻译维持同步删除不变。

### v4.0.1

- **技能系统资源目录重构**：技能流程模板 `resources/skills/` → `resources/skill_flows/`（成员与文件格式不变）；技能文档 `install/skill_docs/` → `resources/skill_docs/`；词典种子由 `install/skill_seed.py`（Python 硬编码）改为 `resources/skill_words/seed.json`（纯 JSON 数据），`lib/skill_db.py` 种子装载同步调整——首次安装只读 JSON，不再执行代码。
- **主体「提示词增强」**：新增增强技能池 `resources/skill_enhances/`（`seed.json` 登记 md 提示词与 script 后处理技能，含 general-enhance 通用增强与示例脚本 `upper_case_demo.py`）；SPA 主体卡片新增「提示词增强」弹窗（`PromptEnhanceDialog.vue`，与「生成提示词」互不影响）；服务端新增端点：`GET /spa/skill_enhances`（技能列表）、`GET /spa/skill_enhance/content`（md 全文）、`GET /spa/skill_enhance/sample`（结果样本图预览，路径受限）、`POST /spa/prompt_enhance`（md 注入 system → LLM 全模式生成 → script 技能 `run(text, ctx)` 链式后处理，脚本 30 秒超时、目录路径校验防穿越）；增强结果支持复制或直接填入主体描述。
- **中→英翻译磁盘缓存**：以源提示词 + LLM 配置的 md5 为键，持久化到 `install/en_translate_cache.json`（上限 800 条按时间淘汰，原子写 + 线程锁）。同提示词重复运行直接复用上次翻译结果，跳过 LLM 翻译调用；中文内容变化或切换翻译模型自动失效重翻。
- **修复 SPA 启动器目标节点被重置**：目标节点下拉框重新获得焦点（如切走浏览器标签页再切回）时不再强制重置为本节点，仅已选目标被删除时回落；SPA 页面右上角「运行」改为先强制落盘暂存再入队工作流，避免编辑后立刻运行读到旧数据。
- 其他：`install/` 运行时产物全部不入库（仅保留 `.gitignore` 与 `__init__.py`）；storyboard-design 技能提示词微调；网页会话 CDP 通道与 DeepSeek 分镜导入适配调整。

### v4.0.0

- **全新 SPA 导演台（Vue3 + Element Plus 单页应用）**：新增 `MiniMaxRefDirectorSPA` 节点，新标签页打开独立导演台，编辑结果经服务端落盘（`user/default/MiniMaxRefDirector/spa/state/{node_id}.json`）并通过 WebSocket 回写目标节点 `timeline_data`，刷新/重开不丢数据：
  - **四个菜单**：全局参数（基础设置 / LLM / 全局提示词 / 技能词典 / 技能文档）、主体管理、分镜（三栏：分镜列表 + 提示词与技能 + 参数/预览）、视频生成记录；
  - **视频生成记录**：多选按顺序合并、无损合并后台任务、记录删除；
  - **分镜级主体**：分镜预览中被引用的主体可单独「自定义」（深拷贝主体及其引用资源），仅对当前分镜生效；
  - 前端源码在 `spa/`（Vite 构建，产物 `js/spa/index.html` 已入仓），支持 dev server 热更新联调。
- **网页会话 LLM 代理（DeepSeek / 豆包 / 千问）**：新增 CDP 网页会话通道（`lib/webchat_cdp.py` + `webchat_cdp_driver/`），通过 Playwright 附加用户真实 Chrome（`--remote-debugging-port=9222`）完成网页会话自动化，无需浏览器扩展，也无需 `playwright install` 下载浏览器；LLM 设置面板可一键启动浏览器，未安装 playwright 时其余 LLM 模式不受影响。
- **DeepSeek 分镜导入**：SPA 分镜页新增导入对话框，可从 DeepSeek 网页会话导入分镜脚本并解析为时间线片段（`spa/src/utils/deepseekImport.js` 导入管线，支持回读校验与调试）。
- **技能系统（Skill）**：提示词模板迁移为技能库（`resources/skills/`，含 audio-design / character-design / firstframe-design / h3-prompt-builder / story-design / storyboard-design 等，`prompt.md` + `skill.json`）；新增 SQLite 技能词典存储与 CRUD（`lib/skill_db.py`）、技能备注（`lib/skill_notes.py`）与首次安装种子数据（`install/skill_seed.py`）；分镜生成可按技能注入写作规范。
- **llama-server 配置页与 SPA LLM 全局默认**：新增本地 llama-server 配置页（`lib/llama_server.py`），SPA 的 LLM 全局默认配置支持多级回退。
- **master_audio 落盘登记**：主音频文件登记到生成记录，配合视频记录的无损合并后台任务使用。
- **移除 director 节点 `video_mode` 选项**及相关的自动翻译开关逻辑，提示词写作统一由技能与 LLM 链路承担。
- 依赖更新：`requirements.txt` 新增 `playwright>=1.40.0`（仅网页会话代理模式需要）。

### v3.1.9

- **插件 / LoRA 依赖管理节点（`MiniMax Ref Ext Manager`）**：新增工具节点（MiniMax Ref Director/Utils），节点体上「打开管理面板」按钮弹出可拖拽/缩放面板，展示当前工作流用到的全部自定义节点归属插件与 LoRA 引用：
  - 已安装插件按目录列出并标注「工作流用到」，git 仓库型插件可一键 `git pull` 更新；
  - 工作流用到但本地缺失的插件：后端经 ComfyUI-Manager 数据库（`custom-node-list.json` + `node_db/*`，惰性读取 + 进程级缓存）给出候选仓库，选中后一键 `git clone` 到 `custom_nodes`；
  - LoRA：比对 `models/loras` 目录（名称 / 子目录 / 去扩展名 stem 匹配）；缺失引用可经 **ModelScope**（填 `owner/name` 或模型页链接 → 列出模型文件 → 选择下载）落盘到 `models/loras`；
  - 安装 / 更新完成后需重启 ComfyUI 生效（面板内有提示）。后端路由挂载于 `server.py` 现有 `/minimax_ref/api/ext/*` 组，逻辑见 `ext_mgmt.py` / `ext_node.py`。
- **片段级「降噪」开关**：分镜编辑器「引导强度」控件下方新增「降噪」开关与可折叠参数（起始α / 末端α / 斜坡 / 随机种子）。开启后 Guide 在 motion-context 路径内嵌调用 ComfyUI-H3-Context-Noise 注入锥形噪声（`tail_frames` 自动取该段引导强度吸附后的合法 H3 run）：
  - prev_tail / frames 路径：`MiniMaxH3ContextTaperNoise`；
  - 该插件未安装或调用失败时自动降级跳过（告警日志，行为等同未开启），不阻断执行。
  - 
### v3.1.8

- **优化主体参考绑定**：
  - 绑定链路收敛到后端统一服务 `/h3/build_subject_bindings`：subject 定义（subject_definition）、保留分析（retention_analysis）与图片 / 音频 / 视频媒体清单由后端一次生成，前端（画布与分镜编辑器）直接消费结果，替代原先各处的本地拼装，多段复用与结果一致性更稳。
  - 描述区输入 `@` 唤起主体选择器，快速插入 `<@主体>` 引用并自动完成绑定；引用类子主体按类型自动命名（图片 1 / 视频 1 / 音频 1）并回收复用，音频引用自动回写父主体的音轨绑定（audioRef）。
  - 保留描述支持段级覆盖：编辑器中针对某段手动指定的 retention 优先于主体卡片默认值。
  - 生成前对「被 @ 提及 / 已添加但未定义」的主体给出未匹配提醒，避免绑定静默丢失。
- **提示词导演向快速功能**：
  - 分镜编辑弹窗新增导演控制列：**运镜 / 景别 / 构图 / 微表情** 均为一键多选快捷标签（chip），点选即随该段生成请求注入；音频段自动隐藏运镜与表演控件。
  - 运镜支持时间线级「全局默认」（设置菜单），未单独设置的段自动跟随；任一段可点选覆盖为自定义，或一键清除回到「跟随默认 / 自由」，空选择即交由模型自由书写，避免技术标签污染正文。
  - 微表情内置表演提示词库（抿唇 / 转瞬微笑 / 视线游移等），支持从本地 JSON 导入自定义词库扩充；选中后由 LLM 按各镜头情绪织入克制写实的表演描写，中文输出下自然意译为中文。
  - 生成结果支持一键复制完整 H3 提示词（带剪贴板反馈）。
- **翻译链路运镜保真**：中 → 英翻译时把镜头运动改写为 `camera motion, ...` 触发短语并保护引号内容，确保下游运镜 LoRA 精确触发、台词/标语不被改写。
- **片段级「双采」输出（Second Pass）**：任一片段右键菜单可标记「Second Pass / 二次采样 X2」，片段右上角即时显示 `#2` 角标；Director 将 `secondPass`（可与 Flash VSR 的 `upscale` 叠加）逐段写入 guide 时间线，Guide 在循环中按段以布尔输出 `secondPass`，下游采样链路据此对**该片段单独**执行第二遍采样精修——逐段独立开关，不影响其他片段。
- 分镜编辑器左侧面板支持分栏拖动调整宽度；LLM 生成任务改由后端统一调度处理；随版本更新示例工作流 `workflow/MinimaxH3 V3.1.8.json`。

### v3.1.6

- 时间线支持**批量导出 Excel**：一键将全部片段与主体导出为 `.xlsm` 文件（含 `Timeline` 与 `Subjects` 两个工作表，`H3PromptJson` / `GuideStrength` 等字段完整保留，片段列、主体关联关系列带下拉校验）。
- 时间线支持**导入 Excel**：从 `.xlsm`（需为 Excel 另存的 XML 表格格式）还原全部片段与主体；片段 `H3PromptJson` 缺失时自动调用 VLM 生成；导入片段开始时间重叠时自动延后排序，并带导入进度动画。

### v3.1.3

- 修复 LLM 生成中文提示词偶发报错：`parse_generated_json` 改为 `json.loads(..., strict=False)`，允许 JSON 字符串值内出现未转义的控制字符（模型直接写原始换行/制表符），不再报 `Invalid control character at: ...`。
- 中文提示词输出语言强制：生成 prompt 末尾追加 `## Output Language` 强制指令（中/英文模板分别约束），中文模板的示例与语言规则同步改为中文，避免模型被模板中的英文正文/示例带偏——点「中」按钮后仍输出英文的问题。

### v3.1.2

- 提示词输入框关键词高亮：时间线编辑器与主体卡片的全部 prompt textarea（Segment Prompt、summary / detailed_description / overall_soundscape / non_diegetic_music、保留描述、H3 预览）支持 `<@主体>`、`<#主体:对白>`、`<d>...</d>` 彩色高亮，所见即所得。
- 保留描述（段级覆盖）弹窗允许引用 `relation:none`（仅引用）的主体；左右 prompt 中仍保持禁用。
- 生成提示词时间戳位置规则强化：`At MM:SS.mmm` 必须紧跟所属 `[Shot N]` 标记之后，禁止前置，避免模型生成"时间戳在镜头标记前"的错误写法。
- 翻译保护增强：
  - 双引号（含全角 `"…"` / `'…'`）包裹的内容在翻译时保持原语言，不做占位掩码，杜绝改写（单引号 `'` 不参与保护，避免与英文撇号冲突）。
  - 翻译模板明确：引号内台词/标语/歌名等逐字保留。
- 视频素材去除"下载/投屏"按钮：`controlsList="nodownload noremoteplayback"` + `disablePictureInPicture`；并隐藏 360 等浏览器视频扩展注入的悬浮操作层。

### v3.1.1

- 修复 motion context 模块误命中：`_get_motion_context_module()` 此前按目录名前缀匹配，可能加载旧版 `ComfyUI-H3-Motion-Context`，其 `MiniMaxH3MotionContext.apply()` 缺少 `encode_mode` 参数，运行时报 `TypeError: apply() got an unexpected keyword argument 'encode_mode'`。
- 现在仅匹配 **`ComfyUI-H3-Motion-Context-MultiRef`**（其 `apply()` 支持 `encode_mode` / `anchor_mode` / `crop` 显式参数），MultiRef 不存在时抛出明确错误提示，不再尝试兼容旧版。

### v3.1.0

- 修复音频链路误判：当时间线音频段越界、全为补白空白段、或源音频文件加载失败时，不再合成全零静音音轨，正确视为「无音频」——避免生成结果出现「无声 + 被标记无损（image_latent）」的错误分支。
- 修复 `master_audio` 缓存误命中：缓存键由对象 id 改为内容指纹（sha1），消除 forLoop / 跨 prompt 场景下复用旧音频合成的隐患。
- 新增轻量诊断日志：Guide / Director 输出 `audio_segments` 段数，便于排查音频链路。

### v3.0.0

- 全面重构为 MiniMax H3 Reference-to-Video 流程：
  - 新增时间线导演（Timeline Editor），多段分镜编排。
  - 新增 Hybrid Loader（fl2va + ref2va 混合加载）。
  - 新增视频素材条：生成视频自动回填、拖拽上传、按选中顺序合并。
  - 新增 subject 主体分析与 VLM 提示词写作。
  - 提示词输出语言跟随用户输入（中文/英文）。
  - 多 Tab / 多工作流素材隔离，互不干扰。
  - 节点 API 收敛为 `MiniMaxRef*` 系列，配置集中于 Settings 面板。

### v2.1.0

- 早期版本：基于 MiniMax 早期参考视频流程的导演节点与配置面板（已被 v3 取代，历史代码见 `.bk` 备份文件）。

## 免责声明

本项目为社区开源实现，与 MiniMax 官方无关联。使用请遵守各服务商 API 服务条款与相关法律法规。
