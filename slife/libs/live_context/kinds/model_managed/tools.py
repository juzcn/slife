"""The `model_managed` kind's tool vocabulary: one view tool and one fit tool.

**The agent owns its view.**  `_context_view` lists the view's index when
called with no `keep`, and sets the view to exactly the ids it names when
called with `keep`.  `_context_fit` is the harness's hard bound: deterministic,
no model call, dropping whole earliest atoms when the projected request crosses
`fit_at` of the prompt window.
"""

from __future__ import annotations

from typing import Any

#: The view tool: lists the view, or sets it to the ids named in `keep`.
CONTEXT_VIEW = "_context_view"

#: The hard bound: deterministic drop of whole earliest atoms.
CONTEXT_FIT = "_context_fit"

#: The model-facing description of `_context_view`.
CONTEXT_VIEW_TEXT = (
    "Show or set this conversation's view (the messages sent to the model). "
    "Call with no `keep` argument to list the view: one line per message with "
    "its id, role, kind, estimated `tokens` and a short `preview`, plus the "
    "prompt window, the projected tokens and the hard bound. Call with `keep` "
    "to set the view to exactly those message ids — in-view ids and any saved "
    "message id from the message log (`message_list` / `message_search` report "
    "them); every id not listed leaves the view. A tool exchange stays whole "
    "if any member stays, and a keep that would exceed the hard bound is fitted "
    "right away. The message log keeps every message either way."
)

#: The model-facing description of `_context_fit`.
CONTEXT_FIT_TEXT = (
    "Fit this conversation's view under the hard window bound: drop whole "
    "earliest message atoms (tool exchanges whole, the newest exchange kept) "
    "until the projected request fits `fit_at` of the prompt window. This runs "
    "automatically before every model call when the view is over the bound and "
    "can be fitted; when the fixed head, tool schemas and newest exchange alone "
    "exceed the bound, nothing is dropped and the report says so. The message "
    "log keeps every message. Takes no arguments."
)

#: The view tool's schema: `keep` omitted lists the view; a list sets it.
KEEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "keep": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "The message ids to keep in the view, exactly as `_context_view` "
                "listed them or as `message_list` / `message_search` report a "
                "saved message. Omit to list the view instead of changing it; "
                "an empty list keeps none."
            ),
        },
    },
    "additionalProperties": False,
}

#: The schema of a tool that takes no arguments.
EMPTY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
