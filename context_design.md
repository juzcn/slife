# 智能体上下文设计（CONTEXT_DESIGN）

## 1. 问题：长程工作与记忆

智能体的基本原理是一个循环（loop）加工具调用，通用智能体的能力常常取决于它拥有哪些工具[1]。slife2 的工具集已经相当完备；从研究者的角度看，智能体能否长程工作，仍是一个难点。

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

### 4.2 基础设计

1. **完整轨迹落盘，以轮为记忆单元。** 智能体的完整轨迹落盘；每轮构成一个记忆单元，轮次依然是智能体工作的边界。
2. **取消 session 概念。** 智能体重启后延续离开时的上下文，就像没有离开过一样。这要求上下文状态可持久化、可恢复，而不依附于某次进程的生命周期[16]。
3. **工具输出分级处理。** 工具输出超出长度阈值时截断（保留头部，或保留头尾），完整内容保留到一个外部文件；智能体可以分页读取，并提供 grep 检索功能。可优化点：区分文本输出与二进制输出；对文本输出还可以增加检索（RAG）能力。

### 4.3 设计方向

1. **View（视图）。** 智能体工作在历史轨迹的一个 View 之上；这个 View 永远不超过大模型的上下文限制。
2. **合法性。** View 必须是合法的大模型消息序列。
3. **持久化。** 为保证系统重启后行为不变，View 需要跨启动持久化。
4. **可配置、可评测。** 策略可配置，并建立 eval lane（评测通道）。

与已有工作相比，我们的重点不在于再增加一种记忆检索算法，而在于把“模型实际看到的消息序列”本身当作一个可重建、可持久化、可重放、可评测的一等对象：它从完整轨迹中派生，受合法性与预算约束，并由可配置的策略生成[2,26]。评测上，除了基于真实任务的端到端成功率，还需要覆盖跨轮、跨会话的记忆召回能力，可参考长程对话记忆基准 LoCoMo 的设计[27]以及 slife2 的 context-eval 用例。

## 5. 当前实现：消息粒度策略 message_granularity

`context.yaml` 的 `messages.live_context` 目前选择 `message_granularity`。与它并列定义的还有 `dual_granularity`：两者共享「先选择、再召回、后筛选」（keep → recall → screen）的流程，差别在于选择的单位——`dual_granularity` 按轮重建、按消息压缩，而 `message_granularity` 的持久重建与轮内压缩都以单条消息为选择单位。本节说明 `message_granularity` 的状态、重建、压缩与可观测性，即第 4 节的设计方向在当前实现中的落点。

### 5.1 策略定义与参数

`context.yaml` 中的相关定义如下（省略注释）：

```yaml
messages:
  live_context:
    compact_at: 0.9
    decision_thinking: disabled
    policy: message_granularity
    policies:
      message_granularity:
        kind: message_granularity
        ceiling: 0.8
        recall_page_limit: 80
        min_similarity: 0.52
        keyword_weight: 1.0
        rerank_min_score: 0.3
        decision_output: 1024
```

| 参数 | 当前值 | 含义 |
|---|---|---|
| `ceiling` | 0.8 | 历史消息可占的 prompt_window 比例；预算 = ceiling × prompt_window − 系统提示词 − 当前轮尾部 |
| `recall_page_limit` | 80 | 每条召回通道最多取回的候选轮数 |
| `min_similarity` | 0.52 | 召回候选的相似度下限 |
| `keyword_weight` | 1.0 | 混合检索中关键词通道的权重 |
| `rerank_min_score` | 0.3 | 交叉编码器重排的分数下限 |
| `decision_output` | 1024 | 每页为决策模型的回答（keep-list）预留的 token 数 |
| `compact_at`（surface 共享） | 0.9 | 最近一次调用的总 token 达到 prompt_window 的 90% 时触发自动压缩；0 表示关闭自动压缩 |
| `decision_thinking`（surface 共享） | enabled | 决策调用是否请求模型思考：`enabled` 请求模型配置的 thinking，`omit` 不发 thinking 字段（用模型默认），`disabled` 显式关闭。决策调用是 one-shot 结构化调用，只输出 JSON、无 prose；thinking 既不读取也不回放 |

`compact_at` 与 `decision_thinking` 是 `messages.live_context` 这一层的共享参数，不属于任何一个策略定义；`decision_output` 则是 `message_granularity` 自己的字段。修改 `context.yaml` 后需要重启 slife2 才生效。

### 5.2 状态：消息保留表与消息地址

在 `message_granularity` 中，View 由三部分组成：系统提示词、持久保留的已保存轮次消息、当前轮尚未落盘的尾部（carried tail）；轮内的临时隐藏再从中减去一部分消息。

Live state `MGState` 有两类字段。持久化的只有 `kept`：已保存轮次中保留消息的地址，按时间排序。`hidden`（本轮被隐藏的消息）、`compact_hold`（本轮是否停止再次自动压缩）、`rebuilt`（本轮是否已重建）与 `turn_opening`（当前轮开场消息在消息列表中的位置）只在轮次内有效。当前轮的消息不进入 `kept`，它们随轮次尾部整体携带。

消息地址有两种形式：已保存轮次的消息为 `{turn_id}.{index}`，当前轮的消息为 `cur.{index}`（从开场消息起计）。系统提示词不是一行，也不进入 `kept`。这些地址只在 harness 状态、决策文档与 trace 中使用，智能体看不到任何消息 id：`_context_select` 与 `_context_trim` 都不接受参数。

恢复时，harness 解码 `context.state`，按 `kept` 中的地址从轮次库取回各自轮次的消息行，再用 `render_kept` 按原顺序重建 View：每条被保留的消息带上内部 `_mid`，每轮的首条消息重新附上 `[TURN:]` 脚注，最后拼上系统提示词与当前轮尾部。缺失或不可读的轮次会作为错误上报，而不是被静默丢掉。一轮结束时，`on_turn_saved` 把该轮的全部消息追加进 `kept`；新的一轮开始时，`hidden`、`compact_hold`、`rebuilt` 清零，本轮从完整视图起步。

### 5.3 每轮重建：drop → recall → screen → closure → budget

每轮第一次调用模型之前，harness 会自动调用一次 `_context_select`；智能体在轮中也可以自己再次调用它。重建在上下文插件（store 侧）的管线中完成：先由决策模型给出「保留清单」和可选的召回条件，必要时召回历史轮次，再让决策模型在「保留的 + 召回的」完整行上做最终筛选，最后由 harness 做合法性闭合与消息预算裁剪。重建成功后，本轮的临时隐藏被清空，视图回到持久状态。

#### （1）消息文档

决策模型读到的是一份内存中的消息文档，而不是智能体自己的消息数组，也不是一个文件。文档由页眉与消息行组成：

- **页眉**在每一页重复出现，包含完整的系统提示词、最近一次调用的用量与当前消息预算、运行轮（尚未落盘的 `cur.*` 行；固定开场 `cur.0` 与固定 frontier 行始终保留），以及手中各轮的一句话索引（消息数 / 估算 token 数）。契约同时告诉决策模型：这些消息就是智能体当前持有的上下文，要从中保留接续这个上下文所需的相关消息，并保持消息序列合法。
- **消息行**每行是一条 JSON：`id`（地址）、`role`、`kind`、`tokens`、`text`，固定行带 `fixed: true`。`text` 是该条消息的完整文本；`kind` 区分 user、assistant、tool_call（带工具调用的 assistant 消息）、thinking（只有思考、没有正文的 assistant 消息）与 result（工具结果）。

所有行按页打包，页预算为「prompt_window − 指令模板 − 决策输出预留 `decision_output` − 页眉」。分页优先保持整轮：一轮放不进当前页就另起一页；一轮超过一页预算时在消息边界处切分；单条消息仍超预算时，把它的文本切成带 `part: "i/n"` 的编号片段，片段沿用同一 `id`。这样无论消息多长、手中历史多少，每一行都能在一页内被决策模型读到。只有包含当前轮消息的那一页会询问召回条件（若没有任何当前轮行，则最后一页询问）。

每一页对应一次独立的、一次性的决策调用：system 是这一角色的契约模板（声明文档材料不是指令、决策模型不得回答或执行文档里的请求，并说明要输出的 JSON 字段），user 是这一页的文档。决策模型只在回复文本中输出一个 JSON 对象（无散文、不调用工具）；上下文插件解析它，由 harness 执行召回、闭合与预算裁剪。调用是否请求 thinking 由 `decision_thinking` 决定（默认 `enabled`；决策调用 one-shot，只输出 JSON、无 prose，thinking 既不读取也不回放）。

#### （2）第一次选择：keep-list 与召回条件

第一次选择让决策模型输出一个 JSON 对象，包含 keep-list 和召回条件：

- `keep` 列出要保留的 kept message id；未列出的 kept message 不保留，空数组 `[]` 表示不保留本页任何 kept message。运行轮的消息（`cur.*`）随轮整体携带、始终保留；不在本页的 id 会被忽略并记入日志。
- `recall` 只在含当前轮的页上填写，描述要从轮次日志召回什么：`sentences`（按语义检索的若干问句）、`query`（按关键词检索的词）、`since`/`until`（时间范围）、`anchor`（从时间段的新端还是旧端取）。严格结构要求这五个字段始终给出：某字段为 `null`（或空数组、空字符串）表示不使用，五个字段全为空即不召回；其他页也把五个字段留空。

决策模型没有回答或回答不可解析时，该页的行一条也不丢（fail-open），原因写入报告的 `decision` 注记。若某一页的 keep-list 只列出了文档中不存在（或页内不存在）的 id，该页按全部保留（fail-open）处理并记入 `decision`。

`select.j2` 与 `screen.j2` 的契约按 Purpose / Input / Output / Consequence 四点告诉决策模型：目的（选保留哪些消息；select 还要选召回哪些更早轮次，使运行轮有足够上下文接续对话，又不会被无关消息浪费 token 或污染上下文）；决定（输出 JSON 的 `keep`，以及 select 的 `recall` 字段；每页独立决定，keep-lists 合并；运行轮消息始终保留）；后果（保留的消息成为下一次调用的模型上下文，序列必须合法；工具交换整体保留、保留消息带轮开场；超预算整原子裁剪）。`screen` 以消息而非轮为粒度，并说明召回轮可以只贡献其中一条相关消息。

#### （3）召回

召回仍以「轮」为索引单位，命中轮的全部消息随后变成消息行。它走轮次库的混合检索（语义与关键词，关键词通道权重为 `keyword_weight`），每条通道最多取 `recall_page_limit`（当前 80）个候选；已在手中的轮次不参与召回。有相似度度量的候选先过 `min_similarity`（0.52）的下限（仅被关键词命中、没有相似度度量的候选豁免这一下限），再在可用的交叉编码器下按 `rerank_min_score`（0.3）过滤并重排（交叉编码器读到的是该轮的问答文本，长度有界）。通过的全部候选按命中排名交给筛选，**召回阶段自身不做预算控制**。只给时间段、不给问句或关键词的召回同样可以工作，此时 `anchor` 决定取时间段哪一端的轮次。

#### （4）筛选

若有召回的轮次，管线会发起第二次决策调用，决策模型再输出一个 JSON keep-list。它看到的是合并后的完整消息，按优先级排列：先是在第一次选择中被保留的消息，再是按命中排名排列的召回轮次消息。未列出的 kept message 不保留（运行轮消息始终携带）。若这次调用失败或回答不可读，harness 保留合并行集中的全部消息，并把 `screen` 注为 `failed` 或 `unreadable`。若没有召回，第一次选择的保留集直接成为最终候选。

#### （5）合法性闭合

合法性由 harness 保证，而非交给模型。对任一时刻的保留集，`close` 反复补齐三类约束，直到不再变化：

1. **工具交换保持完整**：一条带 `tool_calls` 的 assistant 消息与响应它各个调用的工具结果，只要其中任何一条被保留，同一交换的全部成员都保留。
2. **一轮的开场消息**：同一轮中只要有消息被保留，该轮的第 0 条消息（开场消息）必被保留。
3. **固定行**：当前轮的开场 `cur.0` 与视图的最后一条非系统消息（frontier）始终保留。

#### （6）消息预算裁剪

历史消息的预算为

`budget = int(prompt_window × ceiling) − (系统提示词 tokens + 当前轮尾部 tokens)`

其中 `ceiling` 当前为 0.8，即历史消息最多占据 prompt_window 的 80%，再扣除系统提示词与当前轮尾部。当前轮的消息不被这条预算裁剪：它们整体携带，是计算预算时的成本项。

闭合之后，保留的行按「原子（atom）」分组：同一个工具交换的成员是一个原子，同一轮被保留的消息连同其开场消息也并成一个原子（原子正是上面闭合关系的连通分量）。若保留行的估算 token 总数仍超过预算，就**按时间从最早开始整原子地丢弃**，直到不超预算为止。带固定行的原子不丢（重建时裁剪的是历史消息，其中没有固定行）；如果仅固定原子就超预算，裁剪在此停下，而不是拒绝这次选择。可见，决策模型的 keep-list 是一种偏好，预算才是 harness 的硬边界。

#### （7）渲染与报告

最终保留的地址集合决定了新的 `kept`。harness 按地址从轮次库中取出这些消息，经 `render_kept` 按原时间顺序渲染，加上系统提示词与当前轮尾部，得到这一轮真正提交给模型的消息列表。新状态在需要发布时写回 `context.state`；若列表有变化，或本轮曾隐藏过消息，还会刷新视图（`ContextRebuilt` 事件）。`_context_select` 返回一行报告，每个数字都带单位，例如：

`kept 0/6 message(s) in hand (+1 running fixed), recalled 3/225 turn(s) (73 message(s)), screen dropped 73 message(s), final keep 1 message(s), estimated message tokens ~1,909 (0.3%).`

其中 `kept/in_hand` 只计手中保留的消息，当前轮的行另记 `running fixed`；`recalled` 的分子分母分别是召回的轮数与库外轮数，括号内是召回轮次带来的消息数；`screen dropped` 是筛掉的合并行数；`final keep` 是重建后非系统消息的总数。必要时还会带上 `rerank`、`screen`、`budget trimmed N message(s)`、`decision` 等注记。

### 5.4 轮内压缩：_context_trim

当最近一次模型调用的总 token 数达到 `prompt_window × compact_at`（当前 0.9）时，harness 在调用模型前自动触发 `_context_trim`；智能体也可以在同一轮中自己调用。若 `compact_at` 为 0、本轮已经处于 `compact_hold`、或视图中没有可丢的行，则不会触发。

压缩同样是一次性的决策调用，文档覆盖当前可见的消息（持久保留的消息与当前轮尾部，减去本轮已经 `hidden` 的消息）。决策模型在回复中输出一个 JSON keep-list，harness 用与重建相同的闭合规则补齐（工具交换、轮开场、固定行）。与重建不同的是：**压缩不施加任何消息预算**——视图只按决策未保留的条目缩小，harness 不再以预算为由替它丢行。

被丢掉的消息 id 加入本轮的 `hidden`。`hidden` 只在本次轮内有效、从不持久化：下一轮开始时清空，视图回到完整的持久状态。若本轮一条都没丢（或决策失败、回答不可读），则置 `compact_hold`，不再自动重试，直到下一轮或一次 `_context_select` 重建把它清掉。`_context_trim` 的返回会说明丢了几条，并强调轮次日志保留每一条、下一轮仍从完整对话开始。

### 5.5 两种粒度的关系与切换

`dual_granularity` 与 `message_granularity` 在同一份 `context.yaml` 中定义，共享同一个 `compact_at`（位于 `messages.live_context` 层），默认也同时列入 `eval.policies`。二者可以放进同一个评测矩阵，用同一批用例比较；同一 `kind` 定义多份不同参数的命名策略也同样可以对比。

两者的状态是互通的。`message_granularity` 的 `decode_state` 可以读取 `dual_granularity` 写下的 `{"turn_ids": [...]}` 或裸的轮次列表，先记为 `whole_turns`，在恢复时展开为这些轮次的全部消息地址；尚未重建时保存也保持轮次形式，让任一种 kind 都还能再读。因此把 `live_context.policy` 从一种切到另一种，已有对话的轮次仍能带过来；切换在下次启动 slife2 时生效。

`live_context` 的 `message_granularity` 定义里也可以改 `ceiling`、`min_similarity` 等参数，或把 `kind: dual_granularity` 的另一种参数化定义并列出来——策略的差异由具名定义表达，而不必改代码。

### 5.6 可观察、可重放与可评测

打开 `trace.enabled` 后，每一次重建都向独立于对话存储的 JSONL 写入一条事件：策略名与 kind、设置、prompt_window 与最近用量、`in_hand` 与 `outside`（手中的行与库中其余轮次）、`pages`/`screen_pages`、`head_tokens`/`carried_tokens`/`base_cost`/`budget`、第一次选择的保留 `keep`、召回条件 `recall` 与其漏斗 `recall_funnel`（状态、问句、嵌入与重排模型、排名、门控、重排与最终顺序）、召回的结果 `recalled`、筛选状态 `screen` 与 `screen_offered`/`screen_kept`、预算裁剪前的 `pre_trim`、最终 `final` 与被裁掉的 `trimmed`、渲染后的 `tokens` 以及是否 `changed`。即使不打开 trace，运行日志也会记录 `message_select_decided`（保留 id 与召回条件）、`message_recall_funnel`（ranked/gated/reranked 的轮 id 与分数）、`message_screen_decided`（保留/丢弃计数与 id）和 `recall_rebuilt` 的最终计数，便于在线排查。

离线重放（`slife2.lab.replay`）对 `message_granularity` 事件重算的是策略负责的那部分算术：召回顺序由记录的漏斗按新策略的 `min_similarity`、`rerank_min_score` 重新门控；第一次选择与筛选的 keep 结果取自记录（模型输入不重问）；闭合、消息预算（可由 `--ceiling` 覆盖）与预算裁剪根据轮次库中的原始行重新计算。改变 `keyword_weight` 或 `recall_page_limit` 会影响线上检索本身，无法离线重算，报告把它们标为「继承」并指出定义改了什么。`matches_recorded` 给出重放得到的结果是否与记录的 `final` 一致。

在真实流水线的评测（`slife2.lab.eval`）中，`message_granularity` 作为实验条件之一，与 `dual_granularity` 共用上下文与工具流水线；每个条件产出成功率、context recall、token 成本、模型调用次数、上下文大小与重建次数等指标，并可做条件间的配对比较。这样，5.3 与 5.4 描述的重建与压缩行为，就能在带标准答案的用例上直接度量。

### 5.7 小结：与设计方向的对应

回到 4.3 的设计方向：View 就是由 `kept` 地址集合决定的持久保留消息加上当前轮尾部，始终受 `ceiling` 预算约束；合法性由闭合规则统一保证；View 跨启动由 `context.state` 持久化、按地址从轮次库重建；策略与参数写在 `context.yaml`，并通过 trace、离线重放与 eval lane 进入研究闭环。`message_granularity` 是这条设计路径上的当前实现；它是否优于按轮重建、消息粒度在预算利用率与召回质量之间如何取舍，正是后续评测要回答的问题。

## 6. 初步实证：真实轮次上的 eval lane 数据

第 5 节说明了 `message_granularity` 的实现。这一节用当前仓库的 `slife2.lab.eval` 在**真实轮次**上做一次小规模实证：检验 `message_granularity` 能否从真实的历史轨迹中找回并保留回答所需的轮次，并在同一批用例上与 `dual_granularity` 对照。这是 13 个用例、单次重复的 pilot，目的是打通「真实数据 → 当前策略 → 评测与重放」的闭环并暴露问题，而不是给出最终的性能排序。

### 6.1 数据与用例

- **数据源**：当前 home 的 `agents/slife2/turns.db`，截至 2026-12-27 共 413 个已保存轮次。
- **历史窗口**：取 4 段连续的 TUI 对话窗口——337–351（15 轮，12-15：cua-driver 安装、DeepSeek 1214、agent benchmark）、353–369（16 轮，12-15/17：DeepSeek 官方 MCP、deepseek-tools、MCP registry）、373–388（16 轮，12-19/20：EPS、浙江/安徽人口、百炼 decision-model、MIT 协议）、389–407（17 轮，12-21/27：论文评审、盲文调研报告、x 视频、SCI 排版、cxdc 链接）。没有最终 assistant 文本的第 366、394 轮以及被中断的第 406 轮不进入 history。
- **探针构造**：每个窗口取 3–4 个源轮次，共 13 个探针。每条 `history` 由窗口内各真实轮次的「首条 user 文本 + 最后一条非空 assistant 文本」组成（去掉图片引用；非目标轮次的 user/assistant 截断至 500/2200 字符，目标轮次放宽至 700/4000 字符）。13 条用例都设 `context: []`，即全部历史初始归档，只能靠召回进入上下文。`turns` 是一句针对目标轮次答案事实的提问（如“之前你帮我安装 cua-driver 时，装的版本号是多少？”），并附“请只根据我们之前的对话回答，不要调用工具或重新检索”；`expect` 用 `contains` 或 `regex` 检查该事实；`relevant` 指向目标轮次在 history 中的下标。
- **产物**：用例 `context-eval/real-turns-cases.yaml`（sha256 `8cc6bec6…`），来源映射 `context-eval/real-turns-provenance.json`，生成脚本 `context-eval/build_real_turn_cases.py`。
- **运行**：2026-12-27 在仓库根目录执行 `python -m slife2.lab.eval --home . --cases context-eval/real-turns-cases.yaml --policy message_granularity --repeat 1 --no-start --out runtime/eval-real-turns-mg.json`；同一批用例再跑一次 `--policy dual_granularity`（输出 `runtime/eval-real-turns-dual.json`）。模型为 `bailian/deepseek-v4.1-flash-1214`，嵌入 `BAAI/bge-m3`，重排 `BAAI/bge-reranker-v2-m3`；`compact_at` 0.9，其余策略参数同 5.1。

### 6.2 汇总结果

| 指标 | message_granularity | dual_granularity |
|---|---:|---:|
| 运行 / 错误 | 13 / 0 | 13 / 0 |
| 端到端成功 | 13/13 (1.00) | 13/13 (1.00) |
| context recall | 12/13 = 0.923（95% CI 0.769–1.000） | 12/13 = 0.923（95% CI 0.769–1.000） |
| 平均重建后上下文 tokens | 2,791.7 | 2,933.3 |
| 平均 agent 迭代数 | 1.15 | 1.54 |
| 平均 agent 侧总 tokens | 66,622.3 | 92,311.6 |
| 最大单次上下文 tokens | 60,638 | 64,028 |
| 平均重建次数 | 1.00 | 1.00 |
| 平均墙钟秒 | 10.42 | 10.53 |

按同一 `(case, repeat)` 配对（`slife2.lab.analysis`，seed 0，1000 次重采样）：

- 成功与 context recall 完全相同（配对检验 p = 1.0）。
- 策略直接控制的重建后上下文大小：`message_granularity` 平均 2,791.7 tokens，比 `dual_granularity` 低 141.6 tokens（bootstrap 95% CI −301.9 至 +1.0；符号翻转 p = 0.25），差异不显著。
- 观测到的 agent 侧总 token 均值低 25,689.3（95% CI −54,151.5 至 −1,377.2；p = 0.063），最大单次上下文低 2,634.2（95% CI −3,635.3 至 −1,721.3；p = 0.00024）。但这组差异伴随迭代数差异：`dual_granularity` 有 5 个用例额外调用了 `turn_search` / `turn_list` / `turn_read`（平均 1.54 次迭代），`message_granularity` 只有 1 个用例如此（平均 1.15 次）。因此总 token 差异不能只归因于上下文策略；更能代表策略效果的是上面几乎相等的重建后上下文大小。
- 最终保留的已保存轮次数：`message_granularity` 平均 1.00 轮（13 例中 11 例恰好只保留目标轮，1 例保留目标轮及其前一整轮，1 例因召回失败未保留任何历史轮）；`dual_granularity` 平均 1.23 轮（4 例多保留了一整轮）。这与 5.5 所述的粒度差异一致，但在本样本里尚未转化为 recall 或成功率的差异。

### 6.3 召回漏斗、重放与失败样例

对 `message_granularity` 的 13 条 trace 事件统计：

- 13/13 的决策模型都给出了召回条件（`recall` 非空）；12/13 的 `recall_status` 为 `asked`（召回漏斗找到候选并进入筛选），1 例为 `no_candidates`。
- 融合召回每条用例产出 15–17 个候选轮；过 `min_similarity`（0.52）后平均剩 4.1 轮，经交叉编码器重排（`rerank_min_score` 0.3）后平均 2.7 轮送入筛选；筛选与闭合后最终保留的已保存消息平均 2.0 条。
- 预算裁剪在 13/13 中都没有触发（`trimmed` = 0，溢出 0）。本轮次窗口只有 15–17 轮，重建后上下文平均约 2.8k tokens（约占 `prompt_window` 606,784 的 0.46%），而消息预算约 483k tokens；所以这批数据检验的是「召回 → 筛选 → 闭合」以及决策模型的取舍，没有检验到预算压力分支。

离线重放（`slife2.lab.replay --home . --trace runtime/eval-trace/34ee5a41 --policy message_granularity --labels runtime/eval-runs/34ee5a41/labels.jsonl --out runtime/replay-real-turns-mg.json`）对这 13 条 trace 重新计算：13/13 事件可重放且 `matches_recorded` = 13/13（重放得到的 final 与记录完全一致）；重放 token 均值 2,791.7、p90 3,453；带标签的 context recall 仍为 0.923；融合召回的 Recall@1 为 0.692、Recall@3 为 0.923，重排后的 Recall@1 为 0.833，最终选中的 Recall@1 为 0.769、MRR 为 0.833（标签 13/13 匹配）。

唯一一次 context recall 失败是 `real-cxdc-platform`：决策模型生成了中英混合的召回条件，融合召回把正确的第 17 轮排在第 1，但相似度 0.449 低于 `min_similarity` 0.52，`gated` 为空（`no_candidates`），最终上下文没有保留任何历史轮；智能体随后自己调用 `turn_search`、`turn_read`（共 3 次迭代）找回了答案，所以端到端成功仍为 13/13，但 context recall 为 0。这个案例说明两点：其一，`min_similarity` 的绝对值阈值对跨语言或措辞距离较远的提问很敏感，是召回漏斗的真实瓶颈；其二，成功率和 context recall 必须分开报告，因为智能体可以用历史查询工具绕过上下文召回。

### 6.4 逐例结果

| 用例 | 源轮次 | 目标事实（期望） | context_recall | 重建 tokens（message） | 重建 tokens（dual） |
|---|---:|---|---:|---:|---:|
| `real-cua-driver-version` | 344 | cua-driver 版本 0.73.7 | 1.00 | 2,682 | 2,681 |
| `real-cua-push-range` | 346 | push 范围 dd7db3b..6186e93 | 1.00 | 2,935 | 2,934 |
| `real-deepseek-tb-score` | 348 | Terminal Bench 4.1 = 61.1 | 1.00 | 3,290 | 3,289 |
| `real-deepseek-official-mcp` | 356 | 官方唯一 MCP：dsh-cua-mcp | 1.00 | 3,095 | 3,094 |
| `real-deepseek-tools-repo` | 359 | 仓库 wuzhechen/deepseek-tools-mcp | 1.00 | 2,542 | 2,966 |
| `real-mcp-registry-count` | 367 | 3932 个 latest server | 1.00 | 3,453 | 3,452 |
| `real-zhejiang-pop-2014` | 374 | 2014 年浙江常住人口 5,890 万 | 1.00 | 2,547 | 2,546 |
| `real-decision-model-input` | 378 | 最大输入 268,288 token | 1.00 | 2,318 | 3,089 |
| `real-license-commit` | 385 | commit 958dcf2 | 1.00 | 2,158 | 2,814 |
| `real-linyin-retire-year` | 392 | 退休年份 2008 年 | 1.00 | 2,292 | 2,291 |
| `real-braille-report-refs` | 393 | 64 条带链接参考资料 | 1.00 | 4,482 | 4,481 |
| `real-cxdc-platform` | 407 | 全国博士学位论文（实践成果）创新水平调查服务平台 | 0.00 | 2,044 | 2,043 |
| `real-context-compact-token` | 405 | 压缩后 77,718 token | 1.00 | 2,454 | 2,453 |

### 6.5 局限与复现

这是一次 pilot，结论应限定在以下范围内：

1. **规模小**：13 个用例、单次重复、单个模型、单个日期；bootstrap 区间较宽，策略间差异大多不显著。
2. **历史是文本化的真实轮次**：`history` 只取每轮的首条 user 与最后一条 assistant 文本（有截断），不含中间的工具调用与工具输出；因此它测的是「真实语言内容上的记忆召回」，而不是完整消息数组的 token 压力。
3. **探针问题是为人写的**：任务问题与期望事实来自对真实轮次的阅读，不是真实用户原话；「只根据对话回答」的指令也未能完全阻止 `real-cxdc-platform` 的一次工具回退。
4. **预算分支未覆盖**：如 6.3 所述，`ceiling` 0.8 对应约 483k tokens 的消息预算，而重建上下文只有约 2.8k tokens，自动压缩（`compact_at` 0.9）也没有触发；要检验预算裁剪与轮内压缩，需要更长的真实历史或更小的 `ceiling`（可用 `slife2.lab.replay --ceiling` 先做离线 sweep）。
5. **结论**：在当前真实轮次样本上，`message_granularity` 与 `dual_granularity` 的成功率与 context recall 相同（13/13、12/13），`message_granularity` 保留的轮次与重建上下文略少；现有数据不足以证明哪个策略更优，下一步应扩大真实窗口与重复次数，并结合离线重放比较不同 `ceiling` 与 `min_similarity`。

复现命令（仓库根目录，2026-12-27 的产物路径）：

```bash
python -m slife2.lab.eval --home . --cases context-eval/real-turns-cases.yaml \
  --policy message_granularity --repeat 1 --no-start \
  --out runtime/eval-real-turns-mg.json \
  --csv runtime/eval-real-turns-mg-summary.csv \
  --rows runtime/eval-real-turns-mg-rows.csv
python -m slife2.lab.eval --home . --cases context-eval/real-turns-cases.yaml \
  --policy dual_granularity --repeat 1 --no-start \
  --out runtime/eval-real-turns-dual.json \
  --csv runtime/eval-real-turns-dual-summary.csv \
  --rows runtime/eval-real-turns-dual-rows.csv
```

每次 eval 的 trace 与 run 目录见报告 `provenance.trace_dir` / `provenance.run_dir`；本次为 `runtime/eval-trace/34ee5a41`（message_granularity）、`runtime/eval-trace/069397a7`（dual_granularity），对应的标签与回放命令见 6.3。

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
