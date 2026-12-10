"""Parse the owner question format and write the Matrix and Linear text.

The format is in paperclip-company skills/owner-approval/SKILL.md, section
"The format". A description that does not have a question line and 2 or more
numbered options is not in the format. Such a question gets no picker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Keycaps 1 to 10, the same keys as the built-in Matrix choice picker.
KEYCAPS: tuple[str, ...] = tuple(f"{n}\ufe0f\u20e3" for n in range(1, 10)) + ("\U0001f51f",)
_VARIATION_SELECTOR = "\ufe0f"

_ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!<>|~])")
_FIELD = re.compile(r"^\*\*(Question|Options|Context|Deadline|Answer):\*\*\s*(.*)$")
_OPTION = re.compile(r"^(\d{1,2})[.)]\s+(.+)$")

# Typed answers. Each form has the word "answer", so a normal message that
# names an issue ("BUS-65: can you summarise it?") goes to the agent.
_EXPLICIT_OPTION = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*-\d+)\s+answer\s+(\d{1,2})\s*$", re.IGNORECASE)
_EXPLICIT_TEXT = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9]*-\d+)\s+answer\s*:\s*(\S.*?)\s*$", re.IGNORECASE | re.DOTALL)
# In a reply to a question message, the issue is known.
_REPLY_OPTION = re.compile(r"^\s*(?:answer\s*:?\s*)?(\d{1,2})\s*$", re.IGNORECASE)
_REPLY_TEXT = re.compile(r"^\s*answer\s*:\s*(\S.*?)\s*$", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class OwnerQuestion:
    question: str
    options: tuple[str, ...]
    deadline: str = ""


@dataclass(frozen=True)
class TypedAnswer:
    """A typed answer. ``identifier`` is empty for a reply to a question message."""

    identifier: str
    number: Optional[int] = None
    text: Optional[str] = None


def _unescape(text: str) -> str:
    """Remove the backslash escapes that Linear adds to Markdown punctuation."""
    return _ESCAPED.sub(r"\1", text)


def parse(description: str) -> OwnerQuestion | None:
    """Return the question, or None when the description is not in the format."""
    if not description:
        return None
    fields: dict[str, list[str]] = {}
    current = None
    for raw in _unescape(description).splitlines():
        line = raw.strip()
        match = _FIELD.match(line)
        if match:
            current = match.group(1)
            fields[current] = [match.group(2).strip()] if match.group(2).strip() else []
        elif current and line:
            fields[current].append(line)
    question = " ".join(fields.get("Question", [])).strip()
    options: list[str] = []
    for line in fields.get("Options", []):
        match = _OPTION.match(line)
        if not match:
            continue
        if int(match.group(1)) != len(options) + 1:
            return None
        options.append(match.group(2).strip())
    if not question or not 2 <= len(options) <= len(KEYCAPS):
        return None
    deadline = " ".join(fields.get("Deadline", [])).strip()
    return OwnerQuestion(question=question, options=tuple(options), deadline=deadline)


def keycap_number(key: str, option_count: int) -> Optional[int]:
    """Return the option number of a keycap key, or None. U+FE0F is optional."""
    bare = (key or "").replace(_VARIATION_SELECTOR, "")
    for index, keycap in enumerate(KEYCAPS[:option_count]):
        if bare == keycap.replace(_VARIATION_SELECTOR, ""):
            return index + 1
    return None


def parse_typed(text: str) -> Optional[TypedAnswer]:
    """``BUS-65 answer 2`` or ``BUS-41 answer: <own words>``."""
    match = _EXPLICIT_OPTION.match(text or "")
    if match:
        return TypedAnswer(identifier=match.group(1).upper(), number=int(match.group(2)))
    match = _EXPLICIT_TEXT.match(text or "")
    if match:
        return TypedAnswer(identifier=match.group(1).upper(), text=match.group(2))
    return None


def parse_reply(text: str) -> Optional[TypedAnswer]:
    """A reply to a question message: ``2``, ``answer 2`` or ``answer: <own words>``."""
    match = _REPLY_OPTION.match(text or "")
    if match:
        return TypedAnswer(identifier="", number=int(match.group(1)))
    match = _REPLY_TEXT.match(text or "")
    if match:
        return TypedAnswer(identifier="", text=match.group(1))
    return None


def picker_text(identifier: str, title: str, question: OwnerQuestion) -> str:
    lines = [f"**Owner question {identifier}:** {title}", "", question.question, ""]
    lines += [f"{KEYCAPS[i]} {option}" for i, option in enumerate(question.options)]
    if question.deadline and question.deadline.lower() != "none":
        lines += ["", f"Deadline: {question.deadline}"]
    lines += ["", f"Tap a number to answer. Or reply with the number, or type `{identifier} answer <number>`."]
    return "\n".join(lines)


def option_answer(number: int, option: str) -> str:
    return f"Owner answer: {number}. {option}"


def text_answer(text: str) -> str:
    return f"Owner answer: {text}"
