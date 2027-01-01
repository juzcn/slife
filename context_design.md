# 智能体上下文设计（CONTEXT_DESIGN）

## 1. 问题：长程工作与记忆

智能体的基本原理是一个循环（loop）加工具调用，通用智能体的能力常常取决于它拥有哪些工具[1]。slife 的工具集已经相当完备；从研究者的角度看，智能体能否长程工作，仍是一个难点。

智能体在长程工作中（即使是单轮）会产生大量轨迹数据；用户的反馈或接续又会产生更多连续多轮的轨迹数据。对于当前工作，历史轨迹具有不可忽视的价值：有时是显性需要——明确要召回某段历史；有时则近乎自发——好比人在解决问题时，会凭直觉觉得“该搜索一下”，还是在已有知识里找答案。

因此，从当前主流大模型的上下文限制来看，完整地在线持有相关的工作轨迹是不可能的。同时，无论是当前轨迹还是历史轨迹，完整轨迹都充斥着大量无用、甚至会污染上下文的数据。所以，完整轨迹既不可能，也不应该全部进入上下文[2-5]。

### 1.1 人的记忆与回忆

对人来说，这是记忆和回忆的问题。我不是认知学家，但从个人体会来看，无论是记忆还是回忆都有两个机制：一个是隐性的，一个是显性的。人的大多数经历自动进入记忆；有意识的记忆属于显性记忆——人告诉自己“我要记住这个”，把记忆当作一项工作。回忆也一样：大多数回忆会自动浮现，但有时人需要努力去回忆，把回忆当作专项工作。每个人的记忆和回忆能力不同，会直接影响到他为人处事的各个方面。

认知科学中的若干经典结论为这一区分提供了参照：工作记忆的容量十分有限，早期被估计为“7±2”个组块[7]，后经修正被认为更接近 4 个组块[8]；长时记忆包含可外显陈述的记忆与非陈述性的记忆系统[9]；记忆的提取也受环境统计规律的塑造，近期和频繁出现的信息更容易被想起[10]。这些结论并不能直接翻译成算法——科学上我们并不确切知道人是如何记忆和回忆的，其中有不少无法科学验证的假设——但它们为“什么值得留在上下文里、什么该被召回”提供了直觉。

我们可以把大模型的上下文比作人的工作记忆：两者都有大小限制，也都需要某种“上下文工程”来管理记忆和回忆[2,6]。已有一些基于特定假设的代码实现，它们可能时灵时不灵；不可否认，这些并不精确的认知，对智能体记忆与回忆的设计仍然有帮助。

### 1.2 智能体的记忆：完整落盘与外部存储

从智能体的角度出发，自动记忆就是把完整轨迹落盘。对智能体来说，这种落盘是无意识的：它是机械的、完整的、无差别的——不存在“哪些有用的该记住、哪些无用的可以忘记”的区分[11]。智能体未必需要人类意义上的显性记忆。

人知道自己的记忆并不可靠，所以经常依赖外部存储来帮助记忆：写日记、写笔记都是外部方法，所谓“好记性不如烂笔头”。给智能体提供写日记、写笔记的功能，正是对这种做法的模拟，也是显性记忆的一部分。认知科学中“延伸心智”的观点把外部载体也视为认知系统的一部分[12]，而人对“信息触手可及”的依赖也说明了外部存储的地位[13]。轨迹和外部存储并不割裂：轨迹本身就包含“我要写一条笔记记一下”，所以两者相互关联，同属一个记忆整体。

按照现在的做法，智能体的记忆可以做到完整，这是它比人强的地方。挑战我们的是如何实现记忆的自动浮现和有意识的回忆。由于上下文的限制和污染问题，怎样浮现、回忆对当前工作有价值的内容，变得很棘手。已有智能体系统对此做了不同尝试：生成式智能体用“记忆流”记录全部经历，并按近期性、重要性与相关性检索[14]；Reflexion 用言语化的反思作为跨轮记忆[15]；MemGPT 则把上下文当作可换页的虚拟内存来管理[16]。

## 2. 技术前提：无状态调用与可改写的消息数组

现在展开设计。技术前提是：智能体调用大模型是无状态的，也就是说，大模型自身没有记忆；它的输入是上下文——一个满足合法性约束的消息数组；它的输出是下一条消息。从第一条 user message 到最后一条 assistant message，构成逻辑上的一轮，也即调用大模型的一个循环（loop）。

正常的 Agent Loop 是：给它添加一条 user message，它回复 thinking 与工具调用消息，Agent 执行工具并返回执行结果；迭代多次后，大模型生成最终回复消息（assistant message），一轮结束[1]。所以，原始的 Agent Loop 就是 Agent 添加消息、大模型生成消息的往返迭代；每次提交给大模型的，就是这样一个不断增长的消息数组。对非技术人员而言，这看起来就好像大模型有记忆一样。

这一机制带来一个特别的能力：调用大模型所用的消息数组是可以被改写的，甚至是可以“伪造”的，只要序列合法。大模型调用的无状态性决定了每次调用都是独立的，它并不知道前一次调用用的是什么消息数组。也就是说，我们可以伪造任意消息，而大模型会认为属于它的部分都是它自己生成的。我们需要利用这一机制来实现回忆功能。

## 3. 相关做法及其局限

（1）**自动记忆。** 将完整的消息数组落盘。落盘只是表示“记住了”，并不表示“能够回忆出来”。在 Agent 设计中，自动记忆属于 Harness 的职责，Agent 不参与决定。

（2）**朴素实现。** 按照 Agent Loop 的原理，从 user 到 assistant message 构成一轮，每轮落盘，下一轮接续，所有消息数组都进入上下文。这就是普通模式下的长程工作。但这一设计受大模型上下文长度的限制，甚至单轮的消息数组都可能突破限制；一旦突破，大模型返回 400 错误，无法继续。研究表明，模型对长上下文的利用并不均衡：关键信息位于上下文中间时容易被忽略[3]；在更严格的评测中，模型的实际可用上下文也常常远小于其宣称的长度[4,5]。上下文工程的研究正是要解决这个问题[2]。

（3）**工具输出。** 第一个局部问题，是工具输出的大小具有随机性：大多数工具的输出较短，但也有些工具的输出长度不确定。我们并不知道工具输出的哪些部分对当前工作重要，却必须采取机械的方法压缩——超过某个阈值就截断，或只取头部、取头取尾，或做 summary，或 dump 到一个文件里、让智能体在需要时按块读回。SWE-agent 的实践表明，对观察结果的精简和截断本身就是智能体—计算机接口设计的一部分[17]；也有工作尝试将推理与观察解耦，以减少冗长观察对上下文的占用[18]。在文本压缩方向，LLMLingua 等工作提供了基于语言模型的 token 级压缩方法[19]。

（4）**阈值压缩。** 传统方法是当接近上下文阈值时做压缩。策略可有多种：保留最近几轮，或保留最近 n 条消息，或移除工具输出，或移除 thinking，或对以前的轮次做 summary。其缺点是机械性：没有一种做法能适合所有场景，有时效果好，有时效果差；效果差时，会导致智能体后续工作缺失关键信息，或者需要重新迭代。递归摘要类的方法[20]、面向长程搜索的上下文摘要[21]，以及把上下文当作可管理内存的 MemGPT[16]，都在不同程度上尝试缓解这一问题。

（5）**会话与污染。** 但无论怎么做，连续多轮的上下文总会溢出；而且无关的轮次会污染上下文，严重时就像提示词注入攻击[22]。最简单的设计是每次重启都新开上下文，这正是现在的 session 概念。它的代价是：智能体重启后对过去一无所知，常被比作金鱼的记忆。但这个设计仍然是主流的——很多 Agent 在上下文快满时提醒用户重新开 session，并提供新 session 的提示词，把当前工作接续过去。另一个常见做法，是让智能体使用外部文件写下重要信息，这些文件跨 session 可用：相当于把今天的工作记在笔记本上，明天翻开笔记本重新干活。最近的一系列“智能体记忆”系统——从生成式智能体的记忆流[14]、Reflexion 的言语化反思[15]，到 Mem0、A-MEM 等记忆架构[23,24]——都在尝试让这类跨轮、跨会话的经验可检索、可更新。

（6）**轮中插话。** 现代智能体还允许用户在一轮进行中“插话”。就像你在处理一项工作时，旁边有人问你“你什么时候能做完啊”，或者问一个与工作完全不相关的问题“你中午去哪里吃饭”。这无疑会改善用户体验，也增加了上下文工程的复杂性。混合主动式交互的研究很早就指出，用户随时介入是智能系统设计的常态而非例外[25]。

## 4. 我们的设计

### 4.1 目标

目标是建立一个能够长程工作的智能体：它能够根据当前工作的需要，从历史轨迹中重建上下文，并且能够压缩当前上下文，使智能体在长程工作中始终拥有相关的上下文——既不撑爆大模型的上下文限制，又不让不相关的内容污染上下文。这一设计需要开展研究性工作，测试各种方案，并形成能够发表的论文。

**核心约束：No session, No turn。** 这是所有策略设计的出发点与硬约束。整个系统只有一条连续的消息流：没有 session，重启后对话延续离开时的上下文；没有 turn 边界，任何渠道的消息都可以在任何时刻进入这条流，一次运行只是这条流上的一段执行。任何上下文策略——无论是输入如何折叠、保留哪些消息、如何召回、工具结果如何裁剪、工具如何加载——都只改变这条流被表示、被保留或被召回的方式，不能引入 session 或 turn 边界，也不能用一次重置丢掉对话的连续性。下文的每一种输入折叠策略与 live_context 策略都在这一约束下设计，并在 eval lane 中比较。

### 4.2 基础设计

1. **完整轨迹落盘，以消息为记忆单元。** 智能体的完整轨迹逐条消息落盘；会话是一条连续的消息流，没有 turn 边界，也没有 session——模型需要时可以长程工作，不必开新 session 或新 turn。
2. **取消 session 概念。** 智能体重启后延续离开时的上下文，就像没有离开过一样。这要求上下文状态可持久化、可恢复，而不依附于某次进程的生命周期[16]。
3. **工具输出分级处理。** 工具输出超出长度阈值时截断（保留头部，或保留头尾），完整内容保留到一个外部文件；智能体可以分页读取，并提供 grep 检索功能。可优化点：区分文本输出与二进制输出；对文本输出还可以增加检索（RAG）能力。

### 4.3 设计方向

1. **View（视图）。** 智能体工作在历史轨迹的一个 View 之上；这个 View 永远不超过大模型的上下文限制。
2. **合法性。** View 必须是合法的大模型消息序列。
3. **持久化。** 为保证系统重启后行为不变，View 需要跨启动持久化。
4. **可配置、可评测。** 策略可配置，并建立 eval lane（评测通道）。

与已有工作相比，我们的重点不在于再增加一种记忆检索算法，而在于把“模型实际看到的消息序列”本身当作一个可重建、可持久化、可重放、可评测的一等对象：它从完整轨迹中派生，受合法性与预算约束，并由可配置的策略生成[2,26]。评测上，除了基于真实任务的端到端成功率，还需要覆盖跨轮、跨会话的记忆召回能力，可参考长程对话记忆基准 LoCoMo 的设计[27]以及 slife 的 context-eval 用例。

## 5. 当前实现：输入折叠策略与消息粒度策略

会话是一条连续的消息流：没有 turn 边界，也没有 session（§4.1 的核心约束）。`context.yaml` 用两棵独立的策略树来表达这条流的两个层面：顶层 `input` 决定消息「如何进入」这条流，`messages.live_context` 决定模型「看到」这条流中的哪些消息。

### 5.0 输入折叠策略：input

`context.yaml` 的 `input` 下，每一种策略是一个独立的库（`slife.libs.input.kinds/<kind>/`），策略之间只改变消息的形状，不改变「一条连续消息流」这一前提。当前定义两个策略：

- **`as_tool_pairs`**：所有渠道的输入都通过 harness 工具 `_check_new_input` 的结果进入上下文，模型一次运行的最终 assistant 消息（以及失败/中断的 `[RUN-FAILED:…]`/`[RUN-INTERRUPTED:…]` 记号）通过 `_check_new_answer` 的结果进入上下文，其余工具调用与结果作为普通消息对记录；固定开头用户消息 `user.j2` 是整段对话中唯一的 `user` 消息。`input_messages`、`answer_messages`、`note_messages` 由策略库各自实现。`_check_new_input`/`_check_new_answer` 属于该策略：它们从 `tool_schema.tool_load.autoload` 与目录的模型可见集合中随策略切换而增减。
- **`basic`**（完全不折叠）：所有渠道进入的消息都直接作为 `user` 消息（运行自己的输入携带 `[RUN-PROMPT:{…}]` 前缀，运行中的插话不带该前缀；两者都携带 `channel`），运行的最终回答就是普通的 assistant 消息，失败/中断的记号也是普通 assistant 消息；不插入固定的 `user.j2` 开头消息，也不注册、不列出 `_check_new_input`/`_check_new_answer` 两个工具。

两个策略都保持同一条连续消息流：输入（无论写成工具对还是 `user` 消息）送达后都会触发 `messages.live_context` 策略的选择与重建（后台结果渠道 `async-tool`、`agent-task` 除外，见 §5.3），回答（无论写成 `_check_new_answer` 对还是普通 assistant 消息）都逐条落盘、跨重启恢复。`messages.db` 存的是原生 LLM 消息，与策略无关：切换 `input.policy` 并重启后，已保存的消息在投影给模型时按当前策略重写（`basic` 把 `as_tool_pairs` 的输入/回答工具对拆成普通 `user`/assistant 消息；`as_tool_pairs` 把 `basic` 的普通消息折回工具对，`user.j2` 仍是唯一的 `user` 消息），原始行不被改写，因此两种策略可以交替启动同一个 `messages.db`。TUI 按消息的 `role` 自动适配两种形态：`user` 行画成用户气泡（保留 channel），普通 assistant 行画成回答（携带失败/中断记号时画成 harness 提示行），普通工具调用画成工具面板。eval lane 可以用 `--input-policy as_tool_pairs --input-policy basic`（或 `eval.input_policies`）在同一批 case 上把两个策略作为条件对比较，history 也按策略各自的形状写入。

本节其余部分说明 `message_granularity` 的状态、重建、压缩与可观测性；两者可同时使用，`basic` 只改变消息形态，不改变下列规则。

### 5.1 策略定义与参数

`context.yaml` 中的相关定义如下（省略注释）：

```yaml
messages:
  live_context:
    compact_at: 0.9
    decision_thinking: disabled
    keyword_weight: 1.0
    policy: message_granularity
    policies:
      message_granularity:
        kind: message_granularity
        ceiling: 0.8
        recall_page_limit: 80
        min_similarity: 0.52
        rerank_min_score: 0.3
        decision_output: 4096
        exclude_channels: [async-tool, agent-task]
        exclude_types: [task_response, cancel_task, broadcast]
```

| 参数 | 当前值 | 含义 |
|---|---|---|
| `ceiling` | 0.8 | 历史消息可占的 prompt_window 比例；预算 = ceiling × prompt_window − 固定头部 − 当前运行尾部 |
| `recall_page_limit` | 80 | 每条召回通道最多取回的候选消息数 |
| `min_similarity` | 0.52 | 召回候选的相似度下限 |
| `rerank_min_score` | 0.3 | 交叉编码器重排的分数下限 |
| `decision_output` | 4096 | 每页决策模型的回答额度：单次决策调用的 `max_tokens`，也是分页为回答（keep-list）预留的 token 数；消息粒度的一页可能包含数百条消息，keep-list 可达数千 token（1024 是按 turn 粒度的页定的） |
| `exclude_channels` | `[async-tool, agent-task]` | 后台结果渠道：送达这些渠道的消息（一次性结果）不重新触发选择——无论是折入运行中的一次运行，还是结果到达空闲对话、由它自己开启一次运行；每项按完整渠道名或 `name:` 前缀匹配 |
| `exclude_types` | `[task_response, cancel_task, broadcast]` | 消息开头 marker 的 `type` 字段属于结果或通知（而非新输入）的类型：同样不重新触发选择（折入运行中或开启新运行都一样）；适用于 `peer_agent:<peer>`、`agent:<name>`、`subagent:<name>` 等共享渠道上的 A2A 交换 |
| `compact_at`（surface 共享） | 0.9 | 最近一次调用的总 token 达到 prompt_window 的 90% 时触发自动压缩；0 表示关闭自动压缩 |
| `keyword_weight`（surface 共享） | 1.0 | 混合检索中关键词通道的权重（语义通道恒为 1.0）；`message_search` 与重建的召回读取同一个值，0 表示去掉关键词通道 |
| `decision_thinking`（surface 共享） | disabled | 决策调用是否请求模型思考：`enabled` 请求模型配置的 thinking，`omit` 不发 thinking 字段（用模型默认），`disabled` 显式关闭；省略该键时代码默认 `enabled`；参考配置选 `disabled` |

修改 `context.yaml` 后需要重启 slife 才生效。

### 5.2 状态：消息保留表与消息地址

在 `message_granularity` 中，View 由三部分组成：固定头部（系统提示词，以及 `as_tool_pairs` 下由 `user.j2` 渲染的固定开头用户消息；`basic` 下没有后者）、持久保留的已保存消息、当前运行尚未落盘的消息尾部（carried tail）；运行内的临时隐藏再从中减去一部分消息。

Live state `MGState` 有两类字段。持久化的只有 `kept`：已保存消息的消息行 id（整数），按时间排序。`hidden`（本次运行被隐藏的消息）、`compact_hold`（本次运行是否停止再次自动压缩）、`rebuilt`（本次运行是否已重建）与 `run_opening`（当前运行消息在消息列表中的起点）只在运行内有效。当前运行的消息不进入 `kept`，它们随运行尾部整体携带。

消息地址有两种形式：已保存消息为其 `messages.db` 行 id，当前运行的消息为 `cur.{index}`（从运行起点起计）。系统提示词与开头用户消息不是行，也不进入 `kept`。这些地址只在 harness 状态、决策文档与 trace 中使用，智能体看不到任何消息 id：`_context_select` 与 `_context_trim` 都不接受参数。

恢复时，harness 解码 `context.message_ids`，按 `kept` 中的 id 从消息库取回消息行，再用 `render_kept` 按原顺序重建 View：每条被保留的消息带上内部 `_mid`（行 id），前面是固定头部，最后拼上当前运行尾部。缺失或不可读的消息会作为错误上报，而不是被静默丢掉。一次运行结束时，`on_run_saved` 把该次运行写入的每条消息的 id 追加进 `kept`。

### 5.3 每条输入后的重建：select → recall → screen → closure → budget

每一条送达的输入消息（运行的首条输入，以及运行中折入的消息——在 `as_tool_pairs` 下经 `_check_new_input` 进入，在 `basic` 下作为 `user` 消息进入）送达之后，harness 都会自动调用一次 `_context_select`；例外是结果与通知类的送达——由策略设置的 `exclude_channels`（默认 `[async-tool, agent-task]`：后台工具调用的结果 `async-tool:<tool>` 与 agent task 的回答 `agent-task:<name>`，定时运行也以它到达）和 `exclude_types`（默认 `[task_response, cancel_task, broadcast]`：A2A 消息开头 `[PeerAgent:{…}]`/`[Agent:{…}]`/`[Subagent:{…}]` marker 的 `type` 字段）列出——它们是一次性的结果或通知而不是新输入，折入正在运行的一次运行时不重新触发选择（`input_delivered` 对这些送达保留 `rebuilt` 标志）。A2A 语义上：普通消息（`message`、`group_message`）与 task 消息（`task_request`、`task_input`、`approval`）都是新输入，会重新触发选择；task 的结果（`task_response`，含 unreachable/acknowledged 通知）、任务撤回（`cancel_task`）与 fire-and-forget 事件（`broadcast`）不触发。若结果到达时没有运行在跑、由它开启一次新的运行，该次运行开头的选择照常发生。智能体在运行中也可以自己再次调用它。重建在上下文插件（store 侧）的管线中完成：先由决策模型给出「保留清单」和可选的召回条件，必要时召回历史消息，再让决策模型在「保留的 + 召回的」完整行上做最终筛选，最后由 harness 做合法性闭合与消息预算裁剪。重建成功后，本次运行的临时隐藏被清空，视图回到持久状态。

#### （1）消息文档

决策模型读到的是一份内存中的消息文档，而不是智能体自己的消息数组，也不是一个文件。文档由页眉与消息行组成；文档行把**原始消息原样**（即 `messages.db` 的 `message` 列，标准 LLM 消息）放进 `message` 字段，另加 `id`、`at`、`tokens` 等附加字段：

- **页眉**在每一页重复出现，包含固定头部中的开头用户消息（以标准消息 JSON 行渲染；系统提示词不进入决策文档——它固定、不可选，只在消息预算中计费）、决策时刻（`NOW: <YYYY-MM-DDTHH:MM+HH:MM>`）、最近一次调用的用量与当前消息预算、以及手中消息的计数与估算 token 数；运行中的 `cur.*` 消息始终保留。
- **消息行**每行是一条 JSON：`id`（地址）、`at`（消息写入时间，按 `YYYY-MM-DDTHH:MM+HH:MM` 渲染，取信封 `_at`：当前运行的消息是创建时打上的时间，已保存消息在恢复进实时列表时由运行时把其行上的 `created_at` 放进 `_at` 信封）、`tokens`、`message`（原始 LLM 消息原样：`role`/`content`/`tool_calls`/`tool_call_id`/`thinking`，不含任何 `_` 前缀信封键，运行提示前缀已去掉）；折进来的输入行额外带 `channel`（来自哪个渠道，信封 `_channel`，已保存消息恢复时由行上的 `channel` 列带上）；固定行带 `fixed: true`。行上不再有 `kind`、`text` 这类二次渲染字段。

所有行按页打包，页预算为「prompt_window − 指令模板 − 决策输出预留 `decision_output` − 页眉」，以消息为粒度：整条消息装页，单条消息自身超过页预算时不拆分，而是独占一页。只有包含当前运行消息的那一页会询问召回条件（若没有任何当前运行行，则最后一页询问）。

每一页对应一次独立的、一次性的决策调用：system 是这一角色的契约模板，user 是这一页的文档。决策模型只在回复文本中输出一个 JSON 对象（无散文、不调用工具）；上下文插件解析它，由 harness 执行召回、闭合与预算裁剪。调用是否请求 thinking 由 `decision_thinking` 决定。

#### （2）第一次选择：keep-list 与召回条件

第一次选择让决策模型输出一个 JSON 对象，包含 keep-list 和召回条件：

- `keep` 列出要保留的已保存消息 id；未列出的不保留，空数组 `[]` 表示不保留本页任何已保存消息。运行中的消息（`cur.*`）随运行整体携带、始终保留；不在本页的 id 会被忽略并记入日志。
- `recall` 只在含当前运行消息的页上填写，描述要从消息日志召回什么：`sentences`（按语义检索的若干问句）、`query`（按关键词检索的词）、`since`/`until`（时间范围）、`anchor`（从时间段的新端还是旧端取）。五个字段始终给出，为空表示不使用；全为空即不召回。

决策模型没有回答或回答不可解析时，该页的行一条也不丢（fail-open），原因写入报告的 `decision` 注记。若某一页的 keep-list 只列出了文档中不存在（或页内不存在）的 id，该页按全部保留处理。

#### （3）召回

召回直接在消息日志上进行：每条消息（包括工具结果）都进入关键词索引并按块进入向量索引。它走消息库的混合检索（语义与关键词，关键词通道权重为 `keyword_weight`），每条通道最多取 `recall_page_limit`（当前 80）个候选；已在手中的消息不参与召回。有相似度度量的候选先过 `min_similarity` 的下限（仅被关键词命中、没有相似度度量的候选豁免），再在可用的交叉编码器下按 `rerank_min_score` 过滤并重排。通过的全部候选按命中排名交给筛选，**召回阶段自身不做预算控制**。只给时间段、不给问句或关键词的召回同样可以工作，此时 `anchor` 决定取时间段哪一端的消息。

#### （4）筛选

若有召回的候选，管线会发起第二次决策调用，决策模型再输出一个 JSON keep-list。它看到的是合并后的完整消息，按优先级排列：先是在第一次选择中被保留的消息，再是按命中排名排列的召回消息。未列出的消息不保留（运行中的消息始终携带）。若这次调用失败或回答不可读，harness 保留合并行集中的全部消息，并把 `screen` 注为 `failed` 或 `unreadable`。若没有召回，第一次选择的保留集直接成为最终候选。

#### （5）合法性闭合

合法性由 harness 保证，而非交给模型。对任一时刻的保留集，`close` 反复补齐两类约束，直到不再变化：

1. **工具交换保持完整**：一条带 `tool_calls` 的 assistant 消息与响应它各个调用的工具结果，只要其中任何一条被保留，同一交换的全部成员都保留（`_check_new_input` 与 `_check_new_answer` 的工具对同样如此）。
2. **固定行**：当前运行的开场 `cur.0` 与视图的最后一条非系统消息（frontier）始终保留。

#### （6）消息预算裁剪

历史消息的预算为

`budget = int(prompt_window × ceiling) − (固定头部 tokens + 当前运行尾部 tokens)`

其中 `ceiling` 当前为 0.8。当前运行的消息不被这条预算裁剪：它们整体携带，是计算预算时的成本项。

闭合之后，保留的行按「原子（atom）」分组：同一个工具交换的成员是一个原子（原子正是上面闭合关系的连通分量）。若保留行的估算 token 总数仍超过预算，就**按时间从最早开始整原子地丢弃**，直到不超预算为止。带固定行的原子不丢；如果仅固定原子就超预算，裁剪在此停下，而不是拒绝这次选择。可见，决策模型的 keep-list 是一种偏好，预算才是 harness 的硬边界。

#### （7）渲染与报告

最终保留的 id 集合决定了新的 `kept`。harness 按 id 从消息库中取出这些消息，经 `render_kept` 按原时间顺序渲染，加上固定头部与当前运行尾部，得到这次运行真正提交给模型的消息列表。新状态在需要发布时写回 `context.message_ids`（`{"kept": [...]}`）；若列表有变化，或本次运行曾隐藏过消息，还会刷新视图（`ContextRebuilt` 事件）。`_context_select` 返回一行报告，每个数字都带单位，例如：

`kept 0/6 message(s) in hand (+2 running fixed), recalled 73 message(s) from 225 outside, screen kept 0/73 message(s), final keep 1 message(s), estimated message tokens ~1,909 (0.3%).`

其中 `kept/in_hand` 只计手中保留的已保存消息，当前运行的行另记 `running fixed`；`recalled` 是召回的消息数，`outside` 是库中其余消息数；`screen kept` 是筛选阶段在合并候选中保留的条数与候选总数（kept/offered）；`final keep` 是重建后非系统消息的总数。必要时还会带上 `rerank`、`screen`、`budget trimmed N message(s)`、`decision` 等注记。

### 5.4 运行内压缩：_context_trim

当最近一次模型调用的总 token 数达到 `prompt_window × compact_at`（当前 0.9）时，harness 在调用模型前自动触发 `_context_trim`；智能体也可以在同一次运行中自己调用。若 `compact_at` 为 0、本次运行已经处于 `compact_hold`、或视图中没有可丢的行，则不会触发。

压缩同样是一次性的决策调用，文档覆盖当前可见的消息（固定头部、持久保留的消息与当前运行尾部，减去本次运行已经 `hidden` 的消息）。决策模型在回复中输出一个 JSON keep-list，harness 用与重建相同的闭合规则补齐（工具交换、固定行）。与重建不同的是：**压缩不施加任何消息预算**——视图只按决策未保留的条目缩小。

被丢掉的消息 id 加入本次运行的 `hidden`。`hidden` 只在本次运行内有效、从不持久化：下一次运行开始时清空，视图回到完整的持久状态。若本次运行一条都没丢（或决策失败、回答不可读），则置 `compact_hold`，不再自动重试，直到下一次运行或一次 `_context_select` 重建把它清掉。`_context_trim` 的返回会说明丢了几条，并强调消息日志保留每一条、下一次运行仍从完整对话开始。

### 5.5 live_context 的三种 kind 与评测

会话天生是消息粒度的。`context.yaml` 定义并可选三种 `messages.live_context` kind，它们共用同一种状态编码 `{"kept": [消息行 id, ...]}`，因此切换策略并重启后同一个 `messages.db` 仍然可读：

- **`message_granularity`**：§5.1–§5.4 描述的完整流程——决策模型给出 keep-list 与召回条件，召回、筛选、闭合与预算裁剪，并有自动/手动压缩。
- **`model_managed`**：智能体自己管理视图。它用 `_context_view` 读取视图（含 prompt 窗口、投影 token 数与硬上限）或把视图设为指定 id 集合，用 `message_list`/`message_read`/`message_search` 查消息日志；没有决策模型、召回、筛选与固定行，harness 只保证合法性（工具交换保持完整）并在每次模型调用前用确定性的 `_context_fit` 执行硬上限（`fit_at`，默认 0.9 的 prompt 窗口），按整原子从最早丢弃，并为自己的报告对留出余量。
- **`static_window`**：评测基线，固定视图、无决策模型、无召回/筛选/闭合/压缩、无 harness 工具；视图就是初始种子（case 的 `context`）加上每次保存追加的 id——种子为全部历史时是 whole-context 条件，种子为最近若干交换时是 recency-window 条件。

同一 kind 可以在 `context.yaml` 中以不同名字定义多份不同参数的策略，放进同一个评测矩阵比较；`eval.policies` 默认列出 `message_granularity` 与 `model_managed`。

### 5.6 可观察、可重放与可评测

打开 `trace.enabled` 后，每一次重建都向独立于对话存储的 JSONL 写入一条事件（`v: 2`）：策略名与 kind、设置、prompt_window 与最近用量、`in_hand`（手中的消息 id，当前运行为 `cur.N`）、`outside`、`pages`/`screen_pages`、`head_tokens`/`carried_tokens`/`base_cost`/`budget`、第一次选择的保留 `keep`、召回条件 `recall` 与其漏斗 `recall_funnel`（以消息 id 计）、召回的结果 `recalled`、筛选状态 `screen` 与 `screen_offered`/`screen_kept`、预算裁剪前的 `pre_trim`、最终 `final` 与被裁掉的 `trimmed`、渲染后的 `tokens` 以及是否 `changed`。即使不打开 trace，运行日志也会记录 `message_select_decided`、`message_recall_funnel`、`message_screen_decided` 和 `recall_rebuilt` 的最终计数。

离线重放（`slife.lab.replay`）对 `message_granularity` 事件重算策略负责的那部分算术（`static_window` 不写重建事件；`model_managed` 写自己的视图重建事件，两者的重放都直接采用记录的 `final`）：召回顺序由记录的漏斗按新策略的 `min_similarity`、`rerank_min_score` 重新门控；第一次选择与筛选的 keep 结果取自记录；闭合、消息预算（可由 `--ceiling` 覆盖）与预算裁剪根据消息库中的原始行重新计算。改变 surface 的 `keyword_weight` 或定义的 `recall_page_limit` 会影响线上检索本身，无法离线重算，报告把它们标为「继承」。`matches_recorded` 给出重放结果是否与记录的 `final` 一致。

在真实流水线的评测（`slife.lab.eval`）中，case 的 `history` 按所选 `input` 策略的形状写入消息库（`as_tool_pairs` 下为 `_check_new_input` / `_check_new_answer` 工具对，`basic` 下为普通 `user` / assistant 消息），`context` 与 `relevant` 按 history exchange 编号指定初始上下文与标注；`--input-policy`（或 `eval.input_policies`）可把两个输入策略作为 `<live>+<input>` 条件对参与同一矩阵与配对比较；exchange 可带 `at`，写入消息库时使用该真实写入时间，因此基于真实对话构建的 case 保留原来的时间线；任务提示写在 `messages` 字段中。每个条件产出成功率、context recall、token 成本、模型调用次数、上下文大小与重建次数等指标，并可做条件间的配对比较。运行自身的 usage 不含决策与筛选调用（§5.3），因此 context 插件把每次决策调用（`select`/`screen`/`trim`）的 kind、agent、模型、usage、耗时与错误报告给 observer，eval lane 将其记录为 `decisions-<n>.jsonl` 并在每行与汇总中单独计为 `decision_usage`/`all_tokens`，使需要额外决策调用的策略与不调用决策模型的策略按完整成本比较。基于真实对话的 `context-eval/real-turns-cases.yaml` 用真实写时间戳，探针允许模型查阅历史消息工具但禁止联网搜索，使 `message_granularity` 与 `model_managed` 都能各自通过自身机制作答。

### 5.7 小结：与设计方向的对应

回到 4.3 的设计方向：View 就是由 `kept` 消息 id 集合决定的持久保留消息加上固定头部与当前运行尾部，始终受 `ceiling` 预算约束；合法性由闭合规则统一保证；View 跨启动由 `context.message_ids` 持久化、按 id 从消息库重建；策略与参数写在 `context.yaml`，并通过 trace、离线重放与 eval lane 进入研究闭环。每条消息单独入库，也避免了运行被中断时整轮丢失：中断的运行保留它已经产生的每一条消息。不设 turn 与 session 的概念也与人类行为一致——人没有 turn 的概念，可以在任何时刻插话。

## 参考文献

[1] Yao, S., Zhao, J., Yu, D., et al. ReAct: Synergizing Reasoning and Acting in Language Models. ICLR 2023. arXiv:2210.03629. https://arxiv.org/abs/2210.03629

[2] Mei, L., Yao, J., Ge, Y., et al. A Survey of Context Engineering for Large Language Models. arXiv:2507.13334, 2025. https://arxiv.org/abs/2507.13334

[3] Liu, N. F., Lin, K., Hewitt, J., et al. Lost in the Middle: How Language Models Use Long Contexts. Transactions of the Association for Computational Linguistics, 2024, 12: 157–173. DOI: 10.1162/tacl_a_00638.

[4] Hsieh, C.-P., Sun, S., Kriman, S., et al. RULER: What's the Real Context Size of Your Long-Context Language Models? COLM 2024. DOI: 10.52202/087200-0102. arXiv:2404.06654.

[5] Bai, Y., Lv, X., Zhang, J., et al. LongBench: A Bilingual, Multitask Benchmark for Long Context Understanding. ACL 2024. DOI: 10.18653/v1/2024.acl-long.172.

[6] Baddeley, A. D., & Hitch, G. Working Memory. In: Psychology of Learning and Motivation, Vol. 8. 1974: 47–89. DOI: 10.1016/S0079-7421(08)60452-1.

[7] Miller, G. A. The Magical Number Seven, Plus or Minus Two: Some Limits on Our Capacity for Processing Information. Psychological Review, 1956, 63(2): 81–97. DOI: 10.1037/h0043158.

[8] Cowan, N. The Magical Number 4 in Short-Term Memory: A Reconsideration of Mental Storage Capacity. Behavioral and Brain Sciences, 2001, 24(1): 87–114. DOI: 10.1017/S0140525X01003922.

[9] Squire, L. R. Memory Systems of the Brain: A Brief History and Current Perspective. Neurobiology of Learning and Memory, 2004, 82(3): 171–177. DOI: 10.1016/j.nlm.2004.06.005.

[10] Anderson, J. R., & Schooler, L. J. Reflections of the Environment in Memory. Psychological Science, 1991, 2(6): 396–408. DOI: 10.1111/j.1467-9280.1991.tb00174.x.

[11] Zhang, Z., Bo, X., Ma, C., et al. A Survey on the Memory Mechanism of Large Language Model based Agents. arXiv:2404.13501, 2024. https://arxiv.org/abs/2404.13501

[12] Clark, A., & Chalmers, D. The Extended Mind. Analysis, 1998, 58(1): 7–19. DOI: 10.1093/analys/58.1.7.

[13] Sparrow, B., Liu, J., & Wegner, D. M. Google Effects on Memory: Cognitive Consequences of Having Information at Our Fingertips. Science, 2011, 333(6043): 776–778. DOI: 10.1126/science.1207745.

[14] Park, J. S., O'Brien, J. C., Cai, C. J., et al. Generative Agents: Interactive Simulacra of Human Behavior. UIST 2023. DOI: 10.1145/3586183.3606763. arXiv:2304.03442.

[15] Shinn, N., Cassano, F., Gopinath, A., et al. Reflexion: Language Agents with Verbal Reinforcement Learning. NeurIPS 36, 2023. DOI: 10.52202/075280-0377. arXiv:2303.11366.

[16] Packer, C., Wooders, S., Lin, K., et al. MemGPT: Towards LLMs as Operating Systems. arXiv:2310.08560, 2023. https://arxiv.org/abs/2310.08560

[17] Yang, J., Jimenez, C. E., Wettig, A., et al. SWE-agent: Agent-Computer Interfaces Enable Automated Software Engineering. NeurIPS 37, 2024. DOI: 10.52202/079017-1601. arXiv:2405.15793.

[18] Xu, B., Peng, Z., Lei, B., et al. ReWOO: Decoupling Reasoning from Observations for Efficient Augmented Language Models. arXiv:2305.18323, 2023. https://arxiv.org/abs/2305.18323

[19] Jiang, H., Wu, Q., Lin, C.-Y., et al. LLMLingua: Compressing Prompts for Accelerated Inference of Large Language Models. EMNLP 2023. DOI: 10.18653/v1/2023.emnlp-main.825. arXiv:2310.05736.

[20] Zhou, W., Jiang, Y. E., Cui, P., et al. RecurrentGPT: Interactive Generation of (Arbitrarily) Long Text. arXiv:2305.13304, 2023. https://arxiv.org/abs/2305.13304

[21] Wu, X., Li, K., Zhao, Y., et al. ReSum: Unlocking Long-Horizon Search Intelligence via Context Summarization. arXiv:2509.13313, 2025. https://arxiv.org/abs/2509.13313

[22] Greshake, K., Abdelnabi, S., Mishra, S., et al. Not What You've Signed Up For: Compromising Real-World LLM-Integrated Applications with Indirect Prompt Injection. AISec 2023. DOI: 10.1145/3605764.3623985. arXiv:2302.12173.

[23] Chhikara, P., Khant, D., Aryan, S., et al. Mem0: Building Production-Ready AI Agents with Scalable Long-Term Memory. ECAI 2025. DOI: 10.3233/FAIA251160. arXiv:2504.19413.

[24] Xu, W., Liang, Z., Mei, K., et al. A-MEM: Agentic Memory for LLM Agents. NeurIPS 38, 2025. DOI: 10.52202/085713-0593. arXiv:2502.12110.

[25] Horvitz, E. Principles of Mixed-Initiative User Interfaces. CHI 1999. DOI: 10.1145/302979.303030.

[26] Zhang, Q., Hu, C., Upasani, S., et al. Agentic Context Engineering: Evolving Contexts for Self-Improving Language Models. arXiv:2510.04618, 2025. https://arxiv.org/abs/2510.04618

[27] Maharana, A., Lee, D.-H., Tulyakov, S., et al. Evaluating Very Long-Term Conversational Memory of LLM Agents. ACL 2024. DOI: 10.18653/v1/2024.acl-long.747. arXiv:2402.17753.
