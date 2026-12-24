# Query Validation Boundaries

[中文](QUERY_VALIDATION_BOUNDARY_CN.md) | **English**

Suppose someone asks how long a customer has to request a refund under a contract. An answer can sound plausible while citing a contract with the same name in a different KB or attributing an older clause to the current version. The application limits what a query can access and checks that citations refer to actual text it delivered. Readers still need to decide whether that text is trustworthy and applicable and whether the answer accounts for conditions and exceptions.

## Follow the checks through a query

| Step | What the program checks | What it means for you |
| --- | --- | --- |
| Select a Knowledge Base (KB) | Matches the ID or display name using a trusted catalog. With an administrator's explicit `--config`, uses the designated Registry, asset root, and Publication identity | The same filename can appear in different KBs. Tool parameters cannot switch KBs or request arbitrary server files |
| Open a Session | Pins the Publication and its index Generation. A lease records whether the Session is still valid | An update leaves this Session on the same version. Open a new Session to see the update |
| Search → Read / Find | Search identifies candidates; Read opens extracted text; Find locates a literal term within a document. You can Read or Find directly with a valid document ID | A hit may lack the answer. Read the context, subsequent pages, and source |
| Register evidence, validate citations, and display the answer | Ask registers evidence from trusted text actually delivered and checks that citations match it | Citations identify text consulted in this run. Review interpretation, applicability, and coverage separately |

Basic Query checks KB selection, the pinned Session, and tool operations, leaving source review to you. Agentic Ask uses the same retrieval scope and also checks model tool requests, research results, and answer citations.

## At publication time

Candidate preparation checks the Registry, Publication Manifest, and assets. Index sealing and a separate Publish operation check the complete index contents as well, including the actual cluster and index UUIDs, mappings, settings, aliases, and write protection, and record sealing evidence. A conditional update in SQLite changes the current Publication pointer (HEAD) only if its previous state still matches, so it cannot overwrite a concurrent change to HEAD. The final index check does not hold the Registry, so writes to other KBs can continue. The sealing evidence is compared again before the switch, and Publish is rejected if it changed in the meantime. Verification observes the system at the time of the check. There is no single atomic lock across the entire verification window for SQLite, local files, and OpenSearch.

Overwriting a source contract directly does not publish a new version. Use Update and complete publication so new Sessions see matching versions, text, and search indexes. After Delete is published, removed documents should be absent from new Sessions. Valid older Sessions use their originally pinned Publication while its resources pass verification. [Knowledge Base Maintenance](KB_ADMIN_WORKFLOW_EN.md)

## When opening a Session and using tools

A stable catalog configuration resolves the current ACTIVE Publication to exact pins and explicitly performs a full Publication audit. An administrator can also supply complete pins in query configuration and open a Session after verification. That route checks the pinned identity and Session admission. The two opening paths have different scopes, and ordinary tool calls have their own checks.

| Where | What is checked |
| --- | --- |
| Session admission and tool operations | KB identity, the relationship between the pinned Manifest and Registry, sealing evidence, and the lease. Each operation records the Session state once at its start and once at its end; checks in between only read it. Closing, expiry, or invalidation takes effect at the next check, after which the Session must be reopened. Ask checks the Session before creating a model client |
| Search | Identity, mappings, settings, aliases, and write protection of the pinned physical index. Hits must belong to its Publication Manifest. Zero hits is a normal result |
| Read / Find | Locates the document within the Publication, verifies the managed original and derived text fingerprints (SHA-256), and checks text ranges, references, or pagination identity. Line numbers refer to the derived text |

Users can supply terms, valid document IDs, line ranges, and continuation data returned by tools. The application resolves original locations through the Publication Manifest. It stores source locations separately from document identity and constrains file and directory reads to the registered KB and asset paths. Arbitrary absolute paths, data from another KB, and model-supplied versions or citations grant no access by themselves.

## Evidence and history

For Ask, the program binds each actual tool call and delivery to a private, one-use receipt. The evidence ledger accepts locatable text delivered by trusted Read or Find operations. It checks source, version, text fingerprint, and line range, and deduplicates repeated regions. Search hits, Read overviews, and empty Find results do not automatically become facts. Fabricated or replayed tool results and invented evidence IDs cannot pass evidence registration or citation validation.

Research closing checks the lease, evidence identities, and citation relationships using receipts verified during the query. Before returning the answer, Ask **rereads the passages it will cite** and checks their identities and text fingerprints. It checks them again after User presentation to catch Session expiry or changed assets while presentation was running. If a file is altered out of band, an earlier receipt still records what was delivered then. A later read or citation recheck encountering a changed asset should fail. These checks do not sweep all uncited text.

Lite, the current research output protocol, requires an accepted structure and citations to registered evidence. Structured presents verified research directly. User presentation receives accepted conclusions and citations, runs without tools, and checks citation IDs and output format. When presentation validation fails, eligible results can fall back to the program's fixed output. Review natural-language interpretation and coverage yourself. CLI currently reports `answer_semantics_verified=false` and `coverage_verified=false`. [Research budgets and answer status](AGENT_BUDGETS_EN.md#如何读回答状态)

## What these checks look like

| Situation | Typical result | What to do |
| --- | --- | --- |
| Pass a `document_id` from KB A to KB B, where the Publication does not contain it | Document unavailable, for example `DOCUMENT_NOT_FOUND` | Search again in the target KB. An ID cannot bypass the selected Publication |
| Pass a reference or continuation from an older Session to the new one | A mismatched version or Session is rejected, for example `DOCUMENT_VERSION_CHANGED`. An expired lease may make the query unavailable | Start with Search or a first Read in the target Session |
| Give Search invalid parameters, or resume Find with a cursor for a different term | Operation rejected, for example `INVALID_TOP_K`, `INVALID_SEARCH_QUERY`, or `INVALID_FIND_REQUEST` | Correct the parameters. Start a new Find after changing the term |
| During Ask, the model requests something invalid, such as a line that does not exist, and then corrects it | The invalid request is rejected and yields no evidence. The answer is still returned when all its citations pass verification, and CLI JSON lists these requests in `recovered_tool_errors`. Integrity, version, and access errors still fail the whole run | No action needed. Check citations as usual |
| Edit registered text or an original directly | Access can report `DOCUMENT_INTEGRITY_FAILED`, or checks may block opening the Session | Stop using the citation and have the administrator check the Publication and assets |
| The model cites fabricated or unregistered evidence | It cannot be accepted as a valid citation. Invalid Research output can produce `AGENT_RUN_REJECTED`. An invalid User presentation can fall back when allowed | Record the failure stage and diagnostic ID and check what text was actually read |
| The material is insufficient and the model abstains under the protocol | May return `completed` with `abstained=true`, a normal completion distinct from a validation rejection | Use Basic Query to check whether the Publication includes the required files and clauses |

Failure codes depend on the layer that rejected the request and the entry point. Interactive CLI limits the size of each JSON line and accepts only allowed actions and fields. Search, Read, and Find each check their input and ranges. [CLI parameters and errors](CLI_Command_Reference_EN.md#query) · [Session and tool troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md)

## Pinned Publications and citation review

Explicit query configuration supplies the KB, Publication, and Generation IDs, the Registry, and the asset root. A new Session must still match the current HEAD. Older Sessions can continue while their leases and referenced resources are valid. [KB catalog and query targets](Configuration_Guide_EN.md#query)

Record the citation ID, filename, and line range. Open that Publication's text and read the surrounding conditions. If the KB has been updated, verify the version first and ask an administrator to check the earlier source if needed. A valid citation establishes the link to verified material. The source may still be wrong, an answer may omit part of the question, and its reasoning or wording may misinterpret the text.

### Deployment and integrity limits

Each tool checks the identity and content in scope for its operation. Out-of-band changes to unrelated files or index text outside the hit set may remain undetected until those items are accessed or a full audit runs. Edits made and reverted between checks may leave no detectable difference. Avoid concurrent out-of-band changes during publication. A privileged local administrator can disable index write protection. The deployment still depends on operating system and OpenSearch access controls. Application prefixes and index write protection are not access control lists.

The current deployment assumes a trusted local administrator and constrains each query to the selected KB and Publication. Enterprise authentication, user-level document authorization, and tenant isolation are outside this scope. Verify permission to send questions and passages to the configured model service. [System Architecture](System_Architecture_EN.md)

### Implementation references

- Opening a query and admitting a Session. [Query entry point](../src/agentic_rag/query_cli.py) · [Sessions and leases](../src/agentic_rag/sessions/service.py)
- Publication and source-asset verification. [Publication verification](../src/agentic_rag/publication/service.py) · [Reading published content](../src/agentic_rag/repository/published.py)
- Evidence registration and final citations. [Evidence ledger](../src/agentic_rag/agent/evidence_ledger.py) · [Citation rechecks](../src/agentic_rag/research.py)
