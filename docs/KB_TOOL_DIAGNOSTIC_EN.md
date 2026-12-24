# Troubleshooting

[中文](KB_TOOL_DIAGNOSTIC_CN.md) | **English**

Find the first failing step. If publication, KB selection, or source reading fails, address it before retrying Ask. Start in the authorized local project directory. Ordinary Basic Query writes its own Session and lease metadata.

[Connection and catalog](#connection) · [Imports and disposal](#maintenance) · [Sessions and tools](#session) · [Ask](#answers) · [Diagnostic switches and files](#debug) · [Read-only metadata](#metadata) · [Authorized live tool diagnostics](#live-tool)

![Troubleshooting flow](images/Troubleshooting_Flow_EN.svg)


| Symptom | Check first |
| --- | --- |
| Python or a module is unavailable | Project directory, Python 3.12, and virtual environment |
| UUID mismatch or OpenSearch unreachable | Trusted loopback address, actual cluster identity, and binding |
| CLI or Web cannot find a KB | First publication, current HEAD, catalog source, and name |
| An import, update, or Full Drop did not succeed | [Failed file, whether names were released, and Drop blockers](#maintenance) |
| A KB can be selected but the Session will not open | Published index, pinned evidence, assets, maintenance admission, or diagnostics settings |
| Search returns candidates but the source text differs | Terms, pinned version, and actual extracted text |
| Source text is readable but Ask fails | Model configuration, transport, budgets, evidence, or presentation |
| Answer covers only part of the question | Check published material, what was read, and the stop reason separately |

<a id="connection"></a>
## 1. Installation, cluster, and KB catalog

### Confirm the project directory

```powershell
Get-Location
Test-Path -LiteralPath './pyproject.toml'
$python = (Resolve-Path -LiteralPath './.venv/Scripts/python.exe' -ErrorAction Stop).Path
& $python --version
& $python -B -m agentic_rag --help
```

Expect Python 3.12 and project command help. If locked dependency installation fails, record the uv error and follow the [Quick Start](../Quick_Start_EN.md#setup). Offline use requires a complete cache.

### Verify that OpenSearch is the same instance

Use this check only for an authorized and verified loopback endpoint. Set the port according to the address confirmed by your administrator.

```powershell
$searchUrl = 'http://127.0.0.1:9210'
$info = Invoke-RestMethod -Method Get -Uri "$searchUrl/" -TimeoutSec 5 -MaximumRedirection 0
$info.version.distribution
$info.version.number
$info.cluster_uuid
```

The distribution must be `opensearch`. Match the UUID against `OPENSEARCH_EXPECTED_CLUSTER_UUID`. Process values for the address or UUID override local file settings. Keep your environment file and keys private. A successful HTTP response does not establish the Registry binding, index identity, or write block. If something differs, confirm the service and project and keep the original binding. [Configuration](Configuration_Guide_EN.md#basic-config)

`agentic_rag healthcheck` only checks reachability. A `red` cluster can still return `OK`. Verify cluster health and Publication integrity separately. For default Type B and C workflows, use an authorized bound KB to check read and write operations. Web's `/api/health` reports application state and `dependencies_checked=false`: it shows that the app responds while leaving external dependencies unchecked.

### Why a KB is missing from the list

```powershell
& $python -B -m agentic_rag.kb_admin list
& $python -B -m agentic_rag.kb_admin status --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_SAMPLE
```

Substitute the actual KB ID. An empty KB with only `created` has no ACTIVE Publication. Check for `status=activated` and the current `active_publication_id`, then review the inventory and filenames. `list-docs` reads the local default Registry and can verify membership. For a misconfigured catalog, conflicting binding, or duplicate name, use the exact ID to check the trusted catalog. Refresh a stale page list. Reopen an existing Session separately. [KB catalog and query targets](Configuration_Guide_EN.md#catalog)

<a id="maintenance"></a>
### An import, update, or Full Drop did not succeed

A failure leaves the current Publication unchanged, and queries keep working. Check `items`, `error`, and `released` in the result, then use this table. `released=true` means the file names are free again, so you can resubmit once the cause is fixed.

| What you see | Cause and action |
| --- | --- |
| `released=false`, or a new submission reports `Pending registration or reservation conflict` or `The first import is unfinished` | The previous batch did not end normally. Make sure no import is running, run `kb_admin cancel --kb KB_ID`, then resubmit |
| `database is locked` | Another command was writing to the same Registry and the wait timed out. Resubmit after it finishes. Run `cancel` first if needed |
| `No extractable text` or `Document contains no extractable text` | The file has no text to extract, which is common for scanned PDFs. Prepare searchable text or leave the file out of the batch |
| `HTML must be UTF-8 or declare a supported charset` or `HTML does not match its declared charset` | The page is not UTF-8 and declares no supported charset, or its declaration does not match the content. Save it as UTF-8 and retry |
| `Parsed text exceeds the 5 MiB index limit per document` | The extracted text of one document is too large. Split it into several files |
| `KB ID already exists, or differs from an existing one only in letter case` | The KB ID is taken. IDs that differ only in letter case count as the same. Choose another ID |
| Drop returns `blocked` | The KB stays usable. Follow `hints` to close Sessions or run `cancel`, then run the same command again |
| Drop reports `Unknown file in KB directory: <relative path>` | The KB directory holds a file whose ownership cannot be verified. Drop neither deletes it nor continues. Find out where it came from, move it elsewhere, and run Drop again. Files left by an interrupted import are removed automatically when their ownership can be verified |

[Commands and result fields](CLI_Command_Reference_EN.md#怎样读管理结果) · [Recovery steps](KB_ADMIN_WORKFLOW_EN.md#恢复决策)

<a id="session"></a>
## 2. Sessions, Search, Read, and Find

After updating or removing material, compare `head_revision` and the new Session’s Publication. An older Session retains its pin while its lease and resources pass checks. Search again in the target KB before using candidates or cursors from an expired, closed, or mismatched Session.

```powershell
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
```

This one-shot command checks candidate search and a temporary Session and writes local lease metadata. To test reading, Find, and pagination together, open the candidate in the same Publication. [User Guide](User_Manual_EN.md#read-and-find) · [Interactive CLI](CLI_Command_Reference_EN.md#query)

| Symptom or code | What to do |
| --- | --- |
| `QUERY_SESSION_UNAVAILABLE`, `RETRIEVAL_UNAVAILABLE` | Verify trusted catalog, ACTIVE Publication, index identity, and assets before opening a new Session. Check maintenance admission and `DEBUG` spelling |
| `INVALID_SEARCH_QUERY`, `INVALID_TOP_K` | Use a short nonempty search. CLI `top_k` defaults to 5 and accepts 1–20 |
| Zero search hits | Verify KB, current files, and terms. Default BM25 matches text. Ranking and hits alone do not establish a fact |
| `INVALID_DOCUMENT_POSITION`, `INVALID_READ_REQUEST` | Verify the range against derived text and the current mode. Try a shorter range and use the returned continuation |
| `INVALID_FIND_REQUEST` or literal term absent | Use a single-line literal term. Check case, document, and cursor. Change terms by starting a new Find |
| `READ_OUTPUT_LIMIT_EXCEEDED`, `FIND_OUTPUT_LIMIT_EXCEEDED` | Reduce the range, match count, or context. The text may have a very long line |
| `DOCUMENT_VERSION_CHANGED`, `DOCUMENT_INTEGRITY_FAILED` | Stop using that reference or cursor. Check version and assets. Avoid editing managed files or indexes directly |
| PDF text is missing | Check for a text layer. The default extracts existing text without OCR. Prepare searchable text for image-only material |

Verification has different scopes: publication checks the full candidate, opening the current Publication by stable identity performs its own audit, and tools verify access and the hits or text they return. Suspected out-of-band changes call for an audit. [Query Validation Boundaries](QUERY_VALIDATION_BOUNDARY_EN.md)

<a id="从一次失败的问答开始"></a>
<a id="answers"></a>
## 3. Investigate a failed Ask

1. Record the KB ID, question type, time, answer mode, public error code, and diagnostic ID if available.
2. Use model-free search and reading in the same KB. Resolve missing text or access first. If reading works, examine the model endpoint and research process.
3. Confirm that `configs/llm.config.toml` is configured and enabled, the key is set, and service, model, and protocol match. Avoid immediately repeating a potentially billable request after a failure.
4. Check the research stop reason, sources read, citations, and usage. For a failed User presentation, check whether the application fell back to its deterministic answer. Some usage or lease failures reject the whole run.

| Result | Interpretation |
| --- | --- |
| `LLM_CONFIG_MISSING` | No active model file. Templates are not loaded automatically. A synthetic D3 check returned this code, exited 1, and made no model request |
| `LLM_CONFIG_INVALID`, `AGENT_CONFIG_INVALID` | Check the structure and accepted fields of the TOML or active research YAML respectively |
| `AGENT_DISABLED`, `LLM_KEY_MISSING` | Check model enablement or process access to `LLM_API_KEY` without echoing it |
| Capture preflight failure | Client `DEBUG_CAPTURE_UNSAFE` signals a failed local protection check. A public Ask may return only `AGENT_UNAVAILABLE` on initialization failure. Disable model captures temporarily and inspect platform metadata |
| `AGENT_RUN_REJECTED` | Use `stop_reason` to distinguish budget, tool, or research protocol issues |
| Diagnostic files show HTTP 429, 502, 503, or a failed connection | The model service is rate limiting or temporarily unavailable. Research retries at most once, and the run fails if that also fails. Timeouts are not retried, to avoid paying twice. Ask again later or check the service status |
| `completed` with `abstained=true` | Normal completion with insufficient evidence. Check whether the KB contains the answer |
| `PARTIAL` or `UNKNOWN` | Coverage was partial or unconfirmed. Check text, conditions, and exceptions per subquestion |

Multi-document questions can miss candidates, stop after insufficient reading, or exhaust the budget. A verified citation identifies its source. CLI still reports `answer_semantics_verified=false` and `coverage_verified=false`. Web displays a subset of the fields. Check each subquestion with Basic Query first. Complex multi-document coverage still needs work. [Research, closing, and presentation budgets](AGENT_BUDGETS_EN.md)

<a id="debug"></a>
## 4. Diagnostic switches and files

### Enable diagnostics

**Platform diagnostics (`.env`)**

The Python application records Session, query-tool, and research event metadata for Basic Query and Agentic Ask. Enable platform diagnostics in `.env` at the effective project root.

```dotenv
DEBUG=True
```

Process settings take precedence. `DEBUG` defaults to off. Empty is also off. It accepts `True` / `False` and `On` / `Off`, case-insensitively. The query application reads this setting when created. Open a new CLI or web query Session after changing it. For changes to Web's process environment, restart Web from the updated terminal.

**Model diagnostics (`configs/llm.config.toml`)**

The LLM client captures model requests, responses, and transport or parsing status. The Agent and output validators add research summaries and validation results. Add or update `[debug]` in the active TOML under the same root. This example enables all three captures.

```toml
[debug]
capture_requests = true
capture_responses = true
capture_validation_errors = true
```

The switches are independent and default to `false` when omitted. A new Ask reads the active TOML. `configs/llm.config.example.toml` is a reference. Start troubleshooting with the first two switches at `false` and `capture_validation_errors = true`. Use diagnostic, validation, and research summaries to check status and codes while collecting less business text. Request and response captures may contain questions, passages, or answers even after redaction.

Either diagnostic channel can run alone or both can run together. Model enablement still depends on active TOML `enabled` and connection settings. Any model capture switch triggers environment, directory permission, and writeability checks before HTTP client creation. Failed preflight prevents requests from that client. Files can be missing or incomplete. Restore your previous settings after reproducing the issue. [Model configuration](Configuration_Guide_EN.md#model-config)

![Diagnostic output directory branching into platform and model logs](images/Debug_Level_EN.svg)

*The platform side uses `.env` and `DEBUG`. The model side uses the three capture switches in `configs/llm.config.toml`; either channel or both can be enabled.*

### Directory layout and run correlation

Both channels write under `output/debug/` at the effective project root. The account digest in `user_<账户摘要>` has 20 characters. `run_<UTC时间>_<随机ID>` is the `run_id`. Each public Ask gets a new run context. Platform events, model research, and optional User presentation record separately under the same run directory. When Ask returns `diagnostic_id`, use it to find the run. It is `a52-` followed by 32 lowercase hexadecimal characters and matches `agent_run_id` in the research summary. The tree uses Chinese placeholders for the account digest, UTC timestamp, random ID, and Agent run ID.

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

Platform events use independent four-digit numbers. Model files use six-digit numbers assigned to HTTP attempts within that run. Retries get new numbers. Match request, response, transport diagnostics, and application validation by number or `request_id`. Disabled captures, unvisited stages, and write failures leave gaps. Summary `model_calls` counts research attempts. Manifest `request_count` counts HTTP attempts in the capture channel, which can include retries and User presentation.

### `platform/` event files

| File | Trigger | Writer or stage | Contents and use |
| --- | --- | --- | --- |
| `event_0001.json` and so on | `DEBUG` was enabled when the query application was created, and the operation reached an observed step | `QueryApplication` records open, renew, close, and dispatched Search, Read, and Find operations. `QueryDebug` gathers timings and receives Agent dispatch, evidence, budget, and presentation events | Use `action`, `outcome`, `phase`, `elapsed_ms`, and available error categories. Depending on the action, inspect candidate or match counts, line ranges, output characters, backend or validation times, call and evidence counts, budget stage, or `stop_reason` |

The platform writer retains allowed fields only, excluding full questions, text, tool payloads, and model content. It writes event files only. Disabled diagnostics, early exits, or write failures can leave no matching event. The platform channel numbers up to 256 events per run, with limits of 1 MiB per file and 5 MiB per channel.

### `llm/` model captures

| File | Trigger | Writer or stage | Contents and use |
| --- | --- | --- | --- |
| `capture_ready.json` | Any capture switch is on and local preflight reaches the marker write | `local_capture.secure_capture`, before requests | `format` and `timestamp` show whether preflight wrote the marker. A request may not yet have been sent |
| `manifest.json` | Any capture switch is on. Manifest is attempted after the marker and updated as captures progress | `DebugTrace.manifest`, preflight and later capture writes | Run and diagnostic IDs, model, switches, request and response counts, file states, `integrity_status`, and `failures`. Distinguishes unavailable captures, limits, and write failures. `COMPLETE` describes capture writes and can occur with zero requests or disabled bodies |
| `request_000001.json` and so on | `capture_requests=true` and the HTTP attempt reaches the pre-send recording step | `OpenAICompatibleClient._execute` → `DebugTrace.request` | Local request ID, attempt number, time, endpoint, model, and redacted JSON body. Check messages, tool definitions, or generation settings. It does not show that the server received the request |
| `response_000001.json` and so on | `capture_responses=true` and an HTTP response arrives, including HTTP errors. Timeout or transport failure without a response produces no response file | `_execute` → `DebugTrace.response`, before application parsing | HTTP status, elapsed time, redacted JSON response and available content length and digest. Non-JSON responses retain only an omission marker and character count |
| `diagnostics_000001.json` and so on | `capture_validation_errors=true` and transport or parser observation reports status for a numbered request. Both success and failure can write one | `_execute`, parser and `observe` → `DebugTrace.diagnostic` | Attempt transport and HTTP status, parse result, finish reason, and available JSON or schema error location and type. Separates timeouts, HTTP errors, and parse failures without response bodies |
| `validation_000001.json` and so on | `capture_validation_errors=true` and Research, final output, closing, or User presentation reaches application validation with a known `request_id` | Agent or User presentation through `correlate_debug` → `DebugTrace.record_validation` | Stage, protocol, status including `PASSED`, stable error code, and available JSON or schema error location and type. Distinguishes output protocol or citation issues from transport |
| `run_summary_<Agent运行ID>.json` | `capture_validation_errors=true` and the Agent creates a research result and reaches the end callback. Success, rejection, or budget exhaustion can write a summary. It can be absent before research starts or on early exit | `DocumentAgent.run` → `record_run_diagnostics` → `DebugTrace.run_summary`, before optional User presentation | Research state, stop reason, model and tool call counts, evidence count, errors, caps, and available token admission data. For later presentation, check the platform `presentation` event |

If all model switches are off, the client creates no `llm/` captures. Defaults are 10 MiB per file and 200 MiB per channel. Oversized files can contain only a `TOO_LARGE` marker. Channel limits, busy locks, and permissions can also leave gaps. Writes after preflight are best effort. Manifests, diagnostics, validation, and research summaries cover their own observations and cannot reconstruct a complete HTTP exchange. Saved requests and responses are redacted JSON that can still contain questions, source passages, tool results, or answers.

### Pick files by symptom

- **Search, Read, or Find fails:** Read the operation, phase, and error category in `platform/event_*.json` first. If an Agent read failure precedes a token stop, inspect events in order and use `stop_reason` and `token_admission` in any `run_summary` to separate the original error from the stopping condition.
- **Model times out or returns unexpected format:** Start with `llm/manifest.json` and matching numbered `diagnostics`. If HTTP and parsing succeeded, check the phase and error code in `validation`. Inspect captured `request` or `response` only when needed and authorized to handle the content.
- **Only a diagnostic ID is available:** Use [saved metadata](#metadata) to locate manifests, platform events, and research summaries. When bodies are absent, check the switches and write status.

D4 injected a **synthetic Read failure** through the actual metadata writer in isolation. This excerpt from `event_0002.json` omits random IDs and timestamps.

```json
{"format":"query-debug-v1","action":"read","outcome":"failed","error_code":"INVALID_DOCUMENT_POSITION","elapsed_ms":1}
```

`--metadata-only` matched the synthetic run and exited 0. One model request via MockTransport created `capture_ready.json`, `manifest.json`, `request_000001.json`, `response_000001.json`, and `diagnostics_000001.json`. This establishes that those files were created without exposing the bodies. It provides no evidence of live service behavior, answer quality, or whether every diagnostic file will appear.

Keep the minimum fields for the shortest time needed. Share codes, stages, and counts first. Review business content and workstation information before sharing logs. [Backup boundaries](KB_ADMIN_WORKFLOW_EN.md#backup)

<a id="已有运行的元数据"></a>
<a id="metadata"></a>
## 5. Read metadata from an existing run

Replace the placeholder with the diagnostic ID. This reads saved local metadata without opening a Session or contacting OpenSearch or the model. The root defaults to `output/debug`; use `--root` to select an isolated run directory for a rehearsal.

```powershell
& $python -B scripts/diagnose_agent_run.py --diagnostic-id 'REPLACE_WITH_DIAGNOSTIC_ID' --metadata-only
```

`--metadata-only` scans manifests, platform events, and run summaries only. A match exits 0, no match exits 1, and malformed input or arguments exit 2. The logs describe recorded events and cannot recover unrecorded requests. To investigate without reading current material, use this command or local `list-docs` for the specific records each reads.

<a id="独立无模型工具诊断"></a>
<a id="live-tool"></a>
## 6. Diagnose live tools when authorized

`scripts/diagnose_published_tool.py` is a maintainer entry point. It reads the live Registry, assets, and trusted OpenSearch without invoking a model. Use it only with live read authorization and a quiescent source Registry. Supply `--allow-live-read` explicitly.

```powershell
& $python -B scripts/diagnose_published_tool.py --help
```

For an authorized example KB, use the command below after verifying the sample ID and terms against the authorized target. Chinese terms are part of the sample data.

```powershell
& $python -B scripts/diagnose_published_tool.py --kb KB_C_SAMPLE --mode chain --query '服务时间' --literal '17:00' --max-lines 5 --timeout-seconds 90 --allow-live-read
```

The source Registry must be quiescent and free of WAL, SHM, or journal sidecars. The program creates a protected temporary copy, writes Session and lease metadata to the copy, and reports whether temporary data was removed. OpenSearch HTTP is restricted to reads and queries against the trusted pinned target. No index is written or rebuilt. The script neither checkpoints the source nor removes its sidecars.

`--mode` accepts `search`, `read` (default), `find`, or `chain`. Required `--query` is nonempty and at most 1,000 characters; `find/chain` also require nonempty `--literal` at most 500 characters. `--read-mode` accepts `lines` (default) or `overview`. `--max-lines` defaults to 5 and accepts 1–100. `--timeout-seconds` defaults to 90 and accepts 1–180. Success exits 0, execution failure or timeout exits 1, and invalid arguments or missing authorization flag exit 2. It reports counts, stages, and elapsed time. It cannot recover a model's prior sequence of tool calls. Without authorization or a quiescent source, use [saved metadata](#metadata) and the local inventory.
