# Changelog

All notable changes to slife are recorded here. Earlier history is in the git
log and release tags.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project versions releases by date (`YYYY.M.D`; earlier entries used
[Semantic Versioning](https://semver.org/)).

## [Unreleased]

### Changed

- Dashboard: the tab bar is docked above the scrolling body, so it stays
  visible and clickable on long lists; clicking a tab switches sections and
  clicking a row moves the cursor to it.
- Dashboard: the panel is a view, not a modal — focus moving to the prompt or
  transcript (click or `Tab`) leaves it open with the keys on the prompt, and
  clicking the panel gives it the keys back; `Ctrl+D` or `Esc` on the panel
  still closes it.
- Dashboard: every listed row in every section carries a 1-based ordinal
  (aligned across the section's rows); the schedule numbers tasks and recent
  runs separately.
- Dashboard Tools: a `*` marks loaded rows (unloaded rows carry no mark);
  loaded tools are listed first, then unloaded (each group in the server's
  order), and the cursor follows the tool a load/unload moved after the
  re-read.
- Dashboard: long row descriptions (MCP/REST servers, tools, tasks, scheduled
  tasks, peers) collapse to a one-line preview — newlines become spaces and
  more than 60 cells is clipped with `…` — so a multi-paragraph description
  no longer stretches its row.
- Dashboard sections draw as their own reads land, so one slow or unreachable
  server no longer leaves every section on `loading…` until its timeout; a
  late/stale load or action worker is dropped by generation.
- Closing the dashboard during an action in flight now closes it consistently
  (`Esc`, `Ctrl+D` or focus leaving cancel the local wait; the server-side
  call may still apply).
- The A2UI surface panel builds its body before changing screen state, and a
  renderer failure falls back to a localized text error rather than crashing
  the message pump.

### Fixed

- LLM backends: the provider SDK clients are built with an explicit timeout
  from the registry (`transport.llm_connect`, 30 s) instead of the SDKs'
  five-second connect default, so a cold TLS handshake through a slow link no
  longer fails a call with `APITimeoutError ... timed out after 5s`; a
  timeout's reported cause is the transport phase (`ConnectTimeout`/
  `ReadTimeout`) rather than anyio's internal `CancelledError`.
- Toolhub: a paged catalogue browse refreshes declarations only on its first
  page, so walking a large catalogue (`tool_catalogue`, `tool_list` with
  `offset`) no longer pays every connecting plugin's settle wait on each page;
  the dashboard's Tools section stops sitting on `loading…` for tens of
  seconds while a server is still connecting.
- Dashboard: wrapped tool/MCP rows keep the cursor in view — scrolling targets
  the row's wrapped visual span, so the arrow keys no longer stop at the fold;
  paging counts only the body below the docked tab bar.
- A2UI: a Button label bound to the data model follows updates; a Slider bound
  to a missing path submits the minimum it displays; `ui_catalog` reports an
  unusable catalog in a model-facing sentence; renderer placeholder strings are
  localized.
- Dashboard: a Models list re-selects its active model when a refresh offers
  it again; overview/server/tool columns align by terminal cell width in
  Chinese; duplicate task/async status marks share one formatter.
- TUI: `Ctrl+D` on a watch screen refuses before abandoning an active surface
  (no longer cancels the form while opening nothing); a pending signature no
  longer steals `y`/`n` typed into a focused surface field; question-related
  notes and errors land on the active transcript; orphan tool results render a
  localized line instead of only logging.
- Restore: tool results pair with the nearest preceding matching call in row
  order (a reused call id across runs no longer steals an earlier result); a
  malformed `message_id` no longer aborts restore; `_check_new_input`'s
  "nothing waiting" poll is not drawn as a user message; the restored count
  counts only rows actually drawn.
- TUI inbox plugin: a timed-out or cancelled signature withdraws an unclaimed
  hand-over, and a failed push fails the parked signature immediately.
- Dashboard/TUI cleanup: short-lived client connect/close boilerplate moved to
  `_one_shot`, dead `_dismiss_surface` parameter and `_hide_dashboard` return
  removed, stale picker references and docstrings updated.

## [2027.1.2] - 2027-01-02

### Added

- **The `Ctrl+D` dashboard**: a panel above the plan that gathers every
  configuration and inspection view into one place, each section read through
  to the server that owns it. Overview (agent, model, display mode, connection,
  context, tool and server counts); Models (switch via `model_switch`); MCP and
  REST servers (state, transport, tool counts, description, error; `Enter`
  switches the entry off/on through `mcp_set_enabled` / `rest_api_set_enabled`);
  Tools (the whole catalogue with loaded markers; `Enter` loads/unloads via
  `tool_load` / `tool_unload`); Subagents and Agent tasks (watch views; `x`
  cancels a running task); Async (background tool calls; `Enter` cancels a
  running call); Schedule (tasks and recent runs; run now, re-run a missed or
  failed run, skip a run); Peers (the A2A mesh roster, read-only). Actions that
  start work, stop work or close a run ask inline (`y`/`n`); a failing server
  is one red line in its own section.
- Agent-server management reads `async_tasks(agent)` and
  `cancel_async_task(agent, task_id)` (over `slife.libs.harness.async_tasks.listing`
  and `cancel_async`), and toolhub management calls `tool_catalogue` and
  `tool_unload` — the same bodies as `tool_list` and `func_tool_unload`.
  Cross-process names (`ASYNC_TASKS`, `CANCEL_ASYNC_TASK`, `SCHEDULE_LIST`,
  `SCHEDULE_RUNS`, `SCHEDULE_RUN_NOW`, `SCHEDULE_RUN_SKIP`, `MCP_SET_ENABLED`,
  `REST_API_SET_ENABLED`, `TOOL_LOAD`, `TOOL_UNLOAD`, `TOOL_CATALOGUE`) moved
  to `slife.libs.plugin.vocabulary`.
- TUI clients for the dashboard's owners: `MCPServersClient.states` /
  `catalogue` / `load_tool` / `unload_tool`, `MCPAgentClient.async_tasks` /
  `cancel_async_task`, `MCPAgentTaskClient.cancel`, `MCPFamilyClient`,
  `MCPScheduleClient`, `MCPPeerClient`. `slife` passes `schedule_url`,
  `mcp_tools_url` and `restapi_tools_url` into the window.

### Changed

- The status bar's key hint is the short set: `Esc`/`Ctrl+C` interrupt, `Ctrl+N`
  new, `Ctrl+D` dashboard, `Ctrl+L` mode, `Ctrl+C` quit.
- Interactive panels above the plan are mutually exclusive and yield to
  questions: a blocking surface, approval or signature arriving over the
  dashboard closes it; on an A2UI surface `Ctrl+D` abandons the interaction
  (the same cancellation as `Esc`) and opens the dashboard; clicking into the
  prompt or typing there abandons both — the surface cancels, the dashboard
  closes.

### Removed

- The `Ctrl+S` model picker and `Ctrl+O` watch picker, with `ModelPicker`,
  `ConversationPicker`, `_Picker`, `WatchChoice`, `QuestionStrip` and their
  CSS, strings and tests. Model switching moved to the dashboard's Models
  section; watching moved to its Subagents and Agent tasks sections.

## [2027.1.1] - 2027-01-01

### Added

- The `input` surface in `context.yaml`: the input-folding strategy is a
  per-kind library package under `slife.libs.input.kinds/<kind>/`.  The shipped
  `as_tool_pairs` folds every channel input into the `_check_new_input` tool
  pair and every run's answer into the `_check_new_answer` pair, with `user.j2`
  as the only `user` message.  The new `basic` strategy folds nothing: every
  channel input is a `user` message carrying its channel (the run's own input
  also carries the `[RUN-PROMPT:{…}]` lead), a run's answer is the plain
  assistant message, and neither
  `user.j2` nor the two input/answer harness tools are used.  Both keep the
  single continuous no-session/no-turn stream; the input policy owns the
  opening head, its harness tools, its autoload/visibility entries, and the
  message shapes.  The TUI draws both shapes (plain user/assistant rows, an
  unfolded cut-in as its user bubble, an assistant failure note as the harness
  line).
- `messages.db` rows are strategy-agnostic and compatible across the two
  `input` strategies at startup: saved rows are adapted in the model
  projection (`InputPolicy.restored_messages` / `adapt_saved`) — `basic`
  unwraps `as_tool_pairs` harness pairs into plain `user`/assistant messages,
  `as_tool_pairs` folds `basic` plain rows into input/answer pairs with
  deterministic call ids — without rewriting the stored rows, so a
  conversation restores and continues under either strategy and can switch
  back and forth.
- `tool_schema.tool_load.disable_tools` (a surface-level setting, not a policy
  parameter): the named tools are hidden from the model's list,
  `tool_search`/`tool_list` and the catalogue counts, seeded unloaded, and
  refused when loaded or called — the test switch for taking tools away from
  the model.  Harness tools any defined input / live_context policy writes as
  pairs cannot be disabled (a defined policy may be selected by the eval lane;
  refused at config load).
- The eval lane compares `input` strategies: `run(..., input_policies=...)`,
  `eval.input_policies` (empty = the selected `input.policy`) and
  `--input-policy NAME ...` run every `(live_context, input)` condition
  (labelled `<live>+<input>` when comparing), seed case history in each
  strategy's own shape, and report the input policy per row and aggregate;
  paired comparisons cover the two input strategies like any other policies.
- The eval lane offers its agents an allowlist of hub tools (`EVAL_TOOLS`):
  the conversation's message record (`message_list`, `message_read`,
  `message_search`, `message_summarize`), the harness tools (`_context_select`,
  `_context_trim`, `_context_view`, `_context_fit`, `context_usage`,
  `plan_write`, `_check_new_input`, `_check_new_answer`) and the dump readers
  (`dump_read`, `dump_grep`).  A filtered hub client enforces it — `list_tools`
  is filtered and any other `call_tool` name is refused — through
  `run(allowed_tools=...)` and the CLI's `--tools memory|all` (default
  `memory`); the report's provenance records the list.  Without it the agent
  saw the home's whole catalogue (`desktop-commander`, `pdf-toolkit`, web
  search) and could answer a history probe from the machine instead of the
  View.
- The context plugin reports every decision call (`select`, `screen`, `trim`)
  to an optional `on_decision` observer: kind, agent, model, usage, elapsed
  time and any error; a test seam with no measured usage is still reported as
  a call.  An observer that raises is logged and the decision still answers.
- The eval lane records every decision call in
  `runtime/eval-runs/<tag>/decisions-<n>.jsonl` and per row
  (`decision_calls`, `decision_count`, `decision_usage`), and accounts for it
  in aggregates, bootstrap intervals, paired comparisons (`decision_tokens`,
  `all_tokens`) and both CSVs, so a policy that pays a decision model is no
  longer compared as if those calls were free.
- An eval case's history exchange may carry `at`, the write time its messages
  are stored with; omitted, each exchange is stamped when it is seeded.
- The real-turn case builder writes each exchange's real write time, allows
  the model's own history tools in the probe (no web search), and numbers runs
  from the message store's rows (the `turn` table is gone); the committed
  real-turn cases, provenance and prompts are regenerated on that numbering.
- New `messages.live_context` kind `static_window`: the evaluation baseline, a
  fixed view with no decision model, no recall, no screen, no closure, no trim
  and no harness tool.  The view is the seeded keep-list (the case's `context`)
  and grows by each saved run — seeded with the whole history it is the
  whole-context condition, seeded with the last exchanges the recency-window
  condition — and it carries the same `{"kept": [...]}` state payload as the
  other kinds.  Defined as `static_window` in `context.yaml` and wired into the
  registry, the eval lane and replay.
- New baseline and LongMemEval suites under `context-eval/`: the real-turn
  cases seeded as whole-context, recency-3, recency-5 and summary-3 conditions,
  the LongMemEval oracle-100 set (plain and whole-context seeds), and a
  de-identified copy of the real-turn cases with its residual report.
- The eval lane writes its own tool catalogue beside its recordings
  (`runtime/eval-runs/<tag>/tools.db`, through `build_server(catalogue_path=…)`)
  instead of the home's `agents/tools.db`, so a condition's in-process hub
  merge — the `agent` source's harness tools follow the condition's policy —
  cannot purge the rows the live hub serves (`_context_select`/`_context_trim`
  for a `model_managed` condition, none for `static_window`).
- Fixed: the real-turn case builder's run scan read a key it never wrote and
  could not run.
- Fixed: `message_granularity`'s boundary latched `rebuilt` even when the run's
  tool list did not declare `_context_select`, so a transient catalogue gap
  disabled context selection for the rest of the run; the miss now leaves the
  boundary unsettled (it retries at the next boundary) and logs
  `context_select_undeclared` once per run.
- Fixed: the eval CLI registers itself as a client of the shared servers for
  the run and releases the record on exit, so another client leaving no longer
  stops the machine's daemons (embeddings, model backends) under a live
  evaluation.
- Fixed: `analysis.paired_binary` counted every pair as true for `b_rate`, so
  binary comparisons (success, context hit) reported the wrong `b_rate`.
- Fixed: `message_granularity`'s boundary re-ran `_context_select` for every
  delivered input, including background results handed back to the running
  run — an async tool call's result (`async-tool:<tool>`), an agent task's
  answer (`agent-task:<name>`) and a scheduled run's answer (which arrives as
  an agent task).  Under both input strategies (`as_tool_pairs` and `basic`)
  a delivery on either result channel no longer clears the boundary's
  `rebuilt` flag (the running messages are fixed and the saved rows are
  unchanged), so a long run is not re-selected for every one-shot background
  result it receives; every other channel still re-decides.  A result that
  opens a run of its own (an agent task's answer arriving at an idle
  conversation) does not trigger a selection either: a new run starts with the
  boundary settled (`new_run`) and only a new-input delivery clears it; an
  agent task's own run marks its description delivered so its once-per-run
  rebuild stands.
- The result-delivery exclusion is `message_granularity`'s policy settings,
  `exclude_channels` and `exclude_types`, not a fixed list.  `exclude_channels`
  (shipped `[async-tool, agent-task]`) exempts whole result channels;
  `exclude_types` (shipped `[task_response, cancel_task, broadcast]`) exempts
  A2A messages on the shared `peer_agent:<peer>` / `agent:<name>` /
  `subagent:<name>` channels by their leading marker's `type` — a task's
  result, a task withdrawn and a fire-and-forget event are results or notices,
  while ordinary messages (`message`, `group_message`) and task messages
  (`task_request`, `task_input`, `approval`) still re-decide the boundary.
- `send_message` requires a non-empty `channel` naming where the message came
  from — a blank channel is refused so every input row and boundary decision
  knows its source.  The eval lane sends its prompts on `tui`.

### Fixed

- Decision calls (`_context_select`'s select and screen steps, and
  `_context_trim`) send the policy's `decision_output` as the call's
  `max_tokens` — doubled when `decision_thinking` is enabled, so thinking
  (budgeted out of the same cap) leaves the answer its whole allowance —
  instead of inheriting the model's configured output allowance, and
  `message_granularity`'s `decision_output` default is 4096.  A repeating
  answer previously streamed until the caller's request clock (a screen answer
  of 356k tokens ran 768 s against the rebuild's 300 s RPC deadline and was
  reported as a transport timeout); it now stops at the allowance with an
  unreadable answer the fail-open path reports in seconds.  The model servers'
  `stream_chat` carries the per-call `max_tokens`, so a model-server daemon
  from an older build refuses the keyword — run `slife down` after upgrading.
- `message_granularity`'s select decision document states how many saved
  messages of the conversation are outside the page (`OUTSIDE: N saved
  message(s) of this conversation are not shown in this document and can be
  recalled.`), so the model can recall them; the shipped `context.yaml` lowers
  `rerank_min_score` from 0.3 to 0.01, because the cross-encoder floor gated
  out recalled messages (the top-ranked candidate for a LongMemEval labelled
  message scored ~0.04).
- The decision document's header renders the fixed head as its opening user
  message only; the system prompt is fixed and never selectable, so it no
  longer enters the document (it is still counted in the message budget).
- `python -m slife.lab.eval --home <data>` now makes the named home the data
  directory the run goes through: the launcher spawns every server with
  `--data-dir` from `paths.data_dir()`, which outside a checkout is `~/.slife`
  — a directory a machine with no installation has no `slife.yaml` in, so the
  eval failed on its first `describe` from any other working directory.  The
  override is set for the length of `main` and the previous value is put back.
- Removing a subagent mid-run no longer refuses with "still running a run; wait
  for it" when the run settles in the same event-loop turn `wait_idle`'s
  timeout fires: `Loop.wait_idle` reads the `idle` event itself after a
  timed-out wait, and the removal cancels the resident loop when a run is
  still in its opening and has no `run_task` yet.

### Changed

- Prompt templates tightened after a concatenation review: a subagent's
  identity line no longer calls it a terminal agent; `guide.j2`'s configured
  sources list is rendered from the home's enabled MCP servers, REST APIs and
  CLI entries and installed skills not switched off instead of a fixed list,
  and its `ui_surface` exclusion names agent tasks; `agent_task.j2` explicitly
  overrides the maker prompt's reply routing, states that `_approve` still
  delegates to a named principal or grants locally, and omits its unattended
  sentence when the maker prompt already states it; and `user.j2` has a task
  variant (one task run, its input the task description, its final reply the
  task result) rendered for agent tasks.
- The model's guide moved from the home file `AGENTS.md` into the shipped
  template `slife/libs/agent/templates/guide.j2`, rendered per conversation
  from the selected `input` and `messages.live_context` policies: its
  harness-tool paragraph lists only those policies' `model_visible_tools()`
  (`_check_new_input` / `_check_new_answer` only under `as_tool_pairs`, the
  live-context kind's `_context_*` tools, none for `static_window`) and under
  `basic` it states the input/answer protocol `user.j2` carries for
  `as_tool_pairs`.  The installer no longer seeds `AGENTS.md` and a home no
  longer requires it.
- `messages.live_context`'s `keyword_weight` is a surface-level shared setting
  (beside `compact_at` and `decision_thinking`), not a field of the
  `message_granularity`, `model_managed` or `static_window` definitions:
  `message_search` (the fixed tool) and the rebuild's recall read the one value
  whichever policy is selected, and rebuild trace events record it under
  `surface_settings`.  The `MessagesSettings` protocol is removed — kinds'
  settings are their own fields only.
- WeChat: `peer_wechat_id` is renamed to `wechat_id` — the
  `wechat_send_message` argument, the `[Wechat:{…}]` marker key (still the
  tool's argument names) and the `wechat_check_status` field.
- pytest: the controller runs a hang watchdog (`tests/conftest.py`): two
  minutes without test activity prints every worker's current test from the
  status files the workers write, and four minutes aborts with the controller's
  stacks and kills the workers instead of sitting until the CI step is
  cancelled.  Test waits are wall-clock deadlines with generous patience rather
  than fixed poll counts, so a loaded runner no longer turns them into flakes.
- CI: the fast lane is split into two parallel shards per OS (`--shard K/N`),
  the e2e lane runs as its own parallel job, lint/type check live in one
  Ubuntu job, and `--maxfail=1` stops a failed lane at its first failure.

## [0.11.0] - 2026-12-31

### Added

- New `messages.live_context` kind `model_managed`: the agent owns its view.
  - `_context_view` lists the view (id, role, kind, tokens, preview, plus the
    prompt window, projected tokens and hard bound) when called with no `keep`,
    and sets the view to exactly the named ids when called with `keep` — saved
    ids from `message_list` / `message_search` may be named too.  Tool
    exchanges stay whole and the message log keeps every message.
  - `_context_fit` is the harness's hard window bound (`fit_at`, default 0.9
    of the prompt window): deterministic, no model call, dropping whole
    earliest atoms (the newest exchange stays) before every model call when the
    view is over the bound and the drops can meet it; it reserves room for its
    own report pair and stays quiet until the list grows past it.  No decision
    model, no recall, no screen and no fixed rows run for this kind.
  - The live state is the same `{"kept": [...]}` payload `message_granularity`
    writes, so a `messages.db` stays readable across a policy switch on
    restart.
  - `context.yaml` defines `model_managed` beside `message_granularity` (which
    it selects) and enables context trace; `eval.policies` lists both, and the
    registry, the eval lane and replay accept it as a second kind.
- `AgentLoop.tools_tokens()` and `estimate_tools_tokens` charge the advertised
  tool schemas into a request's token estimate.
- The native LLM message and the harness's own fields are isolated.
  - `Message.to_record()` (and the `messages.db` `message` column on save) is
    the model-compatible LLM message alone; `channel` is no longer written
    into the body.
  - Harness fields ride a hop beside the body on `Message.to_envelope`
    (`_mid`, `_at`, `_channel`) and are stored in the row's own columns:
    `created_at` (the message's own write stamp when it carries one, else the
    run's start for an input row and its end for the rest) and `channel`.
  - Live messages are stamped as they are written (`Message.at`), so a long
    run's messages keep distinct `created_at` values once saved.
  - The `kind` column is dropped from the `messages.db` schema; `message_kind`
    derives the class from the message body wherever it is needed (save-time
    answer/input placement, `message_list`/`message_read`/`message_search`
    output, the TUI probe), and lives once in the store (`db.message_kind`).
  - `message_granularity` decision documents carry time and render each message
    as the standard LLM chat message itself (`message`: role, content,
    tool_calls, tool_call_id, thinking) instead of a flattened text: a row is
    `id`, `at`, `tokens`, `message` and — for a message folded in as input —
    `channel`; the fixed head is rendered as the same message objects and the
    header prints `NOW`.  Paging is by the message: pages hold whole messages
    and a message over the page budget gets a page of its own instead of
    being split into parts.  Restoring a saved message attaches its row's
    `created_at`/`channel` as `_at`/`_channel` on the envelope.  Times shown to
    the model — the document's `NOW`/`at`, the run prompt's `now`, and
    `created_at` in `message_list`/`message_search`/`message_read` — share one
    display cut from the clock (`shown`), `YYYY-MM-DDTHH:MM+HH:MM` to the
    minute.

### Changed

- The agent task's input message is rendered from `agent_task_user.j2` — the
  task's name and description — instead of the raw description, and is
  delivered as the task's `_check_new_input` result.
- The `MessagesSettings` protocol is narrowed to `keyword_weight` (the one
  setting shared code reads); a kind's own settings dataclass carries the rest.
- Lab and eval lane: per-policy report rows add context precision and hit rate
  (with bootstrap intervals), rows keep every task answer, labels are written
  for every trace event of a relevant case, and reports record their exported
  paths and context-config/case digests.
- Replay searches trace directories recursively (including the eval lane's
  nested per-policy trees), records intervals for message/recall/match and
  labeled metrics, and pairs message count, utilization and over-budget counts.
- `message_list`, `message_search` and `message_read` state that they read
  saved messages, one line per message, and that a run's messages are saved
  when the run ends; `message_list` documents the window `total` and the paging
  arithmetic, and `message_read` documents its full output (`what_model` plus a
  `Returns:` block).
- `message_summarize` captures the in-flight annotation only from a call named
  exactly `message_summarize`, not from any tool whose name ends in it.
- `message_granularity`: the `_context_select` answer and logs report the screen
  step in keep terms (`screen kept K/N message(s)`, `screen_kept` /
  `screen_offered`) instead of a "dropped" count; `_context_trim` keeps its drop
  wording.
- Message kinds: `input` (instead of `user`) is the derived class of a message
  delivered into the conversation (`_check_new_input`'s result, from any
  channel); `message_kind` is not stored — `message_list`, `message_read`,
  `message_search` and the live-context views derive it from the message.

### Fixed

- `message_search` reports a damaged hit in place (`unreadable: true`, empty
  preview) and skips stale index ids instead of failing the whole page.
- `message_read` no longer returns the always-false `unreadable` flag, and a
  malformed stored live state under `message_search`'s `exclude_context` is a
  `ToolError`.
- `message_summarize` accepts an explicit empty `summary` or `tags` alone to
  clear that field; the guard had refused every call whose values were falsy.
- `message_granularity`: the automatic trim gate builds the visible rows from
  the full list, so a hidden message no longer renumbers or skips `cur.N` rows
  and suppresses auto trim.
- `message_granularity`: the trim decision document's header now says only the
  running opening and the last message are always kept, not every `cur.*`
  message, matching `trim.j2` and the selectable rows; the decision model no
  longer keeps the whole running tail and lets the current turn overflow.
- Agent tasks read the runtime's opening (not the restore-time snapshot) for
  attachment injection, so an attach after `_context_select` adds its part to
  the task's media message instead of appending another.
- A damaged exchange partner of a recalled message now refuses the rebuild
  instead of entering as half an exchange.
- Replay derives a recalled message's exchange partners the way the live
  rebuild does, and `decision_summary` compares saved ids only for
  `screen_reduced`.
- Replay applies the recorded screen drops only to the rows it was offered: a
  counterfactual `rerank_min_score` that recalls messages the screen never saw
  keeps them instead of dropping them with the screen's keep-list.

### Removed

- The unused compaction half of `MessagesPolicy` (`compact_schema`,
  `compact_view`, `compact_selectable`, `compact_due`, `compact_unknown`,
  `compact_apply`, `compact_usage`); the `message_granularity` runtime owns the
  trim flow and the policy is the definition value, tool descriptors, message
  price and live-id scheme.

- CI: the pytest steps carry timeouts so a wedged `pytest-xdist` dispatch fails
  the run instead of hanging, and two 10-second test deadlines were widened for
  loaded Windows runners.

## [0.10.2] - 2026-12-29

### Changed

- The conversation is one continuous stream of message rows: each run delivers
  its input through `_check_new_input`, folds its final assistant answer through
  `_check_new_answer`, and the selected `message_granularity` policy decides
  what stays in hand after every delivered input.
- Each conversation is served by a resident loop; every delivered input opens a
  run, and cut-ins fold into the running run at the next boundary.
- System prompts stack from `system.j2`, `agent.j2` / `AGENTS.md`,
  `subagent.j2` and `agent_task.j2`, with a fixed `user.j2` opening message.
- Messages are stored one row per message in `agents/**/messages.db`; the
  obsolete `turns.db` migration script is removed.
- Comments and test vocabulary now describe current behavior only, using loop
  and run terminology.

### Fixed

- Each delivered input triggers its context selection before another waiting
  input is taken, and folded cut-ins no longer carry the run-prompt lead.
- Decision documents strip the `[RUN-PROMPT:…]` lead from message text.
- Trim decisions receive the selectable message ids, and the running run's
  opening row stays fixed even when saved messages precede it.
- An in-memory client disconnecting no longer cancels another caller's run.
- TUI restore skips unreadable rows in the orphan-result map and draws a
  restored answer's reasoning and text in one block.
- Markers are wrapped through `markers.wrap`; a stale top-level `peer_agent`
  config key and dead code were removed.
- CI: ruff formatting and timeout checks pass; e2e row counts and slow Windows
  approval waits were corrected.

[Unreleased]: https://github.com/juzcn/slife/compare/v2027.1.2...HEAD
[2027.1.2]: https://github.com/juzcn/slife/releases/tag/v2027.1.2
[2027.1.1]: https://github.com/juzcn/slife/releases/tag/v2027.1.1
[0.11.0]: https://github.com/juzcn/slife/releases/tag/v0.11.0
[0.10.2]: https://github.com/juzcn/slife/releases/tag/v0.10.2
