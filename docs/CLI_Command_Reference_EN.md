# CLI Reference

[中文](CLI_Command_Reference_CN.md) | **English**

Run these commands in PowerShell at the project root. Follow the [Quick Start](../Quick_Start_EN.md) for the first demo publication. Review [Configuration](Configuration_Guide_EN.md) for scope and [Knowledge Base Maintenance](KB_ADMIN_WORKFLOW_EN.md) before writing or disposing of data. Chinese names and search terms in the commands match the demo data.

[Entry points](#entrypoints) · [Inventory](#inventory) · [Ingest](#ingest) · [Delete, Compact, and Drop](#disposal) · [Basic Query](#query) · [Ask](#ask) · [Start Web](#启动-web) · [Diagnostics](#diagnostics) · [Advanced](#advanced)

<a id="基础变量与帮助"></a>
<a id="entrypoints"></a>
## 1. Entry points and KB selection

```powershell
$python = './.venv/Scripts/python.exe'
& $python -B -m agentic_rag --help
& $python -B -m agentic_rag query --help
& $python -B -m agentic_rag ask --help
& $python -B -m agentic_rag.kb_admin --help
```

| Task | Module and action |
| --- | --- |
| Inspect and manage KBs | `agentic_rag.kb_admin` with `new`, `list`, `status`, `list-docs`, `rename`, `insert`, `update`, `delete`, `cancel`, `compact`, or `drop` |
| One-shot search | `agentic_rag.kb_admin query` returns one JSON object and closes its Session |
| Basic Query Session | `agentic_rag query` supports Search, Read, Find, status, renew, and close |
| Agentic Ask | `agentic_rag ask` requires an enabled model and offers two answer modes |
| OpenSearch reachability | `agentic_rag healthcheck` |
| Physical cleanup review for one document | `agentic_rag.prune_review`, a read-only blocker check |

Use these Type B and C commands for routine maintenance.

### Select a KB

Management `--kb` takes a KB ID of 1–96 ASCII letters, digits, underscores, or hyphens, beginning with a letter or digit. Display names are 1–256 nonblank characters without control characters. Use PowerShell single quotes around names containing spaces.

- `--kb-name` and `--kb_name` are aliases. For `new`, `rename`, and `compact`, they set the **target** display name. Other applicable actions resolve existing KBs by exact, unique name.
- Existing-KB operations normally prefer `--kb` if supplied. `list-docs` accepts exactly one of ID or name; `list` accepts neither. Compact selects its source with `--source-kb` or `--source-kb-name` (alias `--source_kb_name`). The source ID takes precedence.
- `agentic_rag query/ask` requires a target. `--config` is mutually exclusive with `--kb` and `--kb-name`. ID takes precedence if both ID and name are provided. Names use the same trusted catalog as Web. Administrators verify explicit `--config`, which opens only the current Publication.

<a id="知识库管理"></a>
<a id="知识库与当前文档"></a>
<a id="inventory"></a>
## 2. Create, list, inspect, or rename a KB

| Operation | Arguments | Result to check |
| --- | --- | --- |
| `new` | New `--kb` required. `--kb-name` defaults to the ID | `status=created` and `published=false` indicate an empty KB |
| `list` | No KB target | `knowledge_bases` array. A missing Registry can yield an empty array with valid defaults |
| `status` | `--kb` or unique `--kb-name` | Target's `active_publication_id`, `head_revision`, `documents`, and `registered_documents` in `knowledge_bases` |
| `list-docs` | Exactly one of `--kb` and `--kb-name` | `kb_id`, `count`, and sorted `documents`: Type B root-relative paths or Type C filenames. Reads only the local Registry. An empty KB can return an empty array |
| `rename` | `--kb` and new `--kb-name` required | `status=renamed`, `kb_id`, `name`, and `previous_name`. The ID stays the same; names can repeat |

The IDs below match the Quick Start. Check the status of an existing KB before attempting creation.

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

The `documents` count covers the current collection; `registered_documents` can include historical identities. `head_revision` is the current Publication pointer's revision and is independent of the query lease revision. Check configuration for an unknown KB, ambiguous name, or untrusted binding.

For `list` and `status`, `knowledge_bases[].status` is lifecycle state: `active` or `disabled`. An empty KB is `active` with `active_publication_id=null`. Public commands provide no action to disable it. Public JSON omits the execution-path `mode` and the Compact plan's environment label.

This `list-docs` object came from the isolated D3 check and retains fixture ID `c_demo`. It does not describe your KB.

```json
{
  "kb_id": "c_demo",
  "count": 3,
  "documents": ["contract.md", "refund_policy.md", "service_hours.md"]
}
```

<a id="资料维护"></a>
<a id="ingest"></a>
## 3. Insert and Update

Insert submits new documents and Update submits replacements. The default workflow prepares, indexes, verifies, and publishes. Prepare complete originals first. These actions reject `--dry-run` and staged execution options in the default workflow.

### Type C standalone files

`--file` is required and accepts multiple paths or globs. Relative paths resolve from the working directory. Quote patterns so the program selects files. The default supports Markdown, DOCX, and PDF. Insert adds a new identity. Update matches the current name and retains that filename. Check the inventory if names collide or do not match. Create the [Quick Start directory](../Quick_Start_EN.md#publish-c) yourself.

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md' './source_data/kb_c_sample/refund_policy.md' './source_data/kb_c_sample/contract.md'
```

For a first batch, choose explicit paths or the wildcard form below. Verify that none of the matched files is already registered.

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/*.md'
```

Run Update only when the new version with the same filename is ready.

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md'
```

### Type B source roots

Run from the project root. `--source-root` and `--file` used with it both accept absolute paths and paths relative to the working directory, including a mix.

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_B_SAMPLE --kb-name '客服资料 B 类示例'
& $python -B -m agentic_rag.kb_admin insert --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --recursive --file-type '*.html' '*.pdf'
```

| Option | Constraints |
| --- | --- |
| `--source-root` | Existing, readable absolute or working-directory-relative path with no escapes or links. Reuse the root after binding |
| `--file-type` or `--file_type` | One or more supported patterns: `*.html`, `*.md`, `*.docx`, `*.pdf`. Omit to scan all supported formats |
| `--recursive`, `--no-recursive` | Mutually exclusive. Directory scans are nonrecursive by default |
| `--file` with a root | One or more exact file paths within the root, absolute or relative to the working directory. No glob. Do not combine with `--file-type` or `--no-recursive`. Exact selection needs no `--recursive` |

The scan selects four HTML and Markdown files under `pages/`, excluding the optional PDF. To add that PDF separately, prepare `documents/refund_terms.pdf` in the root and verify that it has not been registered.

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --file './source_data/kb_b_sample/documents/refund_terms.pdf'
```

To update two published documents, place the revisions at their original root-relative paths, then specify both exact paths.

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --file './source_data/kb_b_sample/pages/service_hours.md' './source_data/kb_b_sample/pages/terms/contract.md'
```

<a id="怎样读管理结果"></a>

### Read write results

Top-level `status` is the outcome; `stage` is the progress or point of failure. After `status=activated` and `stage=published`, check `publication_id`, the `status` command, and a query. A `ready` entry under `items` was prepared. Check the batch outcome. A failure can include `change_set_id`, `stage`, `items`, `error`, or `summary`. An unrecorded stage can be absent. On failure, `released=true` means the file names of this batch are free again and the corrected files can be resubmitted. If `released=false`, read `release_error` and use `cancel` below. Delete and Compact previews report `dry_run=true` without top-level `status` or `stage`. Drop preview reports `status=preview` and `dry_run=true` without `stage`.

| Exit code | Default management meaning |
| --- | --- |
| 0 | Normal result or preview. Read the action's result fields |
| 1 | Top-level `failed`, `conflict`, `blocked`, or `partial` |
| 2 | Argument or entry-point error, usually with `kb_admin:` on stderr |

If an import was killed, for example by closing the window or a power loss, submitting the same names again can report an unfinished change. Make sure no import is still running, then release them:

```powershell
& $python -B -m agentic_rag.kb_admin cancel --kb KB_C_SAMPLE
```

`status=cancelled` lists the closed changes under `cancelled`. `nothing_to_cancel` means there was nothing to release. `cancel` only touches unpublished changes. The current Publication and queries are unaffected.

The following summary extracts fields from multiple synthetic D3 management responses. Individual commands return their own envelopes.

```json
{"new":"created","insert":"activated","head_revision":1,"search_total":1}
```

<a id="compact-与-full-drop"></a>
<a id="default-production-compact-and-full-drop"></a>
<a id="disposal"></a>
## 4. Delete, Compact, and Full Drop

### Delete updates the searchable collection

Supply at least one current document name or case-sensitive pattern in `--doc-name` (alias `--doc_name`). `--name` and `--file` are rejected. `*.md` matches root-level names; `**/*.md` spans directories. Each pattern must match, and at least one current document must remain.

For Type C, enter the original filename without a directory.

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_C_SAMPLE --doc-name 'refund_policy.md' --dry-run
```

For Type B, enter the root-relative path with `/` separators. Omit the source root and absolute path.

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_B_SAMPLE --doc-name 'pages/terms/contract.md' --dry-run
```

Preview returns `dry_run`, `documents`, `count`, `publication_id`, and `head_revision`. Check names, count, and Publication before rerunning without `--dry-run`. The collection changes for new Sessions after publication. Scope or HEAD can change between the two runs. [Delete procedure](KB_ADMIN_WORKFLOW_EN.md#删除某些文档)

### Compact copies the current collection

Choose a published source by `--source-kb` or display name. `--kb` must be a new target ID. `--kb-name` is optional. Preview the target first.

```powershell
& $python -B -m agentic_rag.kb_admin compact --source-kb KB_C_SAMPLE --kb KB_C_NEXT --dry-run
```

Check source, target, source Publication, and membership in `compact`. Remove `--dry-run` after review; success is `activated`. The target gets its own Publication and the source remains separate. A failure can leave an unpublished target. Inspect status first. Preview can check the actual index without writing to the target.

### Preview and verify the entire KB for Drop

```powershell
& $python -B -m agentic_rag.kb_admin drop --kb KB_C_SAMPLE --dry-run
```

Use `--kb` or an exact, unique `--kb-name`. Preview can list assets, Generations, and `blockers`; it does not guarantee execution. Full Drop is irreversible. Verify the maintenance window, published data, leases, and ownership. [Full Drop procedure](KB_ADMIN_WORKFLOW_EN.md#删除整个库full-drop)

Execution prompts for `Y` in an interactive terminal. `--force` skips confirmation only. It cannot be combined with `--dry-run` or bypass ownership and safety checks. Ordinary Drop rejects `--confirm`. Actual results can be `deleted`, `blocked`, or `partial`. Keep `task_id` or error details and check the receipt. When a new Drop returns `blocked`, the KB is left as it was and can still be queried and updated. Follow `hints` to clear the blockers, then run the same command again. Expired Sessions no longer block Drop. Avoid recreating the KB or manually cleaning leftovers before attempting recovery.

<a id="无模型检索与原文"></a>
<a id="query"></a>
## 5. Basic Query CLI protocol

### One-shot search and interactive Sessions

```powershell
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
& $python -B -m agentic_rag query --kb KB_C_SAMPLE
```

One-shot search requires `--text`, returns `publication_id`, `generation_id`, and `search`, and uses a 600-second internal lease. Interactive query accepts `--ttl-seconds` from 1 to 3600, default 3600. It reads JSON Lines from stdin, at most 65536 characters per line including the newline. Opening succeeds with `ok:true` and `session`; subsequent success returns `ok:true` and `data`. Failure returns `ok:false` and `error`. The program closes the Session on `close` or EOF. Any action, startup, or close failure makes the command exit 1. Invalid arguments or target combinations exit 2.

Send Search first, then insert its candidate's `document_id` in the next two requests. Enter each line separately.

```json
{"action":"search","query":"服务时间","top_k":5}
{"action":"read","document_id":"REPLACE_WITH_DOCUMENT_ID","mode":"lines","start_line":1,"max_lines":20}
{"action":"find","document_id":"REPLACE_WITH_DOCUMENT_ID","query":"17:00"}
{"action":"status"}
{"action":"close"}
```

| Action | Inputs | Response or effect |
| --- | --- | --- |
| `search` | Nonempty `query` up to 1000 characters. `top_k` integer 1–20, default 5. Optional `strategy` accepts only `bm25` | `results` include document identity, rank, score, and reference metadata. `total` is the match count. Read candidates to verify the text |
| `read` | `document_id` required. `mode` defaults to `lines`; also accepts `overview`, `section`, and `full` | Text with line numbers or headings and optional `continuation`. Line numbers refer to derived text |
| `find` | `document_id` and nonempty single-line `query`, max 500 characters. `case_sensitive` defaults to false. `max_matches` 1–20, default 20. `context_lines` 0–10, default 3 | Matches, context, ranges, and `next_cursor`. Pagination binds the case setting |
| `status` | No extra arguments | Session state, Session and lease IDs, Publication and Generation, expiration, and `revision` |
| `renew` | Current nonnegative `expected_revision` required. `ttl_seconds` 1–3600, default 60 | Extends a valid lease subject to total lifetime. The Publication stays pinned |
| `close` | No extra arguments | Closes the Session and exits interactive query |

Session times are UTC microseconds. Read `revision` with `status` and send it as `expected_revision`. This example uses initial revision 0. The Publication's `head_revision` is a separate field.

```json
{"action":"renew","expected_revision":0,"ttl_seconds":60}
```

### Read modes and pagination

In lines mode, `start_line` defaults to 1. Omit `stop_line` to read to the end. If supplied, it must be at least the starting line and within the text. Effective default `max_lines` is 100. Text per call is capped at 12000 characters. Full mode also uses the line and character limits.

Overview accepts `heading_offset` (default 0), `max_headings` (effective maximum 50), and `heading_query` (1–200 nonblank characters). Section mode needs a `section_id` of 1–100 characters from the same document's overview. Line, overview, and section options apply only to their modes. `full` takes none of those fields. Read can also check `expected_sha256` and `expected_reference`.

Non-null `data.continuation` contains the next Read request fields defined by `ReadRequest`. It may contain `mode`, `start_line` or `heading_offset`, a digest, and the full version reference. Copy it unchanged, add `"action":"read"`, and submit it. Section pagination continues in lines mode. A `null` continuation means there is no next page.

### Find cursors

Non-null `data.next_cursor` contains `document_id`, `artifact_sha256`, `query`, `case_sensitive`, `match_offset`, and possibly null `expected_reference`. In the same Session, resubmit the document, term, and case setting, with the whole object under `cursor`. An outer `expected_reference` must match the actual version if provided. The tool checks the text and match position. Lines and columns are 1-based and the end column is inclusive. Search again after disconnecting or changing versions.

The following D3 fixture summary includes search, text, match, and close results. Actual responses determine pagination. Its fixed search behavior provides no evidence of real BM25 ranking quality.

```json
{
  "exit": 0,
  "search_total": 1,
  "read": "# 服务时间\n\n工作日服务时间为 09:00–17:00。\n",
  "find": "17:00",
  "close": "closed"
}
```

For `INVALID_TOP_K`, `INVALID_SEARCH_QUERY`, or `UNSUPPORTED_RETRIEVAL_STRATEGY`, check input. For `INVALID_READ_REQUEST`, `INVALID_FIND_REQUEST`, or `INVALID_DOCUMENT_POSITION`, check mode, positions, pagination, and ranges. For `READ_OUTPUT_LIMIT_EXCEEDED` or `FIND_OUTPUT_LIMIT_EXCEEDED`, reduce the range or context. For `DOCUMENT_VERSION_CHANGED`, `RETRIEVAL_UNAVAILABLE`, or `QUERY_SESSION_UNAVAILABLE`, check selection, version, and dependencies, then reopen as needed. Unclassified single-line failures often report `QUERY_FAILED`. [Troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md)

<a id="问答与显示名"></a>
<a id="问答与-web"></a>
<a id="ask"></a>
## 6. Agentic Ask and output formats

Configure and enable the model. Target selection follows Query. `--question` is required and the default active research profile limits it to 4000 characters. `--answer-mode` accepts `user` (default) or `structured`. `--output` accepts `text` (default) or `json`. Each invocation handles one question.

```powershell
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode structured --output json
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode user --output text
```

Structured presents accepted research directly. User can make one additional model request for presentation. `text` shows a readable answer and source summary. `json` retains `answer_text`, `sources`, `diagnostic_id`, `usage`, and status, and success may include `source_coverage`, `reference_validity`, and `presentation_status`. `recovered_tool_errors` lists lookups that were refused during research and then corrected, such as a line number out of range. Every citation in the answer was still verified. Usage separates research, presentation, and combined totals. Unknown values can be omitted. The application formats the answer.

`status=completed` exits 0 and may report `abstained=true` for insufficient evidence. `failed` exits 1; check `failure_code` and any `stop_reason`. Argument errors exit 2. Citation identity and factual correctness are separate. `answer_semantics_verified` and `coverage_verified` may be `false`. Resolve missing configuration, disabled models, missing keys, or unsafe capture directories as reported.

Both modes cited lines 1–3 of `service_hours.md` in D3's simulated model check. These excerpts omit some fields. Actual model output and coverage vary.

```json
{"status":"completed","presentation_status":"not_requested","abstained":false,"answer_semantics_verified":false,"coverage_verified":false}
```

```json
{"status":"completed","presentation_status":"success","abstained":false,"answer_semantics_verified":false,"coverage_verified":false}
```

A controlled check without active model configuration exited 1 with these fields and made no model request.

```json
{"status":"failed","failure_code":"LLM_CONFIG_MISSING"}
```

<a id="启动-web"></a>
## 7. Start Web

From the project root start one worker on loopback only. Browse to `http://127.0.0.1:8002/`. Stop with Ctrl+C in the startup window.

```powershell
& $python -m uvicorn agentic_rag.web.app:app --host 127.0.0.1 --port 8002 --workers 1
```

Web reads the catalog from `/api/knowledge-bases`. Verify searchability in the selected KB. `/api/health` checks local process responsiveness without testing real indexes or model calls. [User Guide](User_Manual_EN.md)

<a id="诊断"></a>
## Diagnostics

| Entry point | Arguments and scope |
| --- | --- |
| `agentic_rag healthcheck` | No business arguments. Reads OpenSearch `/_cluster/health`. `green`, `yellow`, and `red` all indicate reachability and exit 0. Invalid configuration or failed probe exits 1 |
| `agentic_rag.prune_review` | Requires `--kb`, `--document-id`, and `--dry-run`. Use `--storage-root` in isolation. Reviews physical-cleanup blockers. A valid blocked review exits 1; syntax and raised errors exit 2 |
| `scripts/diagnose_agent_run.py` | Requires `--diagnostic-id`. Prefer `--metadata-only`. Optional `--root` defaults to `output/debug`. Match exits 0, no match 1, bad format or arguments 2 |
| `scripts/diagnose_published_tool.py` | Requires `--kb` and `--query`. `--mode search/read/find/chain` defaults to read; the last two use `--literal`. `--read-mode lines/overview`, `--max-lines` default 5, `--timeout-seconds` default 90. A live read requires authorization and `--allow-live-read` |

Prune uses a stable historical document ID. Do not infer it from a reused name. Live tool diagnosis requires authorization and a quiescent environment and can write isolated copies. Use metadata-only diagnosis to inspect existing events. [Live tool diagnostics](KB_TOOL_DIAGNOSTIC_EN.md#live-tool)

```powershell
& $python -B scripts/diagnose_agent_run.py --diagnostic-id 'REPLACE_WITH_DIAGNOSTIC_ID' --metadata-only
```

<a id="advanced"></a>
## 8. Advanced and auxiliary entry points

- Use the public commands above for default Type B and C workflows.

For Web, see the [User Guide](User_Manual_EN.md). For the scope of CLI Sessions and model requests, see [Query Validation Boundaries](QUERY_VALIDATION_BOUNDARY_EN.md).
