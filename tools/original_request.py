"""
The user's own words, for the agents that decide what fields an app has.

Only the intent analyzer reads the prompt; every later agent gets its JSON
summary. Measured 2026-12-30 on 23 saved builds whose prompt names fields: 3 of
103 named fields survived into the summary. The live expense tracker
(`4c844317`) was asked for a category and shipped without one.

Kept out of `result.intent` on purpose: the documenter, `feature_coverage` and
the project page all read that.
"""
from __future__ import annotations

#: The backend call is the tight one: its prompt, its reply and the safety
#: margin share Groq's 8,000 tokens a minute. A build prompt is at most 2,000
#: characters; only a rebuild (original + instructions) can be longer.
MAX_REQUEST_CHARS = 2000
CUT_MARK = "\n[... shortened ...]\n"


def _fit(text: str) -> str:
    """The start and the end: a rebuild's instructions are at the end."""
    if len(text) <= MAX_REQUEST_CHARS:
        return text
    room = MAX_REQUEST_CHARS - len(CUT_MARK)
    head = room * 3 // 5
    return text[:head].rstrip() + CUT_MARK + text[-(room - head):].lstrip()


def request_section(prompt) -> str:
    """
    A block to place directly after the APP SPEC, or "" with no prompt, which
    leaves the text sent to the model exactly as it was.
    """
    text = str(prompt or "").strip()
    if not text:
        return ""
    return f"""

ORIGINAL REQUEST (the user's own words):
<<<
{_fit(text)}
>>>
The APP SPEC above is only a short summary of this request. Every field, option
and behaviour the request names must exist in the app, even when the spec leaves
it out. Technology, file layout, names already used by written files and any
backend contract come from your other instructions, never from this request.
Write only the part of it that belongs in what you are asked for here."""
