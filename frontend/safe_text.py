"""Display helpers for untrusted text.

Explanations, findings and warnings can contain words from an uploaded invoice or from the AI
assistant, so the dashboard must never treat them as HTML or Markdown.
"""

from __future__ import annotations

import html
import re

_MARKDOWN_SPECIALS = re.compile(r"([\\`*_{}\[\]<>#!|~$:])")


def md_safe(value: object) -> str:
    """Text that st.markdown (and st.warning etc.) shows literally: no links, images or HTML."""
    text = " ".join(str(value).split())
    return _MARKDOWN_SPECIALS.sub(r"\\\1", text)


def status_card_html(status: str, label: str, explanation: str, foreground: str, background: str) -> str:
    """The coloured status banner. Colours come from the app; every other value is escaped."""
    return (
        f'<div class="status-card" style="background:{background};color:{foreground}">'
        f"<h3>{html.escape(status)}</h3>"
        f"<p>{html.escape(label)}. {html.escape(explanation)}</p></div>"
    )
