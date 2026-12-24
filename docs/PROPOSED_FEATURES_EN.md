# Proposed Features

[中文](PROPOSED_FEATURES_CN.md) | **English**

This guide expands the fifteen candidates in the [project overview](../README.md#后续方向) to support design reviews and prioritization. Descriptions of current behavior are based on the public entry points and their implementation. All proposals still need design and validation. They imply neither current support nor a delivery date. Scenarios illustrate requirements and are not run results.

[Product roadmap](#roadmap) · [Ingestion](#sources) · [Retrieval and research](#retrieval) · [Agent architecture and integration](#integration) · [Performance and enterprise operations](#operations) · [Product direction and priorities](#priorities)

<a id="roadmap"></a>
## Product roadmap

The current roadmap groups candidate directions by priority. Its long-term direction is **Agentic RAG Application → Knowledge Retrieval & Research Platform → Enterprise Knowledge Infrastructure**. Phase 3 and the final position are a long-term vision, not current capabilities.

![Product roadmap: core retrieval capabilities, architecture expansion, and enterprise readiness and scalability](images/Proposed_09_Product_Roadmap_EN.svg)

| Phase | Candidate directions and goal |
| --- | --- |
| **Phase 1: Core Retrieval Capabilities (high priority)** | More document formats and structured content; OCR and multimodal understanding; Type D large documents and section-level retrieval; acquisition and synchronization of Type A online sources; Type B Follow Links; evidence coverage and answer quality evaluation for complex questions. The goal is to improve knowledge acquisition, retrieval, and research in the existing Agentic RAG product. See [items 1–4](#sources) and [items 5, 8–9](#retrieval). |
| **Phase 2: Retrieval and Agent Architecture Expansion** | Vector and hybrid search, cross-KB retrieval and research, standardized API/MCP tool interfaces, a pluggable Agent Runtime, and integration with external Agent frameworks and platforms. The goal is to expand gradually from a standalone application into a knowledge retrieval and research platform serving different Agent applications. External integrations are candidates only. See [items 6–7](#retrieval) and [items 10–11](#integration). |
| **Phase 3: Enterprise Readiness and Scalability** | Incremental indexing and performance optimization, parallel processing and caching, safe cleanup of historical indexes and data assets, KB backup, recovery and migration, and user authentication, access permissions, and auditing. The goal is to improve operational efficiency, reliability, and enterprise management gradually in response to business needs, data scale, and user numbers. See [items 12–15](#operations). |

These phases express current priorities, not a fixed development schedule, delivery commitment, or strict sequential dependency. Some architectural directions can be tested earlier through small, independent experiments, especially Agent Runtime; performance and data safety work can also start earlier when operational needs warrant it.

<a id="sources"></a>
## Ingestion and content understanding

### 1. More document formats and structured extraction

The public text-ingestion pipeline covers Markdown, DOCX, PDFs with a text layer, and local HTML. Bound sources preserve directory identity, while standalone files are managed by filename. HTML can be a page in a bound tree or a standalone input on an existing text-ingestion path. Current parsers mainly produce searchable derived text. HTML and DOCX extraction keeps headings and separates cells in a table row. Merged cells and multi-level headers are not reconstructed yet. [Ingestion and parsing](System_Architecture_EN.md#intake) · [Current input rules](CLI_Command_Reference_EN.md#ingest)

Evaluate TXT, CSV, XLSX, PPTX, JSON, XML, EML, MSG, and standalone images in batches based on real sources and query value. A support question about a plan's monthly fee in a particular month should lead back to the workbook sheet, row, column, headers, and units. Slides can preserve page and text-block identity. Email can preserve subject, time, and attachment ownership. Evaluate text and visuals in standalone images alongside item 2.

Reuse original capture, content digests, processing revisions, and publication. Add locatable records for formats that need structure. For tables, check multilevel headers, merged cells, empty values, monetary amounts, and units. Set clear limits and errors for attachment handling, archive size, nesting, and parser failures, with traceability to originals. Validate extraction quality and utility on representative material before adding each format.

### 2. OCR, images, and multimodal document understanding

PDF ingestion currently extracts the existing text layer with OCR disabled. The public pipeline does not interpret image or chart content. OCR can extract text from scanned PDFs and photos. Multi-column reading order, rows and columns, and text–image relationships require layout analysis. Chart trends and the meaning of flowchart nodes and links need separate evaluation of visual interpretation. [Current parsing boundaries](System_Architecture_EN.md#intake)

![OCR text extraction compared with layout and multimodal understanding](images/Proposed_01_OCR_EN.svg)

*Figure 1. Concept illustration showing text extraction from scans and photos and the structure and meaning of tables, charts, and flowcharts.*

A signing date extracted from a scanned contract should link to its original page. An answer about which condition sends a process to a human should identify the matching node and branch. A list of words extracted from the flowchart cannot establish its connections. Store OCR text, page and region coordinates, layout order, and confidence in assets tied to the original version, then decide what enters search or model reading.

Test low resolution, rotation, tables spanning pages, similar glyphs, and reading-order errors. Display and citations should identify low-confidence text and visual inferences. Let users check critical fields such as contract amounts on the original page. For remote recognition or vision models, consider sharing permissions, cost, and latency.

### 3. Type D long-document ingestion and hierarchical retrieval

Search primarily retrieves across whole derived documents. Read can already navigate by heading or line range, and Find can locate a phrase. Large legal texts, equipment manuals, and reports often require comparison across chapters, sections, and appendices. Whole-document ranking and a single read make cross-chapter evidence harder to locate. [Current retrieval and reading](System_Architecture_EN.md#retrieval)

![Current document-level retrieval and proposed long-document retrieval](images/Proposed_02_Long_Document_EN.svg)

*Figure 2. Concept illustration showing how Type D retrieval could reach chapters, sections, and paragraphs and locate evidence within them.*

Register chapters, subsections, and paragraphs under one document version, with stable parent-child relationships and source coordinates. Evaluate document-, chapter-, and paragraph-level Search. Let Read and Find operate within the selected section and expand to surrounding passages or related chapters when needed. For example, use an alarm code to find a troubleshooting section, then check prerequisites in the maintenance chapter. Citations include a section path and verifiable location, with page numbers when available.

Prefer verifiable headings, numbering, contents, and original page information. Fall back to bounded text segments or whole-document retrieval when structure is unavailable or unreliable, and show the resulting precision. Test repeated section names, cross-chapter conditions, long paragraphs, page mappings, navigation after revision, and version consistency within a query.

### 4. Type A online access, change detection, and synchronization

The public workflow ingests downloaded Type B website copies. Type A has two distinct needs. Live access checks an online source on demand. Scheduled sync maintains a searchable snapshot that can be published. Verifying a notice updated today and synchronizing a help center nightly have different availability and consistency requirements. [Current source types](../README.md#sources)

![Type A synchronization and publication workflow](images/Proposed_03_Online_Sync_EN.svg)

*Figure 3. Concept illustration showing change detection, KB changes, and publication verification for scheduled sync, alongside a separate live-access path.*

Maintain canonical addresses, links, fetch times, and digests within trusted sites and URL scopes. Compare snapshots to identify additions, changes, and removals. Use the current intake, verification, and publication process to switch snapshots. For authorized live access, record its source and timestamp and label evidence obtained during that request so it is not silently mixed with pinned material.

Check authorization, robots rules, rate limits, and failure backoff. Validate redirects and limit outbound destinations to prevent server-side request forgery (SSRF). Distinguish withdrawals from temporary unavailability or missed fetches. Test permission changes, partial synchronization, duplicate URLs, deletion propagation, and read consistency across publication.

<a id="retrieval"></a>
## Retrieval and research

### 5. Follow Links for document navigation

Type B Publications already retain some HTML and Markdown link relationships. The current Agent can use Search, Read, and Find. Following links autonomously is a candidate feature. A model could find and read a product page, then follow links to T&C, a CIS, or an FAQ: `Search → Read → Follow Links → Read`. [Current Agent tools](System_Architecture_EN.md#research)

![Follow links from a product page to terms, CIS, or FAQ](images/Proposed_04_Follow_Links_EN.svg)

*Figure 4. Concept illustration showing how a query could find and read a product page, then inspect related documents through controlled links.*

Resolve candidate targets from relationships in the pinned Publication. Open them via a controlled tool that checks access and pins both the product page and destination versions. Give clear results for broken links, unpublished targets, and cross-KB or external links. The proposed tool scope excludes arbitrary file paths and websites.

Bound traversal by depth, number of expansions, and tool budget, and detect repeats and cycles. Test revisions, relative and duplicate links, stale targets, and access isolation. Follow Links could find more evidence. Q9-style questions would still require evaluating whether links cover the right material, whether the model reads it, and whether the answer covers every condition.

### 6. Vector and hybrid search

OpenSearch BM25 full-text search already handles exact identifiers, clause numbers, and original wording. Chinese text is also matched by adjacent character pairs, while dictionary segmentation and synonyms are not supported. Keep BM25 and evaluate vector recall for paraphrases, such as matching “leave a plan early” to “early termination of service.” A hybrid approach could merge candidates and ranking from both methods. Choose weights and merging rules from evaluations. [Current full-text retrieval](System_Architecture_EN.md#retrieval)

Compare designs that reuse OpenSearch capabilities already available in the deployment, along with current index declarations and publication. Track query and embedding inputs, model versions, Publications, and Generations. Candidates still need locations that Read and Find can verify. Embedding models and storage choices remain open.

Compare BM25, vector, and hybrid on jargon, identifiers, paraphrases, numbers, and qualifying terms. Measure precision after merging, latency, embedding costs, and rebuild costs. Verify permission before sending material to an external embedding service. Retain a fallback search method and the existing evidence checks.

### 7. Cross-KB retrieval and evidence synthesis

Current Query and Ask pin a Publication from one KB. A user comparing providers' plans, contracts, and policies may need several independent KBs in one question. Evaluate explicit selection by the caller, routing to authorized KBs, and parallel search over a bounded set. [Current Session binding](System_Architecture_EN.md#sessions)

Each participating KB keeps its own pinned Publication, Generation, and Session permissions. Evidence identifies its KB, version, and source location. Cross-KB ranking and synthesis can be designed separately. For example, present each provider's result first, then compare dates, applicable regions, currencies, and promotion conditions.

Test insufficient permissions, unavailable KBs, publication changes, same-name documents, and reopening citations. Show evidence gaps and applicability. Scores and offers from different dates are not directly comparable. Keep routing, caches, and logs isolated by KB and principal.

### 8. Better coverage, reasoning, and completeness for multi-document questions

The Agent already iterates over tools and verifies citation ownership. It can still miss a search, a read, or a subquestion. A Q9-style SIM-only example compares regular prices, promotion periods, allowances, and cancellation fees across plans. The repository's Q9 regression uses separate material and does not establish acceptance of this illustrative example. [Research Budgets and Answer Coverage](AGENT_BUDGETS_EN.md)

![Price, promotions, and data are covered, but cancellation terms are missing](images/Proposed_05_Evidence_Coverage_EN.svg)

*Figure 5. Concept illustration showing how to check evidence for each part of a question, using missing cancellation terms as the example.*

Break the question down by item and dimension, recording read evidence and unchecked items. Check main terms, exceptions, and dates. Distinguish confirmed facts, conflicting sources, points the material is silent about, and points for which evidence has not yet been found. Attach traceable citations to key conclusions. Keep evidence registration and validation in Python while the model focuses on investigation, reasoning, and wording.

Test missed pages, conflicts between versions, valid citations used with the wrong meaning, and incomplete answers despite available material. Assess actual coverage and completeness. More tokens and more elaborate structured output are comparison variables. Evaluate Follow Links, hybrid retrieval, and external runtimes on the same baseline to isolate their contributions.

### 9. Retrieval and answer quality evaluation

Program regressions already check isolation, publication, tool contracts, and citation boundaries. Quality evaluation also needs a fixed, reviewable set of material, questions, and expected evidence. Include precise single-document lookup, cross-page exceptions, cross-document comparisons, insufficient evidence, and conflicting sources. Record data versions, expected coverage, and acceptable differences in answers.

Measure candidate recall, coverage of evidence actually read, citation location and support, answer correctness and completeness, latency, usage, and cost. Automate location or field checks, and use human review for complex reasoning and meaning. Model grading can assist. Common data, questions, budgets, and run records allow comparison of BM25, hybrid search, Follow Links, and Agent configurations.

The benchmark should distinguish failed retrieval, omitted reading, missing reasoning, and lost detail during presentation. Keep reviewable records of material, annotation disputes, model variation, and cost accounting. Report program regressions and business quality targets separately.

<a id="integration"></a>
## Agent architecture and integration

### 10. Standardized MCP tools and retrieval APIs

Web and CLI are the main entry points. Queries already use Publication-bound Search, Read, and Find. Versioned MCP tools or retrieval APIs could expose these tools and a future validated Follow Links tool to authorized applications. For example, a support assistant could open controlled policy text and obtain a verifiable citation. [CLI query protocol](CLI_Command_Reference_EN.md#query)

Reuse QueryApplication's Session, version, and evidence semantics. Define inputs, outputs, pagination, errors, and compatibility. Default to read-only queries. A trusted local service issues and verifies KB, Session, and evidence identities and enforces authorization, deadlines, quotas, and budgets. Publication and deletion would require separate contracts and privileges if exposed later.

MCP addresses how external callers discover and invoke tools. Item 11 concerns which runtime drives the research. MCP can work with the in-house runtime. Test expired Sessions, fabricated references, unauthorized reads, cancellation, rate limits, and multiple clients.

### 11. Pluggable Agent runtime for external SDKs and Managed Agents

The current in-house runtime manages the multi-step loop, state, budgets, tool dispatch, and validation. An external Agent SDK could provide another orchestrator. A Managed Agent platform could also host some state and execution. Claude-related SDKs or managed offerings are examples to evaluate, with integration scope and behavior to be verified separately. Keep the in-house runtime as the current path and evaluation baseline. [Current research flow](System_Architecture_EN.md#research)

![Current runtime and possible external Agent integration](images/Proposed_06_Agent_Runtime_EN.svg)

*Figure 6. Concept illustration comparing the in-house runtime with an external option while keeping authorization, version pins, and evidence checks in the platform.*

Start with a small adapter exposing controlled tools through MCP or a retrieval API. Let the external runtime drive research and reasoning while the trusted local service pins versions, checks authorization, reads sources, and verifies references. Correlate external requests, returned tool results, and local execution. Identify which state and content would have to leave the host.

Run a small experiment using the same evaluation set. Compare coverage, latency, cost, and reproducibility. Assess privacy, fees, vendor dependence, observability, quotas, and recovery. Verify that local execution remains available after external failures. Integration alone does not guarantee a Q9 solution.

<a id="operations"></a>
## Performance, reliability, and enterprise use

### 12. Incremental indexing, parallel processing, and scale

Successful publication currently builds and verifies a complete index Generation. Publication and atomic HEAD switching preserve consistency with previous versions. A Session and lease can keep their old Generation pinned, and the active Publication survives a failed build. The current focus is small and midsize KBs. Before increasing scale, measure parsing, indexing, verification, and query time and resource use. [Publication mechanism](System_Architecture_EN.md#publish)

![Full rebuild of five documents compared with reuse of two unchanged documents](images/Proposed_07_Incremental_Index_EN.svg)

*Figure 7. Concept illustration showing three updated documents out of five. The incremental candidate reuses unchanged content while retaining pinned-version isolation.*

Evaluate reusing unchanged index content in a new candidate Generation, incremental build and verification, and parallel parsing and indexing. Measure queues, caching, and query concurrency. An incremental solution must protect indexes pinned by valid Sessions, independently validate the candidate, and then switch HEAD. Parallel work, retry, and resumption need observable progress and failure boundaries.

Measure real bottlenecks with reproducible representative KBs. Compare write amplification, recovery, peak concurrency, tail latency, and cost. Test partial writes, repeated retries, concurrent publication, and cache expiry before deciding which changes to adopt.

### 13. Safe cleanup of old versions and assets

Delete changes the searchable collection for a new Publication. To move the current collection, Compact creates a separate KB. Verify it before considering a maintenance Full Drop of the old KB. Per-document Prune currently provides read-only eligibility review. In-place Prune or garbage collection (GC) could reduce buildup of old Generations, versions, and assets within a KB. [Maintenance](KB_ADMIN_WORKFLOW_EN.md#compact) · [Historical cleanup review](CLI_Command_Reference_EN.md#诊断)

Build a protected reference set from current and protected Publications, active Sessions and leases, in-flight work, and other protected objects. Issue a reviewable dry-run plan. At execution, recheck the plan, assets, and index identities, record progress and receipts, and make retries safe. Arrange recovery sources before irreversible deletion.

Test shared assets, KB isolation, active queries, concurrent publication, partial deletion, and retries so referenced resources remain queryable. Recovery rehearsals should cover discrepancies between receipts and actual resources. Let business needs determine retention periods and cleanup criteria.

### 14. KB backup, recovery, and migration

The maintenance guide explains backup boundaries and checks. Compact copies the current collection. Backup scope can also include history, versions, and external sources. Migration, import/export, and recovery across machines need a design that preserves relationships among the Registry, originals, derived assets, Manifest, OpenSearch indexes, and Publication. [Backup and recovery boundaries](KB_ADMIN_WORKFLOW_EN.md#backup)

A versioned export package with a verification manifest could declare its consistency point, retained Publications, source and destination identities, and index restore or rebuild procedure. Restore in isolation, and verify integrity, binding, current Publication, and evidence before taking traffic. Type B also needs a plan for moving the external root and handling subsequent updates.

Test missing or damaged assets, partial recovery, different machine paths, changed cluster or index identities, Search/Read/Find after recovery, and a subsequent publication. Define the recoverable point and handoff conditions, rehearse regularly, and record results. Preview, backup guidance, and one successful copy do not establish recoverability.

### 15. Authentication, authorization, isolation, and auditing

The current deployment assumes trusted local users. The selected KB and pinned Publication constrain queries. Enterprises need to authenticate users and authorize by role and source scope. Evaluate role-based access control (RBAC) for Admin, Editor, and Reader, KB- or document-level access, and organization single sign-on (SSO). For example, support staff can read policies, editors can submit updates, and administrators can publish or dispose of content after approval. [Current deployment boundaries](System_Architecture_EN.md#deployment)

Enforce permissions in every server-side path, including catalog listings, Search, Read/Find, opening citations, Ask, and external Agent tools. Isolate cross-KB orchestration, caches, and Sessions by principal, permissions, and version. Record actor, decision, target, result, and time in protected audit logs, excluding sensitive text when unnecessary.

Test old Sessions and caches after revocation, unauthorized documents, forwarded citations, cross-KB reads, least privilege for service accounts, and tracing administrative actions. UI controls assist interaction; direct service requests must be constrained as well.

<a id="priorities"></a>
## Product direction and priorities

Today the project is a KB application with Web and CLI. A possible direction is a Knowledge Retrieval Platform whose authorized retrieval, version pinning, and evidence capabilities can be reused by other applications and Agents. API access or managed orchestration would depend on actual business, access control, and operating needs.

![Application and retrieval platform connected through a proposed API or MCP](images/Proposed_08_Platform_Positioning_EN.svg)

*Figure 8. Concept illustration distinguishing current query modes from proposed service interfaces, external Agent integration, and enterprise access controls.*

If ingestion and answer quality are the bottlenecks, evaluate Follow Links, Type D, document parsing and OCR, evidence quality, and evaluation benchmarks first. Compare hybrid retrieval, MCP and runtime integration, Type A, and cross-KB retrieval as needed. Scale, in-place cleanup, backup, and enterprise permissions should follow actual usage. Before enterprise deployment, implement access controls and test recovery that match the deployment scope. These suggestions help discuss dependencies and tradeoffs. Priorities and delivery dates remain open.
