# User Guide

[中文](User_Manual_CN.md) | **English**

This guide assumes that a Knowledge Base (KB) has already been published. For initial configuration, creation, and startup, follow the [Quick Start](../Quick_Start_EN.md). The documents, service hours, and refund rules used here are fictional examples for practicing search, reading, and citation checks.

[Select a KB and search](#choose-and-search) · [Read and find](#read-and-find) · [Sessions and updates](#sessions) · [Ask and check citations](#read-answers) · [Command line](#cli) · [Daily use and troubleshooting](#daily)

## Two query modes

| Mode | How it works | What it returns |
| --- | --- | --- |
| **Basic Query** | No LLM is required. You use Search to locate candidates, Read to open text, and Find to locate literal matches in the selected document | Ranked candidates, numbered source lines, and literal matches with context. You check and synthesize the information |
| **Agentic Ask** | You submit a question, and the configured LLM uses tool results to decide what to investigate next. Python executes the tools, enforces scope and budgets, and validates citations | A cited answer, a partial answer, an abstention when evidence is insufficient, or a failure message |

Both modes use published material from the selected KB and the same controlled Search, Find, and Read tools. `Structured` and `User` are presentation modes within Agentic Ask. Citations lead to the source; check the text to assess meaning and coverage.

![Two query modes in the web app](images/Supported_Query_Methods_EN.svg)

*The reader operates the tools in Basic Query; in Agentic Ask, the model selects steps and the platform performs the tool operations.*

<a id="choose-and-search"></a>
## 1. Select a KB and search for candidates

![Web query interface schematic: KB selection, Ask, Basic tools, and sources](images/Web_Query_Interface_EN.svg)


1. Open `http://127.0.0.1:8002`, using the port set at startup.
2. In the “资料库” (Knowledge Base) menu, select the demo KB you just published, such as “客服资料 C 类示例” (Type C support demo). A KB without a current Publication is normally absent from the default list. If the administrator configured a trusted supplemental catalog, the app can discover the KBs listed there.
3. Open “检索与原文核对” (Search and verify source text). Enter `服务时间` (service hours) in “Basic 搜索” (Basic Search), then select “搜索” (Search) or press Enter. The first search can open a Session automatically. You can also select “打开 / 重新打开” (Open / Reopen) first.
4. Check the titles and sources, then select the result for `service_hours.md`. Both a Type B website homepage and its content page may match. Verify the path and open the document that actually states the hours.

Search accepts up to 1,000 characters. “最多返回” (Maximum results) defaults to 5 and accepts 1–20. Results show a relevance score and source. The score orders the candidates. If nothing useful appears, try words from the original text, such as `工作日` (weekdays), then open a candidate and verify the rule.

### Where to find the controls

| Task | Web control |
| --- | --- |
| Set the number of search candidates | “最多返回” (Maximum results), next to “Basic 搜索” |
| Read a result | Select the candidate. The numbered text opens beside or below the results |
| Read more lines | “继续阅读” (Continue reading) |
| Look for a phrase in the selected document | “原文字面关键词” (Literal term) and “查找” (Find) |
| See the next page of matches | “下一页命中” (Next page of matches) |
| Refresh to the current Publication | “打开 / 重新打开” (Open / Reopen) |

<a id="read-and-find"></a>
## 2. Read the source text, find terms, and verify context

Selecting a candidate reads the first page. The web app requests 20 lines at a time, subject to tool limits. The line indicator shows where you are. If more text is available, “继续阅读” appends subsequent lines in the same document and Session. Choosing a different candidate clears the previous pagination state.

### Find a number or phrase

1. Leave the service-hours document selected and enter `17:00` in “原文字面关键词”.
2. Select “查找” and check the lines, columns, and surrounding text. The example should contain “工作日服务时间为 09:00–17:00。” (Weekday service hours are 09:00–17:00).
3. When more matches exist, select “下一页命中”. If you change the term, case sensitivity, page size, or context, select “查找” to start a new search within the document.

| Find setting | Default | Allowed values |
| --- | --- | --- |
| Literal term | Enter manually | Nonempty single line, up to 500 characters |
| Case sensitive | Unchecked | Check to match case, for example for English abbreviations or model names |
| Matches per page | 5 | 1–20 |
| Context lines | 2 | 0–10 |

Find matches literal text. `17:00` and `下午五点` (five in the afternoon) may mean the same thing, but Find does not substitute one for the other. Use Search to locate a document, Find to check the wording, and the surrounding lines to establish the conditions. The interface and Ask tools currently do not follow links in the material. Search for the target document using different keywords.

“Source text” here means text extracted from published assets. Line numbers in the UI and citations belong to this Markdown text. Cells in one row of an HTML or DOCX table are separated by ` | `. Check the original file separately for PDF page numbers, tables, or layout.

If an input is invalid, for example an empty term, a term with a line break, or a line that does not exist, the page only shows the reason. The Session, candidates, and text stay in place, so you can correct the input and continue.

<a id="sessions"></a>
## 3. Close, switch, or resume a query

| Task | Action and result |
| --- | --- |
| Hide the tools for now | Select “×” at the top right. The panel closes and a valid Basic Query Session can still be used |
| End Basic Query | Select “关闭会话” (Close Session). This clears candidates and text. Use Open / Reopen before searching again |
| Switch KBs | Select another KB in “资料库”. The old Session closes and previous answers and results clear. Search again in the new KB |
| Clear the visible Ask conversation | Select “清空对话” (Clear conversation) to clear the input and current answer. Close the Basic Query Session separately |
| See a newly published update | In the original KB select Open / Reopen. Search again and verify the new text |
| Recover from expiration or a read failure | Reopen and search again. Candidates and pagination data from the previous Session cannot be reused |

A Basic Query web Session defaults to 3,600 seconds. After a normal publication switch, an older Session can still read its original Publication while its lease is valid and resources can be verified. For example, an older Session might still show `17:00`; reopen it to check whether the update shows `18:00`. If the old time persists, ask the administrator whether the new Publication was activated. The web app supports reopening and closing. The CLI also supports renewal.

<a id="read-answers"></a>
## 4. Ask a question and check the answer

After enabling the model, choose a KB and an `Answer mode` in Web, enter a question, and select “发送 ↗” (Send). Enter sends the question and Shift+Enter inserts a newline. The input is limited to 4,000 characters. Elapsed time is shown while you wait. Each question is handled independently. Include the subject, scope, and conditions to compare. “Does the support policy say services are available on Saturdays?” gives the system more context than “What about Saturday?”

### Two practice questions

| Question | What to check in the answer |
| --- | --- |
| What are customer support's weekday hours? | The citation should point to `service_hours.md`. Check that both weekdays and the time range match |
| How many days after a purchase may a refund be requested, and what proof is needed? What if a signed contract sets a different deadline? | Use the Quick Start’s three-file Type C KB or four-file Type B KB. Check the refund policy and the contract. The Type B contract path is `pages/terms/contract.md` |

If you published only service hours and the refund policy, the KB lacks the full contract. Even if the refund policy mentions contracts, read the actual contract before deciding which deadline it sets. An answer to a multi-file question can cover only some of its parts. Check the deadline, required proof, and contract exception separately.

### Verify the three refund conditions with Basic Query

If the KB contains the contract, verify the conditions yourself before comparing the model’s answer.

1. Search for `退款政策` (refund policy) and open `refund_policy.md`. Find `14 天` (14 days). Read the surrounding lines, confirm the period starts at purchase, and note the proof-of-order requirement.
2. Search for `合同例外` (contract exception). Open `contract.md` for Type C or `pages/terms/contract.md` for Type B. Find `适用合同约定` (apply the contract terms) and read the next line to see which rule applies if the contract says nothing specific.
3. Ask the refund question in the same KB. Compare the answer and citations against all three conditions. An answer citing only the refund policy can correctly repeat the 14-day period while missing the exception.

Both files can mention refunds and still serve different purposes. The policy gives standard terms, while the contract explains when exceptions apply. Check the signed contract itself to establish its actual deadline.

### Choose Structured or User

| Presentation mode | When to use it |
| --- | --- |
| `Structured` | The program presents accepted research conclusions and citations in a fixed format. It is easier to compare items and requires no extra presentation request |
| `User` | The program may make one tool-free model request for more natural wording. If presentation fails, the system can fall back to a deterministic answer when conditions allow |

These actual excerpts come from an isolated check using synthetic material, simulated index HTTP responses, and scripted model output. The Chinese text is preserved to show what the check returned.

- `Structured`: `C1. 工作日服务时间为 09:00–17:00。 [C1]` (Weekday service hours are 09:00–17:00.)
- `User`: `工作日客服服务时间为 09:00–17:00。 [C1]` (Weekday customer support hours are 09:00–17:00.)

In both runs, `C1` points to lines 1–3 of `service_hours.md` and coverage was marked unconfirmed. This check verified presentation and citation handling. The steps, wording, coverage, and usage can vary with a real model.

### Verify citations

The answer shows citation IDs, titles, and line ranges. Select a citation such as `[C1]` in the answer to expand the passage that was actually read for it. Long passages are shown as excerpts. For the full context, open the file or find the quoted words with Basic Query, then check the conditions. If an update has just been published, a current search may open a newer version. Record the answer time and citations and ask an administrator to verify the earlier statement when necessary.

The program checks that citations correspond to material it consulted. Before acting on an answer, confirm that the material is current and that the conditions and exceptions apply. The configured model service may receive the question, passages, and research content and may charge for the request.

### Read status and diagnostics

| Status | Meaning and next step |
| --- | --- |
| Answer completed with citation sources verified | The citations passed source checks. Verify whether the answer covers the complete question |
| `PARTIAL` or a partial-coverage notice | Some parts may be unanswered. Open the citations and identify the gaps |
| `UNKNOWN` or a coverage-unconfirmed notice | The program has not independently confirmed complete coverage. Check each subquestion |
| Insufficient evidence for a supported conclusion | The run completed and abstained. Confirm the source material with Basic Query |
| Answer completed with deterministic fallback | The research result remains usable and is displayed in the program's fixed format |
| Ask failed, is disabled, or was blocked by budget | Record the message and share the reason or diagnostic ID with the administrator if shown |

A diagnostic ID links a result to local run records. Web shows an ID for some run failures. An early configuration error may have none. CLI JSON may contain `diagnostic_id`, `failure_code`, and `usage`. The web app only displays fields relevant to the current operation. Share the time, selected KB, answer mode, and necessary error codes, keeping credentials and internal source text out of the report. [Troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md)

<a id="cli"></a>
## 5. Query and ask on the command line

In PowerShell at the project root, set `$python = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path`. Replace the KB ID placeholder with the administrator-provided ID or your demo ID.

```powershell
$kb = 'REPLACE_WITH_KB_ID'
& $python -B -m agentic_rag.kb_admin query --kb $kb --text '服务时间'
& $python -B -m agentic_rag query --kb $kb
```

The first Python command runs a one-shot candidate search. The second opens an interactive Session. After seeing `session`, enter JSON one line at a time into the running program. Use the result’s `document_id` in place of the placeholder.

```json
{"action":"search","query":"服务时间"}
{"action":"read","document_id":"REPLACE_WITH_DOCUMENT_ID","start_line":1,"max_lines":20}
{"action":"find","document_id":"REPLACE_WITH_DOCUMENT_ID","query":"17:00"}
{"action":"status"}
{"action":"close"}
```

- Each successful action returns `ok` and `data`. To read the next page, take the nonempty `continuation` object and add `"action":"read"`. For Find, use `next_cursor` with the same document, term, and case-sensitivity setting.
- To renew a **still active** Session, send `status` to get its `revision`. Send a `renew` action with that integer as `expected_revision`. `ttl_seconds` is optional and defaults to 60. For revision 0, enter `{"action":"renew","expected_revision":0,"ttl_seconds":60}`. Total Session lifetime is also limited. Open a new Session after a failed renewal. Renewal preserves the original Publication.
- Finish with `{"action":"close"}`. You can select a KB by `--kb-name` if the name is exact and unique. Use the ID if unsure.

With the model enabled, run Ask separately. The two examples select different presentation modes. Each invocation submits a new question.

```powershell
& $python -B -m agentic_rag ask --kb $kb --question '客服的工作日服务时间是什么？' --answer-mode structured --output json
& $python -B -m agentic_rag ask --kb $kb --question '客服的工作日服务时间是什么？' --answer-mode user --output text
```

`--answer-mode` controls how the answer is presented. `--output` selects the CLI envelope. Choose `text` for reading or `json` for status, sources, and usage. A completed abstention can exit 0. Look for `abstained` or an insufficient-evidence message. `failed` exits 1. An isolated check with missing configuration returned `LLM_CONFIG_MISSING` without sending a model request. CLI JSON can expose `source_coverage` and `reference_validity`; `answer_semantics_verified` and `coverage_verified` are currently `false`. [CLI Reference](CLI_Command_Reference_EN.md)

<a id="daily"></a>
## 6. Daily startup, shutdown, and troubleshooting

At the start of the day, confirm that the local OpenSearch instance provided by the administrator is available. Run the following commands in the project directory and leave the startup window open.

```powershell
$python = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $python -m uvicorn agentic_rag.web.app:app --host 127.0.0.1 --port 8002 --workers 1
```

Open the matching browser address and select the KB again. To finish, close the Basic Query Session, then stop Web with Ctrl+C in the startup window. After setting a model key or other process setting, restart Web from the configured PowerShell window. Starting or stopping Web leaves OpenSearch running independently.

| Symptom | What to do |
| --- | --- |
| The web app opens but the KB list is empty | Verify the project you started. Ask the administrator to check the current Publication and trusted catalog |
| Search returns candidates but no correct answer | Check the source text for version, scope, and exceptions. Titles and rankings are leads for further reading |
| A file changed but the old wording still appears | Have an administrator publish the update. Then reopen the Session and search again. The source file’s modification time does not establish publication |
| Ask is disabled or missing a key | Continue checking source text with Basic Query. Have an administrator configure the model. [Configuration](../configs/README_EN.md) |
| The run takes a long time or the answer is partial | Narrow the question, make the material and conditions explicit, and check the citations. [Research Budgets and Answer Coverage](AGENT_BUDGETS_EN.md) |

For versions, evidence, and the model’s role, see [System Architecture](System_Architecture_EN.md). For publication and document administration, see [Knowledge Base Maintenance](KB_ADMIN_WORKFLOW_EN.md).
