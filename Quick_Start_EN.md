# Quick Start

[中文](Quick_Start_CN.md) | **English**

This guide is for first-time users of Agentic RAG Search on Windows. Publish a Type C KB of fictional customer support documents, then verify the source text in the browser or on the command line. You can try a Type B local website or model-assisted Q&A afterward. [Source types](README.md#sources)

**Success criterion:** Find the current Publication and document inventory, search for `服务时间` (service hours), open `service_hours.md`, and find `17:00` in the document. You can do this without configuring a model.

[Set up](#setup) · [Configure OpenSearch](#opensearch) · [Publish Type C](#publish-c) · [Optional Type B](#publish-b) · [Choose a query mode](#query-modes) · [Basic Query](#basic) · [Optional Agentic Ask](#ask) · [Troubleshooting](#troubleshoot)

<a id="setup"></a>
## 1. Get the source and install dependencies

On the GitHub project page, select **Code → Download ZIP**, extract the archive, and open the directory containing `pyproject.toml`. If you have Git, run the command below to clone the repository.

```powershell
git clone 'https://github.com/smilingsand/agentic-rag-search.git' agentic-rag-search
Set-Location -LiteralPath '.\agentic-rag-search'
```

A short working path such as `C:\rag\agentic-rag-search` leaves room for KB asset paths. Open PowerShell in the project directory and check your current window and location.

```powershell
$PSVersionTable.PSVersion
Get-Location
Test-Path -LiteralPath '.\pyproject.toml' -PathType Leaf
```

The last command should return `True`. If needed, change directory with `Set-Location -LiteralPath 'YOUR_PROJECT_DIRECTORY'`.

| Component | What to prepare |
| --- | --- |
| Python 3.12 | The project requires `>=3.12,<3.13`. Install Python 3.12 for Windows and verify the version. [Python for Windows](https://www.python.org/downloads/windows/) |
| uv | Installs locked dependencies and creates `.venv`. Open a new PowerShell window after installing it so PATH is updated. [uv installation](https://docs.astral.sh/uv/getting-started/installation/) |
| OpenSearch | A separate local search service. Set up an isolated test instance yourself or ask your administrator |
| SQLite | Python includes the SQLite interface. The Registry uses local files and needs no SQLite service |
| Model API | Required only for Agentic Ask |

```powershell
py -3.12 --version
uv --version
```

If the `py` launcher is unavailable, use `python --version` to check the Python on PATH or run your installed Python 3.12 by its full path. Once you confirm the version, install the locked dependencies from the project root.

```powershell
uv sync --locked
if ($LASTEXITCODE -ne 0) { throw '依赖安装失败，请先处理上方 uv 错误。' }
$python = (Resolve-Path -LiteralPath '.\.venv\Scripts\python.exe').Path
& $python --version
& $python -B -c "import sqlite3; print(sqlite3.sqlite_version)"
& $python -B -m agentic_rag --help
& $python -B -m agentic_rag.kb_admin --help
```

Verify that Python in `.venv` is 3.12 and that the entry-point help displays. `$python` is a variable in the current PowerShell window. In a new window, return to the project directory and set it again. A first install needs access to the locked dependencies. On an offline machine, have the administrator prepare a complete cache. An existing working virtual environment alone provides no evidence that a cold install will succeed.

<a id="opensearch"></a>
## 2. Prepare and verify local OpenSearch

The startup steps assume OpenSearch is ready. If you or your administrator already have a verified isolated demo instance, **skip container creation** and [verify the instance identity](#opensearch-identity). Keep it separate from production and shared data. It must allow the demo to create, write, refresh, read back, seal, and search indexes. The default entry point requires a loopback HTTP base address without credentials, an extra path, or query parameters.

<a id="opensearch-docker"></a>
### Start a single-node demo with Docker Desktop

1. Install and start Docker Desktop with the WSL 2 backend and **Linux containers**. Run `docker version` in PowerShell. Confirm that it reports a `Server` and that it is your local Docker Desktop. [Docker Desktop for Windows](https://docs.docker.com/desktop/setup/install/windows-install/)
2. Use Docker Engine 28.0.0 or later. Docker's port publishing documentation notes that on older versions, hosts on the same network segment could access ports published to `localhost`. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)
3. Confirm that port `9210` is free and that the container and volume names are unused. The command below is for an isolated demo on a trusted personal computer. It publishes the port only on loopback and uses unauthenticated HTTP for this container. Keep the existing security settings on other instances, including production.

```powershell
docker run -d --name rag-demo-opensearch -p 127.0.0.1:9210:9200 -v rag-demo-opensearch-data:/usr/share/opensearch/data -e "discovery.type=single-node" -e "DISABLE_INSTALL_DEMO_CONFIG=true" -e "DISABLE_SECURITY_PLUGIN=true" -e "OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m" opensearchproject/opensearch:latest
```

This starts one OpenSearch node. OpenSearch Dashboards is optional. A single node still belongs to a cluster and has a cluster UUID. The named volume keeps indexes and cluster data. Docker downloads the image if it is missing. This example uses the official `latest` tag. The project has yet to verify this exact Docker command or a wider range of OpenSearch versions, so compatibility with the newest image is unconfirmed. KB creation, updates, queries, Compact, and Drop have been run against OpenSearch 2.19.0. To reduce version differences, replace `latest` with `2.19.0`. [OpenSearch installation with Docker](https://docs.opensearch.org/latest/install-and-configure/install-opensearch/docker/)

Give the container time to start. Use `docker ps -a` to check its status and `docker logs --tail 50 rag-demo-opensearch` for its logs. If the port is taken, choose another local port and update the command and address below. If names conflict, verify and reuse your own demo or choose separate names for a new container and volume. Preserve existing containers and data.

A `512m` JVM heap is a starting point for small samples. Docker Desktop also needs memory for overhead outside the JVM heap. OpenSearch recommends allocating at least 4 GB to Docker Desktop. If the logs report a low `vm.max_map_count`, follow the Windows/WSL section of the official guide. [OpenSearch host settings](https://docs.opensearch.org/latest/install-and-configure/install-opensearch/docker/#configure-important-host-settings)

When you finish, use `docker stop rag-demo-opensearch` to stop your demo container. Next time use `docker start rag-demo-opensearch` with the same named volume and verify the cluster UUID again. Retaining the original volume helps preserve the local Registry binding. Avoid using `rm -v` or deleting the volume to resolve startup errors.

<a id="opensearch-identity"></a>
### Verify the instance and configure the project

Run the following read-only checks **only against the confirmed demo address**. Substitute the loopback address verified by the administrator.

```powershell
$searchUrl = 'http://127.0.0.1:9210'
$info = Invoke-RestMethod -Method Get -Uri "$searchUrl/" -TimeoutSec 5 -MaximumRedirection 0
$info.version.distribution
$info.version.number
$info.cluster_uuid
```

Look for the `opensearch` distribution, the actual version, and an assigned cluster UUID. If the UUID is empty or `_na_`, wait for the instance to become ready. Compare it with the UUID confirmed by the administrator before setting it in the project. Port `9210` is the OpenSearch example port, while `8002` is for the web app. The cluster UUID identifies the OpenSearch instance. The namespace generated during the first KB creation identifies the local Registry binding.

Create a local `.env` at the project root. If it exists, keep its settings and first verify that this checkout is specifically for the demo.

```powershell
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env' -ErrorAction Stop
}
Get-Item -Force -LiteralPath '.env' | Select-Object Name
notepad.exe .env
```

In an editor, set these two keys to the address and UUID you just verified.

```dotenv
OPENSEARCH_URL=http://127.0.0.1:9210
OPENSEARCH_EXPECTED_CLUSTER_UUID=REPLACE_WITH_VERIFIED_CLUSTER_UUID
```

Confirm the saved filename is exactly `.env`. Windows Explorer can hide extensions and display `.env.txt` as `.env`. The `Get-Item` command above can verify the actual name. Process environment variables take precedence over file values. If the CLI still connects elsewhere, have an administrator check the environment inherited by this PowerShell window and the project binding. An existing Registry rejects a mismatched instance. Verify the target before continuing.

`& $python -B -m agentic_rag healthcheck` checks whether OpenSearch is reachable and still reports reachability when cluster health is `red`. Verify cluster identity and Publication integrity separately using the UUID, publication status, and actual search steps in this guide. The web health endpoint primarily confirms that the application responds. Dependencies require their own checks.

<a id="publish-c"></a>
## 3. Publish Type C standalone documents

Type C suits short, self-contained files such as service hours, refund policies, and contract notes. Documents are identified by their original filenames. You can submit Markdown, DOCX, or PDF. This demo uses three Markdown files you can create by hand.

Create the **example directory tree** below at the project root. The repository does not bundle these files. If you already have business material there, use a separate demo directory and adjust the command paths. Keep the original files.

```text
source_data/
└─ kb_c_sample/
   ├─ service_hours.md
   ├─ refund_policy.md
   └─ contract.md
```

Create the three example files and save each block to the corresponding file. Keep the Chinese sample text so the later example searches match it.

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

### First publication

Run these commands from the project root. They write to this project's `kb/` and the bound demo OpenSearch. If `KB_C_SAMPLE` already exists, pick a new ID for this demo and substitute it consistently below. Keep the existing KB.

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_C_SAMPLE --kb-name '客服资料 C 类示例'
```

Check that `status` is `created`. This creates an empty KB. Submit files after successful creation.

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md' './source_data/kb_c_sample/refund_policy.md' './source_data/kb_c_sample/contract.md'
& $python -B -m agentic_rag.kb_admin status --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_SAMPLE
```

A successful publication returns `status=activated` and `stage=published`. In the status output, `active_publication_id` should match the `publication_id` returned by the operation, and `head_revision` records the revision of the current Publication pointer. The inventory should contain three documents. If Insert fails, use `items` to see which file failed, then check file paths and OpenSearch binding. One failed file stops the whole batch from being published. When the result shows `released=true`, fix the problem and run the same command again.

<a id="publish-b"></a>
## 4. Optional: Publish a Type B local website directory

Type B suits short website documents saved locally and organized as pages and links. The path relative to the source root identifies each file, for example `pages/terms/contract.md`. HTML, Markdown, DOCX, and PDF are supported. The platform can record links that resolve inside this Publication. The Agent uses Search, Read, and Find. Follow Links is a proposed capability.

You can skip to [Choose a query mode](#query-modes) and continue with your Type C KB. For a Type B demo, create the **example directory tree** below. Reuse the three fictional Markdown files. Add a relative link to `terms/contract.md` in `index.html` and retain `kb_b_sample` as the source root.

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

If `KB_B_SAMPLE` exists, pick a new ID. `--source-root` accepts a path relative to the current working directory.

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_B_SAMPLE --kb-name '客服资料 B 类示例'
```

Publish after creation returns `created`. `--recursive` scans subdirectories. This command selects HTML and Markdown only.

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --recursive --file-type '*.html' '*.md'
& $python -B -m agentic_rag.kb_admin status --kb KB_B_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_B_SAMPLE
```

On success, `status` is `activated` and the inventory contains four entries, including `pages/terms/contract.md`. An optional PDF is outside that count. The examples below use `KB_C_SAMPLE`. Substitute `KB_B_SAMPLE` for Type B, or use the actual ID you chose.

<a id="query-modes"></a>
## Choose a query mode

| Mode | How it works | What it returns |
| --- | --- | --- |
| **Basic Query** | You use Search for candidates, Read for the source text, and Find for a literal match in the selected document. No LLM is needed | Ranked candidates, numbered lines, and matches with context. You check and synthesize the information |
| **Agentic Ask** | You submit a question. The configured LLM chooses each step and uses tool results to investigate and synthesize. Python runs the tools, enforces scope and budgets, and validates citations | A cited answer, a partial answer, an abstention when evidence is insufficient, or a failure message |

Both modes use published content from the selected KB and the same controlled Search, Find, and Read tools. `Structured` and `User` are presentation modes within Agentic Ask. Citations lead back to the sources. Check the source text for meaning and coverage.

![Concept diagram of Basic Query and Agentic Ask](docs/images/Supported_Query_Methods_EN.svg)

*The original figure has Chinese labels. In Basic Query you operate Search, Find, and Read. In Agentic Ask the model decides which steps to take and the program runs those tools.*

<a id="basic"></a>
## 5. Basic Query: Search and check the source text

### In the browser

Leave the startup window open. If port 8002 is already in use, select another free local port and update both the startup command and browser address.

```powershell
& $python -m uvicorn agentic_rag.web.app:app --host 127.0.0.1 --port 8002 --workers 1
```

1. Open `http://127.0.0.1:8002`. Select your demo KB under “资料库” (Knowledge Base), then open “检索与原文核对” (search and verify source text).
2. Enter `服务时间` (service hours) and select “搜索” (Search). The first search can open a Session, or use “打开 / 重新打开” (Open / Reopen) first.
3. Select the service-hours result and verify that the numbered source lines say “工作日服务时间为 09:00–17:00。” (Weekday service hours are 09:00–17:00). The order and scores depend on the indexed content.
4. Enter `17:00` in “原文字面关键词” (literal term in the source text) and select “查找” (Find). Check the matching line and its context. Select “关闭会话” (Close Session) when done. To stop the web app, press Ctrl+C in the startup window.

### On the command line

In another PowerShell window, return to the project directory, set `$python` again, and use the actual published KB ID. Run a one-shot full-text search as follows.

```powershell
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
```

For reading and finding text on the command line, start an interactive process.

```powershell
& $python -B -m agentic_rag query --kb KB_C_SAMPLE
```

After the successful `session` response, enter the following JSON line **while the query process is still running** and press Enter. PowerShell quoting is unnecessary inside the running process.

```json
{"action":"search","query":"服务时间","top_k":5}
```

Choose the matching `document_id` from the result. Substitute it for both occurrences of `REPLACE_WITH_DOCUMENT_ID` below, then enter one line at a time.

```json
{"action":"read","document_id":"REPLACE_WITH_DOCUMENT_ID","start_line":1,"max_lines":20}
{"action":"find","document_id":"REPLACE_WITH_DOCUMENT_ID","query":"17:00"}
{"action":"status"}
{"action":"close"}
```

When `ok` is `true`, look in `data` for the text or matches. Enter `close` to return to PowerShell. After shutdown or when you resume the next day, start Web or CLI from the project directory, select the KB, and open the current Publication. [Working with Sessions and versions](docs/User_Manual_EN.md)

<a id="ask"></a>
## 6. Optional: Enable Agentic Ask

Proceed after confirming that the model service may receive your questions and passages and that you accept possible charges. Basic Query already works on its own.

```powershell
if (-not (Test-Path -LiteralPath '.\configs\llm.config.toml')) {
    Copy-Item -LiteralPath '.\configs\llm.config.example.toml' -Destination '.\configs\llm.config.toml' -ErrorAction Stop
}
notepad.exe .\configs\llm.config.toml
```

Under `[api]`, set `provider`, `base_url`, and `model` for the compatible Chat Completions service you verified. `provider` is only a label, so any service name works. Then set `enabled` at the top of the file to `true`. Verify the template values against your service. The key comes from `LLM_API_KEY`. Keep it out of the model TOML and do not share it. Set it in the project's local `.env` or enter it without echo in the PowerShell window that will run CLI or start Web.

```powershell
$secretInput = Read-Host '输入模型 API 密钥' -AsSecureString
$env:LLM_API_KEY = [System.Net.NetworkCredential]::new('', $secretInput).Password
Remove-Variable -Name secretInput
```

Only new child processes from this window inherit the variable. Closing the window clears that process setting. If Web was already running, stop it with Ctrl+C and start it again from the configured window. The commands below use the same KB ID as Basic Query.

In the browser, select a KB and choose `Structured` or `User` under `Answer mode`. Ask “客服的工作日服务时间是什么？” (What are customer support's weekday hours?). You can also use the CLI. Try one command first: each is a separate Ask and may incur charges.

```powershell
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode structured --output json
& $python -B -m agentic_rag ask --kb KB_C_SAMPLE --question '客服的工作日服务时间是什么？' --answer-mode user --output text
```

`structured` shows research results in a fixed format. `user` may make one additional presentation request. Both require a model. On success, check the hours and citations. A completed run can abstain when it has insufficient evidence. On failure, check the code or the message in the web app. [Model and diagnostics](configs/README_EN.md#model-and-diagnostics) · [User Guide](docs/User_Manual_EN.md#read-answers)

<a id="troubleshoot"></a>
## 7. Troubleshooting

| Symptom | What to check first |
| --- | --- |
| uv is missing, Python is the wrong version, or a module cannot be found | Check the directory for `pyproject.toml`, verify `uv sync --locked` succeeded, and use the Python in this project's `.venv` |
| OpenSearch connection fails or the UUID differs | Verify the isolated instance and port, loopback base address, UUID, and process environment in the current window. Consult the administrator if the binding differs |
| An administrator can see the empty KB but Web cannot select it | `created` indicates an empty KB. Confirm Insert reports `activated` and status has an `active_publication_id` |
| Ingestion or publication fails | Check Markdown, DOCX, or PDF for Type C. Type B also allows HTML. PDF extraction uses the existing text layer. Scans need searchable text first |
| Importing again reports an unfinished change | The last import was interrupted. Make sure no import is running, run `kb_admin cancel --kb KB_ID`, then import again |
| Search misses newly added material | Check publication status, reopen the query Session, and try words used in the source |
| Source text is readable but Ask is unavailable | Check that the model is enabled and that the endpoint, model name, and process key are set. Record the failure message and diagnostic ID |
| The model misses a contract condition | Verify that the contract was published, then check source text one condition at a time. Try narrowing the question. Time or tool budgets can also end the research early |

Before publishing updates, consult [Knowledge Base Maintenance](docs/KB_ADMIN_WORKFLOW_EN.md). [CLI Reference](docs/CLI_Command_Reference_EN.md) · [Troubleshooting](docs/KB_TOOL_DIAGNOSTIC_EN.md)
