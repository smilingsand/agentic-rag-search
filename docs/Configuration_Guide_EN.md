# Configuration Guide

[中文](Configuration_Guide_CN.md) | **English**

To publish and query Type B or Type C material, start with the OpenSearch address and cluster UUID. Configure a model when you want research and question answering. [Quick Start](../Quick_Start_EN.md)

[Minimum configuration](#basic-config) · [Precedence and reload](#precedence) · [Environment variables](#environment) · [Model and diagnostics](#model-config) · [Research budgets](#agent) · [KB catalog and query targets](#catalog) · [Storage and output](#auxiliary)

<a id="basic-config"></a>
## 1. Configure Basic Query

Create `.env` at the project root using the [public template](../.env.example) as a reference. If a file exists, keep it and verify its settings. The following command copies the template only when the file is absent.

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env' -ErrorAction Stop
}
```

Before publishing, running query commands, or starting the web interface, set the following variables.

```dotenv
OPENSEARCH_URL=http://127.0.0.1:9210
OPENSEARCH_EXPECTED_CLUSTER_UUID=REPLACE_WITH_VERIFIED_CLUSTER_UUID
```

- `OPENSEARCH_URL` is the OpenSearch service address. This example uses loopback `127.0.0.1` and port `9210`. Port `8002` is the web port in the Quick Start.
- `OPENSEARCH_EXPECTED_CLUSTER_UUID` uniquely identifies the cluster you expect to use. Open the verified local service root as described in the [Quick Start](../Quick_Start_EN.md), check that `version.distribution` is `opensearch`, then enter the returned `cluster_uuid` in `.env`.

The default Type B and C workflow registers KBs in local SQLite, stores material in local files, and uses OpenSearch for full-text retrieval. Creating a KB, publishing, and Basic Query do not require a model.

Default management uses `kb/registry.sqlite3` and the binding record `kb/.r2a8-isolated`. First initialization creates a namespace that distinguishes resources managed by different Registries. The binding also records the storage root and cluster UUID. Use the KB ID to select a particular Knowledge Base. Even when an endpoint is reachable, verify the selected KB, storage binding, and index ownership. Keep the original binding if it differs and first check the endpoint and process environment.

<a id="precedence"></a>
## 2. Configuration precedence and reload

1. The program locates the default project root from the source location. Before startup, the process variable `RAG_PROJECT_ROOT` can select that root or an absolute path within it. This setting does not move the default Registry. The application determines the location of `.env` before reading it.
2. The application reads UTF-8 `.env` and accepts a byte-order mark (BOM). The process environment takes precedence for matching names. File values are read without writing them into the current process environment or expanding variable references. Empty values follow the rules for the individual field.
3. The application reads the settings needed for the operation. Basic Query reads the target configuration. Ask also reads model and research settings. Files marked `.example` are references for copying.

| Setting | Readers | When changes take effect | Reference |
| --- | --- | --- | --- |
| `.env` and process environment variables | Management, catalog discovery, diagnostics, and model credentials | The CLI rereads on the next run. After changing the process environment, launch Web again from the configured terminal | [Environment variables](#environment)<br>[Model and diagnostics](#model-config) |
| `configs/web-query.json` | Web and CLI selection by ID or display name | Default Web rereads on list refresh, selection, or Ask. If startup encountered invalid configuration, fix it and restart | [KB catalog and query targets](#catalog) |
| `configs/llm.config.toml` | Ask | Loaded for the next question. Research and presentation share that question’s model settings | [Model and diagnostics](#model-config) |
| `configs/agent.yaml` | Ask | The next question loads the research budget and evidence settings | [Research budgets](#agent) |
| Query JSON specified by `--config` | CLI with administrator-provided configuration | Read when opening a new Session or making a new Ask | [KB catalog and query targets](#query) |

The environment file, model and research profiles, trusted catalog, and query files referenced by that catalog must remain within the allowed project directory. The program rejects protected paths containing symbolic links or reparse points such as Windows junctions. Explicit administrator `--config` has its own [path rules](#query). Existing Basic Query Sessions retain the Publication selected when they were opened. After changing an endpoint or catalog, verify the target KB and use a new Session to test it.

<a id="environment"></a>
## 3. Environment variable reference

These settings belong in the root `.env` or the process environment. See the [public template](../.env.example). The default Type B and C workflow first needs the address and UUID. Consult the other settings for models, diagnostics, supplemental catalogs, or auxiliary commands.

### Connection, KB selection, and diagnostics

| Variable | Template, default, and accepted values | Scope |
| --- | --- | --- |
| `OPENSEARCH_URL` | Template and default: `http://127.0.0.1:9210`. Legacy `OPENSEARCH_HOST` is accepted when the URL is unset. The program strips surrounding whitespace and the trailing slash, and adds `http://` when no scheme is given | General settings accept HTTP or HTTPS. Default management and published index clients require a local loopback HTTP root without credentials, query parameters, or a `#` fragment. CLI reachability checks use general URL validation |
| `OPENSEARCH_EXPECTED_CLUSTER_UUID` | Blank in the template, with no usable default. Default management requires a verified UUID and rejects blank values, `_na_`, and `*` | Checks Registry binding, current Publication, and cluster identity. Local operations such as `new` and `list-docs` read it without needing an OpenSearch request |
| `RAG_PROJECT_ROOT` | Process-only at startup. Defaults to the source project's root. An absolute override must stay within that root and pass Section 2 checks | Determines where to read `.env`. It leaves the default Registry in place |
| `RAG_KB_CATALOG` | Commented out in the template. Defaults to `configs/web-query.json` | Used for CLI selection and default Web list, selection, and Ask. A fixed catalog supplied by the caller is not automatically reread. Web may start with an empty list on configuration errors. Fix and restart to restore dynamic reads |
| `LLM_API_KEY` | Blank in the template. Model invocation requires a nonempty key after trimming | Used for model calls only. TOML rejects `api_key` |
| `DEBUG` | Template: `False`. Omitted, blank, `false`, and `off` disable it. `true` and `on` enable it. Case-insensitive. Other values cause a configuration error | Checked before opening a query Session for platform diagnostic metadata |

### Auxiliary tools and OpenSearch reachability

| Variable | Default and valid values | Scope |
| --- | --- | --- |
| `RAG_HEALTHCHECK_TIMEOUT` | 3 seconds, integer in 1–60 | OpenSearch request timeout for CLI `healthcheck` |

<a id="model-config"></a>
## 4. Model and diagnostics

Ask reads `configs/llm.config.toml` for model settings. See the [public TOML template](../configs/llm.config.example.toml). Basic Query works without configuring a model.

Ask sends the question to the configured model service and can also send passages returned by tools. Charges depend on the provider and usage. Verify what data may be sent before enabling it.

```powershell
if (-not (Test-Path -LiteralPath './configs/llm.config.toml')) {
    Copy-Item -LiteralPath './configs/llm.config.example.toml' -Destination './configs/llm.config.toml' -ErrorAction Stop
}
```

The following configuration uses placeholders for URL, service label, and model. Replace them with a compatible service you have verified. The repository template disables the model by default. The service and model in the template have not been verified for availability.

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

After verifying settings and supplying the key, set `enabled` to `true`. Supply `LLM_API_KEY` in local `.env` or the process environment. The [Quick Start](../Quick_Start_EN.md#ask) shows how to enter it without echo. Keep keys out of TOML, URLs, and shared logs.

### Model connection fields

| TOML field | Template, default, and accepted values | Purpose |
| --- | --- | --- |
| `enabled` | Template and default are `false`. Accepts Boolean `true` or `false` | Allows model requests |
| `mode` / `adapter` | Omitted in template. Fixed to `api` and `openai_compatible` | Public Ask uses `DeepSeekAdapter` with an OpenAI Chat Completions-compatible client. The adapter name does not restrict the provider |
| `api.provider` / `api.model` | Template: `deepseek` / `deepseek-flash`. Both are nonempty strings of 1–200 characters. Letters, digits, `_`, `.`, `/`, `:`, spaces, and hyphens are allowed. A model placeholder containing `REPLACE` is rejected regardless of case | `provider` is only a service label and accepts the name of any compatible service. It does not select authentication, endpoint, or vendor. With the label `deepseek`, in any letter case, or DeepSeek's official host, requests carry that service's own parameter to turn off `thinking`. If a DeepSeek model behind another gateway fails after the first lookups, try the label `deepseek`. `model` is sent to the service |
| `api.base_url` | Template: `https://api.deepseek.com`. Use HTTPS or HTTP on local loopback. No credentials, query, or `#` fragment. Port 0 is invalid | The client keeps the API path prefix and appends `/chat/completions`. Browser requests cannot change the address or provide the key |
| `api.api_key` | Rejected in TOML. Use `LLM_API_KEY` | Pass credentials separately |
| `api.timeout_seconds` | Omitted in template. Default 60 seconds, greater than 0 and at most 600 | Per-model-request limit. A call may use a shorter limit. Research has a separate total time limit |
| `api.max_retries` / `api.allow_unauthenticated` | Omitted in template. Fixed to `0` / `false` | The client requires a key and does not retry by itself. Research retries 429, 502, 503, and connection failures at most once, counted against `max_llm_attempts` |
| `api.max_tokens_parameter` | Omitted in template. Defaults to `max_tokens`; also accepts `max_completion_tokens` | Selects which request field limits model output |

Unknown TOML fields are rejected. Ask reports failures for missing or invalid model configuration.

### Optional model-capture fields

Each field is `false` in both the template and program defaults. Accepts a Boolean `true` or `false`.

| TOML field | What it records when enabled |
| --- | --- |
| `debug.capture_requests` | Model requests, potentially including the question and text returned by tools |
| `debug.capture_responses` | Model responses, which can contain sensitive content |
| `debug.capture_validation_errors` | Transport and parse diagnostics, application validation results, and research summaries according to the phase reached. Can include passed or successful results |

The `DEBUG` environment variable controls platform metadata. The three switches above independently control model captures. If any is enabled, the program checks the local environment and directory protections before making a request. A failed check can block Ask. Platform metadata is written when conditions permit. Start troubleshooting with metadata, and protect raw captures as potentially sensitive business content. [Diagnostics](KB_TOOL_DIAGNOSTIC_EN.md#debug)

<a id="agent"></a>
## 5. Research budgets for Agentic Ask

Ask reads [`configs/agent.yaml`](../configs/agent.yaml), which stores research budget and evidence settings. See the [example profile](../configs/agent.example.yaml). A missing or invalid active file can cause Ask to fail.

The template column gives the project baseline in `agent.example.yaml`. Effective values come from the active file. “If omitted” is the program default for a field omitted from a valid configuration. Ranges are inclusive unless stated. Integer fields require integers rather than strings or fractions. Time values must be finite and within range.

During Research, the model selects tools while the program constrains calls, registers source evidence, and checks structure and citations. `Structured` displays results directly. `User` can make one tool-free model request to present them. Research budgets include closing. Run budgets also include optional presentation. Tokens measure the size of model input and output.

### Main research limits
Use `version: a5.2-v1` at the top level and put the settings under `agent`. Unknown fields are rejected.

| Field under `agent` | Template / if omitted | Limit |
| --- | --- | --- |
| `max_llm_rounds` | 10 / 10 | Model research rounds, 1�C100 |
| `max_llm_attempts` | 12 / 12 | Model requests during research, 1�C1000 |
| `max_tool_calls` | 16 / 16 | Tool calls in research, 0�C1000 |
| `max_wall_time_seconds` | 600 / 120 | Elapsed research time, greater than 0 and at most 3600 seconds |
| `max_context_chars` | 64000 / 120000 | Research message context sent to the model, 1024�C2000000 characters |
| `max_tool_result_chars` | 12000 / 12000 | A tool result sent to the model, 1024�C100000 characters |
| `max_question_chars` | 4000 / 4000 | Public Ask question length, 1�C100000 characters |
| `max_answer_chars` | 8000 / 8000 | Agent answer length, 1�C100000 characters |
| `max_output_tokens` | 2048 / 1024 | Model output per research request, 1�C100000 tokens |
| `max_total_tokens` | 30000 / `null` | Total research tokens, including closing. Positive integer or `null` for no configured cumulative cap |
| `max_run_total_tokens` | 50000 / `null` | Total run tokens, including research and optional presentation. Positive integer or `null` for no configured cumulative cap |
| `max_identical_tool_calls` | 2 / 2 | Identical tool calls, 1�C100 |

### Closing and repair

Lite is the current protocol for producing and validating research results. The generic finalization switch and Lite's budget-aware closing and format repair are separate controls.

| Field under `agent` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `allow_finalization` | `false` / `false` | Enable the generic finalization step. Boolean |
| `max_finalization_requests` | 0 / 1 | Generic finalization requests, 0�C1. Lite's budget-aware closing remains available when generic finalization is off |
| `max_lite_repair_attempts` | 1 / 0 | Lite output format repairs, 0�C1 |
| `research_priority_guidance` | `false` / `false` | When eligible, prompt research to prioritize material that still needs verification. Boolean |

### Answer presentation budget

These three settings apply to the optional User presentation request, which also counts toward total run usage.

| Field under `agent` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `presentation_max_output_tokens` | 2048 / 2048 | Presentation output, 1�C100000 tokens |
| `presentation_max_input_chars` | 64000 / 64000 | Presentation input, 1�C2000000 characters |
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
| `max_lines_per_call` | 100 / 100 | Lines per Read or Find call, 1�C100 |
| `max_chars_per_call` | 12000 / 12000 | Characters per Read or Find call, 1�C12000 |
| `max_headings_per_call` | 50 / 50 | Headings per document overview, 1�C50 |
| `max_matches_per_call` | 20 / 20 | Matches per Find call, 1�C20 |
| `default_context_lines` | 3 / 3 | Default context lines for Find, 0�C10 |
| `max_context_lines` | 10 / 10 | Maximum context lines a Find can request, 0�C10 and at least the default |
| `max_query_characters` | 500 / 500 | Find term length, 1�C500 characters |

### Evidence limits

| Field under `agent.evidence` | Template / if omitted | Purpose and range |
| --- | --- | --- |
| `research_max_output_tokens` | `null` / `null` | Research output, 1�C100000 tokens. `null` uses `max_output_tokens` |
| `finalization_max_output_tokens` | 4096 / 4096 | Per-request output cap upon entering finalization, 1�C100000 tokens. Remaining allowance and admission can further reduce it |
| `max_requirements` | 8 / 8 | Subquestions or checks the program can register, 1�C32 |
| `max_items` | 16 / 64 | Evidence items the program can register, 1�C256 |
| `max_excerpt_chars` | 12000 / 12000 | One evidence excerpt, 1�C100000 characters |
| `max_total_excerpt_chars` | 64000 / 64000 | All excerpts in the evidence ledger, 1�C2000000 characters |
| `max_claims` | 8 / 16 | Conclusions the program can structure, 1�C64 |
| `max_structured_chars` | 24000 / 24000 | Structured output, 256�C100000 characters |

Public Ask always uses the evidence mechanism. `agent.yaml` rejects `trace_enabled`, `live_execution_enabled`, `retrieval_strategy`, `evidence.enabled`, and `evidence_output_mode`. Model enablement and captures are configured separately above. Basic Query page sizes and other web controls have their own defaults.

For incomplete answers, first check that the Publication contains the needed material. Change one budget at a time and compare the same question. [Research Budgets](AGENT_BUDGETS_EN.md)

<a id="query"></a>
<a id="catalog"></a>
## 6. KB catalog and query targets

There are two JSON formats. The optional catalog is `configs/web-query.json`. A query configuration specifies the Registry, asset root, and Publication identity for a target. There is no separate catalog template; use the example below. The public query template is [`configs/query.example.json`](../configs/query.example.json).

### Optional catalog

The program discovers published KBs from the bound Registry, so there is no separate setup for default discovery. To add authorized libraries, create `configs/web-query.json` or point `RAG_KB_CATALOG` at a trusted JSON file in the project. Default discovery works without the default catalog file. An override must point to a valid file.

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

The administrator must provide `sample-query.json` from the example. The root object contains only the `knowledge_bases` array. Every entry must have exactly the three example keys. `kb_id` is unique, nonempty, contains no whitespace, and is at most 256 characters. `query_config` can be a trusted project-local file or an inline query object. In both forms, the configured KB ID must match the catalog entry.

The application merges the default catalog or environment-selected catalog with discovered KBs. Entries with the same ID must have matching bindings. A case collision or binding mismatch rejects the whole catalog. When the caller passes a path directly to the loader, it reads that path. Select by display name only when it is exact and unique.

### Explicit query targets

An administrator can use CLI `--config` or refer to or embed the query configuration in a catalog. The administrator verifies the source of an explicit `--config` and can use an absolute path. Relative `--config`, `registry_path`, and `asset_root` resolve from the default project root containing the source. Registry and asset paths must still use allowed project storage locations. The query JSON must have exactly `registry_path`, `asset_root`, and `publication` at the top level. Two forms of `publication` are available; the template shows complete pins.

| Form | Fields | How the application selects a Publication |
| --- | --- | --- |
| Stable identity | `kb_id`, `namespace`, `url`, `cluster_uuid` | Uses the verified binding to find the current Publication and Generation and checks sealed index evidence. A new Session uses the resolved Publication |
| Complete pins | The fields above plus `publication_id`, `generation_id`, `index_uuid`, `manifest_sha256` | The administrator provides the verified Publication identity. `manifest_sha256` must be exactly 64 lowercase hexadecimal characters |

Even with pins, a new Session must open the current Publication. An existing older Session can continue while its lease is valid and the old index and files pass verification. Ordinary users can select a catalog KB with `--kb`. Before using `--config`, verify that the Registry, assets, index, and namespace correspond. [Query Validation Boundaries](QUERY_VALIDATION_BOUNDARY_EN.md)

<a id="auxiliary"></a>
## 7. Storage and output

### Default locations

![Local storage and index binding](images/Storage_Index_Binding_EN.svg)


| Location | Contents |
| --- | --- |
| `kb/registry.sqlite3`, `kb/.r2a8-isolated` | Default Registry and the record binding its storage root and cluster identity |
| `kb/kb_<encoded-KB-ID>/` | Managed source files, derived Markdown, manifests, asset declarations, and working files |
| CLI stdout | Management and query results. Ask can output text or JSON |

If the catalog is visible but text cannot be read, first check the current Publication, Session, and OpenSearch. If text is readable but Ask fails, check model settings and research budgets. [CLI Reference](CLI_Command_Reference_EN.md) · [Troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md)
