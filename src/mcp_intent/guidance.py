"""The guidance an entry tool hands out: task families with their steps, and tagged rules.

A guidance file looks like this:

    families:
      refund:
        when: a customer wants money back for an order
        keywords: [refund, money back, damaged, broken]
        steps: |
          1. Find the order ...
    rules:
      - text: Orders older than 90 days get store credit, not a refund.
        families: [refund]
    fallback: |
      Read the relevant records before changing anything ...

`when` describes the family for routers; `keywords` are optional extra words for the keyword
router. Each rule is returned with every family it is tagged for. `fallback` is returned when no
family matches or the router fails.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_FALLBACK = (
    "Read the relevant records before changing anything, make the change with the matching tool, "
    "and confirm the result before you finish."
)
RULES_HEADING = "Rules that apply:"


class GuidanceError(ValueError):
    """The guidance file or mapping is malformed."""


@dataclass(frozen=True)
class Family:
    name: str
    when: str
    steps: str
    keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rule:
    text: str
    families: tuple[str, ...]


@dataclass(frozen=True)
class Guidance:
    families: Mapping[str, Family]
    rules: tuple[Rule, ...] = ()
    fallback: str = DEFAULT_FALLBACK
    _by_family: Mapping[str, tuple[str, ...]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not self.families:
            raise GuidanceError("guidance needs at least one family")
        for rule in self.rules:
            unknown = [f for f in rule.families if f not in self.families]
            if unknown:
                raise GuidanceError(f"rule tagged with unknown families {unknown}: {rule.text!r}")
        by_family = {
            name: tuple(r.text for r in self.rules if name in r.families) for name in self.families
        }
        object.__setattr__(self, "_by_family", by_family)

    def text_for(self, family: str | Sequence[str] | None) -> str:
        """The answer the entry tool returns for one family, several (in order), or none."""
        names = [family] if isinstance(family, str) else list(family or ())
        if not names:
            return self.fallback.strip()
        if len(names) == 1:
            steps = self.families[names[0]].steps.strip()
            rules = list(self._by_family[names[0]])
        else:
            steps = "\n\n".join(f"{n}:\n{self.families[n].steps.strip()}" for n in names)
            rules = [r.text for r in self.rules if any(n in r.families for n in names)]
        if not rules:
            return steps
        listed = "\n".join(f"- {r}" for r in rules)
        return f"{steps}\n\n{RULES_HEADING}\n{listed}"

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Guidance:
        families_data = data.get("families")
        if not isinstance(families_data, Mapping) or not families_data:
            raise GuidanceError("'families' must be a non-empty mapping")
        families = {}
        for name, spec in families_data.items():
            if not isinstance(spec, Mapping) or not spec.get("when") or not spec.get("steps"):
                raise GuidanceError(f"family {name!r} needs 'when' and 'steps'")
            keywords = tuple(str(k).lower() for k in spec.get("keywords") or ())
            families[str(name)] = Family(str(name), str(spec["when"]), str(spec["steps"]), keywords)
        rules = []
        for item in data.get("rules") or ():
            if not isinstance(item, Mapping) or not item.get("text") or not item.get("families"):
                raise GuidanceError(f"each rule needs 'text' and 'families': {item!r}")
            rules.append(Rule(str(item["text"]), tuple(str(f) for f in item["families"])))
        fallback = str(data.get("fallback") or DEFAULT_FALLBACK)
        return cls(families, tuple(rules), fallback)

    @classmethod
    def from_yaml(cls, path: str | Path) -> Guidance:
        data = yaml.safe_load(Path(path).read_text())
        if not isinstance(data, Mapping):
            raise GuidanceError(f"{path}: expected a mapping at the top level")
        return cls.from_mapping(data)
