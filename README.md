# BugGraph Skill 0.2.0

> 后续版本：基于本项目的黑客松版本（缺陷种子裂变 Agent）见 [bugsearch-hackathon](https://github.com/ykghl123/bugsearch-hackathon)。

运行环境：macOS arm64（终端 `uname -m` 为 `arm64`）、原生 CPython 3.12。`build-repo` 生成本地整库代码图；`build` 处理单个 UTF-8 Go、Java 或 Python 文件和一份 UTF-8 Markdown PRD（每个文件非空、最大 1 MiB）。

## 首次安装

1. 对照随 ZIP 提供的 SHA-256 执行 `shasum -a 256 <ZIP>`，解压到自己可写的空目录。`SKILL_DIR` 指向解压后的 `buggraph/`（含 `SKILL.md`）。
2. 在终端执行一次。首次安装需要能从团队已批准的 pip 软件源取得锁定版本；如默认源未经批准，先按团队要求配置该进程的 pip 软件源或使用批准的本地 wheel 目录（`PIP_NO_INDEX=1`、`PIP_FIND_LINKS`）。不要把含凭证的软件源 URL 写入命令、日志或包内。安装器不修改全局 Python，第三方依赖只接受锁定的 wheel SHA-256，不编译或松绑；唯一的应用 wheel 从 `wheels/` 安装，不走索引。

   ```sh
   python3.12 -I "$SKILL_DIR/skill.py" install
   ```

   固定环境为 `$HOME/.local/share/buggraph/skill-0.2.0-go`。升级时使用新包重新执行 `install`，原 `skill-0.2.0` 环境不变。若目标已存在则不覆盖；安装失败先人工核对该目录。之后的自检与建图不联网装包，不依赖激活 venv 或系统 `PATH` 上的 `buggraph` / `cgr`。

### 从双包版本升级

Skill 的命令和参数不变。原 `python -m bugseed` 改用 `python -I -m buggraph`；终端命令 `bugseed` 仍是同一入口的兼容别名。独立 Python 脚本须将 `from bugseed.prd_graph import Graph` 等导入改为 `from buggraph.prd_graph import Graph`。不再安装 `bugseed` 包。旧图的 `bugseed/prd-hierarchy/v2` 格式、清单中的 `runtime.bugseed` 兼容字段和工作台请求头保持可用。

## 整库建图（无需配置模型）

安装完成后，将 `REPO` 指向本地仓库，`OUT` 指向仓库外尚不存在的目录：

```sh
PY="$HOME/.local/share/buggraph/skill-0.2.0-go/bin/python"
"$PY" -I "$SKILL_DIR/skill.py" doctor --repo
"$PY" -I "$SKILL_DIR/skill.py" build-repo --source "$REPO" --out "$OUT"
```

默认扫描当前磁盘上的 UTF-8 `.go`、`.java` 和 `.py`，包括测试与未提交文件；`--include-web` 额外扫描 `.js`、`.jsx`、`.mjs`、`.cjs`、`.ts`、`.tsx`，跳过压缩 `.min.js`、声明文件 `.d.ts`、`resources/static/` 以及 `.next`、`.nuxt`、`.cache`、`coverage`。始终跳过符号链接、`.git`、`.venv`、`venv`、`.yarn`、`node_modules`、`__pycache__`、`target`、`dist`。保留相对路径，使用临时源码快照一次运行 BugGraph hybrid（Tree-sitter + CGR）。只做静态分析，不执行源码、不读模型配置。输出目录及日志按源码权限保管。

Go 无需额外参数。包含 `_test.go`，排除 `vendor/` 下的 Go 文件。识别结构体、具名字段、接口、函数、值接收者和指针接收者方法。按目录和包名解析同包跨文件调用；接口声明不作为方法实现。跨包调用、接口动态分派、构建标签筛选和完整类型推断不在支持范围内。含 Go 的仓库首次升级需要重新建图。

`code_graph.json` 通过文件哈希、解析数量、节点唯一性及边端点校验后才发布。`manifest.json` 记录 `stages.code` 统计及 `parse_with_errors` 语法警告；`prd` 和 `fusion` 跳过。静态分析可能遗漏反射、动态分派或框架注入。失败时查看本次 `code.log`，用新目录重试。`--workspace` 可替换 `--out`，此时在指定父目录下自动生成唯一子目录。

## CR 链接作为源码输入

源码无法提供本地路径时，可把代码评审（CR）链接作为源码根目录输入：`build-repo --source <CR链接>`、`fuse-repo --source <CR链接>`、`fuse-multi --repo NAME <CR链接>`（可与本地目录混用）。单文件 `build` 不支持 CR 链接。该能力为可选适配器，仅使用本地目录时无需配置。

- 前置：本机安装并登录评审 CLI（默认 `review-cli`，可用 `BUGGRAPH_REVIEW_CLI` 指定可执行路径），且具备该仓库 SSH 权限；默认链接格式为 `https://reviews.example.com/repos/{project}/reviews/{review}/...`（基址可用 `BUGGRAPH_REVIEW_BASE_URL` 配置，可带文件路径，解析只取 project 与 review）。
- 元数据与时间：调用 `review-cli api get_review_info` 与 `build_fetch_command`，记录 `revision`、`base_commit`、`branch`、`status`、`subject`、`created`、`updated`、`commit_time` 等。`fuse-multi --preview` 只查询这些元数据，不拉取源码树、不写输出目录。
- 完整源码：正式运行时用 `git fetch --depth 1` 浅取 CR 的 revision（Gerrit ref）并 checkout 到临时目录，得到该时刻的完整源码树（不是只有 CR diff 文件），随后完全复用现有 `snapshot_repo` → hybrid 构图 → `verify_repo` 主流程；临时目录退出时清理。
- 自动层级解析：普通源码仓直接拉取 CR revision 整树；版本配置仓（如 `your-group/app-versions`）会读取 CR 变更文件 `src/<product>/online.json`，映射到同组源码仓 `console-<product>`（如 `console-demo`），并优先使用与 subject 开头工单号同名的分支（如 `task-12345`），否则使用 `master`/`main`。产品映射失败时通过 `get_person_repo` 扫描同组可访问仓库，仍失败回退 CR 项目整树。三个源码输入命令均支持可重复 `--cr-repo REPO[@BRANCH]` 显式补充/覆盖仓库。
- 产物：`manifest.json` 的 `source` 为 CR 链接，`cr`（单仓命令）或 `repositories[NAME].cr`（`fuse-multi`）记录 CR 元数据（含 `fetched_at`、`original_project`、`code_sources`：每个解析仓库的 project/resolution/ref/branch/commit/files）。不修改 `code_graph.json` 结构或代码构建主流程。
- 失败与边界：非法链接、评审 CLI 未登录、project/ref/ssh 地址不一致、git 拉取失败、检出 commit 与 revision 不一致、空源码树都会明确失败；不执行仓库代码，不打印 token；`--reuse` 场景仍会拉取快照核对文件哈希。

## 独立 PRD 构图

先按下文配置模型并确认原文、文件名和候选证据可发送至该端点。只构建需求图，不读取源码。可逐篇指定 `--prd`，也可以用 `--prd-dir "$PRD_DIR"` 代替或补充文件列表；支持下文的 `--preview`。成功时 `quality_report.json` 只报告需求图质量，不计算代码匹配率。

```bash
"$PY" -I "$SKILL_DIR/skill.py" doctor
"$PY" -I "$SKILL_DIR/skill.py" build-prd --prd "$MD1" --prd "$MD2" \
  --authorize-prd-model --feature-relation-model-pairs -1 --feature-relation-batch-size 6 --out "$NEW_OUT"
```

每次使用新目录和临时模型缓存。长文档按章节分块（72 个非空行或约 6000 字符，不拆单行），按父级、类型和名称合并，需求与场景保留行号差异。无功能归属的正文补抽一次。行为去重包含条件、结果、例外和适用范围。`prd-NNN/prd_graph.json` 为可复用的单篇基础图；`prd_graph.json` 为合并后统一增强的图，推断关系需复核。任何关系批次失败都不发布统一图。

`build`、`fuse-repo`、`fuse-multi` 也支持上述关系参数。默认 `-1` 判定全部未解决候选，可能产生大量请求；正数限制总对数，`0` 只用本地关系规则（原文抽取仍需模型）。每批 1 至 16 对，默认 6。`fuse-repo` 每篇独立，`fuse-multi` 任一文档复用 JSON 时统一增强仅使用本地规则。单请求超时 300 秒，在线请求间隔至少 2 秒。

统一图 `metadata.stage_stats` 记录阶段新增节点、边、过滤数、重试数与批次数；`table_field_coverage` 按字段名及原文表格行的引文统计，无字段时 `rate` 为空。`per_document` 内查看 `recovery_sections`、`unassigned_sections` 和 `table_field_coverage.missing`。覆盖不等于约束已验证。

在相同代码、模型、参数下独立构图两次，执行 `"$PY" -I "$SKILL_DIR/skill.py" compare-prd "$GRAPH1" "$GRAPH2" --out "$NEW_REPORT"`。仅接受同一批原文的统一图（文件名和摘要一致）。对齐节点的文档、行号、类型、引文及行为字段，忽略临时编号，输出节点与关系的增减数及 Jaccard 相似度。该命令不调用模型。

## 卡片作为需求输入

需求不在 Markdown 中时，可用 `--card "标题 + 链接"`（可重复，一次一张卡）把卡片作为需求输入，支持 `fuse-multi`、`build-prd`、`fuse-repo`。默认链接格式须为 `https://cards.example.com/issues/{space}-{sequence}`（可带 `?source=...`），基址可用 `BUGGRAPH_CARD_BASE_URL` 配置；解析以链接为准，标题仅作展示；多张卡重复传入，不自动展开子卡或关联卡。

- 运行前本机需安装并登录卡片 CLI（默认 `card-cli`，可用 `BUGGRAPH_CARD_CLI` 指定路径）。`--preview` 会只读拉取卡片并展示转换后文档大小、图片数量与 `model_required`，不回显正文、不写目录、不调模型。
- 卡片转换为确定性 Markdown（文件名 `{space}-{sequence}.md`）：包含标题、卡片元信息（编号/类型/状态/优先级/链接/更新时间/负责人）、属性表、HTML 正文（表格完整展开 rowspan/colspan）以及末尾 `## 图片` URL 清单。**转换后的 Markdown 是唯一原文**，节点行号、引文回查、字段覆盖率都以它为准。
- 图片只记录 URL 清单（含 fileId），不下载、不做 OCR/视觉识别；当前抽取链路为文本模型。
- 卡片输入没有预置需求图 JSON：正式运行必须带 `--authorize-prd-model`，未授权会在抓取卡片前停止；授权后仍需 `doctor` 通过。转换后的 Markdown 保存在输出目录 `cards/{space}-{sequence}.md`；`manifest.json` 的 `documents[].card`（以及 `quality_report.json` 的 `documents[*].card`）记录 `space/sequence/url/title/type/status/images/fetched_at/markdown_sha256` 等来源信息。重复传入同一卡片会按 space/sequence 去重。
- 边界：卡片 CLI 缺失或未登录/无权限、卡片返回非单卡或身份不符、卡片正文为空、转换后 Markdown 超过 1 MiB、拉取超过 45 秒或返回超过 2 MiB 时，都会在创建输出目录前（或当前阶段）明确失败，不复用旧结果。单文件 `build` 不接受 `--card`。

```sh
"$PY" -I "$SKILL_DIR/skill.py" fuse-multi \
  --repo backend "$BACKEND" \
  --card "【示例需求】https://cards.example.com/issues/your-space-123?source=copy-shortcut" \
  --preview

# 确认卡片预览与模型授权后
"$PY" -I "$SKILL_DIR/skill.py" fuse-multi \
  --repo backend "$BACKEND" \
  --card "【示例需求】https://cards.example.com/issues/your-space-123?source=copy-shortcut" \
  --authorize-prd-model --out "$NEW_OUT"
```

### 可选平台适配器配置

卡片与 CR 输入均为可选能力，默认使用占位地址和通用 CLI 名，不连接任何真实服务；不配置时可只使用本地目录与 Markdown。接入自有平台时设置以下环境变量，并让对应 CLI 遵循约定接口：

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `BUGGRAPH_CARD_BASE_URL` | `https://cards.example.com` | 卡片链接基址，链接为 `{base}/issues/{space}-{sequence}` |
| `BUGGRAPH_CARD_CLI` | `card-cli` | 卡片查询 CLI；调用 `card-cli card get --space <SPACE> --sequence <SEQUENCE> --brief`，返回 `{"code":200,"cards":[{"space","sequence","title","type","status","updatedAt","properties":[{"name","value"}],"owners":[{"name"}],"detail"}]}` |
| `BUGGRAPH_REVIEW_BASE_URL` | `https://reviews.example.com` | CR 链接基址，链接为 `{base}/repos/{project}/reviews/{review}` |
| `BUGGRAPH_REVIEW_CLI` | `review-cli` | 评审查询 CLI；调用 `api get_review_info`、`build_fetch_command`、`get_diff_file`、`get_repo_branch`、`get_person_repo`，统一附加 `-o json` |
| `BUGGRAPH_GIT_SSH_HOST` | `git.example.com` | 校验 CR 拉取命令中的 SSH 主机名，并用于构造同组仓库 SSH 地址 |

## 多仓库 × 多需求：统一融合

单仓和多仓均用 `fuse-multi`。先执行 `doctor --repo`，再预览。下面的例子将前端、后端和整个 PRD 目录合成一张图，只有一个代码目录时保留一组 `--repo` 即可。

```sh
"$PY" -I "$SKILL_DIR/skill.py" fuse-multi \
  --repo frontend "$FRONTEND" --repo backend "$BACKEND" \
  --prd-dir "$PRD_DIR" --preview

# model_required 为 true 时先执行 doctor，核对清单并确认模型授权后再建图
"$PY" -I "$SKILL_DIR/skill.py" fuse-multi \
  --repo frontend "$FRONTEND" --repo backend "$BACKEND" \
  --prd-dir "$PRD_DIR" --authorize-prd-model --out "$NEW_OUT"
```

`--prd-dir` 可重复。按目录参数顺序递归收集 `.md` 和 `.markdown`（大小写不限），目录内按路径排序。跳过隐藏文件、隐藏目录、符号链接、`node_modules`、`vendor`、`venv`、`__pycache__`、`dist`、`build`、`target`、`coverage`。每个目录至少要有一份 Markdown，每份为非空 UTF-8、最多 1 MiB。`--preview` 只列出输入路径、大小、显式复用计划和是否需要模型，不校验图内容，不运行模型，不写文件。正式运行会重新扫描，若只授权了指定文件，应改用显式 `--prd` 列表。

只复用显式提供的 JSON，不自动选择同目录的旧图。目录与 `--prd` 重叠时同一路径只处理一次，显式 JSON 优先；同一路径指定不同 JSON 会报错。所有文件都提供了 JSON 时，无须 `--authorize-prd-model` 或模型配置。

可重复追加 `--repo NAME ROOT` 与 `--prd MD [JSON]`。JSON 是可选的第二路径，应提供当前 Markdown 对应的单文档需求图；缺省时抽取结果保存在输出中。仓库默认包含 Go、Java、Python 和 JS/TS 家族；若已有由 `build-repo --include-web` 生成的对应代码图，可追加 `--reuse frontend "$FRONTEND_GRAPH"`。纯 Java/Python 仓库可复用旧图；已有不含前端源码的代码图不能用于复用包含前端源码的仓库。每个仓库单独快照、建图或校验；结果及日志在 `repos/NAME/`。

成功时输出统一的 `code_graph.json`、`prd_graph.json`、`merged_graph.json`、`quality_report.json` 和 `manifest.json`。仓库节点带 `source_project`、`original_node_id` 和带仓库前缀的路径；需求节点带文档内容哈希生成的 `document_id`、原始 ID 和带文档前缀的路径。相同原文只抽取一次，显式提供的图仍会检查冲突。不同内容但同名 PRD 会分别保留。失败时根据清单核对已完成阶段，旧输出不覆盖。

`manifest.json` 的 `quality_report` 记录报告状态和路径。报告中 `graphs` 是三张图的节点和边数，`table_field_coverage` 按有统计的字段总数加权，`documents` 给出每篇的覆盖率和未归属章节。`matching.match_rate` 是有 `IMPLEMENTED_BY` 或 `EXERCISES` 直接关联的节点数除以可匹配节点数，命中多个仓库只算一次，无分母时为 `null`。`unmatched` 按融合图节点 ID 列出原文路径、起止行号、节点类型和原始 ID。

统一图里的 `IMPLEMENTED_BY` 等关联是本地规则得到的候选，不等于已验证实现或需求验收通过。不会推断跨仓库 HTTP/RPC 调用；Java 的 hybrid 补边也不意味着 JS/TS 调用边完整。`manifest.json` 的 `multi_repo_matches` 表示关联到多个仓库的需求节点数，不表示跨服务调用数。复用已有需求图时不调用模型；缺少 JSON 时会向配置的模型端点发送 PRD 文件名和内容，且必须先获得用户明确授权。引文校验不能发现未被引用的新增需求，原文变化时需重新抽取。

## 单仓库与一份或多份 PRD 融合

使用 `doctor --repo` 自检。最小输入是当前仓库路径和 Markdown 路径；`--code-graph` 可复用 `build-repo` 的代码图，省略时自动建图；每组 `--prd` 可只给 Markdown，也可同时给 Markdown 和已抽取的 JSON。首次没有需求图时，在下方命令加入 `--authorize-prd-model` 并完成模型预检：

```sh
"$PY" -I "$SKILL_DIR/skill.py" fuse-repo --source "$REPO" \
  --prd "$MD1" --authorize-prd-model --out "$NEW_OUT"
```

单份只保留一组 `--prd`。默认仅使用通用本地规则。提供代码图和全部需求图 JSON 时无需模型配置，不执行源码或外发数据；任何缺失需求图 JSON 的抽取都会发送对应 PRD 文件名和内容，必须先获得明确授权。Markdown 须为非空 UTF-8、每份不超过 1 MiB。复用前核对所有源码文件哈希、需求图文档名、行号、引文、节点和引用。若代码已变，省略 `--code-graph` 即可自动重建。核对引文无法发现未被引用的新增需求；文档版本变化时应重新抽取需求图。

结果包含 `manifest.json`、共用的 `code_graph.json` 和按输入顺序隔离的 `prd-001/`、`prd-002/` 等目录，各自有 `prd_graph.json` 和 `merged_graph.json`。查看 `documents` 获取逐份状态与路径。失败返回非零，其他成功文档保留；再次执行使用新目录。`eligible` 减去 `unmatched` 数组长度表示关联到方法或用例的节点数，不是验收通过数。`CONFIG_CONTEXT` 和 `SOURCE_EVIDENCE` 仅供追溯。

## 单文件与 PRD：配置与自检

把 `lm.local.example.toml` 复制到包外的 `${XDG_CONFIG_HOME:-$HOME/.config}/buggraph/lm.local.toml`（若已有配置请手动核对，勿覆盖），权限设为 `600`。用编辑器填写获批的模型名与 OpenAI 兼容 API 基址（例如 `https://<获批主机>/v1`，不能把凭证放在 URL 内）。保持 `api_key_env = "BUGGRAPH_API_KEY"`，不要在 TOML 同时填写 `api_key`。不要向聊天或日志粘贴配置、密钥、环境变量值。

**Comate 必须在运行器所在机器继承密钥环境变量。** 在启动实际运行 Agent 的进程之前，通过组织批准的密钥注入方式设置并 `export BUGGRAPH_API_KEY`；然后从该环境重新启动客户端／本地 Agent 服务。仅在已经运行的客户端的终端中 `export`，通常不会影响独立 Agent 进程；Dock/Finder 启动也不保证继承终端变量。若使用远程 Agent，需在远程运行器注入，而非只设在本机。用同一 Comate 执行通道跑 `doctor` 检查是否生效，不运行 `env` 或回显变量值。

```sh
PY="$HOME/.local/share/buggraph/skill-0.2.0-go/bin/python"
"$PY" -I "$SKILL_DIR/skill.py" doctor
```

`doctor` 仅检查本地配置、已验收 BugGraph wheel 安装来源、解析器和同环境 CGR 等；`network_checked: false` 并不代表真实模型联通。配置缺失或不在当前进程生效则停，不退回全局环境。

## 在 Comate 使用

在支持本地 Skill 的客户端中，把解压后的整个 `buggraph/` 复制到项目的 `.claude/skills/buggraph/`（不要覆盖已有同名 Skill）；`SKILL.md` 和 `skill.py` 应在同一目录。刷新或新开会话，在对话框输入 `/` 并点选 `buggraph`。其他版本使用该版本支持的本地 Skill 安装入口。先请求“只运行 doctor，不调用 PRD 模型”。之后指定一份源码和一份 PRD，可混用本地路径和附件；若客户端没给出可读的本地附件路径，请改用本地绝对路径。不给输出目录时会在当前工作区生成新目录。明确授权将这份 PRD 发给已配置端点后再执行正式建图。候选包已完成真实界面点选，未提交对话，Comate 执行与附件传递未验收。

终端等价流程（不能替代 Comate 点选验收）：

```sh
"$PY" -I "$SKILL_DIR/skill.py" build --source "$SOURCE" --prd "$PRD" --workspace "$WORKSPACE"
# 或将 --workspace "$WORKSPACE" 替换为 --out "$NEW_OUT"
```

只向配置的端点发送 PRD 抽取所需的内容及文件名；源码在本地静态建图，不执行，融合也在本地。不把配置或密钥放进产物。`manifest.json` 记录已生成的文件路径和阶段状态，部分失败时保留已完成的图。输出包含源码快照和需求引文，按原始资料权限保管。

## 维护与发布

`code/buggraph/` 是唯一源码包，含工作台的 `web/static/`。日常安装无需 uv。维护者使用 Python 3.12 和 uv 0.13.13 离线构建；脚本会核对全部源码和静态文件，更新 wheel 与 `skill.py` 的 `WHEEL_SHA256`。`--check` 只对比，不更新发布文件。修改源码后必须重新构建，在全新环境安装并回归；同版本旧环境不会自动更新。

```sh
python3.12 -I "$SKILL_DIR/build_wheel.py"
python3.12 -I "$SKILL_DIR/build_wheel.py" --check
# 按首次安装步骤在新环境安装后执行：
PY="$HOME/.local/share/buggraph/skill-0.2.0-go/bin/python"
"$PY" -I "$SKILL_DIR/skill.py" doctor --repo
"$PY" -I "$SKILL_DIR/test_package.py" -v
"$PY" -I "$SKILL_DIR/test_repo.py" -v
"$PY" -I "$SKILL_DIR/test_prd_quality.py" -v
```

## 同事换机验收清单

- [ ] 核对 ZIP SHA-256，在另一台 macOS arm64 机器用 Python 3.12 从新目录首次安装，确认 `pip check` 通过。
- [ ] 在 Comate 点选 `buggraph`，先跑 `doctor`。检查 Python 和 CGR 的绝对路径都在 `skill-0.2.0-go/bin/`，`buggraph.wheel_sha256` 与 `skill.py` 中的 `WHEEL_SHA256` 一致；`network_checked` 为 `false`。
- [ ] 用全新中性 Go / Java / Python 文件和 UTF-8 Markdown PRD，路径含中文、空格；分别检查本地路径及附件＋路径混用。若附件不可解析，应明确请求本地路径，不猜或把正文写入命令。
- [ ] 有受控的本地模型响应时先离线跑；真实模型只在单独授权端点、发送范围后用无敏感资料验证。记录 `manifest.json`、三图实际路径和各阶段状态；区分 Comate、真实模型和第二台机器三项结果。
- [ ] 用已存在的输出目录重试，应拒绝且不改旧结果。不要提交或转发配置、凭证、原始业务资料或不脱敏图谱。
