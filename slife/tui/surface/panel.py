"""The fixed strip a blocking surface waits in.

A surface is a question, so it waits where the window's other questions wait:
between the transcript and the plan strip, above the prompt.  A modal over the
whole window would hide the conversation the question is about and the prompt
it will continue from; the strip keeps both in view.

The panel is the scroller: a form taller than the cap scrolls inside it rather
than pushing the transcript off the screen.  Its border carries the title and
the keys hint, so the body is the surface and nothing else.  The screen knows
nothing about A2UI — it asks the registry for a renderer by `kind` and hands it
the submit callback that ends the question.
"""

from __future__ import annotations

import json
from typing import Any

from rich.text import Text as RichText
from textual import events
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.message import Message as TextualMessage
from textual.widget import Widget
from textual.widgets import Static

from slife.libs.harness.i18n import t
from slife.tui.surface.registry import SurfaceRenderer
from slife.tui.widgets import ChatView, HistoryInput


class SurfacePanel(VerticalScroll):
    """One blocking surface, drawn above the plan strip.

    Submit is the renderer's: a Button posts `Submitted(action)`.  Esc is the
    panel's: `Cancelled` is a cancellation, which the server returns to the
    model as a cancellation rather than a failure.

    **A surface nobody can answer is still escapable.**  The footer hint is in
    the border, so every surface says how to leave it; the submit button is the
    plugin's contract (`slife.libs.a2ui.validate` refuses one that has none).
    """

    can_focus = True

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", priority=True),
    ]

    class Submitted(TextualMessage):
        """The renderer resolved an action from a pressed Button."""

        def __init__(self, panel: SurfacePanel, action: dict[str, Any]) -> None:
            self.panel = panel
            self.action = action
            super().__init__()

    class Cancelled(TextualMessage):
        """The person left without submitting — `Esc`, or the run ended."""

        def __init__(self, panel: SurfacePanel) -> None:
            self.panel = panel
            super().__init__()

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._renderer: SurfaceRenderer | None = None
        self._body: Widget | None = None
        #: What had the keys before the surface asked for them: the prompt, or a
        #: watch screen's transcript.  `Esc` and a submit both end in focus
        #: coming back here, which is where the person was.
        self._previous_focus: Widget | None = None
        #: Bumped on every `show`: a focus check scheduled for one surface must
        #: not cancel the surface that replaced it.
        self._generation = 0
        self.display = False

    @property
    def active(self) -> bool:
        """Whether a surface is waiting for an answer."""
        return self._renderer is not None

    # --- the question --------------------------------------------------------

    def show(self, title: str, renderer: SurfaceRenderer) -> None:
        """Mount *renderer*'s body and put the question on screen.

        **The body is built before anything on screen changes.**  A renderer
        that raises — a widget construction error, a malformed component tree —
        leaves the panel exactly as it was, so the caller can replace it with
        its text fallback rather than leaving half a form registered as active.
        """
        body = renderer.render(self._submit)
        self._generation += 1
        self._renderer = renderer
        self.border_title = RichText(title)
        self.border_subtitle = RichText(t("surface_hint"))
        previous = self.screen.focused
        # A widget that is already hidden (the dashboard panel a question just
        # closed) is not a place focus can go back to; leave it to the fallback.
        self._previous_focus = (
            previous if previous is not None and previous.display else None
        )
        self._body = body
        self.display = True
        self.mount(body)
        self.call_after_refresh(self._focus_first)

    def close(self) -> None:
        """Take the question down, dispose its state, and give the keys back."""
        body, self._body = self._body, None
        # **`is_mounted` is not the question.**  `show` registers the body as a
        # child immediately, but Textual sets `is_mounted` only when its mount
        # message is processed — so a surface replaced in the same run as it
        # was shown skipped this removal and both forms stayed in the panel
        # (`remove()` queues the prune, which the body processes on mounting).
        if body is not None:
            body.remove()
        renderer, self._renderer = self._renderer, None
        if renderer is not None:
            renderer.dispose()
        self.border_title = None
        self.border_subtitle = None
        self.display = False
        self._restore_focus()

    def action_cancel(self) -> None:
        """Leave without an answer — the panel's `Esc`."""
        self.post_message(self.Cancelled(self))

    # --- leaving by using the prompt -----------------------------------------

    def on_blur(self) -> None:
        """The panel itself lost the keys; schedule the focus check."""
        self._check_focus_later()

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        """A control inside the form lost the keys — maybe to the prompt."""
        self._check_focus_later()

    def _check_focus_later(self) -> None:
        generation = self._generation
        self.call_after_refresh(self._cancel_if_focus_left, generation)

    def _cancel_if_focus_left(self, generation: int) -> None:
        """Abandon the surface like `Esc` when the keys moved outside it.

        **Typing in the prompt means giving up on the interaction**, the same
        answer `Esc` gives (`answer_surface` with `cancelled`).  Focus moving
        between the form's own controls is not leaving: the check runs after
        the refresh and looks at where the keys ended up.  A stale check from
        an earlier surface (the generation moved on) and a check from a surface
        already closed or answered are both ignored.
        """
        if generation != self._generation or not self.active:
            return
        focused = self.app.focused
        if focused is None or (
            focused is not self and self not in list(focused.ancestors)
        ):
            self.post_message(self.Cancelled(self))

    def _submit(self, action: dict[str, Any]) -> None:
        """The renderer's callback: one Button's resolved action."""
        self.post_message(self.Submitted(self, action))

    def _focus_first(self, attempt: int = 0) -> None:
        """Put the keys in the first thing that can take them.

        A form opens on its first field, and a confirmation on its button, so a
        person who pressed nothing yet can type or press `Enter` immediately.
        A surface with no focusable component focuses the panel, which keeps
        `Esc` and the wheel working without inventing a control.

        **The body mounts a frame after `show`.**  A refresh can land before
        its children exist, and then this finds nothing to focus — the keys
        stay on the prompt and the panel is mouse-only until somebody clicks a
        field.  The retry gives the mount its next frames; only a surface that
        truly has no focusable component settles for the panel.
        """
        if not self.is_mounted or not self.active:
            return
        # Someone — the first attempt, or the person — already has the keys
        # inside the panel: do not take them back.
        focused = self.screen.focused
        if (
            focused is not None
            and focused is not self
            and self in list(focused.ancestors)
        ):
            return
        for widget in self.query("*"):
            if widget.can_focus and widget.display and not widget.disabled:
                widget.focus()
                return
        if attempt < 5:
            self.call_after_refresh(self._focus_first, attempt + 1)
        else:
            self.focus()

    def _restore_focus(self) -> None:
        # **`is_mounted` is sticky.**  Textual does not clear it when a widget
        # is removed, so a picker that was focused when the surface opened and
        # closed on the blur still answers `True` here — and focusing it does
        # nothing, leaving the keys wherever the removal dropped them.
        # `parent` is the live answer: a removed widget has none.  A panel
        # taken down with its screen has no screen left to focus anything on.
        previous = self._previous_focus
        self._previous_focus = None
        if self.parent is None:
            return
        if previous is not None and previous.parent is not None and previous.display:
            previous.focus()
            return
        prompt = self.screen.query_one_optional(HistoryInput)
        if prompt is not None and prompt.parent is not None:
            prompt.focus()
        else:
            transcript = self.screen.query_one_optional(ChatView)
            if transcript is not None and transcript.parent is not None:
                transcript.focus()

    def on_unmount(self) -> None:
        """A panel taken down with its screen still owns its renderer."""
        renderer, self._renderer = self._renderer, None
        if renderer is not None:
            renderer.dispose()


class FallbackRenderer:
    """A surface drawn as text: an unknown kind, or a renderer that failed.

    The two reasons are different facts and say different sentences; a failed
    A2UI render is not "this window has no renderer for a2ui surfaces".
    """

    def __init__(self, kind: str, payload: dict[str, Any], *, error: str = "") -> None:
        self._kind = kind
        self._payload = payload
        self._error = error

    def render(self, submit) -> Widget:
        body = json.dumps(self._payload, ensure_ascii=False, indent=2)
        headline = (
            t("surface_render_failed", err=self._error)
            if self._error
            else t("surface_no_renderer", kind=self._kind)
        )
        return Static(
            RichText(f"{headline}\n\n{body}"),
            classes="a2ui-text",
        )

    def dispose(self) -> None:
        return None
