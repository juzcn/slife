重构slife

1、以消息粒度管理会话，取消turn边界
2、用户消息harness 工具调用 check new input 进入上下文
3、大模型的一轮的最后一条assitant message, 以 check new answer 进入上下文
4、这样上下文中没有传统意义的轮次，永远只有一轮
5、开头的user消息用一个固定文本渲染，用user.j2
6、turn.db 改为 messages.db
7、所有turn 工具变为 message 工具
8、删除双粒度上下文策略

- 强化了处理的一致性：所有channel 都以 check new input 进入上下文
- 只有一个loop，多个runs
- BM25和语义（分chunks） all rows

我们的设计确保Agent可以长程工作，不需要开新session，不需要开新turn，因为我们没有session没有turn。

取消turn的概念是模拟人类行为的一个重要改进，因为人没有 turn的概念。

每条消息入库也避免了Turn中断导致的整个turn丢失

Thought for 2m 44s, searched for 3 patterns, ran 25 shell commands

❯ 每个以check new input进入的消息都调用 message_granularity policy

check 以agent、subagent和agent task模式运行的系统提示词拼装，清晰每部分角色，修复错误，去除重复表述。

系统提示词： 

Agent Loop： system.j2 + agents.md 
Subagent Loop ：system.j2 + agents.md + subagent.j2 
AgentTask Loop： 如果是Agent的task， 则Agent的提示词+agenttask.j2，如果是Subagent的 task， 则Subagent的提示词+agenttask.j2 ， 也就是追加到当前Agent/SubAgent的身份上

User.j2 是user message。

check 逻辑性，角色和正确性，连贯性，和不重复
