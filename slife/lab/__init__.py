"""The context-engineering lab: trace, offline replay, and the eval lane.

**Everything here is inert until asked for.**

* `slife.lab.trace` — one JSONL event per rebuild, written by the context
  plugin when the home's `context.yaml` says `trace.enabled: true`: the
  decision, the candidate pool with its scores and costs, the budget
  arithmetic, the selection, the rendered estimate, an event id and the
  embedding/reranker model facts.  Research data, written outside `messages.db`.
* `slife.lab.replay` — offline replay of those events through named policy
  definitions and ceiling settings, with intervals, paired comparisons,
  relevance-labeled recall metrics and CSV exports; `python -m
  slife.lab.replay`.
* `slife.lab.labels` — the JSONL relevance labels a recall evaluation reads.
* `slife.lab.cases` and `slife.lab.eval` — the eval lane: a YAML case format
  and a live matrix that runs cases through the real run pipeline under each
  named policy, recording model calls and context decision calls and tracking
  `context.yaml`'s trace, with success, context-recall and cost metrics
  (the run's usage and the decision calls' usage); `python -m slife.lab.eval`.
* `slife.lab.analysis` — the bootstrap intervals, paired tests and retrieval
  metrics both reports use.

The config itself is not here: `context.yaml` is a home file beside
`slife.yaml`, delivered with it and read by `slife.libs.host.context_config`.
Each context surface in it (`tool_schema.tool_load`, `messages.tool_result`,
`messages.live_context`) defines and selects its own policy; policies are lazy
library packages under `slife.libs.<surface>.kinds` and implement the surface
protocol in `slife.libs.<surface>.contract`.
"""
