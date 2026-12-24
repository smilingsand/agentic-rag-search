# 配置指南

**中文** | [English](Configuration_Guide_EN.md)

如果只是用 B/C 类资料建库和查询，先设置 OpenSearch 地址和集群 UUID。需要智能研究与问答时，再配置模型。安装和首次操作见[快速上手](../Quick_Start_CN.md)。

[最少配置](#basic-config) · [读取顺序和生效时机](#precedence) · [环境变量](#environment) · [模型和诊断](#model-config) · [研究预算](#agent) · [库目录与查询目标](#catalog) · [辅助配置](#auxiliary)

<a id="basic-config"></a>
## 1. 基础查询先配什么

在项目根目录创建 `.env`，可参考同一目录下的 [`.env.example`](../.env.example)。如果已经有 `.env`，保留文件并核对设置。下面的命令只在文件不存在时复制模板。

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env' -ErrorAction Stop
}
```

在发布资料、执行查询 CLI 命令或启动 Web 查询界面前，请先设置以下环境变量。

```dotenv
OPENSEARCH_URL=http://127.0.0.1:9210
OPENSEARCH_EXPECTED_CLUSTER_UUID=REPLACE_WITH_VERIFIED_CLUSTER_UUID
```

- `OPENSEARCH_URL` 是 OpenSearch 的服务地址。这里用本机回环地址 `127.0.0.1` 和示例端口 `9210`。`8002` 是快速上手使用的 Web 界面端口。
- `OPENSEARCH_EXPECTED_CLUSTER_UUID` 是你预期连接的 OpenSearch 集群的唯一标识。按[快速上手](../Quick_Start_CN.md)访问你已确认归属的本机服务根地址，检查 `version.distribution` 是否为 `opensearch`，再将返回的实际 `cluster_uuid` 填入 `.env`。

默认 B/C 流程用 SQLite 在本机登记知识库，用本地文件保存资料，用 OpenSearch 检索正文。建库、发布和基础查询（Basic Query）无需启用模型。

默认管理入口使用 `kb/registry.sqlite3` 和绑定记录 `kb/.r2a8-isolated`。首次初始化会为登记库生成命名空间（namespace），用来区分不同登记库管理的资源。绑定记录还保存存储根路径和集群 UUID。KB ID 用来选择具体的知识库。即使服务地址可以访问，也要核对所选库、存储绑定和索引归属。若提示绑定不一致，保留原绑定记录，先检查端点地址与进程环境变量。

<a id="precedence"></a>
## 2. 配置参数读取顺序和生效时机

1. 程序根据源码位置找到默认项目根目录。可在启动程序前，用进程环境变量 `RAG_PROJECT_ROOT` 指定默认项目根目录下的绝对路径，也可使用默认根目录本身。这个设置不会迁移默认登记库。`.env` 的读取位置由程序在打开文件前确定。
2. 程序用 UTF-8 读取 `.env`，允许文件带 BOM（UTF-8 文件开头的编码标记）。同名值同时存在时，以启动程序的进程环境变量为准。文件值只供程序读取，不会写回当前进程环境。文件里的变量引用也不会自动替换。留空时，程序按各字段的规定处理。
3. 程序按当前操作读取所需配置。例如，基础查询读取查询目标，发起 Ask 时才需要模型和研究配置。带 `.example` 的文件用于参考或复制。

| 设置 | 哪些入口读取 | 修改后怎样生效 | 具体说明章节 |
| --- | --- | --- | --- |
| `.env`、进程环境变量 | 管理命令、库目录发现、诊断和模型凭据 | CLI 下次运行时读取。更改进程环境变量后，从已设置新值的终端重启 Web | [第 3 节 环境变量参考](#environment)<br>[第 4 节 模型和诊断](#model-config) |
| `configs/web-query.json` | Web，以及按库 ID 或显示名选库的 CLI | 默认 Web 在刷新库列表、选库或发起 Ask 时重读。若启动时配置有误，修正后重启 | [第 6 节 库目录与查询目标](#catalog) |
| `configs/llm.config.toml` | 发起 Ask | 下次问答加载。研究和回答展示使用同一次问答加载的模型设置 | [第 4 节 模型和诊断](#model-config) |
| `configs/agent.yaml` | 发起 Ask | 下次问答加载研究预算与证据设置 | [第 5 节 Agentic Ask 的研究预算](#agent) |
| `--config` 指定的查询 JSON | 由管理员指定配置的 CLI 命令 | 打开新会话或发起新 Ask 时读取 | [第 6 节 库目录与查询目标](#query) |

环境文件、模型与研究配置、受信库目录及其中引用的查询配置须留在允许的项目目录内。程序会拒绝这些受保护路径中的符号链接和 Windows 目录联接等重解析点。管理员显式指定 `--config` 的路径规则见[查询目标](#query)。已有基础查询会话继续使用打开时选定的发布版本。改端点或目录后，先核对目标知识库，再打开新会话验证。

<a id="environment"></a>
## 3. 环境变量参考

本节为项目根目录的 `.env` 的设置和进程环境变量。公开模板是 [`.env.example`](../.env.example)。默认 B/C 流程先设置地址和 UUID。只有用到模型、诊断、补充库目录或辅助入口时，才需要看对应的其他行。

### 连接、选库和诊断

| 变量 | 模板、默认值和填写要求 | 影响范围 |
| --- | --- | --- |
| `OPENSEARCH_URL` | 模板和缺省地址均为 `http://127.0.0.1:9210`。未设置时也兼容旧变量 `OPENSEARCH_HOST`。程序会去掉首尾空白及末尾斜杠，省略协议时补 `http://` | 通用设置可读取 HTTP 或 HTTPS。默认知识库管理和已发布索引客户端要求本机回环 HTTP 根地址，不能带用户名密码、查询参数或 `#` 片段。CLI 可达性检查使用通用 URL 校验 |
| `OPENSEARCH_EXPECTED_CLUSTER_UUID` | 模板留空，程序无可用默认值。默认管理入口要求预先核实的 UUID，拒绝空值、`_na_` 和 `*` | 用于核对登记库绑定记录、当前发布和实际集群。`new`、`list-docs` 等本地操作也读取此配置，操作本身无需访问 OpenSearch |
| `RAG_PROJECT_ROOT` | 只在启动程序的进程环境中设置，默认取源码所在的项目根。设为绝对路径时须留在默认项目根内，路径须通过第 2 节的检查 | 决定 `.env` 从哪里读取。不会迁移默认登记库 |
| `RAG_KB_CATALOG` | 模板将此项注释掉，未设置时查找 `configs/web-query.json` | CLI 选库，以及默认 Web 的库列表、选库和 Ask 会读取；Web 若由调用方提供固定目录，则不会自动重读。启动遇配置异常时，Web 可能以空库列表启动；修正后重启可恢复动态读取 |
| `LLM_API_KEY` | 模板留空。程序去掉首尾空白后，执行模型调用需要非空密钥 | 只在调用模型时使用。TOML 禁止写 `api_key` |
| `DEBUG` | 模板为 `False`。缺省、空值、`false` 或 `off` 为关，`true` 或 `on` 为开。不区分大小写，其他值报配置错误 | 创建新查询会话前检查，用于平台诊断摘要 |

### 辅助工具和 OpenSearch 可达性检查

| 变量 | 默认值和填写要求 | 影响范围 |
| --- | --- | --- |
| `RAG_HEALTHCHECK_TIMEOUT` | 默认 3 秒，1–60 的整数 | CLI `healthcheck` 的 OpenSearch 请求超时 |

<a id="model-config"></a>
## 4. 模型和诊断

问答时会读取 `configs/llm.config.toml`，此文件中保存大模型设置参数。参数模板请参考 [`configs/llm.config.example.toml`](../configs/llm.config.example.toml)。Basic Query 无需配置模型。

问答会向配置的模型服务发送问题，也可能发送工具返回的资料片段。费用取决于供应商和实际用量。启用前请确认允许发送的数据范围。

```powershell
if (-not (Test-Path -LiteralPath './configs/llm.config.toml')) {
    Copy-Item -LiteralPath './configs/llm.config.example.toml' -Destination './configs/llm.config.toml' -ErrorAction Stop
}
```

下面是配置结构。地址、服务标签和模型名是占位符，请将占位符替换为已确认可用的兼容服务。仓库模板默认关闭模型，模板中的服务和型号尚未验证可用性。

```toml
enabled = false
mode = "api"
adapter = "openai_compatible"
[api]
provider = "REPLACE_WITH_PROVIDER_LABEL"
base_url = "https://model.example.invalid/v1"
model = "REPLACE_WITH_MODEL_NAME"
timeout_seconds = 60
max_tokens_parameter = "max_tokens"
[debug]
capture_requests = false
capture_responses = false
capture_validation_errors = false
```

确认设置并填写密钥后，将 `enabled` 改为 `true`。
密钥用 `LLM_API_KEY` 从本机 `.env` 或启动程序的进程环境提供。可按[快速上手](../Quick_Start_CN.md#ask)在当前终端输入，屏幕不会回显。TOML、URL 和共享日志里不要放密钥。

### 连接模型所需的字段

| TOML 字段 | 模板、默认值和填写要求 | 作用 |
| --- | --- | --- |
| `enabled` | 模板和默认值均为 `false`，只接受真正的布尔值 `true` 或 `false` | 控制是否允许调用模型 |
| `mode` / `adapter` | 模板未列出。程序固定使用 `api` 和 `openai_compatible` | 正式问答由 `DeepSeekAdapter` 将请求交给兼容 OpenAI Chat Completions 的客户端，适配器名称不限制供应商 |
| `api.provider` / `api.model` | 模板为 `deepseek` / `deepseek-flash`。两项均须为 1–200 字符的非空文本，允许字母、数字、`_`、`.`、`/`、`:`、空格和连字符。含 `REPLACE` 的模型占位值会被拒绝，不区分大小写 | `provider` 仅是服务标签，可填任意兼容服务的名字，不会据此选择认证方式、地址或供应商；标签为 `deepseek`（不区分大小写）或地址是 DeepSeek 官方域名时，请求里会附加该服务专用的 `thinking` 关闭参数；经其他网关使用 DeepSeek 模型时，如多轮查阅报错，可把标签写成 `deepseek`。`model` 是发给服务的模型名 |
| `api.base_url` | 模板为 `https://api.deepseek.com`。须提供 HTTPS 地址，或使用本机回环 HTTP。不能在 URL 中加认证信息、查询参数或 `#` 片段。端口不能为 0 | 客户端保留已配置的 API 路径前缀，再追加 `/chat/completions`。浏览器请求不能更换地址或提供密钥 |
| `api.api_key` | TOML 禁止此字段，使用 `LLM_API_KEY` | 密钥单独传递 |
| `api.timeout_seconds` | 模板未列出，默认 60 秒。须为大于 0 且不超过 600 的数值 | 单次模型 API 请求的时间上限。一次调用可使用更短时限，整个研究另有总时间限制 |
| `api.max_retries` / `api.allow_unauthenticated` | 模板未列出，固定为 `0` / `false` | 客户端自身不自动重试，并要求提供密钥。研究过程另对 429、502、503 和连接失败最多重试一次，计入 `max_llm_attempts` |
| `api.max_tokens_parameter` | 模板未列出，默认 `max_tokens`，也可填 `max_completion_tokens` | 决定请求用哪个字段名来限制模型的最大输出长度 |

TOML 会拒绝未识别的字段。缺少模型配置文件或配置不合法时，Ask 会给出相应的失败提示。

### 模型捕获的可选字段

以下开关在模板中均为 `false`，程序默认也关闭。每项只接受布尔值 `true` 或 `false`。

| TOML 字段 | 启用后记录什么 |
| --- | --- |
| `debug.capture_requests` | 模型请求，可能含问题和工具返回的正文 |
| `debug.capture_responses` | 模型响应，可能含敏感内容 |
| `debug.capture_validation_errors` | 按实际阶段记录传输和解析诊断、应用校验结果及研究摘要。状态可包含成功或通过 |

环境变量 `DEBUG` 控制平台摘要。上表三个开关单独控制模型捕获。开启任一模型捕获时，程序会在请求前检查本地运行环境和目录保护。如果检查未通过，问答可能被阻止。平台摘要会在条件允许时写入。排查时优先查看摘要，对原始捕获按可能含业务正文的敏感资料保管。见[诊断指南](KB_TOOL_DIAGNOSTIC_CN.md#debug)。

<a id="agent"></a>
## 5. Agentic Ask 的研究预算

问答时会读取 [`configs/agent.yaml`](../configs/agent.yaml)，该文件保存模型研究预算与证据的参数设置。参数请参考模板文件 [`configs/agent.example.yaml`](../configs/agent.example.yaml)。如果缺少实际配置文件或文件内容无效时，问答可能失败。

表中的“当前值”是公开模板 `agent.example.yaml` 给出的项目基线，实际生效值以活动文件为准。“省略时”是有效配置中省略可选字段时程序使用的默认值。表内的范围包含端点，另有说明的除外。需要整数的字段只接受整数，不能用字符串或小数代替。时间必须为有效数值，并符合相应范围。

研究阶段（Research）由模型选择工具，程序控制调用范围、登记原文证据并核对结构和引用。`Structured` 由程序直接整理展示；`User` 可增加一次不调用工具的模型请求来组织答案。研究预算包含研究收尾。整次运行（Run）的预算还包含这次可选展示。Token 是模型计算输入和输出长度的单位。

### 主要研究限制

文件顶层使用固定的 `version: a5.2-v1`，各项设置写在 `agent` 对象里。未识别的字段会报错。

| `agent` 下的字段 | 当前值 / 省略时 | 限制什么 |
| --- | --- | --- |
| `max_llm_rounds` | 10 / 10 | 模型研究轮数，1–100 |
| `max_llm_attempts` | 12 / 12 | 研究中的模型请求次数，1–1000 |
| `max_tool_calls` | 16 / 16 | 研究中的工具调用次数，0–1000 |
| `max_wall_time_seconds` | 600 / 120 | 研究从开始到结束的实际经过时间，大于 0 且不超过 3600 秒 |
| `max_context_chars` | 64000 / 120000 | 发给模型的研究消息上下文，1024–2000000 字符 |
| `max_tool_result_chars` | 12000 / 12000 | 一次交给模型的工具结果，1024–100000 字符 |
| `max_question_chars` | 4000 / 4000 | 正式 Ask 的问题长度，1–100000 字符 |
| `max_answer_chars` | 8000 / 8000 | Agent 答案长度，1–100000 字符 |
| `max_output_tokens` | 2048 / 1024 | 单次研究模型输出，1–100000 token |
| `max_total_tokens` | 30000 / `null` | 研究总量，含收尾。填写正整数，或用 `null` 表示未配置这项累计上限 |
| `max_run_total_tokens` | 50000 / `null` | 全次运行总量，包含研究和可选展示。填写正整数，或用 `null` 表示未配置这项累计上限 |
| `max_identical_tool_calls` | 2 / 2 | 相同工具调用的次数，1–100 |

### 收尾和修复

Lite 是当前正式问答用于组织和校验研究结果的协议。下表区分通用收尾开关与 Lite 自己的收尾和格式修复设置。

| `agent` 下的字段 | 当前值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `allow_finalization` | `false` / `false` | 是否开启通用的最终整理步骤，只接受 `true` 或 `false` |
| `max_finalization_requests` | 0 / 1 | 通用最终整理的请求次数，0–1。当前正式问答的 Lite 协议另有自己的预算收尾规则 |
| `max_lite_repair_attempts` | 1 / 0 | Lite 协议允许的输出格式修复次数，0–1 |
| `research_priority_guidance` | `false` / `false` | 符合条件时，是否提示研究优先覆盖尚需核实的内容。只接受 `true` 或 `false` |

### 回答展示预算

下面三项用于 `User` 模式下可选的展示请求。展示同样计入整次运行的累计额度。

| `agent` 下的字段 | 当前值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `presentation_max_output_tokens` | 2048 / 2048 | 展示输出为 1–100000 token |
| `presentation_max_input_chars` | 64000 / 64000 | 展示输入为 1–2000000 字符 |
| `presentation_timeout_seconds` | 30 / 30 | 展示请求的时间上限，大于 0 且不超过 600 秒 |

### 预算档位

升档有条件。档位表示**同一次运行允许达到的累计上限**，各档额度不能相加。即使还有余量，剩余时间、上下文容量、证据和模型用量记录也会影响是否可继续。

| `agent.budget_packages` 下的字段 | 当前值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `enabled` | `true` / `false` | 是否允许在符合条件时升档，只接受 `true` 或 `false` |
| `answer_reserve_tokens` | 4096 / 0 | 从整次额度为回答预留 token，整数且至少为 0 |
| `closing_completion_tokens` | 512 / 512 | 为研究收尾预留输出 token，整数且至少为 1 |
| `min_remaining_seconds` | 30 / 30 | 升档所需的最少剩余秒数，可为 0 |
| `packages` | 两档 / 无档位 | 轮次、请求次数和工具数的范围与主要研究限制相同。两个 token 上限均为正整数 |

| 当前档位 | 研究轮数 | 模型请求次数 | 工具调用次数 | 研究总 token | 整次运行总 token |
| --- | --- | --- | --- | --- | --- |
| 第一档 | 12 | 15 | 20 | 36000 | 56000 |
| 第二档 | 14 | 18 | 24 | 42000 | 62000 |

启用档位时，基础研究和整次运行均须填写累计 token 上限，且至少有一档。每次升档的五项上限都须比前一档高。模型请求次数须至少覆盖研究轮数，整次运行的 token 上限须至少等于研究上限加回答预留。

### 文档工具限制

| `agent.document_limits` 下的字段 | 当前值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `max_lines_per_call` | 100 / 100 | 单次 Read 或 Find 的行数上限，1–100 |
| `max_chars_per_call` | 12000 / 12000 | 单次 Read 或 Find 的字符上限，1–12000 |
| `max_headings_per_call` | 50 / 50 | 单次文档概览的标题数，1–50 |
| `max_matches_per_call` | 20 / 20 | 单次 Find 的命中数，1–20 |
| `default_context_lines` | 3 / 3 | Find 默认附带的上下文行数，0–10 |
| `max_context_lines` | 10 / 10 | Find 可请求的最大上下文行数，0–10 |
| `max_query_characters` | 500 / 500 | Find 查询词长度上限，1–500 字符 |

### 证据限制

| `agent.evidence` 下的字段 | 当前值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `research_max_output_tokens` | `null` / `null` | 研究输出，1–100000 token。`null` 表示沿用 `max_output_tokens` |
| `finalization_max_output_tokens` | 4096 / 4096 | 根据证据整理最终输出的设置，1–100000 token |
| `max_requirements` | 8 / 8 | 可登记的子问题或核对点，1–32 |
| `max_items` | 16 / 64 | 可登记的证据项数，1–256 |
| `max_excerpt_chars` | 12000 / 12000 | 单项证据摘录，1–100000 字符 |
| `max_total_excerpt_chars` | 64000 / 64000 | 证据登记表中全部摘录，1–2000000 字符 |
| `max_claims` | 8 / 16 | 可整理的结论数，1–64 |
| `max_structured_chars` | 24000 / 24000 | 结构化输出，256–100000 字符 |

正式 Ask 始终使用证据机制。`agent.yaml` 拒绝 `trace_enabled`、`live_execution_enabled`、`retrieval_strategy`、`evidence.enabled` 和 `evidence_output_mode`。模型启用与日志捕获在上一节单独配置。Web 基础查询的页大小等控件另有默认值。

复杂问题没答全时，先确认已发布资料是否包含需要的内容，再决定是否调整预算。一次改一项，用同一问题比较结果。见[研究预算专题](AGENT_BUDGETS_CN.md)。

<a id="query"></a>
<a id="catalog"></a>
## 6. 库目录与查询目标

本节讲两种 JSON：可选的库目录 `configs/web-query.json`，以及为某个查询目标指定登记库、资料目录和发布身份的查询 JSON。仓库没有独立的库目录模板，本节给出示例结构。查询 JSON 的公开模板是 [`configs/query.example.json`](../configs/query.example.json)。

### 可选的库目录

默认情况下，程序会从已绑定的登记库发现当前已发布的知识库，因此不需要单独设置。如果要补充明确授权的库，可建立 `configs/web-query.json`，也可用 `RAG_KB_CATALOG` 指向项目内可信的 JSON 文件。没有默认目录文件时，程序仍会自动发现默认库。指定了覆盖路径时，该路径必须指向有效文件。

```json
{
  "knowledge_bases": [
    {
      "kb_id": "KB_C_SAMPLE",
      "name": "客服资料 C 类示例",
      "query_config": "configs/sample-query.json"
    }
  ]
}
```

示例中的 `sample-query.json` 须由管理员准备。目录根对象只有 `knowledge_bases` 数组。每项必须有示例中的三个键，不能增减。`kb_id` 不能为空，不能含空白，最长 256 字符，且必须唯一。`query_config` 可以是可信的项目内文件路径，也可以直接放入查询配置对象。两种写法都要求查询配置里的 KB ID 与目录条目一致。

默认目录或环境变量指定的目录会和自动发现的库合并。同 ID 的条目必须对应相同的绑定。大小写冲突或绑定不一致时，整份目录都会被拒绝。调用方直接向目录加载器提供路径时，加载器读取该路径。按显示名选库时，需要输入准确且唯一的名称。

### 指定查询目标

管理员可用 CLI 的 `--config` 读取一份查询 JSON，也可在库目录中引用配置或直接写入对象。显式 `--config` 由管理员确认来源，可用绝对路径。相对的 `--config`、`registry_path` 和 `asset_root` 都以源码所在的默认项目根目录为基准。登记库和资产路径仍须落在程序允许的项目存储位置。查询 JSON 的顶层必须且只能有 `registry_path`、`asset_root`、`publication` 三个字段。`publication` 支持下表两种字段组合。仓库模板展示的是完整固定发布的写法。

| 写法 | 字段 | 程序如何选发布 |
| --- | --- | --- |
| 稳定身份 | `kb_id`、`namespace`、`url`、`cluster_uuid` | 根据已核验的绑定找到当前发布和对应的索引代次，检查索引封存证明。新会话使用找到的发布 |
| 完整固定发布 | 上述字段再加 `publication_id`、`generation_id`、`index_uuid`、`manifest_sha256` | 管理员直接给出已核验的发布身份。清单摘要 `manifest_sha256` 必须是由 64 个小写十六进制字符组成的字符串 |

固定配置也只能为当前发布打开新会话。已打开的旧会话在租约（会话的有效期记录）仍有效、旧索引和相关资料文件仍能通过校验时，可以继续使用先前发布。普通用户用 `--kb` 从目录选库即可。管理员使用 `--config` 前，先核对登记库、资料目录、索引和命名空间是否对应。见[查询验证边界](QUERY_VALIDATION_BOUNDARY_CN.md)。

<a id="auxiliary"></a>
## 7. 存储和输出

### 默认存储和输出

![本地存储与索引绑定示意](images/Storage_Index_Binding.svg)


| 位置 | 保存什么 |
| --- | --- |
| `kb/registry.sqlite3`、`kb/.r2a8-isolated` | 默认登记库及核验其存储根与集群身份的绑定记录 |
| `kb/kb_<编码后的库 ID>/` | 程序管理的源文件、转换后的 Markdown、清单、资料文件声明及工作文件 |
| CLI 标准输出（stdout） | 管理及查询结果。Ask 可选文本或 JSON |

若能列库但读不到文本，先查当前发布、会话和 OpenSearch。若能读正文但问答失败，再查模型配置或研究预算。见[CLI 参考](CLI_Command_Reference_CN.md)和[故障排查](KB_TOOL_DIAGNOSTIC_CN.md)。
