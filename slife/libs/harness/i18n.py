"""The interface's two languages: English and Chinese, chosen from the OS.

One translation table and a :func:`t` accessor.  Two languages only, no YAML, no
catalogs, no dependency — detection is the OS's own answer in a dozen lines of
stdlib, and the whole user-facing surface is the strings in this one file.

**It lives in the libraries because the lines cross process boundaries.**  The
window draws most of these, and two of them — a peer or a channel coming online —
are composed by a *daemon* that must not import the terminal package for the
vocabulary (`slife.libs.harness.notes`).  One table, imported by both sides,
is what keeps `⚡ jill online` from being spelled twice.

**What is translated is the interface, and nothing else.**  The model never reads
any of this: the system prompt, every tool schema, every job's result strings and
every log line are English by rule, and a conversation that changed language with
the terminal's would be a second variable in the one place a difference is
expensive to find.  External text — a tool's result, a peer's message, a
daemon's own sentence — passes through untouched, because it is somebody else's
words rather than this window's chrome.  Tool *labels* stay English too: `read
file` is a name the model calls, and translating it would put the screen and the
tool list in disagreement about what a tool is called.

**A missing key raises rather than rendering blank.**  `t()` is looked up in a
plain dict and `str.format` is always applied, so a typo'd key and a forgotten
placeholder are both a `KeyError` at the call site — which is where the bug is —
instead of an empty slot or a literal `{err}` on somebody's screen.  Strings
without placeholders format to themselves.

**The language is decided once, before anything is built.**  It is resolved at
import from the OS and `--lang` (`slife.main`) overrides it at start-up, so
every `t()` in this process answers the same way and a string composed early —
the prompt's placeholder, the status bar's first connection state — cannot
disagree with one composed late.  Nothing switches it while a window is up.
Tests override it through :func:`set_language`; the autouse fixture in
`tests/conftest.py` pins it to English, so the suite's assertions do not depend
on the locale of the machine running them.
"""

from __future__ import annotations

import locale
import os
import sys


def _on_windows() -> bool:
    """Whether this is the one platform whose UI language is not in the C locale.

    A function rather than the comparison inlined below, because a type checker
    folds `sys.platform == "win32"` against the machine it is *analysing* on and
    then calls the other branch unreachable — which is true of the analysis and
    false of the code.  Here the answer is a `bool` that nothing can fold.
    """
    return sys.platform == "win32"


def _os_language() -> str:
    """The OS display language tag — ``zh_CN``, ``en_US``, ...

    **Windows keeps the UI language out of the C locale**, so the Win32 API is
    asked directly: an English Windows in Spain reports ``es_ES`` from
    `locale.getlocale()`, which is the *region* rather than the language the
    interface is in.  `GetUserDefaultUILanguage` is the user's own setting,
    falling back to the system's when none is set — which is the language the
    window should follow.  Elsewhere the POSIX variables are the authority, most
    specific first (`LC_ALL` overrides `LANG`, as POSIX specifies).
    """
    if _on_windows():  # pragma: no cover — Windows-only
        import ctypes

        # `windll` is a Windows-only attribute of `ctypes`, so a checker
        # analysing another platform cannot see it at all — the same ignore the
        # kernel32 calls carry (`slife.libs.host.runtime`), for the same reason:
        # the attribute is real on the one platform this branch runs on.
        langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()  # type: ignore[attr-defined]
        return locale.windows_locale.get(langid, "")
    return (
        os.environ.get("LC_ALL")
        or os.environ.get("LC_MESSAGES")
        or os.environ.get("LANG")
        or ""
    )


def _detect_language() -> str:
    """``"zh"`` for any Chinese locale, else ``"en"``.

    A tag like ``zh`` / ``zh_CN`` / ``zh_HK`` counts as Chinese on its ``zh``
    prefix: Simplified, Traditional and the region variants share the strings
    here, and a window that refused one of them would be a window with no words
    in it.  Detection never raises — the OS query can fail on an unknown
    language id or an unset environment — and any failure degrades to English,
    because a window that cannot be drawn is worse than one in the wrong
    language.  **That degrade is the fallback registered in SDD Appendix C**:
    *it gives up* the operator's locale, *it does not cover* a locale that
    resolves, and the failure goes nowhere because the window it draws is the
    only thing the answer feeds.
    """
    try:
        code = _os_language().lower()
    except Exception:  # noqa: BLE001 - degrade to English on any detection failure
        return "en"
    return "zh" if code.startswith("zh") else "en"


#: Resolved once at import, overridable before anything is built (`set_language`).
_LANGUAGE: str = _detect_language()


def set_language(lang: str) -> None:
    """Override the active language — `--lang`, and the tests' own pin."""
    global _LANGUAGE
    _LANGUAGE = lang


#: key → {lang: text}.  Every user-facing string of the window lives here.
#:
#: **The glyphs are not in these strings.**  `slife.libs.harness.glyphs.GLYPHS`' marks
#: (▸ ▾ ⟐ ↑ ✗ ✓ …) are attached as their own spans at the call site, so a
#: translation cannot drop one, and no entry carries a symbol that is not a word.
#: The one thing that *is* inside the text is a trailing or leading space where
#: the string is a fragment of a line rather than a line — `" requests
#: approval"`, `"Switched to "` — because a translator moving the fragment has
#: to be able to move its spacing with it.
#:
#: **A counted noun is two keys rather than one.**  `str.format` has no plural
#: machinery and neither does this table, so `{n} run` and `{n} runs` are
#: separate entries that Chinese gives the same value: the *caller* picks, which
#: is the only place that knows the count, and a language that inflects
#: differently from English is a value change rather than a code change.
_STRINGS: dict[str, dict[str, str]] = {
    # ── the harness's own lines (`slife.libs.harness.notes`) ──────────────────────
    # The count of messages, in the two spellings the notes below are written in.
    "message_one": {
        "en": "{n} message",
        "zh": "{n} 条消息",
    },
    "message_many": {
        "en": "{n} messages",
        "zh": "{n} 条消息",
    },
    # History came back when the window opened.
    "restored": {
        "en": "restored {messages}",
        "zh": "已恢复 {messages}",
    },
    # The trim's five lists, as the one sentence the transcript shows.  The
    # verdict a name carries is its list's, so each label is that verdict.
    "trim_unloaded": {
        "en": "unloaded: {names}",
        "zh": "已卸载：{names}",
    },
    "trim_refused": {
        "en": "refused (the system needs them): {names}",
        "zh": "拒绝（系统需要）：{names}",
    },
    "trim_no_load_state": {
        "en": "no load state: {names}",
        "zh": "无加载状态：{names}",
    },
    "trim_unknown": {
        "en": "unknown: {names}",
        "zh": "未知：{names}",
    },
    "trim_not_loaded": {
        "en": "not loaded: {names}",
        "zh": "未加载：{names}",
    },
    "trim_nothing": {
        "en": "nothing to unload",
        "zh": "没有可卸载的",
    },
    # A run the person stopped.
    "interrupted": {
        "en": "interrupted",
        "zh": "已中断",
    },
    # A run that stopped itself — the harness's record, with its own reason
    # quoted rather than restated.
    "run_failed": {
        "en": "run failed: {error}",
        "zh": "运行失败：{error}",
    },
    # A run that was cut short before its answer — cancelled by its caller or
    # stopped by the harness — with the reason quoted for the same reason.
    "run_interrupted": {
        "en": "run interrupted: {reason}",
        "zh": "运行中断：{reason}",
    },
    # The window could not put its agent on the mesh, and why.  `reason` is the
    # transport's own sentence, quoted rather than restated.
    "not_on_the_mesh": {
        "en": "not on the mesh: {reason}",
        "zh": "不在 A2A 网上：{reason}",
    },
    # A peer, or a channel's own link, coming up and going away.  One sentence
    # for both, because to the person reading a transcript they are the same
    # news; what the two producers supply is the name.
    "online": {
        "en": "{name} online",
        "zh": "{name} 在线",
    },
    "offline": {
        "en": "{name} offline",
        "zh": "{name} 离线",
    },
    # A peer taking or leaving a role.  The post is a name, not an agent, and
    # the line is how another agent learns whom to name in `_approve`.
    "post_taken": {
        "en": "{name} takes the post {post}",
        "zh": "{name} 上岗 {post}",
    },
    "post_left": {
        "en": "{name} leaves its post",
        "zh": "{name} 下班",
    },
    # A fallback fired and the person should know: `effect` is what they can no
    # longer count on, `reason` is the cause and the repair.  Once per
    # condition (`slife.libs.harness.degrade`), never per poll.
    "degraded": {
        "en": "! {effect} — {reason}",
        "zh": "！{effect} — {reason}",
    },
    # ── a restored conversation (`slife.tui.restore`) ────────────────────
    # One stored row the screen could not read.  The row itself goes to the log;
    # this is what the person is told, because the note under it counts what did
    # come back.
    "message_unreadable": {
        "en": "a stored run could not be drawn",
        "zh": "有一条存档轮次无法绘制",
    },
    # ── the window (`slife.tui.app`) ─────────────────────────────────────
    # The prompt, addressed to whoever this instance is.
    "input_placeholder": {
        "en": "Message {agent}…",
        "zh": "给 {agent} 发消息…",
    },
    # The status bar's connection word.  Two states on screen and no more; the
    # reasons are `system_health`'s (`SDD.md` §10.2).
    "connection_connecting": {
        "en": "connecting",
        "zh": "连接中",
    },
    "connection_disconnected": {
        "en": "disconnected: {err}",
        "zh": "连接已断开：{err}",
    },
    # What a run, a switch or an approval raises when there is no transport.
    "not_connected": {
        "en": "not connected to the agent server ({state})",
        "zh": "未连接到 agent server（{state}）",
    },
    # The Models section with nothing to offer: said rather than shown as an
    # empty list, because a section with no rows reads as broken.  The tool
    # that would fix it is the thing worth naming.
    "no_models": {
        "en": "no models are configured; `model_set` adds one",
        "zh": "未配置任何模型；可用 `model_set` 添加",
    },
    "model_list_failed": {
        "en": "the models could not be listed: {err}",
        "zh": "无法列出模型：{err}",
    },
    "model_switch_failed": {
        "en": "the model was not switched: {err}",
        "zh": "模型未切换：{err}",
    },
    # `Ctrl+N` against a conversation the server refused to clear — a run still
    # holds it, so the transcript stays up rather than claiming a clear that did
    # not happen.
    "context_not_cleared": {
        "en": "the context was not cleared: {err}",
        "zh": "上下文未清空：{err}",
    },
    # The switch that happened.  **Two keys and not one**, because the second
    # clause is conditional and a template that always carried it would have to
    # translate an empty string: `moved` is empty when nothing was running, and
    # the app passes the clause in (`slife.tui.app.switch_model`).  The
    # wording is the window's, and the facts in it are the agent server's.
    "model_switched": {
        "en": "`default:` is now `{default}`; it was `{previous}`.{moved}",
        "zh": "`default:` 现在是 `{default}`；之前是 `{previous}`。{moved}",
    },
    "model_switched_moved": {
        "en": " {n} conversation(s) already running moved with it, from the next run.",
        "zh": " {n} 个已经在跑的对话也随之切换，从下一轮开始。",
    },
    # The approval answer that arrived after the run it belonged to had ended.
    "approval_undelivered": {
        "en": "the answer was not delivered: {err}",
        "zh": "答复未能送达：{err}",
    },
    # ── a tool call's panel (`slife.tui.widgets`) ────────────────────────
    # The four states of a call, as the collapsed header row's trailing word.
    # The fourth is not a failure: it says the run ended while the window was
    # still waiting, which is a fact about the run and not about the tool —
    # so it is drawn in the dim colour, with no verdict attached.
    "tool_running": {
        "en": "running",
        "zh": "运行中",
    },
    "tool_done": {
        "en": "done",
        "zh": "完成",
    },
    "tool_error": {
        "en": "error",
        "zh": "错误",
    },
    "tool_interrupted": {
        "en": "interrupted",
        "zh": "已中断",
    },
    # The line under it, in the expanded panel.  It says the one thing the window
    # knows — the run ended first — and deliberately does not distinguish a
    # cancellation from a failure: the difference is the run's business and is
    # already on screen above it, and what a reader of *this* panel needs is why
    # there is no result under it.
    "tool_interrupted_note": {
        "en": "The run ended before this call answered, so there is no result to show.",
        "zh": "本轮在此调用返回前就已结束，因此没有结果可显示。",
    },
    "tool_arguments": {
        "en": "Arguments",
        "zh": "参数",
    },
    "tool_no_arguments": {
        "en": "(no arguments)",
        "zh": "（无参数）",
    },
    "tool_error_heading": {
        "en": "Error",
        "zh": "错误",
    },
    "tool_result_heading": {
        "en": "Result",
        "zh": "结果",
    },
    # What the tool returned, when that is more than the preview shows.  The
    # number is the whole result's, which is the one fact the preview cannot
    # carry.
    "tool_result_chars": {
        "en": "{n:,} characters in all",
        "zh": "共 {n:,} 字符",
    },
    # A tool result whose call panel is not in the transcript (a duplicate
    # call id, or a watcher that joined after the call started).  It still
    # gets a line of its own instead of disappearing from the screen.
    "tool_result_without_call": {
        "en": "tool result with no call shown ({call_id}): {preview}",
        "zh": "未显示调用的工具结果（{call_id}）：{preview}",
    },
    # ── reasoning (`slife.tui.widgets.AssistantMessage`) ─────────────────
    # The label, and the count the collapsed form carries beside it.  Chinese
    # counts reasoning in characters too, so `字` rather than `字符`: the block
    # is prose, and that is the counter a reader of it expects.
    "thinking": {
        "en": "Thinking",
        "zh": "思考",
    },
    "thinking_chars": {
        "en": "({n:,} chars)",
        "zh": "（{n:,} 字）",
    },
    # ── token counts ──────────────────────────────────────────────────────
    # Under an answer, and in the status bar when the model has no window to be
    # a percentage of.  One key for both, because it is one word — and it is a
    # key at all rather than a literal because it is written twice.
    #
    # **The two values are the same on purpose.**  `token` is the word Chinese
    # technical writing uses; the entry exists so that a translator looking for
    # it finds it, not because this file has a better one.
    "tokens": {
        "en": "{n:,} tokens",
        "zh": "{n:,} tokens",
    },
    # ── the dashboard (`slife.tui.dashboard`) ─────────────────────────────
    # The `Ctrl+D` screen.  Key caps (`Esc`, `Enter`, `x`, `y`, `n`, `←/→`)
    # stay English; the words after them are the interface's.  Headings,
    # notices and empty-list sentences are the window's; every row's data is
    # the owning server's.
    "dashboard_header": {"en": "dashboard — {agent}", "zh": "面板 — {agent}"},
    "dashboard_loading": {"en": "loading…", "zh": "加载中…"},
    "dashboard_load_failed": {
        "en": "the dashboard could not be read: {err}",
        "zh": "面板读取失败：{err}",
    },
    # Section names: short tabs, and the heading each section opens with.
    "dashboard_tab_overview": {"en": "Overview", "zh": "总览"},
    "dashboard_tab_models": {"en": "Models", "zh": "模型"},
    "dashboard_tab_mcp": {"en": "MCP", "zh": "MCP"},
    "dashboard_tab_rest": {"en": "REST", "zh": "REST"},
    "dashboard_tab_tools": {"en": "Tools", "zh": "工具"},
    "dashboard_tab_subagents": {"en": "Subagents", "zh": "Subagents"},
    "dashboard_tab_tasks": {"en": "Agent tasks", "zh": "Agent 任务"},
    "dashboard_tab_async": {"en": "Async", "zh": "异步"},
    "dashboard_tab_schedule": {"en": "Schedule", "zh": "定时"},
    "dashboard_tab_peers": {"en": "Peers", "zh": "Peer agent"},
    "dashboard_title_models": {"en": "Models", "zh": "模型"},
    "dashboard_title_mcp": {"en": "MCP servers", "zh": "MCP 服务器"},
    "dashboard_title_rest": {"en": "REST servers", "zh": "REST 服务器"},
    "dashboard_title_tools": {"en": "Tools", "zh": "工具"},
    "dashboard_title_subagents": {"en": "Subagents", "zh": "Subagents"},
    "dashboard_title_tasks": {"en": "Agent tasks", "zh": "Agent 任务"},
    "dashboard_title_async": {"en": "Async tools", "zh": "异步工具"},
    "dashboard_title_schedule": {"en": "Schedule", "zh": "定时任务"},
    "dashboard_title_peers": {"en": "Peer agents", "zh": "Peer agent"},
    # The footer's key hints (the action beside Enter/x is the row's own).
    "dashboard_key_sections": {"en": "←/→ sections", "zh": "←/→ 分区"},
    "dashboard_key_rows": {"en": "↑/↓ rows", "zh": "↑/↓ 行"},
    "dashboard_key_refresh": {"en": "r refresh", "zh": "r 刷新"},
    "dashboard_key_close": {"en": "Esc close", "zh": "Esc 关闭"},
    # The action words the footer prints after Enter / x.
    "dashboard_act_switch": {"en": "switch", "zh": "切换"},
    "dashboard_act_models": {"en": "models", "zh": "模型列表"},
    "dashboard_act_toggle": {"en": "toggle", "zh": "切换"},
    "dashboard_act_enable": {"en": "enable", "zh": "启用"},
    "dashboard_act_disable": {"en": "disable", "zh": "停用"},
    "dashboard_act_load": {"en": "load", "zh": "加载"},
    "dashboard_act_unload": {"en": "unload", "zh": "卸载"},
    "dashboard_act_watch": {"en": "watch", "zh": "观看"},
    "dashboard_act_cancel": {"en": "cancel", "zh": "取消"},
    "dashboard_act_run_now": {"en": "run now", "zh": "立即运行"},
    "dashboard_act_run_again": {"en": "run again", "zh": "重跑"},
    "dashboard_act_skip": {"en": "skip", "zh": "跳过"},
    # The overview's row labels.  The values below them are the status bar's
    # own words (`status_mode_*`, `status_tools_loaded`, `status_servers`).
    "dashboard_row_model": {"en": "model", "zh": "模型"},
    "dashboard_row_mode": {"en": "display mode", "zh": "显示模式"},
    "dashboard_row_agent": {"en": "agent", "zh": "agent"},
    "dashboard_row_connection": {"en": "connection", "zh": "连接"},
    "dashboard_row_context": {"en": "context", "zh": "上下文"},
    "dashboard_row_tools": {"en": "tools", "zh": "工具"},
    "dashboard_row_servers": {"en": "servers", "zh": "服务器"},
    # Confirmations: the prompt is followed by `dashboard_confirm_hint`.
    "dashboard_confirm_hint": {
        "en": "{prompt}  y yes  n no",
        "zh": "{prompt}  y 是  n 否",
    },
    "dashboard_confirm_cancel_task": {
        "en": "Cancel task {name}?",
        "zh": "取消 task {name}？",
    },
    "dashboard_confirm_cancel_async": {
        "en": "Cancel async call {tool} ({task_id})?",
        "zh": "取消异步调用 {tool}（{task_id}）？",
    },
    "dashboard_confirm_schedule_run": {
        "en": "Run {name} now?",
        "zh": "立即运行 {name}？",
    },
    "dashboard_confirm_schedule_rerun": {
        "en": "Run {name} again (due {due})?",
        "zh": "重跑 {name}（到期 {due}）？",
    },
    "dashboard_confirm_schedule_skip": {
        "en": "Skip {name} due {due}?",
        "zh": "跳过 {name}（到期 {due}）？",
    },
    # Action notices, shown as one line in the section that ran the action.
    "dashboard_notice_tool_loaded": {"en": "loaded {name}", "zh": "已加载 {name}"},
    "dashboard_notice_tool_evicted": {
        "en": "(evicted {names})",
        "zh": "（挤出了 {names}）",
    },
    "dashboard_notice_tool_refused": {
        "en": "{name} was not loaded: {reason}",
        "zh": "{name} 未加载：{reason}",
    },
    "dashboard_notice_tool_unloaded": {"en": "unloaded {name}", "zh": "已卸载 {name}"},
    "dashboard_notice_tool_unload_refused": {
        "en": "{name} cannot be unloaded: it is held by the system",
        "zh": "{name} 无法卸载：系统需要它",
    },
    "dashboard_notice_tool_no_load_state": {
        "en": "{name} has no load state",
        "zh": "{name} 没有加载状态",
    },
    "dashboard_notice_tool_unknown": {
        "en": "{name} is not in the catalogue",
        "zh": "目录中没有 {name}",
    },
    "dashboard_notice_tool_not_loaded": {
        "en": "{name} was already unloaded",
        "zh": "{name} 本来就没有加载",
    },
    "dashboard_notice_server_on": {"en": "{name} switched on", "zh": "{name} 已启用"},
    "dashboard_notice_server_off": {"en": "{name} switched off", "zh": "{name} 已停用"},
    "dashboard_notice_task_cancel": {
        "en": "task {name}: {status}",
        "zh": "task {name}：{status}",
    },
    "dashboard_notice_async_cancel": {
        "en": "async call {task_id}: {status}",
        "zh": "异步调用 {task_id}：{status}",
    },
    "dashboard_notice_schedule_started": {
        "en": "started {name} now",
        "zh": "已立即启动 {name}",
    },
    "dashboard_notice_schedule_rerun": {
        "en": "re-opened {name} due {due}",
        "zh": "已重开 {name}（到期 {due}）",
    },
    "dashboard_notice_schedule_skipped": {
        "en": "skipped {name} due {due}",
        "zh": "已跳过 {name}（到期 {due}）",
    },
    # Empty lists, unconfigured sources and read failures: one sentence per
    # section, so an empty section says what would fill it.
    "dashboard_empty_mcp": {
        "en": "no MCP servers are configured",
        "zh": "未配置 MCP 服务器",
    },
    "dashboard_empty_rest": {
        "en": "no REST servers are configured",
        "zh": "未配置 REST 服务器",
    },
    "dashboard_empty_tools": {"en": "the catalogue is empty", "zh": "工具目录为空"},
    "dashboard_empty_subagents": {
        "en": (
            "{agent} has no subagents yet — the model makes one with `subagent_create`"
        ),
        "zh": "{agent} 还没有 subagent — 模型可用 `subagent_create` 创建",
    },
    "dashboard_empty_tasks": {
        "en": "no agent tasks — the model starts one with `agent_task_start`",
        "zh": "还没有 agent task — 模型可用 `agent_task_start` 启动",
    },
    "dashboard_empty_async": {
        "en": "no background tool calls",
        "zh": "没有后台工具调用",
    },
    "dashboard_empty_schedule_tasks": {
        "en": "no scheduled tasks — the model writes one with `schedule_set`",
        "zh": "还没有定时任务 — 模型可用 `schedule_set` 写入",
    },
    "dashboard_empty_schedule_runs": {"en": "no runs yet", "zh": "还没有运行记录"},
    "dashboard_empty_peers": {
        "en": "no peers on the mesh",
        "zh": "mesh 上没有其他 peer",
    },
    "dashboard_tasks_unconfigured": {
        "en": "the agent-task server is not configured",
        "zh": "未配置 agent-task server",
    },
    "dashboard_schedule_unconfigured": {
        "en": "the schedule server is not configured",
        "zh": "未配置 schedule server",
    },
    "dashboard_peers_unconfigured": {
        "en": "not on the A2A mesh — `a2a_peer_agent:` is not configured",
        "zh": "未接入 A2A mesh — 未配置 `a2a_peer_agent:`",
    },
    "dashboard_hub_unconfigured": {
        "en": "the toolhub is not configured",
        "zh": "未配置 toolhub",
    },
    "dashboard_family_unconfigured": {
        "en": "the {kind} tool family is not configured",
        "zh": "未配置 {kind} 工具族",
    },
    "dashboard_servers_failed": {
        "en": "the tool servers could not be listed: {err}",
        "zh": "无法列出工具服务器：{err}",
    },
    "dashboard_catalogue_failed": {
        "en": "the catalogue could not be listed: {err}",
        "zh": "无法列出工具目录：{err}",
    },
    "dashboard_catalogue_error": {"en": "catalogue: {err}", "zh": "目录：{err}"},
    "dashboard_async_failed": {
        "en": "the background calls could not be listed: {err}",
        "zh": "无法列出后台调用：{err}",
    },
    "dashboard_schedule_failed": {
        "en": "the scheduled tasks could not be listed: {err}",
        "zh": "无法列出定时任务：{err}",
    },
    "dashboard_schedule_runs_failed": {
        "en": "the scheduled runs could not be listed: {err}",
        "zh": "无法列出定时运行记录：{err}",
    },
    "dashboard_peers_failed": {
        "en": "the peer roster could not be read: {err}",
        "zh": "无法读取 peer 名单：{err}",
    },
    "dashboard_schedule_tasks_heading": {"en": "Tasks", "zh": "任务"},
    "dashboard_schedule_runs_heading": {"en": "Recent runs", "zh": "最近运行"},
    "dashboard_schedule_next": {"en": "next {when}", "zh": "下次 {when}"},
    "dashboard_schedule_off": {"en": "off", "zh": "已关闭"},
    "dashboard_peers_you": {
        "en": "you  {agent}  {status}",
        "zh": "我  {agent}  {status}",
    },
    "dashboard_peers_assumed": {"en": "assumed", "zh": "推定"},
    # The Models section on a model this list does not offer.  Said, so the
    # missing cursor is not read as a broken section and `Enter` doing nothing
    # is explained rather than felt.
    "models_missing": {
        "en": "{name} is not one of these — Enter picks nothing",
        "zh": "{name} 不在其中 — Enter 不会选择任何模型",
    },
    # …and what to call that model when the record has no name at all.
    "models_in_use": {
        "en": "the model in use",
        "zh": "当前使用的模型",
    },
    # ── the surface panel (`slife.tui.surface.panel`) ───────────────────
    # The panel's footer, drawn in its border subtitle.  The key names stay as
    # they are; only the actions after them are words.
    "surface_hint": {
        "en": "Esc cancels  ·  Tab moves focus",
        "zh": "Esc 取消  ·  Tab 切换焦点",
    },
    # A surface the model gave no title for is still named by the interface,
    # with the kind the registry dispatched on.  `a2ui` is a proper name and
    # stays as it is; `{kind}` is the envelope's, not this table's.
    "surface_untitled": {
        "en": "{kind} surface",
        "zh": "{kind} 界面",
    },
    # The label a Button falls back to when the model's label component is
    # empty.  The catalog requires a label child; this is what a broken one
    # reads as rather than a blank button.
    "surface_submit": {
        "en": "Submit",
        "zh": "提交",
    },
    # A surface's text fallback.  An unknown kind and a renderer that raised
    # are two different facts, not one sentence with a payload attached.
    "surface_no_renderer": {
        "en": "This window has no renderer for {kind!r} surfaces.",
        "zh": "本窗口没有 {kind!r} 类型界面的渲染器。",
    },
    "surface_render_failed": {
        "en": "This surface could not be rendered: {err}",
        "zh": "该界面无法渲染：{err}",
    },
    # A surface event from the model whose envelope this build cannot read.
    "surface_unreadable": {
        "en": "A surface from the model was unreadable: {err}",
        "zh": "模型发来的界面无法读取：{err}",
    },
    # The answer call for a surface did not reach the waiting run.
    "surface_answer_undelivered": {
        "en": "surface answer was not delivered: {err}",
        "zh": "界面答复未能送达：{err}",
    },
    # Renderer-time damage: a tree that passed validation still cannot be laid
    # out (a missing component or root, an empty Card, an unknown component
    # kind from a custom catalog).
    "surface_missing_root": {
        "en": "The surface has no root.",
        "zh": "界面没有根组件。",
    },
    "surface_missing_component": {
        "en": "(missing component {id!r})",
        "zh": "（缺少组件 {id!r}）",
    },
    "surface_empty_card": {
        "en": "(empty card)",
        "zh": "（空卡片）",
    },
    "surface_unsupported_component": {
        "en": "[{kind}] is not supported by the terminal.",
        "zh": "终端不支持 [{kind}]。",
    },
    # ── the agents and tools the dashboard lists (`slife.tui.app`) ──────
    "subagents_failed": {
        "en": "the subagents could not be listed: {err}",
        "zh": "无法列出 subagent：{err}",
    },
    "tasks_failed": {
        "en": "the agent tasks could not be listed: {err}",
        "zh": "无法列出 agent task：{err}",
    },
    # ── the watch screen (`slife.tui.watch`) ─────────────────────────────
    "watch_header": {
        "en": "watching {subagent} — Esc closes",
        "zh": "正在观看 {subagent} — Esc 关闭",
    },
    "watch_task_header": {
        "en": "watching task {task} — Esc closes",
        "zh": "正在观看 task {task} — Esc 关闭",
    },
    # The task's brief, above the live run.  The status is the server's word
    # (`running`, `finished`, ...), drawn as it was written rather than mapped.
    "task_brief_title": {
        "en": "task {name} — {status}",
        "zh": "task {name} — {status}",
    },
    "watch_failed": {
        "en": "the conversation could not be watched: {err}",
        "zh": "无法观看该对话：{err}",
    },
    # The protocol's first frame is the history; one that is not is a build
    # this screen cannot read, said rather than drawn as if the live half were
    # the whole conversation.
    "watch_snapshot_missing": {
        "en": "the watch stream did not open with the conversation's history",
        "zh": "观看流没有以会话历史开头",
    },
    "watch_closed": {
        "en": "watching ended: {reason}",
        "zh": "观看结束：{reason}",
    },
    "watch_closed_generic": {
        "en": "watching ended",
        "zh": "观看结束",
    },
    # ── the approval row (`slife.tui.widgets.ApprovalPrompt`) ────────────
    # Leading spaces, because the tool's name is a span of its own before it:
    # the fragment carries its own separator, so a translation that reorders the
    # sentence does not have to reach back into the code for one.
    "approval_requests": {
        "en": "  requests approval",
        "zh": "  请求批准",
    },
    "approval_more": {
        "en": "{n} more",
        "zh": "还有 {n} 项",
    },
    "approval_approve": {
        "en": "approve",
        "zh": "批准",
    },
    "approval_deny": {
        "en": "deny",
        "zh": "拒绝",
    },
    "approval_approved": {
        "en": "approved",
        "zh": "已批准",
    },
    "approval_denied": {
        "en": "denied",
        "zh": "已拒绝",
    },
    "approval_delegated": {
        "en": "waiting for {post} to approve {name}",
        "zh": "等待 {post} 审批 {name}",
    },
    "signature_queued": {
        "en": "another signature is waiting; answer this one first",
        "zh": "还有一项签名在等待；请先回答当前这一项",
    },
    "signature_unreadable": {
        "en": "A signature request was unreadable: {err}",
        "zh": "无法读取一项签名请求：{err}",
    },
    # ── what a model *is* (the Models section's note, and the status bar) ──
    "model_context": {
        "en": "ctx {n:,}",
        "zh": "上下文 {n:,}",
    },
    "model_thinking": {
        "en": "thinking",
        "zh": "推理",
    },
    "model_vision": {
        "en": "vision",
        "zh": "视觉",
    },
    # ── the plan strip (`slife.tui.widgets.PlanView`) ────────────────────
    # How much of the model's own list it says is done.  The statuses themselves
    # are glyphs, and the item text is the model's, so this is the only word the
    # strip adds.
    "plan_header": {
        "en": "plan {done}/{total}",
        "zh": "计划 {done}/{total}",
    },
    # ── the status bar (`slife.tui.widgets.StatusBar`) ───────────────────
    # The display mode the window is in: the classic transcript, or Live mode
    # following the model's live view (`tui.display:`).
    "status_mode_classic": {
        "en": "classic mode",
        "zh": "经典模式",
    },
    "status_mode_live": {
        "en": "Live mode",
        "zh": "Live 模式",
    },
    "display_mode_unsaved": {
        "en": "the display mode was not saved: {err}",
        "zh": "显示模式未写入配置：{err}",
    },
    "status_working": {
        "en": "working",
        "zh": "处理中",
    },
    # Messages sent that have not had their run yet.
    "status_queued": {
        "en": "{n} queued",
        "zh": "{n} 个排队中",
    },
    # The model's list against the catalogue: loaded first, every category
    # after — so a skill and a CLI entry count in the total.  The label leads in
    # both languages, which also keeps the numbers where the eye expects them
    # beside the other counts.
    "status_tools_loaded": {
        "en": "tools {loaded}/{total}",
        "zh": "工具 {loaded}/{total}",
    },
    # The tool servers behind the tools: how many answered, out of how many are
    # supposed to.  The denominator leaves out switched-off entries — the bar
    # reports health, and a server somebody switched off is configuration.
    "status_servers": {
        "en": "servers {ready}/{total}",
        "zh": "服务器 {ready}/{total}",
    },
    # The one dim row's key hint.  **The key caps stay English** — `Esc`, `Ctrl+N`
    # — because they are what is printed on the keyboard and a translated one
    # breaks the key-to-action scan; the words after them are the words.
    # Only the few keys a person presses without looking are named here; the
    # dashboard's own keys live on its footer and in the README.
    "status_keybinds": {
        "en": (
            "Esc/Ctrl+C interrupt  Ctrl+N new  Ctrl+D dashboard  "
            "Ctrl+L mode  Ctrl+C quit"
        ),
        "zh": ("Esc/Ctrl+C 中断  Ctrl+N 新对话  Ctrl+D 面板  Ctrl+L 模式  Ctrl+C 退出"),
    },
}


def t(key: str, **fmt: object) -> str:
    """The localized string for *key*, formatted with *fmt*.

    Looked up strictly and formatted unconditionally, so both a key that does
    not exist and a placeholder nobody supplied raise `KeyError` here — at the
    call site, which is where the typo is — rather than reaching a screen as a
    blank slot or a literal `{err}`.  A key with no placeholders formats to
    itself, so there is one code path rather than two.
    """
    entry = _STRINGS[key]
    text = entry.get(_LANGUAGE, entry["en"])
    return text.format(**fmt)
