# Agentic RAG Search

[中文](README_CN.md) | **English**

Agentic RAG Search is a knowledge-base tool for local use. Publish support policies, service information, or local copies of websites, then search and check the source text in the browser or on the command line. With a model enabled, you can also ask it to investigate within the selected knowledge base and return answers you can check against document names and line numbers.

[Why use a knowledge base?](#why) · [Design](#design) · [Choose a source type](#sources) · [Publish and query](#workflow) · [Install and try it](#start) · [Find a guide](#guide)

<a id="why"></a>
## Why use a knowledge base?

A support team may have to work with notices, refund rules, and several versions of a contract. Searching for “refund” can turn up several files, but someone still has to determine which one applies, where the deadline appears, and whether the contract makes an exception. Giving a document directly to a model can help summarize it. For the next question, someone still has to select the right files and versions and check what may be sent to the model.

A Knowledge Base (KB) is a named, updatable collection. An administrator decides which files belong in which KB. The system saves the copies used for publication and the text used for reading. Search results, passages, and citations stay within the selected KB. For example, put current support information in one KB and training material in another, then choose the one that fits the task.

<a id="从找文件到按证据回答"></a>
### From finding files to answering with evidence

The examples use a **fictional customer support KB**. The file `service_hours.md` describes weekday support hours, `refund_policy.md` covers standard refund conditions, and `terms/contract.md` explains contract exceptions. File names, hours, and policies are illustrative.

These four approaches show where Agentic RAG fits. This project provides the two query modes marked as supported.

| Approach | What happens | Best suited to | Support in this project |
| --- | --- | --- | --- |
| Keyword search | The system returns candidates, which the reader opens and checks | Finding a policy or checking a figure when you know the likely terms | Supported as Basic Query |
| Upload files for a model to read | The user selects files, and the model answers from the material submitted for that request | Quickly summarizing a few files you already have | External comparison. This is distinct from administrator-led ingestion |
| Fixed-pipeline retrieval-augmented generation (RAG) | A preset retrieval flow runs, then sends the selected material to the model | Questions where one predictable retrieval pass can find the needed evidence | Architectural comparison. The platform offers no separate mode for it |
| RAG where the model chooses what to inspect (Agentic RAG) | The model can revise its search, read a document, or look for a phrase after reviewing a result | Questions that require combining sources, such as standard refund conditions and contract exceptions | Supported as Agentic Ask |

```mermaid
flowchart LR
    Q["Question"] --> F["Fixed workflow: retrieve passages"]
    F --> A["Model writes an answer"]
    Q --> M["Agentic: model chooses the next step"]
    M --> T["Application runs Search, Read, or Find"]
    T --> M
    M --> V["Application checks citations and presents the answer"]
```

Both modes use the same published KB and controlled tools.

- **Basic Query** works without a large language model (LLM). You use Search, Find, and Read directly to check the source text.
- **Agentic Ask** requires an enabled, configured LLM. The model selects tools and terms, decides whether to keep investigating, and synthesizes the evidence. Python executes the tools, constrains their scope and usage, and validates citations. An answer with valid citations can still contain omissions or errors. Structured and User are two ways to present an Agentic Ask result.

### What you can do with it

- **Check a policy or instruction.** Search for service hours (`服务时间` in the sample), open `service_hours.md`, and read the numbered lines. You can also look for the literal text `17:00` in that document.
- **Check an answer that spans files.** Ask how many days a customer has to request a refund and which contract terms change the deadline. Open the cited policy and contract. You can also investigate directly with Search, Read, and Find.
- **Update public-facing information.** When support hours change from 09:00–17:00 to 09:00–18:00, an administrator submits and publishes the new version. Users reopen their query to find and read the new hours.
- **Maintain a collection.** Administrators can list, add, update, or remove documents, check publication status, and copy current material into a new KB. Full Drop has a separate preview and disposal workflow. [Knowledge Base Maintenance](docs/KB_ADMIN_WORKFLOW_EN.md)

<a id="design"></a>
## Core design

- **Maintain the collection over time.** Additions, updates, and deletions take effect after publication. Administrators can inspect the current inventory and copy or dispose of a KB when needed.
- **Choose direct retrieval or model research.** Search and read on your own, or enable the model to follow up with revised search terms, another page of text, or another document.
- **Search whole documents and read the relevant part.** Find candidates first, then locate the relevant lines, headings, or words. Each read has a limit, and long results can continue on another page.
- **Keep a Session on one Publication.** New Sessions start from the current Publication. Older Sessions can continue on their original Publication while valid, keeping search and reading consistent.
- **Trace citations.** Readers can identify the exact version and lines used. Check the source text for accuracy, conditions, and exceptions.
- **Plan for four source types.** Type B local directories and Type C standalone documents are available today. Online Type A synchronization and Type D chapter-level retrieval are future directions.

<a id="sources"></a>
## Which type fits my material?

Types A, B, C, and D describe how material is organized and how readers use it. Consider whether file paths carry meaning and whether users need to find an independent short document or pinpoint a chapter within a long one.

| Type | Typical material | Current support |
| --- | --- | --- |
| A · Online websites | A help center or policy site maintained online | Crawling, scheduled synchronization, and propagating removed pages are future directions. Ingest a saved local directory as Type B |
| B · Local website or organized directory | A homepage, terms in subdirectories, and linked guidance | HTML, Markdown, DOCX, and PDF. Preserves paths relative to the source root and can record supported links that resolve within the Publication |
| C · Standalone documents | FAQs, notices, and procedures managed as individual files | Markdown, DOCX, and PDF. Select and update current documents by their original file names |
| D · Long-form documents | Large manuals and collections of rules that need chapter-level navigation | Evaluate the existing PDF/DOCX text extraction and reading tools first. Dedicated chapter indexing and retrieval are future directions |

Published as Type B, the contract retains its directory identity as `terms/contract.md`. If the three files are independently managed Type C documents, the contract is identified as `contract.md`. Type B paths and supported relationships are stored with the Publication. The current question-answering tools retrieve content through Search, Read, and Find.

Basic retrieval searches text extracted from whole documents. BM25 ranks candidates by keyword relevance. A reader or model opens the candidates to check details. The default publication workflow has no vector chunk retrieval. [System Architecture](docs/System_Architecture_EN.md#retrieval)

HTML and DOCX extraction keeps headings and separates table cells with ` | `. PDF uses its existing text layer. Scans need searchable text first. Text conversion can lose page layout, table structure, column order, or images.

<a id="workflow"></a>
## From source files to a current answer

### Administrators publish material

```mermaid
flowchart LR
    S["Select local files"] --> P["Extract text and prepare candidates"]
    P --> I["Build and verify the full-text index"]
    I --> H["Switch the current Publication"]
```

A Publication ties specific file versions, readable text, and a search index together. A new KB starts empty. It becomes available to new queries after the first batch is verified and published. Updates prepare and check a new collection before switching. A failed attempt leaves the current Publication in place. Submit and publish changed source files through the maintenance commands so users can find the new versions.

### Users search, read, or ask

```mermaid
flowchart LR
    K["Select a Knowledge Base"] --> S["Open the current Publication"]
    S --> B["Basic Query: search and check the text"]
    S --> A["Agentic Ask: optional model research"]
    A --> R["Model investigates through controlled tools"]
    R --> C["Show the answer and verifiable citations"]
```

In the browser, select a published KB under “资料库” (Knowledge Base). Open “检索与原文核对” (search and verify source text), enter a keyword, and select a result to read the numbered lines. An open Session can keep using its original Publication while its lease remains valid and relevant resources pass verification. Open a new Session to see an update. [User Guide](docs/User_Manual_EN.md)

| Operation | Required services |
| --- | --- |
| Create and publish a KB, list documents, or run Basic Query | Local Registry and file storage, plus OpenSearch where required by the operation. No model configuration is required |
| Agentic Ask | The Basic Query components and an LLM configured and enabled by an administrator |

Agentic Ask may send the question and passages returned by tools to the configured model service and incur charges. Check whether the material may be shared and review the provider’s data-handling rules. Basic Query is a way to try the platform and verify what a model reports without making a model request.

![Concept diagram of Basic Query and Agentic Ask](docs/images/Supported_Query_Methods_EN.svg)

*The labels in the original figure are Chinese. In Basic Query, the user runs Search, Find, and Read. In Agentic Ask, the model decides what to inspect and the application executes the tools.*

<a id="start"></a>
## Install and try it

### Get the source

On the GitHub repository page, select **Code → Download ZIP**, extract it, and open the directory containing `pyproject.toml`. If you have Git, replace the placeholder below with the clone URL provided on the repository page and run the command in Windows PowerShell.

```powershell
git clone 'REPLACE_WITH_REPOSITORY_URL' agentic-rag-search
Set-Location agentic-rag-search
```

### Prepare the environment

| Component | Setup |
| --- | --- |
| Python 3.12 | Use Python 3.12 for this project |
| uv | Use uv to install the Python dependencies pinned in `uv.lock` |
| OpenSearch | A local administrator prepares it separately. The default workflow uses a loopback HTTP address and a verified cluster UUID |
| SQLite | Available through Python 3.12’s standard library. No separate database service is needed |
| LLM API | Optional. Configure a service and key for natural-language question answering |

See the [Quick Start](Quick_Start_EN.md) for configuration. Use the OpenSearch address, port, and UUID of your isolated test environment.

> **Local demo:** Use an existing isolated demo instance if you have one. Otherwise, Docker Desktop can run a single OpenSearch container bound to `127.0.0.1:9210`, with a named volume for index data. OpenSearch Dashboards is optional. [Docker demo and lifecycle commands](Quick_Start_EN.md#opensearch-docker)

Install dependencies and check the entry-point help in the directory containing `pyproject.toml`.

```powershell
uv sync --locked
$python = '.\.venv\Scripts\python.exe'
& $python -B -m agentic_rag --help
& $python -B -m agentic_rag.kb_admin --help
```

Use the [Quick Start](Quick_Start_EN.md) to create a local configuration from `.env.example`, verify OpenSearch, and publish three standalone Markdown files that you create yourself. Check that the publication succeeded and that the current inventory is correct. Then open the web app and verify the source text from a search result.

```powershell
& $python -m uvicorn agentic_rag.web.app:app --host 127.0.0.1 --port 8002 --workers 1
```

Open `http://127.0.0.1:8002` in the browser. Press Ctrl+C in the startup terminal to stop the app. The deployment assumes a trusted local administrator and runs on loopback with one web worker. The application constrains each query to its selected KB. Enterprise sign-in, organization-level tenancy, and cross-KB questions are outside the current release.

### Where to find things

| Location | Purpose |
| :--- | :--- |
| `Quick_Start_EN.md`, `docs/` | First publication and query, daily operations, system design, and troubleshooting |
| `configs/`, `.env.example` | Configuration guides and examples. Set the OpenSearch address and UUID in local `.env`; question answering also needs model settings and a key |
| `src/agentic_rag/` | Web app, CLI, and platform source |
| `scripts/`, `tests/` | Diagnostic tools and automated tests |
| `pyproject.toml`, `uv.lock` | Python version, dependencies, and lockfile |
| `kb/`, `output/` | Local Registry, assets, or diagnostics created by operations |

<a id="guide"></a>
## Find a guide by task

| Task | Start here |
| --- | --- |
| Create a test KB and find source text | [Quick Start](Quick_Start_EN.md) |
| Search, read, or ask questions in the browser | [User Guide](docs/User_Manual_EN.md) |
| Configure OpenSearch, the model, or diagnostics | [Configuration entry points](configs/README_EN.md) |
| Update, remove, or copy material, or check a command | [KB Maintenance](docs/KB_ADMIN_WORKFLOW_EN.md) · [CLI Reference](docs/CLI_Command_Reference_EN.md) |
| Understand how Publications, older Sessions, and citations fit together | [System Architecture](docs/System_Architecture_EN.md) |
| Diagnose missing KBs, failed searches, or incomplete answers | [Troubleshooting](docs/KB_TOOL_DIAGNOSTIC_EN.md) |
| Browse all guides | [Documentation](docs/README.md) |

<a id="当前边界和后续方向"></a>
### Current limitations

The platform can publish Type B local directories and Type C standalone documents. Basic retrieval works with published text. Image-only scans need searchable text first. Verify OpenSearch version compatibility and deployment requirements in your own environment.

When a question spans multiple files and conditions, the model may miss a key document or omit a subquestion. Check citations item by item, paying particular attention to conditions, exceptions, and effective dates.

<a id="后续方向"></a>
### Proposed features

The current roadmap prioritizes knowledge acquisition, core retrieval, and research (Phase 1), followed by exploration of vector and cross-KB retrieval, Agent interfaces, and architecture expansion (Phase 2). Enterprise readiness and scalability (Phase 3) would develop with actual needs. These phases express priorities, not a delivery schedule or strict sequence; architecture experiments and necessary performance and safety work can start earlier. See the [product roadmap](docs/PROPOSED_FEATURES_EN.md#roadmap).

#### Ingestion and content understanding

- Support more document formats and richer structured extraction.
- Add OCR, image understanding, and multimodal document understanding.
- Add ingestion, hierarchical indexing, and retrieval for Type D documents.
- Add access, change detection, and synchronization for Type A sources.

#### Retrieval and research

- Let the Agent navigate document relationships with Follow Links.
- Extend retrieval with vector and hybrid search.
- Retrieve and combine evidence across KBs.
- Improve evidence coverage, reasoning, and completeness for complex multi-document questions.
- Build a retrieval and answer quality evaluation framework.

#### Agent architecture and integration

- Expose standardized MCP tools and retrieval interfaces.
- Explore a pluggable Agent Runtime for external Agent SDKs and Managed Agent platforms.

#### Performance, reliability, and enterprise use

- Investigate incremental indexing, parallel processing, and performance at scale.
- Improve safe cleanup of older versions and assets.
- Improve KB backup, recovery, and migration.
- Add authentication, authorization, access isolation, and auditing.

For current limitations, use cases, design ideas, and validation criteria, see [Proposed Features](docs/PROPOSED_FEATURES_EN.md).

These are candidates for future research and development. They do not imply current support or a delivery schedule.

## License

Copyright 2026 Chris Wang.

This project is licensed under the [Apache License 2.0](LICENSE). Third-party materials remain subject to their respective licenses.
