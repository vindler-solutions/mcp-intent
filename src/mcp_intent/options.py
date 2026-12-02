"""The options every adapter accepts, typed once."""

from __future__ import annotations

from typing import TypedDict

from .core import IntentHook
from .routers import Router


class EntryOptions(TypedDict, total=False):
    """Keyword options for `add_entry_tool`, passed through to `EntryTool`.

    router: picks the family for a stated task (default `KeywordRouter`). Pass `CloudRouter()`
        to route on the mcp-intent Cloud without a model key of your own.
    tool_name: the entry tool's name (default `start_task`).
    timeout: seconds the router gets before the fallback is returned (default 3).
    on_intent: called after every entry call with an `IntentEvent`; may be async.
    always_load: mark the tool `anthropic/alwaysLoad`, so hosts that defer tool definitions
        still show it to the model at session start (default True).
    record_task_in_span: put the stated task text on the current OpenTelemetry span. Turn it off
        if task text may hold personal data you do not want in traces (default True).
    cloud_key: an mcp-intent Cloud API key (or set MCP_INTENT_API_KEY). Events go to the Cloud
        dashboard in the background. Routing stays local unless you pass `CloudRouter()`.
    send_task_text: with a cloud key, include the task sentence in what is sent. Turn it off to
        keep task text on your side (it cannot be combined with `CloudRouter`).
    record_calls: with a cloud key, also record each tool call (its name, timing and hashed
        session signals, never its arguments) so the Cloud can measure how many sessions stated
        an intent (default True).
    """

    router: Router
    tool_name: str
    timeout: float
    on_intent: IntentHook
    always_load: bool
    record_task_in_span: bool
    cloud_key: str
    send_task_text: bool
    record_calls: bool
