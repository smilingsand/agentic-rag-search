# Agentic RAG Search System Architecture

[中文](System_Architecture_CN.md) | **English**

This guide explains how local material becomes a searchable, citable Publication, how updates preserve existing queries, and who controls model-assisted research. Start with the [Quick Start](../Quick_Start_EN.md) if you want to publish a KB and check the source text before reading the design.

| Topic | Where to read |
| --- | --- |
| Design tradeoffs and how components work together | [Goals](#goals) · [System layers](#layers) |
| How material is identified and stored | [Data model](#model) · [Storage](#storage) |
| How to ingest files and switch the current Publication | [Ingestion and parsing](#intake) · [Indexing and publication](#publish) |
| Why two readers can see different versions | [Publications and Sessions](#sessions) |
| How Search, Find, and Read differ | [Basic retrieval and source text](#retrieval) |
| How the model investigates and what a citation establishes | [Research](#research) · [Answers and evidence](#answers) · [Budgets and configuration](#budgets) |
| How to maintain, deploy, and troubleshoot | [KB lifecycle](#lifecycle) · [Deployment boundaries](#deployment) |
| Common terms and abbreviations | [Glossary](#glossary) |

<a id="goals"></a>
## 1. Design goals and tradeoffs

Imagine a company maintaining a local customer support KB. `service_hours.md` gives weekday service hours of 09:00–17:00. `refund_policy.md` describes standard conditions and deadlines. `terms/contract.md` covers contract exceptions. This is the **fictional architecture example** used throughout. Its files, figures, and rules illustrate the workflow.

The system addresses three questions. What should new readers see? Can they keep querying current material while an update is prepared? How can they trace a claim back to the version and passage it used?

- **Start from the current Publication.** The administrator submits an update. The system prepares a full candidate set and verifies and publishes it before new queries see it. Search and reading use the same Publication.
- **Keep traceable material.** The system retains captured originals and extracted text. A citation points to the actual version and lines consulted. The reader still decides whether the policy applies.
- **Keep Basic Query independent.** The program and full-text index handle keyword ranking, reading, and in-document Find. An optional language model decides what to inspect next and organizes an answer.

Publication is like replacing a complete service-desk handbook. Review the draft off to the side and put it in use once the whole edition is ready. Someone who already opened the previous edition can check the original pages while they are available. This requires retaining the corresponding text and index, with a tradeoff in storage and cleanup.

<a id="layers"></a>
## 2. System layers and responsibilities

![System architecture: management, query, and shared infrastructure](images/System_Architecture_EN.svg)

The query application uses a Publication-pinned Session to access the Registry, local assets, and OpenSearch. Research orchestration uses that Session and exchanges the question, tool results, and research output with the optional model service.

| Component | Responsibility |
| --- | --- |
| Web and query commands | Select one KB and expose Basic Query and source reading. Ask opens a separate query Session for each question |
| Management commands | Select and prepare files, build candidate indexes, check publication conditions, and handle changes and whole-KB maintenance |
| Registry | SQLite records KBs, document identities, versions, Publications, index bindings, and query leases |
| Local Asset Store | Stores captured originals, extracted text, and Manifests. Access uses controlled paths and digests |
| OpenSearch | Stores full-text index data and ranks candidates with BM25 for each Generation. The application reads source text |
| Research and presentation orchestration | Python coordinates model requests and controlled tools, and checks inputs, usage, tool scope, and citations |
| Optional model service | Receives the question and program-supplied information, proposes a tool call, or submits research or presentation text |

For a model request such as “Find ‘written agreement’ in this document,” Python performs the operation within the current KB and Publication. The model has no arbitrary filesystem, database, or OpenSearch access. The application checks tool names, identities, ranges, and returned results.

### The two supported query modes

The project overview compares keyword search, direct file upload to a model, fixed-pipeline RAG, and Agentic RAG to explain their use. The platform offers the two modes below. Direct file upload for model reading and standalone fixed-pipeline RAG are comparisons. Administrator file intake is part of publication.

- **Basic Query** needs no large language model (LLM). The reader uses Search, Find, and Read to verify the text.
- **Agentic Ask** requires a configured and enabled LLM. The model selects terms and tools, follows up using their results, and synthesizes evidence. Python runs the tools, limits access and usage, and validates citations. Check the text for accuracy and completeness.

Both use the same controlled tools on the selected KB's published material.

### Where the two workflows meet

The diagram above shows component interactions. This workflow starts with administrator submission or reader KB selection and shows where they meet on a Publication.

```mermaid
flowchart TB
    subgraph ADMIN["Management: publish files"]
        S["Select local sources"] --> P["Parse and prepare"]
        P --> I["Build candidate index"]
        I --> V["Verify and publish"]
    end
    subgraph QUERY["Query: use published material"]
        K["Select KB and open Session"] --> B["Basic Query"]
        K --> A["Agentic Ask"]
        B --> T["Search, Find, and Read"]
        A --> T
        T --> O["Return candidates, text, or cited answers"]
    end
    G["Shared Registry, Asset Store, and OpenSearch"]
    L["Optional language model"]
    C["Shared configuration, checks, limits, and diagnostics"]
    V --> G
    G --> K
    A <--> L
    C -.-> ADMIN
    C -.-> QUERY
```

Management switches the current Publication only after verification. Queries use the Session's pinned Publication and get matching candidates and text from the shared index and storage. Agentic Ask adds model use and research budgets.

<a id="model"></a>
## 3. Data model from KB to source line

### Identity, version, and content

A Knowledge Base (KB) has an ID and a display name, for example `support_demo` and “客服资料演示库” (Support Demo). Renaming it does not re-identify files. Selection by name needs a unique name. Commands and configurations can choose an exact ID.

A registered Document has a KB-scoped identity and a source locator. Type C standalone files use original filenames such as `contract.md`. Type B documents use paths relative to the bound root, such as `terms/contract.md`. Moving or renaming a file changes its locator and does not automatically preserve its identity. Identical filenames or contents do not merge documents across KBs.

A Document can have successive Document Versions. A version pins one registered original. A Processing Revision records the parser and settings used for one extraction and has its own revision ID. This keeps the original, extraction, and queryable text separately verifiable.

### Relationships

The diagram shows conceptual relationships. SQLite tables, foreign keys, and file paths have finer constraints.

```mermaid
flowchart LR
    K["Knowledge Base"] --> D["Document identity"]
    D --> V["Document Version"]
    V --> S["Original asset reference"]
    V --> R["Processing Revision"]
    R --> A["Derived text asset"]
    V --> U["Retrieval Unit"]
    R --> U
    U --> A
```

| Term | Recorded information | Support example |
| --- | --- | --- |
| Document | KB-scoped ID and source locator | The same identity tracks the service-hours document |
| Document Version | A captured original and information such as its SHA-256 digest | The 17:00 and 18:00 versions share a Document |
| Processing Revision | Extraction revision ID, parser, and settings digest | Markdown processing for the updated hours has its own revision |
| Asset / Asset Reference | Readable bytes plus KB ownership, asset ID, digest, and controlled location | The original and the derived Markdown each have a reference |
| Retrieval Unit | Version, Processing Revision, and reference to the indexed text | The default Type B/C workflow uses one whole-document unit per Document |

### Changes, Publications, and Sessions

```mermaid
flowchart LR
    C["ChangeSet"] --> P["Candidate Publication"]
    P --> M["Manifest"]
    M --> U["Selected versions and Retrieval Units"]
    I["Index Definition"] --> G["Index Generation"]
    M --> G
    H["Current Publication pointer"] --> P
    S["Query Sessions and leases"] --> P
```

HEAD points at the candidate only after verification. The query Session binds the Publication selected when it opens.

| Term | Purpose |
| --- | --- |
| ChangeSet | Records additions, updates, or deletions and the expected previous Publication. Tracks preparation and publication progress |
| Manifest | Pins Documents, Versions, Processing Revisions, assets, units, and Generation. Type B can also pin source roots and link snapshots |
| Index Definition | Constrains retrieval backend, strategy, and mapping contract |
| Index Generation | Physical index identity created for one complete candidate collection |
| Publication | Uses a Manifest to bind the document collection, Generation, and verification records |
| HEAD | Current Publication ID and pointer revision per KB. Empty KBs have no queryable current Publication |
| Session / Lease | The Session pins the KB, Publication, and Generation. The lease bounds access to that context |

Type B publication extracts supported HTML and Markdown links and resolves relationships against the source root and members of the Publication. For example, a policy link to `terms/contract.md` can be retained if the target matches a published member. External URLs, unpublished targets, and unsupported syntax do not yield queryable material. A recorded link does not mean the current Agent can follow it.

### How one service-hours document changes versions

Use KB ID `support_demo` and source locator `service_hours.md`. Let `doc_service_hours` stand for the **same logical document identity** in both Publications. The actual system generates identifiers. V1, V2, P1, and P2 are illustrative.

| Object | Publication P1 | Publication P2 |
| --- | --- | --- |
| Document identity | `doc_service_hours` | Same logical Document |
| Selected Version | V1, weekdays 09:00–17:00 | V2, weekdays 09:00–18:00 |
| Original asset | References the original captured for V1 | References the revised original captured for V2 |
| Processing Revision and text | Records V1 processing and references its derived Markdown | Records V2 processing and references its derived Markdown |
| Retrieval Unit | Links V1, its Processing Revision, and whole text | Links V2, its Processing Revision, and whole text |
| Unchanged `refund_policy.md` | Manifest includes its existing version and text | Manifest can reuse both, with the material indexed for P2 |

Identity is continuous for the service guide. A version and its asset references identify the bytes. The Manifest determines which version readers see. The program manages physical files and indexes, and a new index Generation leaves logical document IDs unchanged.

<a id="storage"></a>
## 4. Physical storage and the purpose of each copy

This shows the default local layout. Angle brackets mark placeholders for encoded IDs and digests; the program generates the actual names.

```text
kb/
  registry.sqlite3
  .r2a8-isolated
  kb_<编码后的库 ID>/
    sources/sha256/<摘要前两位>/<完整摘要>
    derived/markdown/<编码后的资产 ID>
    derived/manifest/<编码后的资产 ID>
    derived/_claims/<编码后的资产 ID>.json
    work/
output/
  debug/                         # 按配置与实际运行创建
```

`registry.sqlite3` stores relationships between material and Publications. `.r2a8-isolated` binds the root, namespace, and cluster UUID to help administrators avoid writes to an unintended index environment. Within a KB, captured originals can be reused by digest. Controlled references locate text and Manifests. The source directory is where material is prepared for submission; the program manages KB paths. Submit updates through management so text, index, and Publication records take effect together.

An OpenSearch entry contains KB, Publication, Generation, Document, Version, Processing Revision, and Retrieval Unit identifiers, plus the text asset digest and `text`. The index uses the text for retrieval. The application reads numbered lines from the local asset named by the Publication. Removing a file at its original path, editing the index, or changing Registry records manually can invalidate the associated identities and content.

`output/debug/` can hold platform metadata or separately enabled model captures. Diagnostics are for investigation. Keep KB backups separately. [Troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md)

<a id="intake"></a>
## 5. Ingestion, capture, and parsing

### Select the files

A new KB has an ID, name, and empty current state. The first Insert prepares files for a candidate. For Type C, specify standalone files. For Type B, provide a source root, choose whether to scan subdirectories, or specify exact files inside it. Roots and file paths can be absolute or relative to the working directory. Scanning defaults to one level. The program checks scope, types, and ambiguity. Later bound updates use the original root and registered relative paths.

For an update to `service_hours.md`, the program reads the intended file and calculates the **planned original digest**, identifying the exact previous Version in the current Publication. It registers a ChangeSet, captures a controlled copy, and verifies the bytes again. If the file changes between planning and capture, the batch cannot publish as planned. This distinguishes intended files from the bytes sent to the parser.

### Produce consistent readable text

| Format | Default processing | Reading considerations |
| --- | --- | --- |
| Markdown (`.md`) | Native text processing | Headings can guide navigation. Numbered lines refer to stored text |
| HTML (`.html`, Type B) | Extracts readable text from local HTML. `h1`–`h6` become Markdown headings, cells in a table row are separated by ` | `, and the charset declared by the page is used. A `title` inside `<head>` is left out; a saved page without a `<head>` tag keeps it as the first line. Supported links are processed as well | Does not run page scripts or fetch link targets. Merged cells are not reconstructed |
| Word (`.docx`) | Lightweight DOCX text extraction. Heading styles become Markdown headings, cells are separated by ` | `, and text inside content controls is included | Readable output can differ from Word layout or tables. Large text without a heading style is not treated as a heading |
| PDF (`.pdf`) | Docling reads the native text layer locally | No OCR. Page numbers, column order, tables, and images may not be preserved |

Default publication passes derived Markdown to the reading tools and full-text index. Parsing can fail if no usable text is available. For scanned PDFs, prepare searchable text and verify extraction. Check the original file when layout matters.

Only new or changed items need capture and parsing for ordinary Insert/Update. Other candidate items can reuse verified text. After an extraction upgrade, existing documents keep their earlier text until the file is submitted again with Update, even if its content is unchanged, or the KB is rebuilt with Compact. Delete selects document identities and versions to exclude without parsing the removed copies again. One document currently forms one whole-text Retrieval Unit. Readers can still navigate by line or heading.

<a id="publish"></a>
## 6. Build and publish a candidate index

![Candidate collection from change registration to verified publication](images/Publication_Flow_EN.svg)

Capture, parsing, preparation, indexing, verification, or a concurrent HEAD conflict leaves the candidate inactive. Only after verification and comparison does a transaction switch the current Publication.

1. **Assemble the candidate.** Combine retained material with prepared additions and updates and exclude Delete targets. Type B pins the root scope and confirmed relationships. Save the selected versions, assets, and target Generation. Build and verification use this Manifest.
2. **Build the full index.** Create a new physical index for the full candidate text, including unchanged documents. Default mapping is strict and indexes `text` using the standard analyzer and BM25. Its subfield `text.cjk` indexes the same text with OpenSearch's built-in `cjk` analyzer (index schema `s2`). An `s1` index published before the upgrade has only `text`. It remains searchable, and the next change to that KB moves it to `s2`. Writes are batched by document count and bytes. A single text that is too large is reported during preparation. An update can reuse unchanged text while indexing the full collection again.
3. **Verify and seal.** Check cluster, index identity, mappings, and visible documents. After writing, refresh and read back the index and verify write protection. Compare expected and visible content and save evidence for publication. Write blocks help prevent intervening writes. The administrator still protects the service and underlying files.
4. **Compare and switch HEAD.** Check the ChangeSet baseline and verification evidence. Only when the previous pointer matches does a SQLite transaction update the pointer and collection. Compare-and-swap (CAS) prevents an outdated baseline from overwriting a completed publication.

### Fingerprint the bytes

SHA-256 reads every byte and calculates a 256-bit digest, usually written as 64 hexadecimal characters. Identical bytes yield the same digest. Changing a character, encoding, or final newline normally changes it.

UTF-8 text `abc` contains only hexadecimal bytes `61 62 63`, **without a newline or byte-order mark**. Its SHA-256 is:

```text
ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad
```

The program records the expected digest during preparation and recalculates it when reading originals or text. A match checks byte-level consistency. SHA-256 does not encrypt the text or establish that a refund policy is genuine. If an attacker controls both expected digests and assets, comparison alone cannot reveal substitution. The trusted local administrator protects configuration, Registry, storage, and indexes.

### What the program verifies

| Check | What it establishes |
| --- | --- |
| SHA-256 for originals and text | Each matches its registered bytes. Original and text are checked separately |
| Processing configuration fingerprint | Extraction used the settings recorded in preparation |
| Manifest and unit-set digests | Publication description and included Retrieval Units match the prepared set |
| Index readback and mapping and settings digests | Visible documents and mappings match the candidate |
| Cluster UUID and physical index UUID | Service and index identities match trusted records. Content has separate checks |
| Target KB, namespace, and HEAD revision | Ownership, scope, and whether publication still uses the same baseline |

A failed attempt leaves its candidate inactive and does not switch HEAD. A concurrent successful operation can have switched HEAD. If the first publication fails and none succeeds, the empty KB still has no current Publication. An existing Publication remains queryable while its resources remain healthy and verifiable.

A failed batch is closed automatically and releases the file names it held, so the corrected files can be submitted again. A process that was killed cannot do this itself. Use `kb_admin cancel` in that case. Neither changes the current Publication, but candidate indexes or assets can remain. Check state, inventory, and failure stage before deciding what to do. Default one-command management provides no user-facing promise of staged recovery. [Query Validation Boundaries](QUERY_VALIDATION_BOUNDARY_EN.md)

<a id="sessions"></a>
## 7. Which version a query uses

Suppose the example KB begins with Publication 1. Reader A opens it, then the administrator changes closing time from 17:00 to 18:00. Refund rules stay the same. Once Publication 2 passes checks, reader B opens a query.

```mermaid
flowchart LR
    A["A: Session opened before switch"] --> P1["Publication 1"]
    H["Current HEAD after switch"] --> P2["Publication 2"]
    B["B: Session opened after switch"] --> P2
    P1 --> T1["Hours: until 17:00"]
    P2 --> T2["Hours: until 18:00"]
    P1 --> R["Same refund policy version"]
    P2 --> R
```

Reader A can verify earlier citations while the lease is valid and the old Publication and accessed resources still pass checks. A normal HEAD switch neither revokes the old Session nor makes it read the new Publication. Reader B opens Publication 2 by default. Reader A can close and reopen to use it. Expiry, revocation, maintenance admission closure, or failed resource checks can block the old Session. Pinned configuration for a historical Publication cannot open a new historical Session.

A Session pins source context. It does not automatically carry a previous chat question into a new Ask or provide user-facing historical search. Interactive CLI leases default to 3600 seconds and allow 1–3600. Web Basic Query also defaults to 3600 seconds and keeps candidates and pagination in its view state.

### Verification at different stages

| When | Scope |
| --- | --- |
| Build and publication | Candidate assets, complete membership, Generation, and index evidence, followed by HEAD comparison |
| Session opening | Pins the current Publication and verifies records against sealed evidence. Resolving the current Publication through standard KB selection also runs a full verification |
| Individual Search / Read / Find | Checks active Session and scope. An operation records Session state once at the start and once at the end; the checks in between only read. Expiry, closing, or disabling takes effect at the next check. Search checks the pinned index and hit ownership. Read/Find check accessed assets, versions, and source positions |

A successful read confirms those checks for that operation. It does not provide an inventory of untouched files or the whole cluster.

<a id="retrieval"></a>
## 8. Basic retrieval and source text

### Search for candidates worth opening

BM25 ranks keyword relevance using term occurrences, how common terms are in the collection, and document length. The default OpenSearch `standard` analyzer tokenizes text for matching. Queries match analyzed terms across the full document. The standard analyzer splits Chinese into single characters, while the `cjk` subfield matches pairs of adjacent characters. The two scores are added, so documents containing the consecutive wording rank higher. Language and analysis rules still affect results. There is no dictionary segmentation or synonym expansion. Similar Chinese expressions such as `退费时限` and `退款期限` (refund deadline) can return different candidates. If something is missing, try the wording used in the text.

Consider `退款期限` as an illustrative query. Actual candidates and ranking depend on terms and the current collection.

| Fictional document | Possible match |
| --- | --- |
| `refund_policy.md` | Discusses refunds and filing deadlines repeatedly and may rank high |
| `terms/contract.md` | Mentions refunds but uses “special agreement” or “filing period” for exceptions. It may rank lower or require other terms |
| `service_hours.md` | Focuses on support hours and usually lacks the search terms |

The BM25 score expresses relative relevance within this search. It does not identify the applicable contract, confirm an exact phrase, or establish a business conclusion. Read the candidates to verify figures, conditions, and exceptions.

Default Query searches `text` and its `cjk` subfield in a published whole-document index, or only `text` in an older `s1` index. Search returns identity, ranking, and other locating information. Read text through the reading tools. Search terms must be nonempty and at most 1000 characters. `top_k` defaults to 5 and allows 1–20. Documents beyond this bound may still contain relevant material. Try terms closer to their wording.

### From whole-document hits to a verifiable passage

![Whole-document retrieval unit and bounded reading](images/Document_Retrieval_Unit_EN.svg)

Find locates literal matches and returns them with context. Read can select lines or a heading and return text or heading navigation. Outputs are bounded and supplied to the model as needed during Ask.

Users can select a candidate and continue reading. CLI also accepts a reading range. During Ask, the Agent selects a starting line, range, or heading based on what it has. The program enforces line, character, and version bounds and returns continuation data when needed. Whether a passage supports a conclusion depends on the question and text. Short documents can fit a full-mode call. A single page or match context only delivers that portion to the model.

### Find a literal term within one document

Select a document, then enter a single-line literal term such as `书面约定` (written agreement) or `17:00`. Find returns matches, lines, columns, and surrounding text. It is case-insensitive by default and useful for checking exact wording, numbers, or fragments. Synonyms, terms split across lines, and text inside images may require other terms or reading the surrounding text.

General Find accepts up to 500 characters, defaults to 20 matches and 3 context lines, and allows up to 10 context lines. Web defaults to 5 matches per page and 2 context lines. Text output limits can reduce the actual result. Use a continuation cursor if more matches remain. It binds document, text digest, term, case setting, and match offset. Keep the same Publication and query conditions. Web retains the cursor; CLI takes it from the preceding response.

### Read text or navigate by heading

| Mode | Purpose and limits |
| --- | --- |
| Lines (`lines`) | Reads from a starting line through an end line, end of document, or output limit. Useful around a Find match |
| Overview (`overview`) | Lists recognized headings and locations with pagination and optional heading-term filtering. Headings help navigate |
| Section (`section`) | Uses an identifier from the same version to read a section. Follow the continuation in lines mode if it exceeds the limit |
| Full (`full`) | Useful for short documents, subject to the same per-call limit. An interactive request can fail on oversize output. Use returned pagination where available or switch to lines mode |

CLI lines mode starts at 1. General tools allow at most 100 lines and 12,000 characters per call, or 50 headings in an overview. Web requests 20 lines when opening a result and offers Continue reading. The Agent can request a short range, a section, or another page. The application checks and limits each request according to configuration. Lines, headings, and continuation positions divide the text. The program does not infer how much text a claim needs.

Read `continuation` specifies the next range and version. A paged line or section read resumes after the previous end line. Overview resumes at the next heading offset. The CLI reuses the returned request and adds `action=read`; Web manages it for the current candidate. Tool and citation line numbers refer to extracted text. Check the original PDF for page numbers.

[User Guide](User_Manual_EN.md) · [CLI Reference](CLI_Command_Reference_EN.md)

<a id="research"></a>
## 9. How the model investigates a question

```mermaid
flowchart LR
    Q["Question and pinned KB"] --> M["Model chooses next step"]
    M --> X{"Continue researching?"}
    X -->|"Request tools"| P["Python validates and runs tools"]
    P --> T["Search, Read, or Find"]
    T --> M
    T --> E["Register eligible text as evidence"]
    X -->|"Submit research"| V["Check structure and citations"]
    E --> V
    V --> O["Return answer, abstention, or failure"]
```

Published Ask exposes three tools. `search_documents` finds candidates, `read_document` opens text, and `find_in_document` locates terms. Requests stay within the pinned KB and Publication. The Agent has no Follow Links tool, including for Type B. It can search for another document, but cannot use a link to access an external page or arbitrary local path.

### Example investigation of a refund question

This **hypothetical walkthrough** shows what each step can produce. Text and line numbers are fictional. Actual calls, ranking, and ranges vary by run.

**Question:** “How many days do I have to request a refund? What if the signed contract sets a different period?”

1. **Search for candidates.** Search for `退款期限` (refund deadline) and suppose `refund_policy.md` appears. The hit tells the model what to open. The actual rule is in the text.
2. **Read the general rule.** Suppose lines 12–14 say that refund requests must be made within 14 days of purchase, require proof of order, and require consulting a signed contract when it sets a different deadline. The standard rule is established, but the exception still needs confirmation.
3. **Revise the search, then Find.** Search for `特别约定 申请时限` (special agreement and filing period) and suppose it finds `terms/contract.md`. Find `明确约定` (explicitly specified) on line 28, then Read lines 28–29 for the applicable conditions.
4. **Verify the exception and submit research.** Suppose line 28 says to apply the signed contract's explicit deadline and line 29 says to apply the general policy when the contract sets none. The model can report the standard and exception separately with both sources.

Assume the two Read passages were delivered and eligible for the evidence ledger. Search candidates, navigation headings, and content read internally but never delivered cannot serve as citations. Find can provide evidence when it delivers eligible text.

**Illustrative conclusion:** Normally request a refund within 14 days of purchase and provide proof of order [1]. If a signed contract explicitly sets a deadline, use that deadline [2].

- [1] `refund_policy.md`, lines 12–14.
- [2] `terms/contract.md`, lines 28–29.

The model may take a different route, miss the contract, or exhaust its budget. If it can verify only the standard policy, it can explain what it found and which exception remains unchecked. Outcomes include partial coverage, insufficient evidence, or a failure when run conditions are not met.

### What enters the evidence ledger

The Evidence Ledger registers citable text that passed scope, source, and delivery checks for the run. Search hits and overview headings can guide the next read. Eligible Read/Find text and locations delivered to the model can be registered. Text seen only by internal code is unavailable as model citation evidence.

On submission, the program checks that citations point to eligible ledger entries. Before delivery it rereads the lines and checks document and version references and text digests. A citation links source, location, and content. Even with two valid references, an answer can present an exception as a general rule or omit proof of order. Compare applicability, effective dates, and exceptions against the source before acting.

<a id="answers"></a>
## 10. Research results, presentation modes, and output

Agentic Ask uses `semantic-lite-v1` to constrain the research structure submitted by the model. The application checks structure, evidence references, and scope, then prepares the public answer. Structured and User are presentation modes within Ask.

| Mode | How the answer is produced |
| --- | --- |
| `structured` | Program renders accepted research and citations in a fixed format without an additional presentation request. In public JSON, the answer remains a text field alongside source information |
| `user` | When eligible verified evidence exists and budget permits, make one tool-free request to organize the wording. The model sees checked conclusions and their conditions, uncertainty, and evidence. The application checks returned citation IDs. Presentation failures usually fall back to the program's answer. Unverifiable usage, overall budget overruns, or Session expiry can fail the whole Ask |

These **illustrative phrasings** use the same two citations as the [refund example](#research). Actual output varies.

- **Structured** lists the two judgments separately. `Standard rule: request within 14 days of purchase and provide proof of order [1]`. `Contract exception: apply the deadline explicitly set by the signed contract [2]`.
- **User** can present them together: “Normally submit your refund request within 14 days of purchase and provide proof of order [1]. If a signed contract explicitly sets a different deadline, follow the contract [2].”

CLI `--output text` is human-readable. `--output json` carries machine-readable status, sources, and usage. Output format and answer mode are separate. Web presents a subset including the answer, source titles, and line numbers. Selecting a citation expands the passage that was read.

| Status or field | Meaning |
| --- | --- |
| `reference_validity` | Application check of citation validity for this run |
| `source_coverage` | Clues about which sources were read and where evidence may still be missing |
| `answer_semantics_verified=false`, `coverage_verified=false` | Current public output does not independently verify meaning or coverage. Interpret verified citations in context |
| `PARTIAL` / `UNKNOWN` | The answer may cover only part of the question, or it may have no valid coverage status. Check other coverage notices yourself as well |
| Completed with `abstained` | The program may have accepted an insufficient-evidence result. Completion describes the workflow |
| `failed` | Configuration, access, protocol, or budget checks failed. A failure code, stop reason, or diagnostic ID may be available |

<a id="budgets"></a>
## 11. Research budgets, model configuration, and diagnostics

### How budgets limit a run

Budgets independently limit research rounds, model requests, tool calls, context characters, cumulative tokens, and elapsed time. Tokens measure model input and output. Reintroducing a passage in a later request can increase both that input and cumulative usage. The program estimates whether another request and required closing can fit, so it may stop before a counter is exhausted.

The following baseline uses the supplied active `configs/agent.yaml`. Program defaults apply when fields are omitted and can differ from deployed values.

| Research and presentation setting | Baseline in supplied YAML | Program default |
| --- | --- | --- |
| Research rounds / model attempts / tool calls | 10 / 12 / 16 | 10 / 12 / 16 |
| Research time / context character limit | 600 seconds / 64,000 characters | 120 seconds / 120,000 characters |
| Output per research request | 2,048 tokens | 1,024 tokens |
| Cumulative research / cumulative run | 30,000 / 50,000 tokens | Both unset by default |
| Presentation output / input / timeout | 2,048 tokens / 64,000 characters / 30 seconds | Same |

The configured tiers raise research rounds, model attempts, tool calls, cumulative research, and cumulative run in that order to `12 / 15 / 20 / 36,000 / 56,000` and `14 / 18 / 24 / 42,000 / 62,000`. These are **cumulative limits for the run**. Extension depends on the run state, estimates, and time remaining. The configuration reserves 4,096 tokens for the answer and 512 output tokens for closing. Extension also requires at least 30 seconds remaining and does not extend research time.

Research totals include closing. Run totals include research and presentation. The model API request timeout defaults to 60 seconds and can be shortened by stage limits. A research request that fails with 429, 502, 503, or a connection failure is retried at most once. The retry counts against model attempts and elapsed time. Timeouts are not retried, to avoid paying twice. Unknown usage remains unknown, and budgets and estimates cannot stand in for the provider's bill. [Research Budgets and Answer Coverage](AGENT_BUDGETS_EN.md)

### Configuration and sensitive data

- Root `.env` sets the default OpenSearch address and verified cluster UUID. Same-named process variables take precedence. The configuration directory describes trusted catalogs and query configuration for administrators.
- Published Ask uses `configs/llm.config.toml` for an OpenAI Chat Completions-compatible service, with credentials from `LLM_API_KEY`. Browser requests cannot select the endpoint or key. Check the endpoint, sharing permissions, and costs before enabling the model. Questions, passages, and research can leave the host.
- Platform `DEBUG` controls local metadata. The TOML `capture_requests`, `capture_responses`, and `capture_validation_errors` switches control model captures independently. Capture checks local directory protections before running. Limit retention and sharing because files can contain questions, source text, and responses.

A new Ask loads model configuration and research budgets. When troubleshooting environment changes, restart Web or open a new CLI process and reselect the KB. [Configuration](../configs/README_EN.md) · [Troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md)

<a id="lifecycle"></a>
## 12. Routine maintenance and whole-KB disposal

```mermaid
flowchart LR
    N["New: empty KB"] --> I["First Insert and publish"]
    I --> A["Current Publication"]
    A --> U["Insert, update, or logically delete"]
    U -->|"Publish after verification"| A
    A --> C["Optional Compact: separate new KB"]
    A --> D["Separate Drop preview and review"]
    D -->|"Maintenance conditions met"| X["Dispose of target KB"]
```

### Maintain the current collection by document

- **New** creates an empty KB. The first Publication makes a current collection available to queries.
- **Insert** adds material. **Update** finds the current member by its registered filename or root-relative path and processes the prepared revision. Both change new query results only after successful publication.
- **Delete** removes selected documents from the next searchable collection. This is logical deletion. Older Publications and assets may remain protected by references. Default deletion keeps at least one current document. Preview matching names and paths if uncertain.

After updating hours, check that a new Publication was activated and the inventory still includes the refund policy. Reopen the query and read the source using `18:00` to distinguish versions. On publication failure, check current status to learn what new Sessions will see.

### What Compact and Full Drop do

Older Publications can still reference indexes and originals after updates. A source KB might have P1, P2, and P3, with current queries using P3 and prior resources still occupying space. To move current material to a separate KB, use Compact to copy the verified P3 collection and index and publish it under a **new KB ID**.

```mermaid
flowchart LR
    subgraph SOURCE["Source KB retains its Publications"]
        P1["P1: historical"] --> P2["P2: historical"]
        P2 --> P3["P3: current"]
    end
    subgraph TARGET["Target KB with independent ID"]
        PNEW["P′: current documents from P3 only"]
    end
    P3 -->|"Copy current collection"| PNEW
```

The new KB contains the selected current documents and leaves old Publication history in the source. Type B copies captured and verified originals and text and recreates the target's root and link bindings. Later submissions use the original source root. Type C copies verified originals to a workspace and reparses them during ingestion. Critical steps check for changes to the source Publication.

Compact preserves the source documents and indexes. Space can temporarily increase while both KBs coexist. To reclaim space, independently check the new KB's inventory, actual search, and business entry points. Then an authorized administrator can assess disposal of the source. Space is recovered only for resources successfully removed by Full Drop. Leases, unfinished work, and resource validation can affect disposal. Compact is optional migration. Plan backups and restores that preserve history separately.

Full Drop targets an entire KB. Preview and review the KB, leases and unfinished work, index identities, and local assets in a maintenance window with related queries and writes stopped. Ownership records constrain cleanup. External original roots are retained. SQLite, local assets, and OpenSearch are separate systems, so cleanup can be partial. Keep the receipt on `partial`, then check conditions and retry the same disposal under the maintenance procedure.

Per-document historical cleanup currently has read-only Prune Review for references and other blockers. It has no physical cleanup executor. Routine updates do not require Compact. [Knowledge Base Maintenance](KB_ADMIN_WORKFLOW_EN.md)

<a id="deployment"></a>
## 13. Deployment boundaries, troubleshooting, and future work

### Current deployment

Web uses loopback and one worker and limits cross-origin requests. Management and queries use bound local SQLite, assets, and OpenSearch. A KB ID constrains query scope. The application assumes a trusted local administrator. Enterprise identity, cross-department authorization, and enterprise multi-tenancy are outside the current deployment. Default OpenSearch needs a verified isolated instance, cluster UUID, and functional index APIs. Web liveness does not check model or OpenSearch dependencies.

The model is optional. CLI `healthcheck` checks only OpenSearch reachability. [Installation overview](../README.md#start) · [Local setup](../Quick_Start_EN.md)

### Locate failures by layer

| Symptom | Check first | What the user may see |
| --- | --- | --- |
| New KB is not visible | First publication and catalog binding | Empty KB has no discoverable Publication |
| KB is visible but opening or search fails | Session, cluster UUID, physical index, and write protection | Unverifiable query context is refused |
| Document exists but source text is incomplete | Original format, extracted text, and tool bounds | Scanned PDFs, complex layouts, or very long lines can limit extraction or reading |
| Management fails | Failure stage, prepared records, index evidence, and current status | Check the candidate and current Publication separately |
| Basic Query works but Ask fails or misses items | Model configuration, usage, candidates, and passages read | Abstention, presentation fallback, partial coverage, or failure |

### Current tradeoffs and future directions

A full index Generation enables publication of one complete collection and lets earlier Sessions retain their original view. Many publications or large collections need time and space for full writes, verification, older indexes, and assets. Model research uses more requests and time than Basic Query. Candidates, reading limits, and budgets can affect multi-document coverage. Check each condition against the sources.

Saved local sites work as Type B. Online crawling and automatic synchronization are future features. Long documents can be navigated when reading, while chapter-level indexing and retrieval remain future work. Vector and hybrid retrieval, cross-KB queries, enterprise access control, and automatic historical reclamation also require design and verification. Backup and recovery depend on matching Registry, asset, and sealed index identities. Verify consistency and recovery in the actual deployment.

<a id="glossary"></a>
## Glossary

| Term | Meaning |
| --- | --- |
| LLM | Optional large language model that chooses research steps and organizes results |
| BM25 | Term-matching method for ranking search candidates |
| Token | Unit of model input and output size |
| SHA-256 | Algorithm that fingerprints bytes for consistency checks |
| UUID | Identifier of a cluster or physical index |
| Registry | Local SQLite record of KBs, versions, Publications, and query leases |
| Manifest | Versions, assets, Retrieval Units, and Generation selected for a Publication |
| Publication | Snapshot binding a document collection, text, and verified index |
| Generation | Specific index and identity built for one candidate collection |
| HEAD | Current Publication ID and revision used by default in new queries |
| Session | Pinned KB and Publication context for a query |
| Lease | Expiration and state that govern Session access |
| CAS | Compare-and-swap checks that the old pointer matches before setting a new one |

[Documentation](README.md)
