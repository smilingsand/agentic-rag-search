# 知识库维护

**中文** | [English](KB_ADMIN_WORKFLOW_EN.md)

本指南面向维护本机知识库的管理员，适用的资料类型见第 1 节。首次操作前先完成[快速上手](../Quick_Start_CN.md)，核对项目、OpenSearch 根地址、集群 UUID 和登记库绑定。管理命令参数见[CLI 参考](CLI_Command_Reference_CN.md)。

[作业计划](#plan) · [新建与发布](#publish) · [更新](#update) · [删除文档](#删除某些文档) · [Compact](#compact) · [Full Drop](#drop) · [备份与恢复边界](#backup)


![知识库生命周期示意，Compact 和 Full Drop 按需执行](images/KB_Lifecycle.svg)


<a id="开始前"></a>
<a id="plan"></a>
## 1. 开工前确认资料和目标

资料按组织方式和查阅需求分类。同一种文件扩展名可以出现在不同类别中。详见[资料分类](../README_CN.md#sources)。

| 类型 | 当前支持与适用范围 |
| --- | --- |
| A · 在线网站 | 自动抓取和定期同步属于后续方向。已保存为本地目录的副本可按 B 类接入。 |
| B · 本地网站或有组织的资料目录 | 保留来源根内相对路径，可记录发布范围内受支持且可解析的链接关系。 |
| C · 独立文档 | 按原始文件名选择和更新当前文档。 |
| D · 大型长文档 | 可先评估现有 PDF/DOCX 文本抽取和原文阅读是否够用。专门的章节级索引和检索属于后续方向。 |

本指南目前针对 B 类和 C 类资料的维护。

操作示例使用快速上手中手工准备的 `source_data/kb_c_sample/` 和 `source_data/kb_b_sample/`。路径、库 ID 和内容都是演示。真实库操作请先换成获准的目标。在项目根目录运行命令。

```powershell
$python = (Resolve-Path -LiteralPath './.venv/Scripts/python.exe').Path
& $python -B -m agentic_rag.kb_admin list
```

| 核对项 | 为什么要核对 |
| --- | --- |
| 项目、存储根、集群 UUID、命名空间 | 避免把写入发到另一套本机环境 |
| KB ID 与显示名 | 库 ID 是管理目标。显示名可修改，也可能重复 |
| 当前发布 ID、HEAD 修订和文件清单 | 提供此次变更前的对照记录 |
| 来源文件以及要改变的内容 | 判断是新增、更新还是仅移出可查集合 |
| 谁仍在使用及何时操作 | 普通发布可以保护仍有效的旧会话。整库处置应另外安排停用窗口 |

C 类以当前独立原文件名选择文档。不同目录下的同名文件不是两个可自动区分的 C 类输入。B 类绑定本地来源根，文档名用根内相对路径区分。例如 `pages/terms/contract.md` 和 `documents/contract.md` 是不同位置。后续更新继续用原绑定根，不能用另一份同名目录作为替换。更名或移动文件也不会自动映射到之前的文档身份。`rename` 只改库的显示名，文件成员和发布仍由原库 ID 管理。

<a id="新增和更新"></a>
<a id="阶段与可见性"></a>
<a id="publish"></a>
## 2. 新建、提交并核对发布

### 第一次发布 C 类

```powershell
& $python -B -m agentic_rag.kb_admin new --kb KB_C_SAMPLE --kb-name '客服资料 C 类示例'
```

这个动作创建空库，检查 `status=created`。如果 ID 已被使用，按计划选择新的 ID 或明确确认已有库用途。先核对新建结果，再提交下一个命令。

```powershell
& $python -B -m agentic_rag.kb_admin insert --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md' './source_data/kb_c_sample/refund_policy.md' './source_data/kb_c_sample/contract.md'
```

返回 `activated`、`stage=published` 后记录 `publication_id`。文档 `ready` 只表明它已经准备好。以下检查分别验证登记、成员和可查性。

```powershell
& $python -B -m agentic_rag.kb_admin status --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_SAMPLE
& $python -B -m agentic_rag.kb_admin query --kb KB_C_SAMPLE --text '服务时间'
```

`status` 的 `active_publication_id` 应与刚完成的发布一致，文件列表应为三份。检索到候选后，用[用户手册](User_Manual_CN.md#read-and-find)的方式读取原文，核对实际时段。

### 第一次发布 B 类

另用新 ID。按顺序分别核对新建和发布的结果。下面扫描根下的 HTML 和 Markdown，选中 `pages/` 下四项。快速上手中 `documents/` 的可选 PDF 不在这次过滤范围。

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

预期清单包括 `pages/index.html`、`pages/service_hours.md`、`pages/refund_policy.md`、`pages/terms/contract.md`。B 类可保存当前范围内经解析的链接关系。后续查询仍通过关键词、正文阅读和篇内查找。

### 来源目录和已发布版本怎样配合

提交时系统捕获原件，经版本和派生正文校验准备候选。每次成功发布为完整的当前集合建立新索引，未变更资料可复用已准备的正文。只有候选验证成功并原子切换 HEAD 后，新会话才看到这一集。手工修改来源文件不会立即改变查询结果。

D3 隔离夹具用假索引和合成资料验证了 C 类三文档、B 类四文档首发。合成结果都是 `created → activated`，`head_revision=1`。当前示意路径供读者操作，真实端点和目录内容应由管理员复查。更多细节见[系统架构的发布流程](System_Architecture_CN.md#publish)。

<a id="update"></a>
## 3. 更新一个文档

先记下当前发布 ID。示例把工作日服务结束时间从 `17:00` 改为 `18:00`。先手工保存新版原件，再根据资料类型执行对应命令。

**C 类**沿用当前原文件名。

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_C_SAMPLE --file './source_data/kb_c_sample/service_hours.md'
```

**B 类**沿用已绑定的根，并选中根内的同一相对路径。这里用精确文件路径，避免误选其他文档。两个参数的相对路径均以当前工作目录为基准。

```powershell
& $python -B -m agentic_rag.kb_admin update --kb KB_B_SAMPLE --source-root './source_data/kb_b_sample' --file './source_data/kb_b_sample/pages/service_hours.md'
```

复查 `status` 和 `list-docs`。更新不应改变文档成员数量。新开会话搜索“服务时间”，阅读实际显示的时段及条件；需要时把动作前后发布 ID 和正文结果一起记下。仅凭旧会话或搜索候选无法判断更新成功。普通 HEAD 切换后，有效旧会话可在原资源仍可核验时继续读取其固定版本。要看新版使用[重新打开会话](User_Manual_CN.md#sessions)。

程序升级后，HTML 和 DOCX 的标题、表格抽取更完整，但只对重新解析的文件生效。需要时可用原文件再执行一次 `update`（内容不变也可以），或用 [Compact](CLI_Command_Reference_CN.md#compact-与-full-drop) 建立新库。升级后发布过的库不能再用旧版程序查询。

## 删除某些文档

Delete 是一次受控发布，更新当前可查集合。历史发布和资产可能仍保留。按下列顺序操作。

1. 用 `list-docs` 确认文档实际名称。C 用原文件名，B 用带 `/` 的根内相对路径。
2. 预览并核对 `documents`、`count` 和 `publication_id`。模式区分大小写，每个模式都必须命中，并至少留下一个有效文档。
3. 只在明确确认可以移出时，用原命令去掉 `--dry-run`。如果预览后当前发布变了，先重新核对预览。
4. 看到 `activated` 再查新清单，并打开新会话核对结果。以资料是否从集合移出判断，搜索一个仍会匹配其他文档的词不是充分检查。

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_C_SAMPLE --doc-name 'contract.md' --dry-run
& $python -B -m agentic_rag.kb_admin delete --kb KB_B_SAMPLE --doc-name 'pages/terms/contract.md' --dry-run
```

以上是两个独立预览，选你管理的目标执行。比如已核准移出 C 类合同，实际操作如下。演练问答需用该合同的情况下应跳过。

```powershell
& $python -B -m agentic_rag.kb_admin delete --kb KB_C_SAMPLE --doc-name 'contract.md'
```

命中“每层所有 Markdown”的模式范围较大。`*.md` 仅选根层，`**/*.md` 跨层。逐份核对预览，清空最后一份文档会被拒绝。

<a id="compact-验收与切换"></a>
<a id="compact"></a>
## 把当前资料复制到新库（Compact）

多次发布后，源库保留历史引用和索引。若要将现行资料作为一套新库交接，可用 Compact 从已核验的当前发布复制。目标使用**新 ID**，源库保持独立，已有调用方不会自动改到新库。

```powershell
& $python -B -m agentic_rag.kb_admin compact --source-kb KB_C_SAMPLE --kb KB_C_NEXT --dry-run
```

核对 `compact` 计划的源/目标、当前发布和文档。预览可能连接受信 OpenSearch 核验源发布。只有确认该集合和目标后才去掉预览开关。

```powershell
& $python -B -m agentic_rag.kb_admin compact --source-kb KB_C_SAMPLE --kb KB_C_NEXT
```

C 类将核验过的原件复制到目标库工作区并重新解析。根绑定 B 类复制已核验原件与可用派生正文，重新绑定目标的文档和关系，后续更新仍用外部原来源根。源库保留其历史，程序在关键阶段核对源发布是否变化。

```powershell
& $python -B -m agentic_rag.kb_admin status --kb KB_C_NEXT
& $python -B -m agentic_rag.kb_admin list-docs --kb KB_C_NEXT
& $python -B -m agentic_rag.kb_admin query --kb KB_C_NEXT --text '服务时间'
```

检查新库已激活、清单符合预览，读取关键文本并核对业务入口后，再决定是否交接显示名或选库配置。失败后可能留下目标库或候选，先看状态与阶段，不能假定安全重跑同一目标。Compact 期间空间可能增加。源库仍占用空间，只有后续独立、获准的 Drop 实际处置完成才可能释放相应资源。日常更新无需做 Compact。

<a id="删除备份与历史清理"></a>
<a id="drop"></a>
<a id="删除整个库full-drop"></a>
## 删除整个库（Full Drop）

Full Drop 是独立的不可逆操作。清理范围包括目标库登记历史、资产和该库的索引。外部原始来源根由管理员另行管理。执行前安排维护窗口，暂停相关使用者和作业，关闭查询会话。先确认下游已转向正确库、旧库无需保留，并完成获准的备份计划。

### 预览与审核

只示例预览，目标应是你确实计划处置的库。

```powershell
& $python -B -m agentic_rag.kb_admin drop --kb KB_C_SAMPLE --dry-run
```

预览核对 ID、集群 UUID、命名空间、清单文件、代次和所有 `blockers`。活跃租约、未结变更、资源不属于目标或仍在变化都会影响执行。即使预览正常，正式执行也核对当时的状态。确认维护条件满足后，在交互终端对已审核的同一 ID 运行 `drop`，去掉 `--dry-run`。只有提示中的 ID 与显示名吻合才输入 `Y`。`--force` 仅跳过提示，归属、租约、绑定和资源检查仍生效。

### 结果与回执

| 结果 | 怎样处理 |
| --- | --- |
| `deleted` | 保留 `task_id`，确认目标库已移除并核对同环境的其他库仍可查询 |
| `blocked` | 看 `blockers` 和 `hints`。新发起的 Drop 不会关闭这个库，查询和更新照常可用；关闭会话或执行 `cancel` 后重跑同一命令。若返回中带有 `task_id`，说明以前的 Drop 已关闭准入，处理完阻碍后重跑即可继续 |
| `partial` | 可能已提交目标库的 Registry 清理，但索引或文件处置未完成。留存相同 ID、绑定、回执和错误信息 |
| 参数或核验错误 | 查 stderr 和目标状态。若不确定是否进入处置，不改绑定、不手删资源 |

针对已核验的 `partial`，程序按同一库 ID 和绑定保留任务计划；修正已知故障后，经批准可重复同一处置以检查并继续。库记录已删时可能没有显示名可供确认，维护者在核对回执、精确 ID、集群和范围后才按提示用 `--force` 跳过显示名确认。不要另建同 ID 或通过手动删除来绕过检查。资源身份变化或无法确认归属时停止处置并调查。

逐篇历史物理清理目前只有 Prune Review。它只读取审查条件，不执行清理。命令及退出码见[诊断入口](CLI_Command_Reference_CN.md#诊断)。

<a id="恢复决策"></a>

## 发布失败后

失败的候选自身不会推进 HEAD；并行操作如果成功，HEAD 也可能已经换成它的发布。以实际 `status`、成员清单、会话读得内容核对。若首发失败且没有其他成功发布，空库仍无当前发布。出错时记录退出码、库 ID、原基线和当前发布、ChangeSet 或任务标识、错误阶段。

一批文件里只要有一份失败，整批都不发布。结果中 `released=true` 表示文件名已经释放：按 `items` 修正或去掉有问题的文件，再提交一次即可。导入窗口被关掉或断电时程序来不及释放，确认没有导入在运行后执行：

```powershell
& $python -B -m agentic_rag.kb_admin cancel --kb KB_C_SAMPLE
```

失败批次可能留下候选资产或索引。它们不参与查询，整库 Drop 时会在核对归属后一并清理。无法核对归属的文件不会被删除，Drop 会停下并给出它的相对路径。更多错误信息见[故障排查](KB_TOOL_DIAGNOSTIC_CN.md#maintenance)。

准入、根或集群身份不明时不要盲目重试。旧发布只在原资源、状态和租约仍可核验时继续查询。先按[诊断指南](KB_TOOL_DIAGNOSTIC_CN.md)分清失败层，再决定是否另提变更或联系维护者。

## 如何验证一轮维护

推荐留下一份可对照的操作记录。

- 写入前记录目标 ID、名称、来源根（B 类）、当前发布和文档列表。
- 写入后逐条查 `status`、`list-docs`、搜索和阅读；用 `17:00`、`18:00` 等预期差异验证。若用户报告仍见旧版，先区分是否沿用旧会话。
- Compact 新目标核对成员、关键词与根路径；确认实际业务可使用后，再独立审查旧库处置。
- Full Drop 根据回执和列表核验目标；其他库仍需抽检。不要把“列表看不到”当作跨系统清理已全部完成。

<a id="backup"></a>
## 备份与恢复边界

下面用于制定备份方案。当前没有经过验证的一键备份、恢复或跨集群恢复命令。受信绑定和索引封存证明须可对应，不能假定复制文件或导入快照后身份自动保持。

1. 在获准的维护窗口暂停管理写入和访问，确认没有进行中的发布或处置，安排 Registry 的一致性备份。SQLite 备份方法应保证同一状态；不要从活跃文件任意抽取单个副本，也不要手工移除 SQLite sidecar。
2. 在同一一致点保全 `registry.sqlite3`、存储绑定标记、关联的所有 KB 文件资产、封存清单和资产声明；按维护方案保留有关工作文件和处置回执。记下当前发布、代次和索引归属。
3. 用适合该 OpenSearch 环境的备份方式保全相应物理索引及核验所需的集群、索引身份和记录。单独 OpenSearch 快照缺少 Registry 与原文；仅复制 SQLite 缺少可验证的索引和文件。
4. 另行保全原来源根，尤其是供 B 类后续更新的外部目录。库内捕获件对应发布时的内容，不能代替来源系统的独立备份。安全地保存必要配置并独立管理密钥。
5. 在明确隔离环境规划恢复演练，核对绑定、集群 UUID、物理索引 UUID、封存证明、ACTIVE、可读取资产与搜索。迁移至另一集群或路径可能使原绑定或封存证明失效，请先制定经验证的迁移方案。

任何恢复步骤均应先保护现有环境。界面和 CLI 的查询入口使用当前发布；旧数据的备份并不会开放任意历史查询。诊断输出用于定位运行问题，备份需要上述一致数据集合。
