# Changelog

All notable changes to slife are recorded here. Earlier history is in the git
log and release tags.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- Lab and eval lane: per-policy report rows add context precision and hit rate
  (with bootstrap intervals), rows keep every task answer, labels are written
  for every trace event of a relevant case, and reports record their exported
  paths and context-config/case digests.
- Replay searches trace directories recursively (including the eval lane's
  nested per-policy trees), records intervals for message/recall/match and
  labeled metrics, and pairs message count, utilization and over-budget counts.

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

[Unreleased]: https://github.com/juzcn/slife/compare/v0.10.2...HEAD
[0.10.2]: https://github.com/juzcn/slife/releases/tag/v0.10.2
