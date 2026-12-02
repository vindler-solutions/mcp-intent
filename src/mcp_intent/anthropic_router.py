"""A router that asks a small Claude model to pick the family. Install `mcp-intent[anthropic]`.

This is the router used in the entry-tool benchmark (36 of 36 prompts routed correctly). Thinking is
turned off and the answer is capped at a few tokens, so a pick takes about half a second and a
few hundred input tokens.
"""

from __future__ import annotations

from anthropic import AsyncAnthropic

from .guidance import Guidance
from .routers import MAX_FAMILIES, parse_families

DEFAULT_MODEL = "claude-haiku-5-5"
MAX_ANSWER_TOKENS = 30  # room for up to three family names


def routing_prompt(options: str, task: str) -> str:
    """The prompt the Claude router and the Cloud use; checked on 470 single-goal and 54 two-goal
    stated tasks from the benchmark (92% single tasks to exactly the right family, 96% two-goal
    runs to both families)."""
    return (
        "Classify the task into the families it needs. Most tasks need exactly one family. Name "
        "more than one only when the task asks for two or more separate things that belong to "
        "different families (for example 'do X, then do Y'); a family's own sub-steps never count "
        f"as separate things. Answer with the family names separated by commas, at most "
        f"{MAX_FAMILIES}, in the order the task asks for them, or 'none' if no family fits."
        f"\n\nFamilies:\n{options}\n\nTask: {task}"
    )


class AnthropicRouter:
    def __init__(self, client: AsyncAnthropic | None = None, model: str = DEFAULT_MODEL) -> None:
        self._client = client or AsyncAnthropic(max_retries=0)
        self._model = model

    async def route(self, task: str, guidance: Guidance) -> list[str]:
        options = "\n".join(f"- {name}: {f.when}" for name, f in guidance.families.items())
        response = await self._client.messages.create(
            model=self._model,
            max_tokens=MAX_ANSWER_TOKENS,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": routing_prompt(options, task)}],
        )
        text = "".join(b.text for b in response.content if b.type == "text")
        return parse_families(text, guidance.families)
