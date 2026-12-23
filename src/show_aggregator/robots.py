"""robots.txt rules, matched the way RFC 9309 describes.

The standard library's parser changed behaviour between Python versions (older
ones ignore ``*`` and ``$`` in paths), and a crawl must not depend on which
interpreter runs it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit


@dataclass
class Rules:
    """The rules of one robots.txt file."""

    groups: list[tuple[list[str], list[tuple[bool, str]]]] = field(default_factory=list)
    """Each group: its user-agent names (lowercase) and its (allow, path pattern) rules."""

    @classmethod
    def parse(cls, text: str) -> "Rules":
        rules = cls()
        agents: list[str] = []
        lines: list[tuple[bool, str]] = []
        in_rules = False
        for raw in text.lstrip("\ufeff").splitlines():  # some servers send a byte-order mark first
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            name, value = (part.strip() for part in line.split(":", 1))
            name = name.lower()
            if name == "user-agent":
                if in_rules:  # a user-agent line after rules starts a new group
                    rules.groups.append((agents, lines))
                    agents, lines, in_rules = [], [], False
                agents.append(value.lower())
            elif name in ("allow", "disallow"):
                in_rules = True
                if agents and value:  # an empty Disallow permits everything
                    lines.append((name == "allow", value))
        if agents:
            rules.groups.append((agents, lines))
        return rules

    @classmethod
    def deny_all(cls) -> "Rules":
        return cls(groups=[(["*"], [(False, "/")])])

    def _rules_for(self, token: str) -> list[tuple[bool, str]]:
        token = token.lower()
        named = [line for agents, lines in self.groups if any(a != "*" and a in token for a in agents) for line in lines]
        if named or any(a != "*" and a in token for agents, _ in self.groups for a in agents):
            return named
        return [line for agents, lines in self.groups if "*" in agents for line in lines]

    def allows(self, user_agent: str, url: str) -> bool:
        """Whether ``user_agent`` may fetch ``url``. The longest matching rule wins; ties go to Allow."""
        parts = urlsplit(url)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if target == "/robots.txt":
            return True
        token = product_token(user_agent)
        best_length, allowed = -1, True
        for allow, pattern in self._rules_for(token):
            if _matches(pattern, target) and (len(pattern) > best_length or (len(pattern) == best_length and allow)):
                best_length, allowed = len(pattern), allow
        return allowed


def product_token(user_agent: str) -> str:
    """``show-aggregator`` from ``show-aggregator/0.1 (calendar feed builder)``."""
    match = re.match(r"[A-Za-z0-9_-]+", user_agent.strip())
    return match.group(0) if match else user_agent


def _matches(pattern: str, target: str) -> bool:
    """Whether a robots.txt path pattern matches the start of ``target`` (``*`` is any run, a final ``$`` anchors the end).

    Matched piece by piece, taking the earliest place each literal piece can
    go, which is linear in practice. A regular expression built from the
    pattern would take exponential time on a file with many wildcards.
    """
    anchored = pattern.endswith("$")
    pieces = (pattern[:-1] if anchored else pattern).split("*")
    if not target.startswith(pieces[0]):
        return False
    position = len(pieces[0])
    if len(pieces) == 1:
        return position == len(target) if anchored else True
    for piece in pieces[1:-1]:
        found = target.find(piece, position)
        if found < 0:
            return False
        position = found + len(piece)
    last = pieces[-1]
    if anchored:
        return len(target) - len(last) >= position and target.endswith(last)
    return target.find(last, position) >= 0
