# 故障排查

**中文** | [English](KB_TOOL_DIAGNOSTIC_EN.md)

优先找第一处失败。若发布、选库或原文读取未通过，先修复这一层，再试问答。排查从已授权的本机项目目录开始；普通 Basic Query 会写入自己的 Session/Lease 元数据。

[连接与库](#connection) · [导入与删库](#maintenance) · [会话和操作](#session) · [问答](#answers) · [诊断开关与文件](#debug) · [只读元数据](#metadata) · [获准的工具诊断](#live-tool)

![故障排查流程示意](images/Troubleshooting_Flow.svg)


| 看到什么 | 先看哪里 |
| --- | --- |
| Python 或模块不可用 | 项目目录、Python 3.12、虚拟环境 |
| UUID 不匹配，或连不到 OpenSearch | 受信回环地址、实际集群身份和绑定 |
| CLI 或网页找不到库 | 首次发布、当前 HEAD、目录来源与名称 |
| 导入、更新或整库删除没有成功 | [失败的文件、是否已释放文件名、Drop 的阻碍](#maintenance) |
| 能选库但会话打不开 | 已发布索引、固定证明、资产、维护准入或诊断配置 |
| 搜索候选但原文不符 | 查询词、当前会话版本和实际抽取正文 |
| 能读正文但问答失败 | 模型配置、传输、预算、证据或展示 |
| 答复只覆盖一部分 | 分开核对资料、真正阅读的内容和停止状态 |

<a id="connection"></a>
## 1. 安装、集群和库目录

### 先确认打开了正确的项目

```powershell
Get-Location
Test-Path -LiteralPath './pyproject.toml'
$python = (Resolve-Path -LiteralPath './.venv/Scripts/python.exe' -ErrorAction Stop).Path
& $python --version
& $python -B -m agentic_rag --help
```

应看到 Python 3.12 和项目命令帮助。若锁定依赖安装失败，先记录 uv 报错，按[快速上手](../Quick_Start_CN.md#setup)复查。离线使用要有完整缓存。

### 明确是同一个 OpenSearch

仅对已经核实授权的回环响应执行本段。按管理员确认的地址修改端口。

```powershell
$searchUrl = 'http://127.0.0.1:9210'
$info = Invoke-RestMethod -Method Get -Uri "$searchUrl/" -TimeoutSec 5 -MaximumRedirection 0
$info.version.distribution
$info.version.number
$info.cluster_uuid
```

发行类型应为 `opensearch`。核对 UUID 与 `OPENSEARCH_EXPECTED_CLUSTER_UUID` 一致。进程中的 `OPENSEARCH_URL` 或 UUID 会覆盖本地文件值；注意不要把实际环境文件和密钥发给别人。地址返回 HTTP 成功仍需通过登记绑定、索引身份及写块检查。遇到不一致先确认服务和项目，保留原绑定。参见[配置指南](Configuration_Guide_CN.md#basic-config)。

`agentic_rag healthcheck` 只检查 OpenSearch 可达性。响应状态为 `red` 时仍会报告 `OK`，因此集群健康和发布完整性需另行验证。默认 B/C 可据已绑定库的读写验证工作情况。Web 的 `/api/health` 显示应用状态和 `dependencies_checked=false`，可用来确认应用响应，不能证明外部依赖可用。

### 为什么列表里没有库

```powershell
& $python -B -m agentic_rag.kb_admin list
& $python -B -m agentic_rag.kb_admin status --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_SAMPLE
```

换成实际库 ID。仅有 `created` 的空库还没有 ACTIVE。找管理结果看 `status=activated` 与当前 `active_publication_id`；核对清单和文档名称。`list-docs` 只读取默认本地登记库，可用来先查成员。自定义目录存在但配置错、库绑定冲突或名称重复时，用精确 ID 核对受信目录。页面加载时的旧列表可刷新。已有会话则还需重新打开。见[库目录与查询目标](Configuration_Guide_CN.md#catalog)。

<a id="maintenance"></a>
### 导入、更新或整库删除没有成功

失败不会改变当前发布，查询照常可用。先看返回结果里的 `items`、`error` 和 `released`，再对照下表。`released=true` 表示文件名已经释放，处理完原因后可以直接重新提交。

| 看到什么 | 原因与处理 |
| --- | --- |
| `released=false`，或再次提交时出现 `Pending registration or reservation conflict`、`The first import is unfinished` | 上一批没有正常结束。确认没有导入在运行，执行 `kb_admin cancel --kb 库ID`，再重新提交 |
| `database is locked` | 另一个命令正在写入同一个登记库，等待超时。等它结束后重新提交；必要时先执行 `cancel` |
| `No extractable text`、`Document contains no extractable text` | 文件里没有可提取的文字，常见于扫描版 PDF。先准备可搜索文字，或从这一批去掉该文件 |
| `HTML must be UTF-8 or declare a supported charset`、`HTML does not match its declared charset` | 网页不是 UTF-8，又没有声明受支持的编码，或声明与内容不符。另存为 UTF-8 后重试 |
| `Parsed text exceeds the 5 MiB index limit per document` | 单份文档抽取出的正文过大，拆成几份后再导入 |
| `KB ID already exists, or differs from an existing one only in letter case` | 库 ID 已被使用，大小写不同也算同一个。换一个 ID |
| Drop 返回 `blocked` | 库保持可用。按 `hints` 关闭会话或执行 `cancel`，再重跑同一命令 |
| Drop 提示 `Unknown file in KB directory: <相对路径>` | 库目录里有程序无法确认归属的文件，Drop 不会删除它，也不会继续。查明来源并移到别处，再重跑。导入中断留下、能核对归属的文件会自动清理 |

命令和字段说明见[CLI 命令速查](CLI_Command_Reference_CN.md#怎样读管理结果)，处理顺序见[知识库维护](KB_ADMIN_WORKFLOW_CN.md#恢复决策)。

<a id="session"></a>
## 2. 会话、Search、Read 和 Find

若曾修改或删除资料，先对比 `head_revision` 和新会话的发布。旧会话在租约及资源仍可核验时继续锁定原发布。查阅过期、已关闭或版本不匹配的候选和游标时，从目标库重新搜索。

```powershell
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
```

一次命令能验证候选查询和临时会话；它会落本地租约元数据。要同时验证阅读、查找和翻页，按[用户手册](User_Manual_CN.md#read-and-find)在同一发布打开候选或用[逐行 CLI](CLI_Command_Reference_CN.md#query)。

| 现象或代码 | 处理 |
| --- | --- |
| `QUERY_SESSION_UNAVAILABLE`、`RETRIEVAL_UNAVAILABLE` | 先验证受信目录、ACTIVE、索引身份与资产可用，再开新会话。核对维护准入和 `DEBUG` 拼写 |
| `INVALID_SEARCH_QUERY`、`INVALID_TOP_K` | 用非空短关键词，默认 `top_k=5`，CLI 允许 1–20 |
| 搜索零命中 | 核对所开库、当前文件与关键词。默认 BM25 匹配正文，候选排序及命中不等于事实成立 |
| `INVALID_DOCUMENT_POSITION`、`INVALID_READ_REQUEST` | 确认行段属于派生正文和当前模式；先从较短范围尝试。按返回的 continuation 翻页 |
| `INVALID_FIND_REQUEST`、找不到字面词 | 用单行字面词，核对大小写、文档与游标。更换关键词应重启查找 |
| `READ_OUTPUT_LIMIT_EXCEEDED`、`FIND_OUTPUT_LIMIT_EXCEEDED` | 缩小范围、减少命中或上下文。正文可能有极长行 |
| `DOCUMENT_VERSION_CHANGED`、`DOCUMENT_INTEGRITY_FAILED` | 停止沿用引用或游标，核对版本与资产。避免直接编辑库内文件或索引 |
| PDF 找不到字 | 先查看是否有文本层。默认抽取文字，无 OCR；图像材料须先另备可搜索文字 |

发布后的核验分三层：发布核对候选完整集合；按稳定身份打开当前发布做相应审查；各工具核验授权和实际命中或读取的内容。若怀疑带外修改，不能用一次简单搜索代替审计。详见[查询验证边界](QUERY_VALIDATION_BOUNDARY_CN.md)。

<a id="从一次失败的问答开始"></a>
<a id="answers"></a>
## 3. 从一次失败的问答开始

1. 记下库 ID、问题类型、时间、回答模式及公开失败码。有诊断 ID 时一并保存。
2. 用同一个库做无模型检索和阅读。找不到正文时先检查资料与访问。能找到正文再检查模型端点和研究流程。
3. 核对是否已经配置并启用 `configs/llm.config.toml`、已设置密钥、服务端点/模型与协议匹配。失败后避免立即重复付费请求。
4. 查研究停止原因、已读来源、引用和用量。User 展示失败时，检查是否已经用确定性回答回退；有些用量或租约故障会使整次失败。

| 结果 | 怎么区分 |
| --- | --- |
| `LLM_CONFIG_MISSING` | 活动模型文件缺失；模板不自动加载。D3 合成检查实际返回该码，退出 1，未发模型调用 |
| `LLM_CONFIG_INVALID`、`AGENT_CONFIG_INVALID` | 分别查 TOML 或活动研究 YAML 的结构和有效值 |
| `AGENT_DISABLED`、`LLM_KEY_MISSING` | 核对启用状态或进程可见的 `LLM_API_KEY`，避免回显密钥 |
| 捕获预检失败 | 客户端的 `DEBUG_CAPTURE_UNSAFE` 表示未通过本地捕获保护检查。公开 Ask 在客户端初始化失败时可能仅返回 `AGENT_UNAVAILABLE`。可先关闭模型捕获，改用平台摘要排查 |
| `AGENT_RUN_REJECTED` | 结合 `stop_reason` 分辨预算、工具或研究协议问题 |
| 诊断文件里出现 HTTP 429、502、503 或连接失败 | 模型服务限流或暂时不可用。研究阶段最多自动重试一次，仍失败则本次问答失败；超时不重试，以免重复计费。稍后再提问，或核对服务状态 |
| `completed` 且 `abstained=true` | 证据不足的正常完成。先核对库是否真的有答案 |
| `PARTIAL` 或 `UNKNOWN` | 可能答了部分，或未确认覆盖。按子问题检查实际原文、条件和例外 |

跨多份文档的问题可能遗漏候选、读取不足或预算提前耗尽。引用通过验证说明它可定位到相应资料；CLI 当前保留 `answer_semantics_verified=false` 和 `coverage_verified=false`。Web 没有显示全部 CLI 字段。先用 Basic Query 按子问题查原文，再参考[研究、收尾和展示预算](AGENT_BUDGETS_CN.md)。复杂多文档覆盖仍是待完善的验证范围。

<a id="debug"></a>
## 4. 诊断开关和文件

### 设置开关

**平台诊断（`.env`）**

Python 平台程序为 Basic Query 和 Agentic Ask 输出会话、查询工具和研究阶段的事件摘要。在有效项目根目录的 `.env` 中开启平台诊断。

```dotenv
DEBUG=True
```

同名进程环境变量优先于 `.env`。`DEBUG` 默认关闭，空值也表示关闭，支持 `True` / `False` 和 `On` / `Off`，大小写均可。查询应用在创建时读取，修改后请开启新的 CLI 查询会话或 Web 查询会话。若修改的是 Web 进程环境变量，从带新设置的终端重启 Web。

**模型诊断（`configs/llm.config.toml`）**

模型调用客户端（LLM Client）记录模型请求、响应及传输和解析状态，Agent 与模型输出校验程序补充研究摘要和校验结果。在同一项目根目录的活动文件 `configs/llm.config.toml` 中加入或更新 `[debug]` 段。以下示例开启全部三项捕获。

```toml
[debug]
capture_requests = true
capture_responses = true
capture_validation_errors = true
```

三个开关可独立设置，省略时均为 `false`。新发起的 Ask 读取活动 TOML，模板 `configs/llm.config.example.toml` 供参考。排障时建议先把前两项设为 `false`，仅保留 `capture_validation_errors = true`，用诊断、校验和研究摘要核对状态与错误码，减少业务正文的采集。启用请求或响应捕获时，脱敏后的记录仍可能含有问题、资料片段或模型回答。

两套诊断可以同时开启，也可以只开启一套。启用模型仍由活动 TOML 的 `enabled` 和模型连接配置控制。任一模型捕获开关开启时，客户端在建立 HTTP 客户端前检查本地运行环境、目录权限和可写性。预检失败会阻止该客户端发请求，此时记录可能缺失或只有部分文件。复现后恢复原设置。模型配置详见[配置指南](Configuration_Guide_CN.md#model-config)。

![两套 DEBUG 控制机制](images/Debug_Level.svg)

*图：平台诊断与模型诊断分别在 `.env` 和模型 TOML 中配置。*

### 目录与运行关联

两类文件都写到有效项目根目录下固定的 `output/debug/`。`user_<账户摘要>` 使用 20 位散列摘要，`run_<UTC时间>_<随机ID>` 是 `run_id`。一次公开 Ask 创建新的运行上下文，平台事件、模型研究和可选的 User 展示在同一运行目录下各自记录。Ask 返回 `diagnostic_id` 时，可用它查找该运行。它的格式为 `a52-` 加 32 位小写十六进制字符，也对应研究摘要中的 `agent_run_id`。下面列的是可能出现的文件。

```text
output/debug/
└─ user_<账户摘要>/
   └─ run_<UTC时间>_<随机ID>/
      ├─ platform/
      │  └─ event_0001.json
      └─ llm/
         ├─ capture_ready.json
         ├─ manifest.json
         ├─ request_000001.json
         ├─ response_000001.json
         ├─ diagnostics_000001.json
         ├─ validation_000001.json
         └─ run_summary_<Agent运行ID>.json
```

平台事件独立使用四位编号。LLM 文件的六位编号按同一运行中的 HTTP 尝试分配，一次重试会获得新编号。按相同编号或 `request_id` 关联请求、响应、传输诊断和应用校验。被开关省略、未到达或未写成的文件会留下缺项。摘要中的 `model_calls` 统计研究阶段的调用尝试，清单中的 `request_count` 统计该通道的 HTTP 尝试，后者还可能包含重试及 User 展示请求。

### `platform/` 平台事件

| 文件 | 触发条件 | 写入模块或阶段 | 内容与用途 |
| --- | --- | --- | --- |
| `event_0001.json` 等 | 创建查询应用时 `DEBUG` 已开启，且执行到有观测点的操作 | `QueryApplication` 记录会话打开、续期、关闭及经查询分派的 Search、Read、Find 等操作。`QueryDebug` 汇总查询计时，并接收 Agent 工具分派、证据登记、预算和问答展示的事件 | 从 `action`、`outcome`、`phase`、`elapsed_ms` 和可用的错误类别判断失败层。依操作可见候选或匹配数、行范围、输出字符数、后端和校验耗时、工具调用数、证据计数、预算阶段或 `stop_reason` |

平台写入器只保留允许的字段，不存完整问题、原文、工具载荷或模型正文。当前平台写入链只生成事件文件。开关关闭、操作在观测点之前终止，或写入失败时，可能没有对应事件。平台通道每次运行最多编号 256 条事件，限额为 1 MiB/文件、5 MiB/通道。

### `llm/` 模型捕获

| 文件 | 触发条件 | 写入模块或阶段 | 内容与用途 |
| --- | --- | --- | --- |
| `capture_ready.json` | 任一模型捕获开关开启，客户端到达本机捕获预检并写入标记 | `local_capture.secure_capture`，请求前 | 包含 `format` 和 `timestamp`，用来判断是否写出了预检标记。此时可能尚未发出请求 |
| `manifest.json` | 任一模型捕获开关开启，预检写出标记后尝试写清单，随后随捕获进度更新 | `DebugTrace.manifest`，预检及请求、响应、诊断、校验、摘要写入阶段 | 包含运行与诊断 ID、模型、开关、请求和响应计数、文件写入状态、`integrity_status` 和 `failures`。可用于区分尚未捕获、超限和写入失败。`COMPLETE` 描述捕获写入状态，零请求或按开关省略正文时也可能出现 |
| `request_000001.json` 等 | `capture_requests=true`，HTTP 尝试到达发送前的记录点 | `OpenAICompatibleClient._execute` → `DebugTrace.request` | 本地请求 ID、尝试编号、时间、端点、模型及脱敏后的 JSON 请求体。可核对消息、工具定义和生成参数。文件写于发送前，单凭此文件无法确认服务端收到请求 |
| `response_000001.json` 等 | `capture_responses=true`，该尝试收到 HTTP 响应，含 HTTP 错误响应。超时或传输失败且无响应时不生成 | `_execute` → `DebugTrace.response`，业务解析前 | HTTP 状态、耗时、脱敏后的 JSON 响应及可用的内容长度和摘要散列。非 JSON 响应只留下省略标记和字符数 |
| `diagnostics_000001.json` 等 | `capture_validation_errors=true`，存在已编号的请求且传输或解析观测点报告状态。成功和失败都可生成 | `_execute`、客户端解析器及 `observe` → `DebugTrace.diagnostic` | 同一尝试的传输状态、HTTP 状态、解析是否成功、结束原因，或可用的 JSON 错误位置、结构错误类型和字段位置。可在不捕获响应正文时区分超时、HTTP 错误和解析失败 |
| `validation_000001.json` 等 | `capture_validation_errors=true`，研究、最终输出、收尾或 User 展示实际进入相应的应用校验，且能关联已知 `request_id`。未进入校验时不生成 | Agent 或 User 展示通过 `correlate_debug` 调用 `DebugTrace.record_validation` | 可见阶段、协议、状态（含 `PASSED`）、固定错误码及可用的 JSON/结构错误位置和类型。用于区分传输成功后遇到的协议或引用校验问题 |
| `run_summary_<Agent运行ID>.json` | `capture_validation_errors=true`，Agent 生成研究结果对象并到达结束回调。研究成功、拒绝或预算耗尽均可能生成。研究尚未开始或提早退出时可能缺失 | `DocumentAgent.run` → `record_run_diagnostics` → `DebugTrace.run_summary`，在可选的 User 展示前 | 研究状态、停止原因、模型与工具调用数、证据数、错误码、预算上限及可用的 token 准入数据。只汇总研究阶段，可结合平台 `presentation` 事件查看后续展示 |

三个模型开关均关闭时，客户端不创建 `llm/` 捕获。模型通道默认限额为 10 MiB/文件、200 MiB/通道。超大文件可能仅保留 `TOO_LARGE` 标记，通道超量、写入锁忙或权限问题也可能导致缺项。发送前预检之外，文件写入尽力而为。清单、诊断、校验和研究摘要只覆盖各自记录的阶段，无法重建完整 HTTP 交换。请求与响应保存的是脱敏后的 JSON，其中仍可能包含问题、资料片段、工具结果和模型回答。

### 按症状选择文件

- **Search、Read 或 Find 失败**：先查看 `platform/event_*.json` 的操作、阶段和错误类别。若 Agent 的读取失败后又触发 token 限额，按事件顺序核对工具错误，再看已生成的 `run_summary` 中 `stop_reason` 和 `token_admission`，区分原始失败与停止原因。
- **模型超时或返回格式异常**：先看 `llm/manifest.json` 和同编号 `diagnostics`。若 HTTP 和解析成功，再看 `validation` 中的阶段与错误码。确有必要且允许查看业务内容时，再查看已有的对应 `request` 或 `response`。
- **只有诊断 ID**：先用[已有运行的元数据](#metadata)匹配清单、平台事件和研究摘要。缺少正文文件时，可先核对当时的开关和清单写入状态。

D4 在隔离目录用实际摘要写入器注入一个**合成阅读失败事件**。以下为 `event_0002.json` 的字段节选，省略随机标识和时间。

```json
{"format":"query-debug-v1","action":"read","outcome":"failed","error_code":"INVALID_DOCUMENT_POSITION","elapsed_ms":1}
```

对该次合成运行执行 `--metadata-only`，报告匹配成功、退出 0。同一隔离运行通过一条 MockTransport 模型请求生成了 `capture_ready.json`、`manifest.json`、`request_000001.json`、`response_000001.json` 和 `diagnostics_000001.json`。这里只说明文件实际生成，未展示请求或响应正文。此项测试不验证真实服务、问答质量或所有诊断文件均会生成。

保留诊断所需的最少时间和字段。先分享失败码、阶段和计数，发送任何日志前审查其中的业务资料与本机信息。诊断目录用于排障；备份另见[维护指南](KB_ADMIN_WORKFLOW_CN.md#backup)。

<a id="已有运行的元数据"></a>
<a id="metadata"></a>
## 5. 只读查看已有运行

把占位符换成该次运行的诊断 ID。此命令只读取本地诊断元数据，不创建会话或访问 OpenSearch、模型。默认根为项目的 `output/debug`，隔离检查可加 `--root` 指定该演练根。

```powershell
& $python -B scripts/diagnose_agent_run.py --diagnostic-id 'REPLACE_WITH_DIAGNOSTIC_ID' --metadata-only
```

`--metadata-only` 只扫描清单、平台事件和运行摘要。匹配返回 0；没匹配返回 1；结构或参数错误返回 2。现有日志只能解释当时实际记录的事件，无法补出未记录的请求。若既不需要读取当前资料又想定位已有问题，此命令和本地 `list-docs` 是更窄的核对入口，各自读取对应记录。

<a id="独立无模型工具诊断"></a>
<a id="live-tool"></a>
## 6. 获准时独立诊断实际工具

`scripts/diagnose_published_tool.py` 是维护者入口。它读取实时登记库、资产和受信 OpenSearch，即便不会调用模型。只在得到实际读取授权并安排源 Registry 静止窗口后使用，须显式传 `--allow-live-read`。

```powershell
& $python -B scripts/diagnose_published_tool.py --help
```

如获准验证示例库的链路，命令示例如下。先确认下列示例 ID、关键词与授权目标对应。

```powershell
& $python -B scripts/diagnose_published_tool.py --kb KB_C_SAMPLE --mode chain --query '服务时间' --literal '17:00' --max-lines 5 --timeout-seconds 90 --allow-live-read
```

源 Registry 需静止且无 WAL、SHM 或 journal sidecar。程序准备受保护的临时副本，Session/Lease 写入副本，完成后报告临时数据是否移除。OpenSearch HTTP 限定到可信固定目标的读取与查询，无索引写入或重建。程序不会替源做 checkpoint 或移除 sidecar。

`--mode` 可选 `search`、`read`（默认）、`find`、`chain`，`--query` 必填且为非空文本，最长 1,000 字符；`find/chain` 需提供非空的 `--literal`，最长 500 字符。`--read-mode` 可选 `lines`（默认）或 `overview`。`--max-lines` 默认 5、范围 1–100，`--timeout-seconds` 默认 90、范围 1–180。成功退出 0，执行失败或超时返回 1，参数或缺授权开关为 2。它输出计数、阶段和耗时，不能还原先前模型选择的调用序列。若缺授权或无法保证源静止，回到[已有运行元数据](#metadata)和本地清单。
