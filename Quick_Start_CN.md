# 快速上手

**中文** | [English](Quick_Start_EN.md)

这份指南适合第一次在 Windows 上使用 Agentic RAG Search 的人。先发布一个只含虚构客服资料的 C 类独立文档库，再用网页或命令行核对原文。B 类本地网站目录和模型问答可按需要继续。资料类型详见[项目介绍](README_CN.md#sources)。

**完成标准**是查到当前发布和文件清单，搜索“服务时间”，打开 `service_hours.md`，再在篇内找到 `17:00`。这一轮无需配置模型。

[准备环境](#setup) · [配置 OpenSearch](#opensearch) · [发布 C 类](#publish-c) · [可选 B 类](#publish-b) · [两种查询方式](#query-modes) · [基础查询](#basic) · [可选问答](#ask) · [排查](#troubleshoot)

<a id="setup"></a>
## 1. 获取源码并安装依赖

在 GitHub 项目页面选择 **Code → Download ZIP** 并解压。解压后进入含有 `pyproject.toml` 的目录。已安装 Git 的读者也可以运行下面的命令克隆仓库。

```powershell
git clone 'https://github.com/smilingsand/agentic-rag-search.git' agentic-rag-search
Set-Location -LiteralPath '.\agentic-rag-search'
```

建议选择较短的工作路径，例如 `C:\rag\agentic-rag-search`，给库资产预留路径长度。在项目目录打开 PowerShell，以下检查可以确认当前窗口和目录。

```powershell
$PSVersionTable.PSVersion
Get-Location
Test-Path -LiteralPath '.\pyproject.toml' -PathType Leaf
```

最后一条应显示 `True`。不确定自己在哪里时，先用 `Set-Location -LiteralPath '你的项目目录'` 切换。

| 项目 | 开始前要准备什么 |
| --- | --- |
| Python 3.12 | 项目约束为 `>=3.12,<3.13`。安装 Windows 版 3.12，再用版本命令确认；官方入口见 [Python for Windows](https://www.python.org/downloads/windows/) |
| uv | 用于按锁文件安装依赖和创建 `.venv`。安装后打开新的 PowerShell 使 PATH 生效；见 [uv 官方安装说明](https://docs.astral.sh/uv/getting-started/installation/) |
| OpenSearch | 单独运行的本机搜索服务，由你或管理员准备独立测试实例 |
| SQLite | Python 自带 SQLite 接口，本项目把登记信息写在本地文件中，无需启动 SQLite 服务 |
| 模型 API | 仅当使用 Agentic Ask 时才需要 |

```powershell
py -3.12 --version
uv --version
```

若电脑未安装 `py` 启动器，可用 `python --version` 检查 PATH 里的 Python，或运行已安装的 Python 3.12 完整路径。确认是 3.12 后，在项目根目录安装锁定的依赖。

```powershell
uv sync --locked
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请先处理上方 uv 错误。' }
$python = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $python --version
& $python -B -c "import sqlite3; print(sqlite3.sqlite_version)"
& $python -B -m agentic_rag --help
& $python -B -m agentic_rag.kb_admin --help
```

确认 `.venv` 中的 Python 也是 3.12，并能看到入口帮助。`$python` 是当前 PowerShell 窗口里的变量。另开窗口后要重新回到项目目录并设置它。首次安装需要能取得锁定依赖。离线机器应由管理员准备完整缓存；只有已有虚拟环境可用，无法证明冷安装也会成功。

<a id="opensearch"></a>
## 2. 准备并核对本机 OpenSearch

仓库的启动说明以 OpenSearch 已就绪为前提。若已有你或管理员确认的独立演示实例，**跳过创建容器**，直接[核对实例身份](#opensearch-identity)。实例须与生产和共享数据隔离，并允许创建、写入、刷新、读回、封存和搜索演示索引。默认入口需要本机回环 HTTP 根地址，URL 不带认证信息、附加路径或查询参数。

<a id="opensearch-docker"></a>
### 用 Docker Desktop 启动一个单节点演示实例

1. 安装并启动 Docker Desktop，使用 WSL 2 后端和 **Linux containers**。在 PowerShell 运行 `docker version`，确认有 `Server` 信息，且连接的是本机 Docker Desktop。参见 [Docker Desktop Windows 安装指南](https://docs.docker.com/desktop/setup/install/windows-install/)。
2. 使用 Docker Engine 28.0.0 或更新版本。Docker 的端口发布文档指出，旧版同网段主机也可能访问发布到 `localhost` 的端口。参见 [Docker 端口发布](https://docs.docker.com/engine/network/port-publishing/)。
3. 确认 `9210` 空闲，容器名和卷名未被用作其他用途。下面的命令仅用于个人可信本机的独立演示。它只向本机回环地址发布端口，为该演示容器使用无认证 HTTP。已有和生产实例继续沿用各自的安全配置。

```powershell
docker run -d --name rag-demo-opensearch -p 127.0.0.1:9210:9200 -v rag-demo-opensearch-data:/usr/share/opensearch/data -e "discovery.type=single-node" -e "DISABLE_INSTALL_DEMO_CONFIG=true" -e "DISABLE_SECURITY_PLUGIN=true" -e "OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m" opensearchproject/opensearch:latest
```

这里只启动一个 OpenSearch 节点，无需 OpenSearch Dashboards。即使只有一个节点，服务仍称为集群（cluster），并有自己的集群 UUID。命名卷会保存索引和集群数据。若本机没有该镜像，Docker 会联网下载。示例使用官方的 `latest` 标签，项目尚未逐条实测这套 Docker 命令或更大的 OpenSearch 版本范围，不能保证最新镜像兼容。项目在 OpenSearch 2.19.0 上实际完成过建库、更新、查询、Compact 和 Drop，想减少版本差异可把 `latest` 换成 `2.19.0`。参见 [OpenSearch Docker 安装与配置](https://docs.opensearch.org/latest/install-and-configure/install-opensearch/docker/)。

容器启动需要一些时间。可用 `docker ps -a` 查看状态，用 `docker logs --tail 50 rag-demo-opensearch` 查看这个演示容器的日志。若端口冲突，选择未使用的本机端口，并同步修改命令和下文的地址。若名称冲突，先确认并复用自己的演示实例，或给新演示选择独立的容器名和卷名，保留原容器和数据。

`512m` 是小样本使用的 JVM 堆起点。Docker Desktop 的可用内存还要覆盖堆以外的开销，OpenSearch 官方建议为 Docker Desktop 分配至少 4 GB。若日志报告 `vm.max_map_count` 不足，按官方 Docker 指南中的 Windows/WSL 小节处理。参见 [OpenSearch 宿主机设置](https://docs.opensearch.org/latest/install-and-configure/install-opensearch/docker/#configure-important-host-settings)。

演示结束后，如需暂停自己的容器，用 `docker stop rag-demo-opensearch`。下次用 `docker start rag-demo-opensearch` 启动同一容器，保留挂载的命名卷，再核对集群 UUID。保留原卷有助于维持本地登记库绑定；请勿用 `rm -v` 或删除卷来处理启动错误。

<a id="opensearch-identity"></a>
### 核对实例身份并设置项目

**仅对已确认属于演示的地址**执行以下只读检查。将地址替换为管理员确认的回环地址。

```powershell
$searchUrl = 'http://127.0.0.1:9210'
$info = Invoke-RestMethod -Method Get -Uri "$searchUrl/" -TimeoutSec 5 -MaximumRedirection 0
$info.version.distribution
$info.version.number
$info.cluster_uuid
```

应看到发行类型 `opensearch`、实际版本号和已分配的集群 UUID。若 UUID 为空或为 `_na_`，等实例就绪后再核对。用管理员确认的 UUID 与响应核对后，再把它写入本项目。`9210` 是 OpenSearch 端口示例；稍后访问的 `8002` 是网页端口。集群 UUID 标记 OpenSearch 实例，首次建库生成的命名空间（namespace）标记本地登记库绑定，两个值各有用途。

在项目根目录创建本地 `.env`。已有文件时保留原设置，并先确认这份项目副本确实专用于演示。

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env' -ErrorAction Stop
}
Get-Item -Force -LiteralPath '.env' | Select-Object Name
notepad.exe .env
```

在编辑器中设定这两个键，把地址和 UUID 换成刚核对的值。

```dotenv
OPENSEARCH_URL=http://127.0.0.1:9210
OPENSEARCH_EXPECTED_CLUSTER_UUID=REPLACE_WITH_VERIFIED_CLUSTER_UUID
```

保存后确认文件名确实是 `.env`。Windows 若隐藏扩展名，资源管理器可能把 `.env.txt` 显示成 `.env`；上述 `Get-Item` 可以核对真实文件名。同名进程环境变量优先于文件。若命令仍指向别处，请让管理员检查当前 PowerShell 窗口继承的变量与项目绑定。已有登记库拒绝不匹配的实例，遇到这种情况先核对目标。

`& $python -B -m agentic_rag healthcheck` 只检查 OpenSearch 是否可达，返回 `red` 时仍算可达。集群身份和发布完整性需要分别核验，可继续按本指南检查集群 UUID、发布状态和实际搜索。网页健康接口主要说明 Web 应用可响应，也不能替代依赖检查。

<a id="publish-c"></a>
## 3. 发布 C 类独立文档

C 类适合各自能读懂的短文档，例如独立的服务时间、退款政策和合同说明。系统用原文件名识别文档。可提交 Markdown、DOCX 或 PDF，本例用三个易于手工准备的 Markdown 文件。

请在项目根目录下手工准备以下**示意目录**。这些示例文件不随仓库提供。若这里已有业务资料，请另建演示目录并相应修改命令路径，保留原文件。

```text
source_data/
└─ kb_c_sample/
   ├─ service_hours.md
   ├─ refund_policy.md
   └─ contract.md
```

手工创建三个文件，将每段代码块里的内容分别保存到对应文件。

`service_hours.md`

```markdown
# 服务时间

工作日服务时间为 09:00–17:00。
```

`refund_policy.md`

```markdown
# 退款政策

购买后 14 天内可提出退款申请。
申请时需提供订单凭证。
```

`contract.md`

```markdown
# 合同例外

已签合同明确约定退款期限时，适用合同约定。
合同未约定退款期限时，采用一般退款规则。
```

### 首次发布

从项目根目录运行以下命令。它们会写入本项目 `kb/` 和已绑定的演示 OpenSearch。若 `KB_C_SAMPLE` 已存在，先为本次演示选一个新 ID，并在后续命令中一并替换。保留已有库。

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_C_SAMPLE --kb-name '客服资料 C 类示例'
```

确认 `status` 为 `created`。新建的是空库，成功后再提交文件。

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md' './source_data/kb_c_sample/refund_policy.md' './source_data/kb_c_sample/contract.md'
& $python -B -m agentic_rag.kb_admin status --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_SAMPLE
```

发布成功时 `status` 为 `activated`、`stage` 为 `published`。状态中的 `active_publication_id` 应与发布结果的 `publication_id` 对应，`head_revision` 表示当前发布的修订号。清单应有 3 份文档。若 Insert 失败，先看 `items` 里是哪份文件出错，再检查文件路径和 OpenSearch 绑定。一份失败，整批都不发布；结果中 `released=true` 时，修正后重新运行同一条命令即可。

<a id="publish-b"></a>
## 4. 可选：发布 B 类本地网站目录

B 类适合已保存到本地、由页面和链接组织的短网站文档。以来源根（root）内的相对路径识别文件，例如 `pages/terms/contract.md`。支持 HTML、Markdown、DOCX 和 PDF，可记录本次发布范围内可解析的链接。Agent 当前通过搜索、阅读和篇内查找获取内容，无 Follow Links 工具。

可以跳到[两种查询方式](#query-modes)，继续使用 C 类。要做 B 类演示时，手工准备下面的**示意目录**。三份 Markdown 可沿用上节的虚构内容。`index.html` 可写一个指向 `terms/contract.md` 的相对链接，并将 `kb_b_sample` 作为来源根保留。

```text
source_data/
└─ kb_b_sample/
   ├─ pages/
   │  ├─ index.html
   │  ├─ service_hours.md
   │  ├─ refund_policy.md
   │  └─ terms/
   │     └─ contract.md
   └─ documents/
      └─ refund_terms.pdf    （可选示意，以下命令不会导入）
```

若 `KB_B_SAMPLE` 已存在，选择另一个新 ID。`--source-root` 可使用相对于当前工作目录的路径。

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_B_SAMPLE --kb-name '客服资料 B 类示例'
```

确认新建返回 `created` 后再发布。`--recursive` 会扫描子目录，下面只选 HTML 和 Markdown。

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --recursive --file-type '*.html' '*.md'
& $python -B -m agentic_rag.kb_admin status --kb KB_B_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_B_SAMPLE
```

成功时 `status` 为 `activated`，清单应有 4 项，包括 `pages/terms/contract.md`。可选 PDF 不计入这 4 项。以下查询命令默认用 `KB_C_SAMPLE`。查询 B 类时换用 `KB_B_SAMPLE`，若建库时选了其他 ID，则用实际 ID。

<a id="query-modes"></a>
## 两种查询方式怎么选

| 查询方式 | 如何执行 | 会返回什么 |
| --- | --- | --- |
| **Basic Query（基础查询）** | 无需 LLM。用户自主用 Search 搜候选、Read 读正文、Find 在选中的文档里做字面查找 | 候选和排名、带行号的正文、字面匹配及上下文。由用户自己核对和归纳 |
| **Agentic Ask（智能研究与问答）** | 用户提交问题。配置的 LLM 判断下一步，用工具结果继续查阅和归纳；Python 实际执行工具，限制资料范围和调用预算，并核验引用 | 可能得到带引用的答案、只覆盖部分问题的答案、证据不足的弃答或失败提示 |

两种方式共享所选库的已发布资料和受控 Search、Find、Read 工具。`Structured` 和 `User` 都是 Agentic Ask 内的回答展示方式。引用可以核对到来源，答案的含义和覆盖范围仍需结合原文判断。

![概念图：Basic Query 由用户操作 Search、Find、Read；Agentic Ask 由模型决定查阅步骤](docs/images/Supported_Query_Methods.svg)

*两种查询方式的概念图。*



<a id="basic"></a>
## 5. Basic Query：搜索并核对原文

### 在网页使用

保持启动窗口打开。若 8002 已被使用，请选一个空闲的本机端口，同时修改下面的启动参数和浏览器地址。

```powershell
& $python -m uvicorn agentic_rag.web.app:app --host 127.0.0.1 --port 8002 --workers 1
```

1. 在浏览器打开 `http://127.0.0.1:8002`。在“资料库”选择刚才的演示库，打开“检索与原文核对”。
2. 输入“服务时间”并点击“搜索”。首次搜索可打开会话，也可以先点“打开 / 重新打开”。
3. 点击服务时间对应的候选，确认带行号的原文写着“工作日服务时间为 09:00–17:00。”。候选顺序和分数取决于索引中的内容。
4. 在“原文字面关键词”输入 `17:00`，点“查找”，核对匹配行和上下文。结束时点“关闭会话”。在启动窗口按 Ctrl+C 停止网页服务。

### 在命令行使用

在另一 PowerShell 窗口时，先回到项目目录，重新设置 `$python`，并使用实际发布的库 ID。一次全文候选查询可用下列命令。

```powershell
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
```

要在命令行阅读和查找，启动交互进程。

```powershell
& $python -B -m agentic_rag query --kb KB_C_SAMPLE
```

看到成功的 `session` 后，在**仍在运行的查询程序**中输入以下一行 JSON，按 Enter；此时无需 PowerShell 引号。

```json
{"action":"search","query":"服务时间","top_k":5}
```

从结果选出对应文档的 `document_id`。用它替换下面两处 `REPLACE_WITH_DOCUMENT_ID`，再逐行输入，每行按一次 Enter。

```json
{"action":"read","document_id":"REPLACE_WITH_DOCUMENT_ID","start_line":1,"max_lines":20}
{"action":"find","document_id":"REPLACE_WITH_DOCUMENT_ID","query":"17:00"}
{"action":"status"}
{"action":"close"}
```

`ok` 为 `true` 时，在 `data` 查找正文或匹配项。输入 `close` 后回到 PowerShell。停机或次日继续时，从项目目录重新启动 Web 或 CLI，再选库和打开当前发布。会话续读和兼顾新旧发布的操作见[用户手册](docs/User_Manual_CN.md)。

<a id="ask"></a>
## 6. 可选：启用 Agentic Ask

只有在确认模型服务允许接收问题和相关资料片段、并接受可能的费用后再继续。Basic Query 到此已可独立使用。

```powershell
if (-not (Test-Path -LiteralPath '.\configs\llm.config.toml')) {
    Copy-Item -LiteralPath '.\configs\llm.config.example.toml' -Destination '.\configs\llm.config.toml' -ErrorAction Stop
}
notepad.exe .\configs\llm.config.toml
```

按服务方确认的兼容 Chat Completions 设置填写 `[api]` 下的 `provider`、`base_url` 和 `model`（`provider` 只是服务标签，可填任意兼容服务的名字），核对后把文件顶部的 `enabled` 改为 `true`。模板值需按实际服务核实。密钥从 `LLM_API_KEY` 读取，请勿把它放进模型 TOML 或分享给他人。可在项目本地 `.env` 中配置，或者在即将运行 CLI 或启动 Web 的同一 PowerShell 窗口隐蔽输入。

```powershell
$secretInput = Read-Host '输入模型 API 密钥' -AsSecureString
$env:LLM_API_KEY = [System.Net.NetworkCredential]::new('', $secretInput).Password
Remove-Variable -Name secretInput
```

这个进程变量只传给由当前窗口新启动的子进程。关闭临时窗口会清除这次设置。若 Web 先于此设置启动，先在它的窗口按 Ctrl+C，再从已配置的窗口启动。下面的命令沿用基础查询所选的库 ID。

在网页选库后，在 `Answer mode` 选 `Structured` 或 `User`，提问“客服的工作日服务时间是什么？”。也可以在 CLI 运行以下命令。选一种先试，每次执行都会独立发起问答，可能产生费用。

```powershell
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode structured --output json
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode user --output text
```

`structured` 以固定格式展示研究结论，`user` 可以追加一次展示请求。两种模式都需要启用模型。成功时核对时间和引用；完成但证据不足可能以弃答结束。失败则查看失败码或页面提示。详见[配置说明](configs/README_CN.md#模型和诊断)和[用户手册](docs/User_Manual_CN.md#read-answers)。

<a id="troubleshoot"></a>
## 7. 卡在哪一步

| 现象 | 首先核对 |
| --- | --- |
| 找不到 uv、Python 版本不对或找不到模块 | 当前目录是否有 `pyproject.toml`，`uv sync --locked` 是否成功，命令是否使用本项目 `.venv` 的 Python |
| OpenSearch 连接失败、UUID 不一致 | 确认独立实例已运行及端口正确，核对回环根地址、集群 UUID 和当前窗口的进程变量；绑定不一致时联系管理员 |
| 管理员查得到空库，但网页选不到 | `created` 只表示空库；核对 Insert 是否为 `activated`、状态是否已有 `active_publication_id` |
| 上传后解析或发布失败 | C 类检查 Markdown、DOCX、PDF 类型；B 类还可有 HTML。PDF 抽取已有文本层，扫描件需先准备可搜索文字 |
| 再次导入时提示已有未完成的变更 | 上次导入被中途关掉。确认没有导入在运行，再执行 `kb_admin cancel --kb 库ID`，然后重新导入 |
| 搜索不到新内容 | 核对发布状态，重新打开查询会话，尝试原文实际使用的词 |
| 能读原文，但问答不可用 | 核对模型启用状态、端点、模型名和当前进程密钥；记录失败提示和诊断 ID |
| 模型回答遗漏合同条件 | 核对库里是否发布合同，结合正文逐项检查；可缩小问题范围。时间和工具预算也可能提前结束研究 |

需要尝试发布更新时，先阅读[知识库维护](docs/KB_ADMIN_WORKFLOW_CN.md)。更多参数和诊断步骤见[CLI 命令速查](docs/CLI_Command_Reference_CN.md)和[故障排查](docs/KB_TOOL_DIAGNOSTIC_CN.md)。
