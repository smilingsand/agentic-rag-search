# Knowledge Base Maintenance

[中文](KB_ADMIN_WORKFLOW_CN.md) | **English**

This guide is for administrators maintaining local KBs. Section 1 describes the supported source types. First follow the [Quick Start](../Quick_Start_EN.md) and verify the project, OpenSearch base address, cluster UUID, and Registry binding. [CLI options](CLI_Command_Reference_EN.md)

[Plan](#plan) · [Create and publish](#publish) · [Update](#update) · [Delete documents](#delete-selected-documents) · [Compact](#compact) · [Full Drop](#drop) · [Backup and recovery](#backup)

![KB lifecycle, with optional Compact and Full Drop](images/KB_Lifecycle_EN.svg)


<a id="开始前"></a>
<a id="plan"></a>
## 1. Confirm the source material and target

Classify material by its organization and how people need to look it up. The same file extension can appear in different categories. [Source types](../README.md#sources)

| Type | Current support and scope |
| --- | --- |
| A · Online websites | Automated crawling and scheduled synchronization are future directions. Ingest a saved local copy as Type B |
| B · Local website or organized directory | Preserves paths relative to the source root and can record supported links that resolve within the Publication |
| C · Standalone documents | Select and update current documents by their original filenames |
| D · Long-form documents | Evaluate current PDF/DOCX text extraction and reading first. Dedicated chapter indexing and retrieval are future directions |

This guide covers maintenance of Type B and C material.

The examples use the hand-created `source_data/kb_c_sample/` and `source_data/kb_b_sample/` directories from the Quick Start. Paths, KB IDs, and contents are illustrative. Before operating on a real KB, substitute the authorized target. Run the commands at the project root.

```powershell
$python = (Resolve-Path -LiteralPath './.venv/Scripts/python.exe').Path
& $python -B -m agentic_rag.kb_admin list
```

| Verify | Why |
| --- | --- |
| Project, storage root, cluster UUID, and namespace | Keep writes directed to the correct local environment |
| KB ID and display name | The ID identifies the administrative target. The display name can change and can be shared |
| Current Publication ID, HEAD revision, and inventory | Establish a baseline for the change |
| Source files and intended change | Decide whether to insert, update, or remove documents from the searchable collection |
| Who still uses the KB and when to operate | Normal publication preserves valid older Sessions. Schedule a separate downtime window for whole-KB disposal |

Type C selects current documents by their original filenames. Files of the same name in different directories cannot automatically be distinguished as separate Type C inputs. Type B binds a local source root, and each document is identified by its relative path. For example, `pages/terms/contract.md` and `documents/contract.md` are distinct locations. Keep using the bound root for updates. Moving or renaming a file does not automatically map it to its previous identity. `rename` changes the KB’s display name. The same KB ID still manages membership and Publications.

<a id="新增和更新"></a>
<a id="阶段与可见性"></a>
<a id="publish"></a>
## 2. Create, submit, and verify a Publication

### First Type C publication

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_C_SAMPLE --kb-name '客服资料 C 类示例'
```

This creates an empty KB. Check for `status=created`. If the ID is taken, choose a new ID as planned or explicitly confirm the existing KB’s purpose. Verify creation before submitting the next command.

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md' './source_data/kb_c_sample/refund_policy.md' './source_data/kb_c_sample/contract.md'
```

When the response reports `activated` and `stage=published`, record `publication_id`. A document marked `ready` has been prepared. Check the Registry entry, membership, and searchability separately.

```powershell
& $python -B -m agentic_rag.kb_admin status --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
```

The `active_publication_id` in `status` should match the new Publication and the inventory should contain three files. Open the search result and check the hours in the source text. [Read and Find](User_Manual_EN.md#read-and-find)

### First Type B publication

Use a new ID. Verify creation and publication separately. The commands below scan for HTML and Markdown, selecting four items under `pages/`. The optional Quick Start PDF under `documents/` is outside this filter.

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_B_SAMPLE --kb-name '客服资料 B 类示例'
```

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --recursive --file-type '*.html' '*.md'
```

```powershell
& $python -B -m agentic_rag.kb_admin status --kb KB_B_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_B_SAMPLE
& $python -B -m agentic_rag.kb_admin query --kb KB_B_SAMPLE --text '服务时间'
```

The inventory should contain `pages/index.html`, `pages/service_hours.md`, `pages/refund_policy.md`, and `pages/terms/contract.md`. Type B can preserve resolved links within the current scope. Queries still use keyword search, reading, and literal Find.

### How source directories and published versions work together

On submission, the system captures originals and prepares a candidate after checking versions and derived text. Each successful publication builds a new index for the full current collection. Unchanged documents can reuse prepared text. New Sessions see the candidate only after it passes verification and HEAD switches atomically. Manual edits to source files do not immediately affect query results.

D3 used a simulated index and synthetic material in isolation to verify the first publication of three Type C documents and four Type B documents. Both went from `created` to `activated` with `head_revision=1`. Readers can use the supplied paths for a demo. An administrator needs to verify real endpoints and directory contents. [Publication architecture](System_Architecture_EN.md#publish)

<a id="update"></a>
## 3. Update a document

Record the current Publication ID. The example changes the weekday closing time from `17:00` to `18:00`. Save the updated original, then run the command for its type.

**Type C:** Keep the current original filename.

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md'
```

**Type B:** Keep the bound root and select the same relative path within it. The example uses an exact file path to avoid selecting other documents. Relative paths in both options resolve from the current working directory.

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --file './source_data/kb_b_sample/pages/service_hours.md'
```

Recheck `status` and `list-docs`. The update should preserve the document count. Open a new Session, search for `服务时间` (service hours), and read the actual hours and conditions. Record both Publication IDs and the text if useful. An older Session or a search candidate alone is insufficient to verify the update. After a normal HEAD switch, a valid older Session can keep reading the pinned version while its resources still pass checks. [Reopen a Session](User_Manual_EN.md#sessions)

After the program upgrade, HTML and DOCX extraction keeps headings and tables better, but only for files that are parsed again. When you need it, run `update` once more with the original file, even if its content is unchanged, or build a new KB with [Compact](CLI_Command_Reference_EN.md#compact-与-full-drop). A KB published after the upgrade can no longer be queried with the earlier program version.

<a id="删除某些文档"></a>
## Delete selected documents

Delete is a controlled publication that updates the current searchable collection. Older Publications and assets may remain.

1. Use `list-docs` to confirm names. Type C uses original filenames. Type B uses paths relative to the root with `/` separators.
2. Preview and check `documents`, `count`, and `publication_id`. Patterns are case-sensitive. Every pattern must match and at least one usable document must remain.
3. Once removal is authorized, rerun without `--dry-run`. If the Publication changed after preview, check a new preview first.
4. After `activated`, inspect the new inventory and open a new Session. Verify that the intended documents were removed. A term that can still match other documents does not establish this.

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_C_SAMPLE --doc-name 'contract.md' --dry-run
& $python -B -m agentic_rag.kb_admin delete --kb KB_B_SAMPLE --doc-name 'pages/terms/contract.md' --dry-run
```

These are two independent previews. Run the one for your target. The following example applies an authorized removal of the Type C contract. Skip it if you still need the contract for the Ask exercise.

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_C_SAMPLE --doc-name 'contract.md'
```

The recursive Markdown pattern has a broad scope. `*.md` selects the root level, while `**/*.md` spans directories. Inspect the preview document by document. The program rejects removal of the last document.

<a id="compact-验收与切换"></a>
<a id="compact"></a>
## Copy the current collection to a new KB with Compact

After several publications, the source KB retains historical references and indexes. To hand over current material as a new KB, use Compact to copy the verified current Publication. Choose a **new ID**. The source KB remains separate and existing callers keep their previous target.

```powershell
& $python -B -m agentic_rag.kb_admin compact --source-kb KB_C_SAMPLE --kb KB_C_NEXT --dry-run
```

Check the `compact` plan for the source, target, current Publication, and documents. Preview can connect to trusted OpenSearch to validate the source Publication. Remove the preview flag only after confirming the target and collection.

```powershell
& $python -B -m agentic_rag.kb_admin compact --source-kb KB_C_SAMPLE --kb KB_C_NEXT
```

For Type C, the program copies verified originals into the target workspace and parses them again. For bound Type B, it copies verified originals and available derived text and rebinds the target’s documents and relationships. Later updates still use the original external source root. The source KB keeps its history. The program checks whether its Publication changes at critical stages.

```powershell
& $python -B -m agentic_rag.kb_admin status --kb KB_C_NEXT
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_NEXT
& $python -B -m agentic_rag.kb_admin query --kb KB_C_NEXT --text '服务时间'
```

Confirm that the new KB is active and its inventory matches the preview. Read key passages and verify business entry points before handing over the display name or catalog configuration. A failure can leave a target KB or candidate. Inspect state and stage before deciding whether to retry the same target. Compact can temporarily increase storage. The source continues to use space, and only a separate authorized and completed Drop can release its resources. Routine updates do not require Compact.

<a id="删除备份与历史清理"></a>
<a id="drop"></a>
<a id="删除整个库full-drop"></a>
## Remove the entire KB with Full Drop

Full Drop is a separate, irreversible operation. It removes the target KB’s Registry history, assets, and indexes. The administrator manages external source roots separately. Schedule a maintenance window, suspend related users and jobs, and close query Sessions. Verify that downstream users have moved to the right KB, the old KB may be removed, and the authorized backup plan is complete.

### Preview and review

The example only previews. Use a KB you actually intend to dispose of.

```powershell
& $python -B -m agentic_rag.kb_admin drop --kb KB_C_SAMPLE --dry-run
```

Review the ID, cluster UUID, namespace, manifests, Generations, and all `blockers`. Active leases, unresolved changes, resources outside the target’s ownership, or assets still changing can block execution. The actual operation checks its own current state even after a clean preview. When maintenance conditions are satisfied, run `drop` against the same reviewed ID in an interactive terminal without `--dry-run`. Enter `Y` only if the displayed ID and name match. `--force` skips confirmation while ownership, lease, binding, and resource checks remain in effect.

### Results and receipts

| Result | What to do |
| --- | --- |
| `deleted` | Keep the `task_id`. Confirm removal and verify that other KBs in the environment remain searchable |
| `blocked` | Read `blockers` and `hints`. A new Drop does not close the KB, so queries and updates keep working. Close the Session or run `cancel`, then repeat the same command. If a `task_id` is returned, an earlier Drop already closed admission. Clear the blockers and repeat the command to continue |
| `partial` | Registry cleanup may be committed while index or file disposal remains unfinished. Keep the exact ID, binding, receipt, and error details |
| Argument or verification error | Check stderr and the target state. If you are unsure whether disposal started, preserve the binding and resources |

For a verified `partial` result, the program retains the task plan under the same KB ID and binding. With authorization, resolve the known failure and repeat the same disposal to check and resume it. If the KB record has already been removed, a display name may be unavailable. Only use `--force` to bypass display-name confirmation after verifying the receipt, exact ID, cluster, and scope. Avoid recreating the ID or manually deleting resources to bypass checks. Stop and investigate if resource identities change or ownership cannot be established.

Prune Review is currently a read-only review of historical cleanup for an individual document. It does not perform physical deletion. [Diagnostic commands and exit codes](CLI_Command_Reference_EN.md#诊断)

<a id="恢复决策"></a>
## After a failed publication

A failed candidate does not advance HEAD. A concurrent successful operation may already have switched it. Check actual `status`, membership, and text returned by a Session. If the first publication failed and none succeeded, the empty KB still has no current Publication. Record the exit code, KB ID, baseline and current Publications, ChangeSet or task ID, and failure stage.

If one file in a batch fails, nothing in the batch is published. `released=true` in the result means the file names are free again: use `items` to fix or leave out the failing file, then submit the batch again. If the window was closed or power was lost, the program could not release them. Make sure no import is running, then run:

```powershell
& $python -B -m agentic_rag.kb_admin cancel --kb KB_C_SAMPLE
```

A failed batch can leave candidate assets or indexes. Queries never use them, and a Full Drop removes them after checking ownership. A file whose ownership cannot be verified is never deleted: Drop stops and reports its relative path. [More error messages](KB_TOOL_DIAGNOSTIC_EN.md#maintenance)

If admission, source root, or cluster identity is unclear, investigate before retrying. An older Publication can still serve queries while its resources, state, and lease pass validation. Locate the failure layer before submitting another change or contacting a maintainer. [Troubleshooting](KB_TOOL_DIAGNOSTIC_EN.md)

## Verify a maintenance operation

Keep a record that can be compared before and after.

- Before writing, record the target ID and name, Type B source root, current Publication, and inventory.
- After writing, check `status`, `list-docs`, search, and reading. Verify expected changes such as `17:00` to `18:00`. If someone still sees the old text, first check whether they are using an older Session.
- For a Compact target, check membership, search terms, and root path. Verify business use before reviewing disposal of the old KB separately.
- For Full Drop, verify the target against the receipt and catalog. Spot-check other KBs. Absence from a list alone cannot establish that cleanup across all systems finished.

<a id="backup"></a>
## Backup and recovery boundaries

Use these points to design a backup plan. The project has no verified one-command backup, restore, or cross-cluster recovery procedure. The trusted binding and sealed index evidence must still match. Copying files or importing a snapshot does not automatically preserve those identities.

1. In an authorized maintenance window, suspend management writes and access. Confirm that no publication or disposal is in progress. Use a SQLite backup method that captures a consistent state. Avoid copying a single active file or removing SQLite sidecar files manually.
2. At the same consistency point, preserve `registry.sqlite3`, the storage binding marker, all related KB file assets, sealed manifests, and asset declarations. Keep relevant work files and disposal receipts according to your maintenance plan. Record current Publications, Generations, and index ownership.
3. Use an appropriate OpenSearch backup method to preserve the corresponding physical indexes and the cluster and index identities and records needed for verification. An OpenSearch snapshot alone lacks the Registry and source text. A SQLite copy alone lacks verifiable indexes and files.
4. Back up the original source roots separately, especially Type B external directories used for later updates. Captured KB assets contain the material at publication time. Preserve the necessary configuration securely and manage keys separately.
5. Plan a restore rehearsal in an isolated environment. Verify the binding, cluster UUID, physical index UUIDs, sealing evidence, ACTIVE Publication, readable assets, and search. Moving to another cluster or path can invalidate the original binding or sealing evidence. Develop and verify a migration plan first.

Protect the existing environment before recovery. Web and CLI query the current Publication. Backups do not expose arbitrary historical queries. Diagnostic output helps investigate runs. A backup needs the consistent collection described above.
