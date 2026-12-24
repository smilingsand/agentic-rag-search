# CLI 命令参考

**中文** | [English](CLI_Command_Reference_EN.md)

以下命令在项目根目录的 PowerShell 执行。首次建立演示库见[快速上手](../Quick_Start_CN.md)。配置与管辖范围见[配置指南](Configuration_Guide_CN.md)，写入和处置前请核对[知识库维护](KB_ADMIN_WORKFLOW_CN.md)。

[入口和选库](#entrypoints) · [库与文档清单](#inventory) · [写入资料](#ingest) · [删除、复制和处置](#disposal) · [逐行查询](#query) · [模型问答](#ask) · [启动 Web](#启动-web) · [诊断](#诊断) · [高级入口](#advanced)

<a id="基础变量与帮助"></a>
<a id="entrypoints"></a>
## 1. 入口和选库

```powershell
$python = './.venv/Scripts/python.exe'
& $python -B -m agentic_rag --help
& $python -B -m agentic_rag query --help
& $python -B -m agentic_rag ask --help
& $python -B -m agentic_rag.kb_admin --help
```

| 任务 | 模块与操作 |
| --- | --- |
| 查库、管理资料 | `agentic_rag.kb_admin` 的 `new`、`list`、`status`、`list-docs`、`rename`、`insert`、`update`、`delete`、`cancel`、`compact`、`drop` |
| 一次候选搜索 | `agentic_rag.kb_admin query`，输出一份 JSON，随后关闭自己的会话 |
| 基础查询会话 | `agentic_rag query`，支持 Search、Read、Find、状态、续期、关闭 |
| 智能研究和问答 | `agentic_rag ask`，需配置并启用模型，支持两种回答展示 |
| OpenSearch 可达性检查 | `agentic_rag healthcheck` |
| 审查单文档物理清理条件 | `agentic_rag.prune_review`，只读阻塞审查 |

日常管理使用以上 B/C 命令。

### 怎么指定库

管理命令的 `--kb` 是库 ID。ID 由 1–96 个 ASCII 字母、数字、下划线或连字符组成，首位为字母或数字。显示名是面向用户的文本，1–256 字符、非空白、无控制字符；用 PowerShell 单引号包住含空格的名称。

- 管理 `--kb-name` 与 `--kb_name` 同义。在 `new`、`rename`、`compact` 中给**目标**显示名。其他适用入口用精确且唯一的显示名查找已存在的库。
- 管理操作查现有库时，传了 `--kb` 通常优先按 ID 走；`list-docs` 恰好接收 ID 或名称之一。`list` 不接收两者。Compact 的来源单独用 `--source-kb` 或 `--source-kb-name`（`--source_kb_name` 同义），有来源 ID 时按 ID。
- `agentic_rag query/ask` 必须选一个目标。`--config` 与 `--kb`、`--kb-name` 互斥。`--kb` 和 `--kb-name` 同时提供时，ID 优先。名称使用 Web 相同的受信目录。`--config` 由管理员明确核验，只用于打开当前发布。

<a id="知识库管理"></a>
<a id="知识库与当前文档"></a>
<a id="inventory"></a>
## 2. 新建、列库和更名

| 操作 | 参数 | 看哪个结果 |
| --- | --- | --- |
| `new` | 新 `--kb` 必填，`--kb-name` 可选，缺省为 ID | `status=created` 及 `published=false`，说明已建空库 |
| `list` | 无库目标 | `knowledge_bases` 数组。不存在登记库时，在有效默认配置下可返回空列表 |
| `status` | `--kb` 或唯一 `--kb-name` | `knowledge_bases` 内目标库的 `active_publication_id`、`head_revision`、`documents` 和 `registered_documents` 等 |
| `list-docs` | 恰好 `--kb` 或 `--kb-name` | `kb_id`、`count`、排序后的 `documents`。B 为来源根相对路径，C 为文件名。只查本地 Registry，空库可返回空数组 |
| `rename` | `--kb` 和新 `--kb-name` 必填 | `status=renamed`、`kb_id`、`name`、`previous_name`。ID 不变，显示名可能重复 |

下面示例的 ID 对应快速上手。已经建立过的库直接查状态，避免重复新建。

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_C_SAMPLE --kb-name '客服资料 C 类示例'
& $python -B -m agentic_rag.kb_admin list
& $python -B -m agentic_rag.kb_admin status --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_SAMPLE
```

```powershell
& $python -B -m agentic_rag.kb_admin rename --kb KB_C_SAMPLE --kb-name '客服资料 C 类演示'
& $python -B -m agentic_rag.kb_admin list-docs --kb-name '客服资料 C 类演示'
```

`documents` 的管理状态计数是当前集合。`registered_documents` 可能包括历史文档身份。`head_revision` 是当前发布指针的修订，与查询会话里的租约修订号各自独立。未知库、歧义名称或不受信的绑定应先核对配置。

`list` 和 `status` 的 `knowledge_bases[].status` 表示库的生命周期状态，可为 `active` 或 `disabled`。`new` 创建的空库即为 `active`，此时 `active_publication_id` 为 `null`，尚无已发布内容。公开管理命令不提供切换到 `disabled` 的操作。公开 JSON 省略执行路径的 `mode`，Compact 的计划对象也省略环境标签。

D3 隔离实测的 `list-docs` 对象如下，保留夹具 ID `c_demo`。此处为结果对象，不是当前用户库的命令输出。

```json
{
  "kb_id": "c_demo",
  "count": 3,
  "documents": ["contract.md", "refund_policy.md", "service_hours.md"]
}
```

<a id="资料维护"></a>
<a id="ingest"></a>
## 3. Insert 与 Update

两者分别提交新增或现有资料的新版，默认走准备、建索引、核验、发布。先准备完整原件。默认分支不接受为它们传 `--dry-run` 或分阶段选项。

### C 类独立文件

`--file` 必填，可传多个独立文件路径或 glob。相对路径以当前工作目录为基准。用引号包住模式，由程序选择文件。默认接收 Markdown、DOCX、PDF。Insert 为新身份接入；Update 以当前名称识别已有文档，准备新版时保持原文件名。重名或不匹配时应先查清单。以下目录是[快速上手](../Quick_Start_CN.md#publish-c)的示例，先手工准备。

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md' './source_data/kb_c_sample/refund_policy.md' './source_data/kb_c_sample/contract.md'
```

也可以用文件名通配符批量导入。首次导入同一批文件时，从显式列出文件和下面的通配符命令中任选一种。运行前确认通配符匹配到的文件均尚未登记。

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/*.md'
```

只在同名新版已准备好后执行 Update。

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md'
```

### B 类根目录

以下示例在项目根目录运行。`--source-root` 和与它同用的 `--file` 都可以使用绝对或相对路径，也可以混用。相对路径统一以运行命令时的当前工作目录为基准。

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_B_SAMPLE --kb-name '客服资料 B 类示例'
& $python -B -m agentic_rag.kb_admin insert --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --recursive --file-type '*.html' '*.pdf'
```

| 参数 | 约束 |
| --- | --- |
| `--source-root` | 可用绝对路径或相对于当前工作目录的路径。目录须存在、可读且不含路径越界或链接。已绑定后继续使用同一根 |
| `--file-type` 或 `--file_type` | 一个或多个扩展名模式，只允许受支持的 `*.html`、`*.md`、`*.docx`、`*.pdf`；不提供时目录扫描选全部支持格式 |
| `--recursive`、`--no-recursive` | 互斥，目录扫描默认不递归 |
| 与根同用的 `--file` | 一个或多个该根内的精确文件路径，可用绝对路径或相对于当前工作目录的路径，无 glob；不可同时用 `--file-type` 或 `--no-recursive`。精确选择无需额外传 `--recursive` |

上述扫描包含 `pages/` 下四份 HTML 和 Markdown，示意树中可选 PDF 不会入选。要单独新增该 PDF，请先在根内准备 `documents/refund_terms.pdf`，并确认它尚未登记。

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --file './source_data/kb_b_sample/documents/refund_terms.pdf'
```

要同时更新两份已发布的文档，请先将新版原件放到来源根内各自原有的相对路径，再列出两个精确文件路径。

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --file './source_data/kb_b_sample/pages/service_hours.md' './source_data/kb_b_sample/pages/terms/contract.md'
```

<a id="怎样读管理结果"></a>

### 怎样读写入结果

写入响应的顶层 `status` 表示操作结果，`stage` 标明工作流进度或失败时所处的阶段。`status=activated`、`stage=published` 后，再看 `publication_id`、`status` 命令和实际查询。`items` 中 `ready` 说明该项已准备，须继续检查本批整体状态。失败时输出可能有 `change_set_id`、`stage`、`items`、`error`、`summary`。如果阶段尚未记录，`stage` 可能缺失。失败时 `released=true` 表示这批文件名已经释放，修正后可以直接重新提交；`released=false` 时看 `release_error`，再用下面的 `cancel` 处理。Delete 和 Compact 的预览使用 `dry_run=true`，无顶层 `status` 或 `stage`。Drop 预览使用 `status=preview` 和 `dry_run=true`，无 `stage`。

| 退出码 | 默认管理分支含义 |
| --- | --- |
| 0 | 正常结果或预览，读取具体动作的判定字段 |
| 1 | 返回的顶层状态为 `failed`、`conflict`、`blocked` 或 `partial` |
| 2 | 参数或入口抛出的错误，通常在 stderr 看到 `kb_admin:` 提示 |

导入过程被强行结束（例如关掉窗口或断电）后，再次提交同名文件可能提示已有未完成的变更。先确认没有正在运行的导入，再释放它们：

```powershell
& $python -B -m agentic_rag.kb_admin cancel --kb KB_C_SAMPLE
```

返回 `status=cancelled` 时，`cancelled` 列出已关闭的变更；没有需要处理的内容时返回 `nothing_to_cancel`。`cancel` 只处理尚未发布的变更，不改变当前发布和查询。

D3 合成运行将多个管理响应提取为以下摘要。这是节选字段组成的对象，可用来理解顺序，实际命令各自返回自己的封装。

```json
{"new":"created","insert":"activated","head_revision":1,"search_total":1}
```

<a id="compact-与-full-drop"></a>
<a id="default-production-compact-and-full-drop"></a>
<a id="disposal"></a>
## 4. Delete、Compact 和 Full Drop

### Delete 更新可查集合

`--doc-name`（`--doc_name` 同义）至少给一项当前文档名称或大小写敏感的模式。拒绝 `--name` 和 `--file`。`*.md` 只匹配当前名称的根层；`**/*.md` 跨目录。每个模式都要有命中，必须保留至少一份当前文档。

C 类仅登记原文件名。`--doc-name` 填文件名，省略目录。

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_C_SAMPLE --doc-name 'refund_policy.md' --dry-run
```

B 类登记相对于来源根的路径，目录分隔符使用 `/`。`--doc-name` 省略来源根及其磁盘绝对路径。

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_B_SAMPLE --doc-name 'pages/terms/contract.md' --dry-run
```

预览返回 `dry_run`、`documents`、`count`、`publication_id`、`head_revision` 等。先看名称、数量和发布。正式操作用同样参数去掉 `--dry-run`，发布后新会话的集合才更新。预览与执行之间的范围或 HEAD 可变化，完整步骤见[维护指南](KB_ADMIN_WORKFLOW_CN.md#删除某些文档)。

### Compact 复制当前资料

`--source-kb` 或来源显示名选择已发布库。`--kb` 必须是另一个全新 ID，`--kb-name` 可选。先对目标做预览。

```powershell
& $python -B -m agentic_rag.kb_admin compact --source-kb KB_C_SAMPLE --kb KB_C_NEXT --dry-run
```

检查 `compact` 对象内来源、目标、源当前发布与成员。确认后去掉 `--dry-run`，成功是 `activated`。目标库重新发布，源库独立留存。失败可留下未发布目标，先确认状态。预览虽不写入目标库，也可能核验实际索引。

### Drop 预览并核对整个库

```powershell
& $python -B -m agentic_rag.kb_admin drop --kb KB_C_SAMPLE --dry-run
```

`--kb` 或唯一 `--kb-name` 指定目标。预览可列出资产、代次及 `blockers`，不代表后续一定能执行。正式处置不可逆，按[维护指南](KB_ADMIN_WORKFLOW_CN.md#删除整个库full-drop)核对维护窗口、已发布数据、活跃租约和资源归属后再操作。

执行默认要求终端交互，提示确认时输入 `Y` 才继续。`--force` 仅跳过这一步，不能与 `--dry-run` 同用，也不能跨过归属和安全检查。普通 Drop 不接收 `--confirm`。实际结果可能为 `deleted`、`blocked` 或 `partial`；保留 `task_id` 或错误信息，按回执核对。新发起的 Drop 若返回 `blocked`，库保持原样，仍可查询和更新；按 `hints` 处理完阻碍后重新运行同一命令。已过期的会话不再阻碍 Drop。不要重复创建同名库或手工清理残余，再尝试恢复。

<a id="无模型检索与原文"></a>
<a id="query"></a>
## 5. Basic Query 的 CLI 协议

### 一次候选搜索与逐行会话

```powershell
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
& $python -B -m agentic_rag query --kb KB_C_SAMPLE
```

一次搜索必须有 `--text`，返回 `publication_id`、`generation_id` 和 `search` 等字段，内部临时租约为 600 秒。交互命令有可选 `--ttl-seconds`，整数 1–3600，默认 3600 秒。它以 JSON Lines 在 stdin 接受动作，每行最多 65536 字符，包含行尾换行。成功打开先返回 `ok:true` 和 `session`。后续成功返回 `ok:true` 和 `data`，失败返回 `ok:false`、`error`。`close` 或 EOF 结束，程序处理会话关闭。任一动作、会话启动或关闭失败时总体退出 1。命令行参数解析或目标参数组合错误退出 2。

先发 Search，将返回候选中的 `document_id` 填入后两条请求；每行按一次 Enter。这里是请求示例。

```json
{"action":"search","query":"服务时间","top_k":5}
{"action":"read","document_id":"REPLACE_WITH_DOCUMENT_ID","mode":"lines","start_line":1,"max_lines":20}
{"action":"find","document_id":"REPLACE_WITH_DOCUMENT_ID","query":"17:00"}
{"action":"status"}
{"action":"close"}
```

| 动作 | 必填与可选参数 | 返回或副作用 |
| --- | --- | --- |
| `search` | 必填非空 `query`，最多 1000 字符；`top_k` 整数 1–20，缺省 5；`strategy` 可省略，显式值仅接受 `bm25` | `results` 含文档身份、排名、分数及引用元数据。`total` 是匹配总数。候选还需读正文 |
| `read` | 必填 `document_id`，`mode` 默认 `lines`，也可选 `overview`、`section`、`full` | 正文与行号或标题结构，可能带 `continuation`。阅读使用派生正文行号 |
| `find` | 必填 `document_id`、单行非空 `query`，最多 500 字符；`case_sensitive` 默认 false；`max_matches` 1–20，默认 20；`context_lines` 0–10，默认 3 | 命中及上下文、返回范围和 `next_cursor`。大小写规则与续页绑定 |
| `status` | 无额外参数 | 会话状态、会话和租约 ID、发布/代次、到期时间、`revision` 等 |
| `renew` | 必填 `expected_revision`（当前非负整数），`ttl_seconds` 默认 60，1–3600 | 给仍有效的租约增加时间，上限以累计寿命为准。继续固定原发布 |
| `close` | 无额外参数 | 关闭会话，交互命令结束 |

会话时间字段用 UTC 微秒。续期前先用 `status` 读取 `revision`，填入 `expected_revision`。初始修订为 0 的请求举例如下。不要拿发布的 `head_revision` 去续租。

```json
{"action":"renew","expected_revision":0,"ttl_seconds":60}
```

### Read 的模式和续页

行模式 `start_line` 可省略，默认从 1 起。`stop_line` 可省略，默认到文末；若提供，须不小于起始行，范围也须在正文内。`max_lines` 缺省有效上限 100。单次正文字符限制 12000。全文模式同样受行数和字符限制。

概览模式可设 `heading_offset`（缺省 0）、`max_headings`（有效上限 50）和 `heading_query`（1–200 非空白字符）。章节模式需要来自同一文档概览的 `section_id`（1–100 字符）。行、概览、章节参数只可用于各自对应的模式，`full` 无这三类参数。Read 可传可选的 `expected_sha256`、`expected_reference` 做一致性校验。

`data.continuation` 非空时，它就是下一次 Read 的参数对象，字段按 `ReadRequest` 定义，可能含 `mode`、`start_line` 或 `heading_offset`、摘要和完整版本引用。把对象原样复制，加一键 `"action":"read"`，作为下一行。翻章节正文时返回可继续的行模式。若 `continuation` 为 `null`，当前请求无续页。

### Find 游标

`data.next_cursor` 非空时，完整对象字段为 `document_id`、`artifact_sha256`、`query`、`case_sensitive`、`match_offset` 和可能为 `null` 的 `expected_reference`。下一次 Find 在同一会话提交原 `document_id`、`query`、大小写设置，并把这个对象放到 `cursor` 下。`expected_reference` 也可在请求外层传，须与实际版本一致。程序核对原文与匹配位置，返回的行、列从 1 开始，末列包含在内。断开或查询版本改变后重新搜索。

D3 夹具实测提取了以下搜索、正文、匹配与关闭字段。此对象是记录摘要；续页形状以以上协议和实际返回为准。夹具固定了搜索行为，不能据此评价真实 BM25 排名。

```json
{
  "exit": 0,
  "search_total": 1,
  "read": "# 服务时间\n\n工作日服务时间为 09:00–17:00。\n",
  "find": "17:00",
  "close": "closed"
}
```

读常见错误时，`INVALID_TOP_K`、`INVALID_SEARCH_QUERY`、`UNSUPPORTED_RETRIEVAL_STRATEGY` 先查输入；`INVALID_READ_REQUEST`、`INVALID_FIND_REQUEST`、`INVALID_DOCUMENT_POSITION` 先查模式、行列、续页与范围。`READ_OUTPUT_LIMIT_EXCEEDED` 或 `FIND_OUTPUT_LIMIT_EXCEEDED` 可改小范围或上下文。`DOCUMENT_VERSION_CHANGED`、`RETRIEVAL_UNAVAILABLE` 或 `QUERY_SESSION_UNAVAILABLE` 要核对选库、版本与依赖，按需重新开会话。无法归类的单行输入失败常给 `QUERY_FAILED`。失败码和诊断步骤见[故障排查](KB_TOOL_DIAGNOSTIC_CN.md)。

<a id="问答与显示名"></a>
<a id="问答与-web"></a>
<a id="ask"></a>
## 6. Agentic Ask 和输出外壳

需要配置并启用模型。选择目标规则同 Query；`--question` 必填，活动研究配置默认限制 4000 字符。`--answer-mode` 接受 `user`（默认）或 `structured`。`--output` 接受 `text`（默认）或 `json`。每次调用单独处理一个问题。

```powershell
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode structured --output json
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode user --output text
```

Structured 直接展示已接受的研究结果，User 可能增加一次展示模型请求。`text` 返回可读回答及来源等摘要。`json` 保留机器可读外壳，包含 `answer_text`、`sources`、`diagnostic_id`、`usage` 和状态；成功时也可含 `source_coverage`、`reference_validity`、`presentation_status`。`recovered_tool_errors` 列出研究中被拒绝后又改正的查阅请求（例如行号越界），答案的引用仍全部经过核验。`usage` 区分研究、展示与合计，无法确定的用量可缺少数值。输出为应用整理过的回答。

`status=completed` 退出 0，也可能 `abstained=true`，表示证据不足而未给结论。`failed` 退出 1，查看 `failure_code`、可能的 `stop_reason`。参数错误退出 2。引用身份核验与结论正确性分开，当前可能看到 `answer_semantics_verified=false`、`coverage_verified=false`。配置缺失、停用、缺密钥或捕获目录不安全均应先处理相应提示。

D3 的合成模型实测，两种模式都引用 `service_hours.md` 第 1–3 行。以下按实测字段节选，省去部分字段。真实模型的输出和覆盖会随运行变化。

```json
{"status":"completed","presentation_status":"not_requested","abstained":false,"answer_semantics_verified":false,"coverage_verified":false}
```

```json
{"status":"completed","presentation_status":"success","abstained":false,"answer_semantics_verified":false,"coverage_verified":false}
```

缺活动模型配置的受控实测返回如下字段，退出 1，未发送模型请求。

```json
{"status":"failed","failure_code":"LLM_CONFIG_MISSING"}
```

<a id="启动-web"></a>
## 7. 启动 Web

从项目根启动单进程 Web，只绑定本机回环。浏览器访问 `http://127.0.0.1:8002/`，结束时在启动窗口按 Ctrl+C。

```powershell
& $python -m uvicorn agentic_rag.web.app:app --host 127.0.0.1 --port 8002 --workers 1
```

网页通过 `/api/knowledge-bases` 读取库目录。库能否查询仍要在所选知识库上验证。`/api/health` 用来确认本地进程可响应，不检查真实索引和模型调用。选库与查询操作见[用户手册](User_Manual_CN.md)。

## 诊断

| 入口 | 参数和边界 |
| --- | --- |
| `agentic_rag healthcheck` | 无业务参数，只读调用 OpenSearch 的 `/_cluster/health`。返回 `green`、`yellow` 或 `red` 均视为可达并退出 0，配置无效或探测失败时退出 1 |
| `agentic_rag.prune_review` | `--kb`、`--document-id`、`--dry-run` 必填，隔离维护可用 `--storage-root`。输出物理清理阻塞审查，一次有效的阻塞审查退出 1，语法或抛出的错误为 2 |
| `scripts/diagnose_agent_run.py` | `--diagnostic-id` 必填，排障用 `--metadata-only`，可指定 `--root`，默认 `output/debug`。匹配记录退出 0，未匹配 1，格式/参数错误 2 |
| `scripts/diagnose_published_tool.py` | `--kb`、`--query` 必填，`--mode search/read/find/chain`（默认 read），后两类用到 `--literal`。`--read-mode lines/overview`，`--max-lines` 默认 5，`--timeout-seconds` 默认 90。实际读取须经授权并传 `--allow-live-read` |

Prune 的 `--document-id` 用稳定的历史 ID，不能从已复用名称猜。工具级实时诊断的授权、静止条件及隔离副本写入见[故障排查](KB_TOOL_DIAGNOSTIC_CN.md#live-tool)。只查已有事件优先选元数据命令。

```powershell
& $python -B scripts/diagnose_agent_run.py --diagnostic-id 'REPLACE_WITH_DIAGNOSTIC_ID' --metadata-only
```

<a id="advanced"></a>
## 8. 高级与辅助入口

- 默认 B/C 使用上表公开入口。

网页用户参阅[用户手册](User_Manual_CN.md)。CLI 会话管理和模型调用的界限见[查询验证边界](QUERY_VALIDATION_BOUNDARY_CN.md)。
