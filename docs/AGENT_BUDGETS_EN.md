# Research Budgets and Answer Coverage

[中文](AGENT_BUDGETS_CN.md) | **English**

Agentic Ask can search, read, and compare material over multiple steps. A research budget sets stopping conditions for this work. It limits elapsed time, model requests, tool calls, and the amount of context and output the model can handle. These controls help manage operating costs. The model provider bills according to its service and usage. A request may incur charges even if it fails.

## Choose a query and presentation mode

![Agent research and budget flow](images/Agent_Research_Budget_EN.svg)


| Mode | What it is useful for | Which budgets apply |
| --- | --- | --- |
| Basic Query | Find candidates, open text, and check clauses yourself | Query and document-tool limits apply. There is no model research budget |
| Agentic Ask + Structured | Ask the model to investigate and review conclusions and citations in a fixed format | Research model requests count. The application shows accepted research directly |
| Agentic Ask + User | Ask the model to turn accepted research into a readable answer | Research model requests count. At most one additional presentation request is possible when eligible, and it cannot call tools |

During research, the model picks Search to find candidates, Read to open text, and Find to locate words within a document. The program limits the scope and registers the text actually read. A model response can propose multiple tool calls. Rounds, requests, and tool calls are counted separately. Search returns candidates. Evidence can come from the matching text after it is read. Closing also counts against the research budget; the run budget includes optional presentation.

## Why research can end early

Consider a question comparing price, promotions, data allowances, and cancellation fees for SIM-only plans. The model might find plan pages and then read a price list, promotional terms, and allowance details. Each operation uses tool capacity, and the text it returns adds to the next model request's input. Even one long Read can make the next request too large. If the model finds the cancellation policy but reads only its first page, further reading needs tool and model capacity, context space, and time.

A token measures model input or output length. Character limits are counted separately. Before a request, the program checks context length, estimated input, and available output space, including what is reserved for closing and for the answer. The estimate can block a request before actual usage reaches the cumulative limit. Missing or inconsistent model usage can stop research if the program cannot verify that limit. The model configuration sets the provider's per-request timeout. The program can apply a shorter limit based on time remaining in research or the presentation timeout.

A budget extension raises the **cumulative limits** to the next tier. For example, the template starts at 16 tool calls. Raising it to the first tier allows up to 20 calls for the same run. To extend, the program needs fresh evidence from a trusted candidate and a way to continue, such as an unread range after Read, a Find continuation, or another verifiable unread part of the text. Duplicate reads, search hits alone, earlier errors, unknown usage, insufficient time, or too little room for closing can block an extension. A higher tier leaves the research deadline and individual Read and Find output limits in place.

<a id="如何读回答状态"></a>
## Read the answer status

| Result | Meaning |
| --- | --- |
| `COMPLETE` / `PARTIAL` | The Lite research protocol's assessment of full or partial coverage. The program checks format, citations, and obvious conflicts. Check each part of the original question |
| `UNANSWERABLE`, or `completed` with `abstained=true` | The first is Lite's abstention assessment. The latter means the public result completed without citations it could deliver. Check that published material contains adequate evidence |
| `UNKNOWN` or a coverage-unconfirmed notice | No usable coverage assessment is available. A cited answer may still omit a subquestion |
| `failed` and `AGENT_RUN_REJECTED` | Research did not produce an acceptable result. Read `stop_reason`, such as `LLM_ROUND_LIMIT` for rounds, `WALL_TIME_LIMIT` for time, or `TOKEN_USAGE_UNAVAILABLE` if usage could not be verified. Internal `budget_exhausted` maps to this public failure |
| `presentation_status=fallback` | If User presentation is unavailable, eligible verified research can be shown in a fixed format. Unverifiable run usage or a breached run budget can fail the request, for example with `RUN_TOKEN_USAGE_UNAVAILABLE` or `RUN_TOKEN_LIMIT_EXCEEDED` |

Near a limit, the program may use the remaining allowance to finish with a supported conclusion or explicitly report insufficient evidence. It returns a failure if it cannot produce an acceptable result within the limits. Web shows a subset of the statuses. CLI JSON can include `stop_reason`, `diagnostic_id`, and `usage`. Unknown usage stays unknown.

## Troubleshoot in this order

1. In the same KB, use Basic Query to find prices, promotions, allowances, and cancellation terms separately. Check versions, qualifications, and exceptions, including whether cancellation terms were published.
2. Compare Ask's citations and stop reason. If the missing document was never a candidate, first reword the question or revise the search terms. If the document was found but the Read range was too short or research stopped before pagination, specify which conditions to check. Then consider adjusting the corresponding per-call or research limit.
3. Change one setting at a time and compare the same Publication, question, and model. Record what was read, what remained unread, usage, and the stop reason. Confirm data-sharing permission and provider prices before testing. Structured can isolate the research stage from presentation.

With a diagnostic ID, use the existing Python environment at the project root to look up saved metadata. Replace the placeholder with the actual ID. [Troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md#debug) · [CLI diagnostics](CLI_Command_Reference_EN.md#诊断)

```powershell
& $python -B scripts/diagnose_agent_run.py --diagnostic-id 'REPLACE_WITH_DIAGNOSTIC_ID' --metadata-only
```

A larger budget gives the model room to take more steps. It cannot guarantee a hit, detect every omission, or interpret exceptions correctly. Improving evidence coverage for Q9-style multi-document questions remains a proposed feature. [Proposed Features](PROPOSED_FEATURES_EN.md)

## Configuration and when it takes effect

The next Ask reads the active [`configs/agent.yaml`](../configs/agent.yaml). The values in the [public template](../configs/agent.example.yaml) are examples of the project baseline. Your active values can differ. Set the model endpoint, per-request timeout, and captures separately in `configs/llm.config.toml`. The default `api.timeout_seconds` is 60 seconds. It must be greater than 0 and at most 600. [Model and diagnostics](Configuration_Guide_EN.md#model-config)

## Default budgets and closing reserves

The template starts with 10 research rounds, 12 model requests, 16 tool calls, 30,000 total research tokens, and 50,000 total run tokens. “If omitted” applies to an otherwise readable configuration. A missing active file or invalid configuration can cause `AGENT_CONFIG_INVALID`. Integer fields require integers. Times must be finite. Ranges are inclusive unless specified otherwise.

### Main research limits

Use `version: a5.2-v1` at the top level and put the settings under `agent`. Unknown fields are rejected. When both cumulative token caps are set, the research cap must be at most the run cap.

| Field under `agent` | Template / if omitted | Limit |
| --- | --- | --- |
| `max_llm_rounds` | 10 / 10 | Model research rounds, 1–100 |
| `max_llm_attempts` | 12 / 12 | Model requests during research, 1–1000. A retry after rate limiting or a connection failure counts too |
| `max_tool_calls` | 16 / 16 | Tool calls in research, 0–1000 |
| `max_wall_time_seconds` | 600 / 120 | Elapsed research time, greater than 0 and at most 3600 seconds |
| `max_context_chars` | 64000 / 120000 | Research message context sent to the model, 1024–2000000 characters |
| `max_tool_result_chars` | 12000 / 12000 | A tool result sent to the model, 1024–100000 characters |
| `max_question_chars` | 4000 / 4000 | Public Ask question length, 1–100000 characters |
| `max_answer_chars` | 8000 / 8000 | Agent answer length, 1–100000 characters |
| `max_output_tokens` | 2048 / 1024 | Model output per research request, 1–100000 tokens |
| `max_total_tokens` | 30000 / `null` | Total research tokens, including closing. Positive integer or `null` for no configured cumulative cap |
| `max_run_total_tokens` | 50000 / `null` | Total run tokens, including research and optional presentation. Positive integer or `null` for no configured cumulative cap |
| `max_identical_tool_calls` | 2 / 2 | Identical tool calls, 1–100 |

### Closing and repair

Lite is the current protocol for producing and validating research results. The generic finalization switch and Lite's budget-aware closing and format repair are separate controls.

| Field under `agent` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `allow_finalization` | `false` / `false` | Enable the generic finalization step. Boolean |
| `max_finalization_requests` | 0 / 1 | Generic finalization requests, 0–1. Lite's budget-aware closing remains available when generic finalization is off |
| `max_lite_repair_attempts` | 1 / 0 | Lite output format repairs, 0–1 |
| `research_priority_guidance` | `false` / `false` | When eligible, prompt research to prioritize material that still needs verification. Boolean |

### Answer presentation budget

These three settings apply to the optional User presentation request, which also counts toward total run usage.

| Field under `agent` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `presentation_max_output_tokens` | 2048 / 2048 | Presentation output, 1–100000 tokens |
| `presentation_max_input_chars` | 64000 / 64000 | Presentation input, 1–2000000 characters |
| `presentation_timeout_seconds` | 30 / 30 | Presentation request limit, greater than 0 and at most 600 seconds |

### Budget tiers

Tiers are conditional and specify **cumulative caps for the same run**. They are not added together. Remaining time and context, evidence, and model usage can all affect whether research can continue.

| Field under `agent.budget_packages` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `enabled` | `true` / `false` | Allow a tier increase when the conditions are met. Boolean |
| `answer_reserve_tokens` | 4096 / 0 | Tokens reserved for the answer from the run budget, integer at least 0 |
| `closing_completion_tokens` | 512 / 512 | Output tokens reserved for research closing, integer at least 1 |
| `min_remaining_seconds` | 30 / 30 | Minimum remaining seconds required to increase the tier, can be 0 |
| `packages` | Two tiers / none | Research rounds, model requests, and tool calls use the main research ranges. Both token caps must be positive integers |

| Template tier | Research rounds | Model requests | Tool calls | Research tokens | Run tokens |
| --- | --- | --- | --- | --- | --- |
| First | 12 | 15 | 20 | 36000 | 56000 |
| Second | 14 | 18 | 24 | 42000 | 62000 |

To enable tiers, specify cumulative research and run token caps and at least one tier. Each tier must raise all five caps. Model requests must cover at least the number of research rounds, and the run token cap must cover at least research plus the answer reserve.

### Document-tool limits

| Field under `agent.document_limits` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `max_lines_per_call` | 100 / 100 | Lines per Read or Find call, 1–100 |
| `max_chars_per_call` | 12000 / 12000 | Characters per Read or Find call, 1–12000 |
| `max_headings_per_call` | 50 / 50 | Headings per document overview, 1–50 |
| `max_matches_per_call` | 20 / 20 | Matches per Find call, 1–20 |
| `default_context_lines` | 3 / 3 | Default context lines for Find, 0–10 |
| `max_context_lines` | 10 / 10 | Maximum context lines a Find can request, 0–10 and at least the default |
| `max_query_characters` | 500 / 500 | Find term length, 1–500 characters |

### Evidence limits

| Field under `agent.evidence` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `research_max_output_tokens` | `null` / `null` | Research output, 1–100000 tokens. `null` uses `max_output_tokens` |
| `finalization_max_output_tokens` | 4096 / 4096 | Per-request output cap upon entering finalization, 1–100000 tokens. Remaining allowance and admission can further reduce it |
| `max_requirements` | 8 / 8 | Subquestions or checks the program can register, 1–32 |
| `max_items` | 16 / 64 | Evidence items the program can register, 1–256 |
| `max_excerpt_chars` | 12000 / 12000 | One evidence excerpt, 1–100000 characters |
| `max_total_excerpt_chars` | 64000 / 64000 | All excerpts in the evidence ledger, 1–2000000 characters |
| `max_claims` | 8 / 16 | Conclusions the program can structure, 1–64 |
| `max_structured_chars` | 24000 / 24000 | Structured output, 256–100000 characters |

Public Ask always uses the evidence mechanism. `agent.yaml` rejects `trace_enabled`, `live_execution_enabled`, `retrieval_strategy`, `evidence.enabled`, and `evidence_output_mode`. Model enablement and captures use the separate configuration described above. Web Basic Query controls, including page sizes, have separate defaults.

### Implementation references

- Fields, defaults, and ranges. [Research configuration model](../src/agentic_rag/agent/models.py)
- Tier increases, estimates, and closing. [Budget tiers](../src/agentic_rag/agent/budget_package.py) · [Closing admission](../src/agentic_rag/agent/budget_close.py)
- User presentation admission and usage. [Presentation logic](../src/agentic_rag/user_answer.py)
