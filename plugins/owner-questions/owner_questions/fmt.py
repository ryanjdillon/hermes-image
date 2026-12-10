"""Parse the owner question format and write the Matrix and Linear text.

The format is in paperclip-company skills/owner-approval/SKILL.md, section
"The format". A description that does not have a question line and 2 or more
numbered options is not in the format. Such a question gets no picker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Keycaps 1 to 10, the same keys as the built-in Matrix choice picker.
KEYCAPS: tuple[str, ...] = tuple(f"{n}\ufe0f\u20e3" for n in range(1, 10)) + ("\U0001f51f",)

_ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!<>|~])")
_FIELD = re.compile(r"^\*\*(Question|Options|Context|Deadline|Answer):\*\*\s*(.*)$")
_OPTION = re.compile(r"^(\d{1,2})[.)]\s+(.+)$")
_IDENTIFIER = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")
TYPED_OPTION = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*-\d+)\s+(\d{1,2})\s*$")
TYPED_TEXT = re.compile(r"^\s*([A-Za-z][A-Za-z0-9]*-\d+)\s*:\s*(\S.*?)\s*$", re.DOTALL)


@dataclass(frozen=True)
class OwnerQuestion:
    question: str
    options: tuple[str, ...]
    deadline: str = ""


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


def is_identifier(text: str) -> bool:
    return bool(_IDENTIFIER.match(text))


def picker_text(identifier: str, title: str, question: OwnerQuestion) -> str:
    lines = [f"**Owner question {identifier}:** {title}", "", question.question, ""]
    lines += [f"{KEYCAPS[i]} {option}" for i, option in enumerate(question.options)]
    if question.deadline and question.deadline.lower() != "none":
        lines += ["", f"Deadline: {question.deadline}"]
    lines += ["", f"Tap a number to answer. Or type `{identifier} <number>`."]
    return "\n".join(lines)


def option_answer(number: int, option: str) -> str:
    return f"Owner answer: {number}. {option}"


def text_answer(text: str) -> str:
    return f"Owner answer: {text}"
