# 研究预算与回答覆盖

**中文** | [English](AGENT_BUDGETS_EN.md)

Agentic Ask 可以反复搜索、阅读和比较资料。研究预算给这轮查阅设定停止条件，限制等待时间、模型请求和工具次数，也限制能送入模型的上下文和输出量。它帮助控制运行成本。实际费用由模型供应方按服务和用量计费，已经发出的请求即使失败也可能计费。

## 先选查询方式和回答样式

![Agent 研究与预算示意](images/Agent_Research_Budget.svg)


| 选择 | 适合做什么 | 会消耗哪些预算 |
| --- | --- | --- |
| Basic Query（基础查询） | 自己找候选、打开正文、核对条款 | 使用查询和文档工具的范围限制，无模型研究预算 |
| Agentic Ask + Structured（结构化展示） | 让模型研究，用固定格式查看结论和引用 | 有模型研究请求，程序直接展示通过校验的研究结果 |
| Agentic Ask + User（自然语言展示） | 在同一研究流程之后，让模型把已有结果组织成易读的回答 | 有模型研究请求；符合条件时最多追加一次展示请求，展示阶段不能调用工具 |

研究阶段由模型选择 Search（找候选文档）、Read（读正文）和 Find（在一篇文档里定位字面词），由程序限制调用范围并登记实际读到的原文。一次模型回复可以提出多次工具调用，轮次、模型请求和工具调用分别计数。Search 返回的是候选，读到相应正文才可能形成证据。研究收尾也计入研究额度。整次运行（Run）的额度还包含可选展示。

## 为什么会提前结束

以“比较 SIM-only 套餐的价格、促销、流量和取消费”为例。模型可能先搜索套餐信息，再读价格表、促销条款和流量说明。每次查阅占用工具额度，读回的文本会增加下一次模型请求的输入量。即使只用了一次 Read，较长的正文也可能使下一轮放不下。若找到了取消政策但只读到首页，继续阅读还需要工具次数、模型请求、上下文空间和时间。

Token 是模型计算输入与输出长度的单位，和配置里的字符数分别计算。每次发送请求前，程序会检查上下文长度、预计输入和可用输出空间，并考虑收尾及回答预留。达到实际累计上限之前，估算也可能拒绝下一次请求。模型用量记录缺失或不一致时，程序可能因无法核对累计上限而停止。供应方单次请求的超时由模型配置控制，程序还会按研究剩余时间或展示上限约束请求。

续额是升到下一组**累计上限**。例如模板基础工具额度 16，上一档为 20，升到这一档后这次运行最多调用 20 次。升档要求从受信候选取得新证据，并有可继续查阅的线索，例如 Read 还有未读范围、Find 返回可用续页，或已有可核验的未读正文。重复读取、只搜到候选、此前有错误或用量不明、剩余时间或收尾空间不足，都可能阻止升档。升档不会延长研究总时间，也不会放宽一次 Read 或 Find 的输出范围。

## 如何读回答状态

| 看到的结果 | 怎样理解 |
| --- | --- |
| `COMPLETE` / `PARTIAL` | Lite（当前研究输出协议）给出的完整或部分覆盖判断。程序核对格式、引用和明显冲突。请对照原问题逐项检查 |
| `UNANSWERABLE`，或 `completed` 且 `abstained=true` | 前者是 Lite 的弃答判断，后者是公开结果中已完成但没有可交付引用的标志。先确认已发布资料是否有足够证据 |
| `UNKNOWN` 或“覆盖情况尚未确认” | 缺少可用的覆盖判断。即使有引用，也可能遗漏小问 |
| `failed` 和 `AGENT_RUN_REJECTED` | 研究未交付可接受结果。结合 `stop_reason` 定位原因，例如 `LLM_ROUND_LIMIT`（轮次）、`WALL_TIME_LIMIT`（时间）或 `TOKEN_USAGE_UNAVAILABLE`（用量无法核对）。内部的 `budget_exhausted` 会映射到这个公开失败结果 |
| `presentation_status=fallback` | User 展示不可用时，符合条件的已核验研究仍可按固定样式展示。整次用量无法核实或已超上限时会返回失败，例如 `RUN_TOKEN_USAGE_UNAVAILABLE`、`RUN_TOKEN_LIMIT_EXCEEDED` |

临近上限时，程序可能用剩余额度收尾，给出有证据的结论或明确资料不足。若无法在限额内形成可接受的结果，就返回失败，不能把已有片段当成完整答案。页面只显示部分状态，CLI JSON 可提供 `stop_reason`、`diagnostic_id` 和 `usage`；未知的用量不会以零补齐。

## 建议排查顺序

1. 在同一个库用 Basic Query 分别搜索价格、促销、流量和取消条款。核对版本、限定条件和例外，确认最后一项是否确实已发布。
2. 对照 Ask 的引用及停止原因。若漏项文档根本没进入候选，优先改写问题或调整检索词。若找到了文档，诊断又显示 Read 范围不足或研究在翻页前停止，先让问题明确要求查哪些条件，再考虑调整对应的单次范围或研究上限。
3. 每次只改一个参数，用同一发布、问题和模型对照，记录已读、未读、用量及停止原因。试验前核对信息发送权限和供应方价格。Structured 适合先排除展示阶段的影响。

有诊断 ID 时，可在项目根目录用现有 Python 环境查看已生成的元数据。把示例占位符换成实际 ID，路径和输出字段见[故障排查](KB_TOOL_DIAGNOSTIC_CN.md#debug)与[CLI 诊断](CLI_Command_Reference_CN.md#诊断)。

```powershell
& $python -B scripts/diagnose_agent_run.py --diagnostic-id 'REPLACE_WITH_DIAGNOSTIC_ID' --metadata-only
```

提高额度能让研究有机会多作几步，无法保证检索命中、识别遗漏或正确理解例外。Q9 的复杂多文档证据覆盖仍是候选改进方向。可参阅[后续发展方向](PROPOSED_FEATURES_CN.md)。

## 配置项如何对应到运行

实际设置写在 [`configs/agent.yaml`](../configs/agent.yaml)，下次 Ask 加载。[公开模板](../configs/agent.example.yaml)供参考，表中的模板值不代表本机活动值。模型端点、单次请求超时和模型捕获另配在 `configs/llm.config.toml`。其中 `api.timeout_seconds` 省略时是 60 秒，范围为大于 0 且不超过 600 秒。[模型与诊断设置](Configuration_Guide_CN.md#model-config)

## 默认额度与收尾预留

模板从 10 个研究轮次、12 次模型请求、16 次工具调用开始，研究累计 30,000 token，整次运行累计 50,000 token。表中的“省略时”只适用于能正常读取的配置。缺少活动文件或配置内容无效时，Ask 可返回 `AGENT_CONFIG_INVALID`。整数项须填写整数，时间须是有限数值，范围含端点，另有说明的除外。

### 主要研究限制

文件顶层使用固定的 `version: a5.2-v1`，各项设置写在 `agent` 对象里。未识别的字段会报错。研究与整次运行均设置累计上限时，研究上限不能大于整次运行上限。

| `agent` 下的字段 | 模板值 / 省略时 | 限制什么 |
| --- | --- | --- |
| `max_llm_rounds` | 10 / 10 | 模型研究轮数，1–100 |
| `max_llm_attempts` | 12 / 12 | 研究中的模型请求次数，1–1000。限流或连接失败后的一次重试也计入 |
| `max_tool_calls` | 16 / 16 | 研究中的工具调用次数，0–1000 |
| `max_wall_time_seconds` | 600 / 120 | 研究从开始到结束的实际经过时间，大于 0 且不超过 3600 秒 |
| `max_context_chars` | 64000 / 120000 | 发给模型的研究消息上下文，1024–2000000 字符 |
| `max_tool_result_chars` | 12000 / 12000 | 一次交给模型的工具结果，1024–100000 字符 |
| `max_question_chars` | 4000 / 4000 | 正式 Ask 的问题长度，1–100000 字符 |
| `max_answer_chars` | 8000 / 8000 | Agent 答案长度，1–100000 字符 |
| `max_output_tokens` | 2048 / 1024 | 单次研究模型输出，1–100000 token |
| `max_total_tokens` | 30000 / `null` | 研究总量，含收尾。填写正整数，或用 `null` 表示未配置这项累计上限 |
| `max_run_total_tokens` | 50000 / `null` | 全次运行总量，包含研究和可选展示。填写正整数，或用 `null` 表示未配置这项累计上限 |
| `max_identical_tool_calls` | 2 / 2 | 相同工具调用的次数，1–100 |

### 收尾和修复

Lite 是当前正式问答用于组织和校验研究结果的协议。下表区分通用收尾开关与 Lite 自己的收尾和格式修复设置。

| `agent` 下的字段 | 模板值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `allow_finalization` | `false` / `false` | 是否开启通用的最终整理步骤，只接受 `true` 或 `false` |
| `max_finalization_requests` | 0 / 1 | 通用最终整理的请求次数，0–1。关闭通用最终整理不会关闭正式 Lite 问答按预算准入的收尾 |
| `max_lite_repair_attempts` | 1 / 0 | Lite 协议允许的输出格式修复次数，0–1 |
| `research_priority_guidance` | `false` / `false` | 符合条件时，是否提示研究优先覆盖尚需核实的内容。只接受 `true` 或 `false` |

### 回答展示预算

下面三项用于 `User` 模式下可选的展示请求。展示同样计入整次运行的累计额度。

| `agent` 下的字段 | 模板值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `presentation_max_output_tokens` | 2048 / 2048 | 展示输出为 1–100000 token |
| `presentation_max_input_chars` | 64000 / 64000 | 展示输入为 1–2000000 字符 |
| `presentation_timeout_seconds` | 30 / 30 | 展示请求的时间上限，大于 0 且不超过 600 秒 |

### 预算档位

升档有条件。档位表示**同一次运行允许达到的累计上限**，各档额度不能相加。即使还有余量，剩余时间、上下文容量、证据和模型用量记录也会影响是否可继续。

| `agent.budget_packages` 下的字段 | 模板值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `enabled` | `true` / `false` | 是否允许在符合条件时升档，只接受 `true` 或 `false` |
| `answer_reserve_tokens` | 4096 / 0 | 从整次额度为回答预留 token，整数且至少为 0 |
| `closing_completion_tokens` | 512 / 512 | 为研究收尾预留输出 token，整数且至少为 1 |
| `min_remaining_seconds` | 30 / 30 | 升档所需的最少剩余秒数，可为 0 |
| `packages` | 两档 / 无档位 | 轮次、请求次数和工具数的范围与主要研究限制相同。两个 token 上限均为正整数 |

| 模板档位 | 研究轮数 | 模型请求次数 | 工具调用次数 | 研究总 token | 整次运行总 token |
| --- | --- | --- | --- | --- | --- |
| 第一档 | 12 | 15 | 20 | 36000 | 56000 |
| 第二档 | 14 | 18 | 24 | 42000 | 62000 |

启用档位时，基础研究和整次运行均须填写累计 token 上限，且至少有一档。每次升档的五项上限都须比前一档高。模型请求次数须至少覆盖研究轮数，整次运行的 token 上限须至少等于研究上限加回答预留。

### 文档工具限制

| `agent.document_limits` 下的字段 | 模板值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `max_lines_per_call` | 100 / 100 | 单次 Read 或 Find 的行数上限，1–100 |
| `max_chars_per_call` | 12000 / 12000 | 单次 Read 或 Find 的字符上限，1–12000 |
| `max_headings_per_call` | 50 / 50 | 单次文档概览的标题数，1–50 |
| `max_matches_per_call` | 20 / 20 | 单次 Find 的命中数，1–20 |
| `default_context_lines` | 3 / 3 | Find 默认附带的上下文行数，0–10 |
| `max_context_lines` | 10 / 10 | Find 可请求的最大上下文行数，0–10，且不得小于默认上下文行数 |
| `max_query_characters` | 500 / 500 | Find 查询词长度上限，1–500 字符 |

### 证据限制

| `agent.evidence` 下的字段 | 模板值 / 省略时 | 作用和范围 |
| --- | --- | --- |
| `research_max_output_tokens` | `null` / `null` | 研究输出，1–100000 token。`null` 表示沿用 `max_output_tokens` |
| `finalization_max_output_tokens` | 4096 / 4096 | 进入最终整理时的单次输出上限，1–100000 token。实际请求会进一步受剩余额度及收尾准入约束 |
| `max_requirements` | 8 / 8 | 可登记的子问题或核对点，1–32 |
| `max_items` | 16 / 64 | 可登记的证据项数，1–256 |
| `max_excerpt_chars` | 12000 / 12000 | 单项证据摘录，1–100000 字符 |
| `max_total_excerpt_chars` | 64000 / 64000 | 证据登记表中全部摘录，1–2000000 字符 |
| `max_claims` | 8 / 16 | 可整理的结论数，1–64 |
| `max_structured_chars` | 24000 / 24000 | 结构化输出，256–100000 字符 |

正式 Ask 始终使用证据机制。`agent.yaml` 拒绝 `trace_enabled`、`live_execution_enabled`、`retrieval_strategy`、`evidence.enabled` 和 `evidence_output_mode`。模型启用与日志捕获在上一节单独配置。Web 基础查询的页大小等控件另有默认值。

### 实现位置

- 配置字段、缺省值和范围。 [研究配置模型](../src/agentic_rag/agent/models.py)
- 升档、估算与研究收尾。 [预算档位](../src/agentic_rag/agent/budget_package.py) · [收尾准入](../src/agentic_rag/agent/budget_close.py)
- User 展示的准入与用量。 [展示逻辑](../src/agentic_rag/user_answer.py)
