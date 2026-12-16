"""Presentation primitives for the two panes: a stylesheet, and the HTML row builders.

Why there is CSS here at all. The brief requires the agent's trace to sit beside the picks,
and a trace is only useful if it can be *read* - forty-one events at Streamlit's default
container spacing is roughly nine screens of scrolling, with the same `node: retriever ·
seq 7` caption repeated under every one. Streamlit exposes no density control, so the choice
is either a wall of chunky boxes or a small stylesheet. This is the small stylesheet.

Three rules it follows, because brittle CSS against a framework's internals is a real cost:

1. **Our classes on our markup.** Everything prefixed `dw-` is produced by the builders in
   this module, so a Streamlit release cannot rename it out from under us.
2. **`data-testid` only, sparingly, for the handful of Streamlit elements worth tightening.**
   Those attributes exist for Streamlit's own test suite and are the most stable hook the
   framework has. The emotion-cache class names (`.st-emotion-cache-1gulkj5`) are *not* used
   anywhere - they are build hashes and change between patch releases.
3. **Nothing load-bearing is styled.** Every piece of information survives the stylesheet
   failing to load: the rows are still readable HTML, the callouts are still Streamlit
   callouts, and no fact is conveyed by colour alone - each badge carries its text.

**Every interpolated string is escaped.** The trace carries content this system does not
control: tool result previews lifted from restaurant pages, error messages from providers,
model ids, and restaurant names. `safety/injection.py` keeps that content out of the model's
instructions; `html.escape` is the same discipline applied to the one other place it is
re-rendered. A `result_preview` containing `<script>` is a page a restaurant published, and
it must appear in the trace as text.
"""

from __future__ import annotations

import html
from typing import Final

import streamlit as st

from dinewise.schemas import EventKind

__all__ = [
    "ACCENT",
    "LAYOUTS",
    "LAYOUT_RESULTS_FIRST",
    "LAYOUT_SIDE_BY_SIDE",
    "event_row_html",
    "inject_theme",
    "link_html",
    "pane_heading",
    "short_url",
]

LAYOUT_RESULTS_FIRST: Final = "Results first"
LAYOUT_SIDE_BY_SIDE: Final = "Side by side"
LAYOUTS: Final = (LAYOUT_RESULTS_FIRST, LAYOUT_SIDE_BY_SIDE)
"""Two arrangements of the same two panes, and the default is deliberate.

The brief requires the trace to appear *alongside* the final picks, and side-by-side is the
literal reading of that - it is why the two-column layout was built first and why it is still
one click away. What it is not is comfortable: three picks with their constraint matrices,
evidence and unverified panel make the right column far taller than a screen, so the answer and
the trace both end up read by scrolling past each other.

So the default puts the answer first at full width and folds the trace beneath it, with its
event count, spend and token total in the expander's own label. "Alongside" in the sense that
matters - on the same screen, not behind a tab, never more than one click from the reasoning
behind any claim - is preserved either way, and `CHOICES.md` says so in those words.

These live here rather than in `app.py` because `app.py` runs `main()` at import: a test or a
tool that imports a name from it executes the whole page outside a Streamlit script context,
which leaves Streamlit's global element state dirty for whatever runs next. Anything that both
the page and its tests need therefore belongs in a module that is only ever imported.
"""


#: The left rail colour per event kind. Carried alongside the badge *text*, never instead of
#: it: a reader with any form of colour blindness loses nothing here.
ACCENT: Final[dict[EventKind, str]] = {
    EventKind.RUN_START: "#6E7AA8",
    EventKind.RUN_END: "#6E7AA8",
    EventKind.STEP_START: "#5B8FD6",
    EventKind.STEP_END: "#4F9A7A",
    EventKind.MODEL_CALL: "#9A7AC4",
    EventKind.TOOL_CALL: "#4F9A7A",
    EventKind.DECISION: "#E0A245",
    EventKind.DEGRADATION: "#D08B3C",
    EventKind.ERROR: "#C65B5B",
}

_STYLESHEET: Final = """
<style>
/* ---- page frame ------------------------------------------------------- */
/* Streamlit's default top padding is sized for a document, not for a two-pane
   console. Reclaiming it puts the first event and the first pick above the fold. */
div.block-container { padding-top: 2.4rem; padding-bottom: 3rem; max-width: 1600px; }

/* ---- pane headings ---------------------------------------------------- */
.dw-pane-head {
  display: flex; align-items: baseline; gap: .6rem;
  border-bottom: 1px solid rgba(255,255,255,.10);
  padding-bottom: .45rem; margin: 0 0 .9rem 0;
}
.dw-pane-head h2 { font-size: 1.28rem; font-weight: 650; margin: 0; letter-spacing: -.01em; }
.dw-pane-head .dw-pane-sub { font-size: .78rem; color: rgba(232,232,236,.46); }

/* ---- the trace timeline ----------------------------------------------- */
/* One row per event instead of one bordered container per event. The rail on the
   left is what makes a long trace scannable: kinds group visually without each row
   having to shout. */
.dw-row {
  border-left: 2px solid var(--dw-accent, #555);
  padding: .26rem 0 .3rem .62rem;
  margin: 0 0 .1rem 0;
  line-height: 1.38;
}
.dw-row.dw-row-step { margin-top: .55rem; }
.dw-badge {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: .62rem; font-weight: 700; letter-spacing: .07em;
  color: var(--dw-accent, #999);
  text-transform: uppercase;
}
.dw-head { font-size: .9rem; font-weight: 600; color: rgba(232,232,236,.95); }
.dw-head-strong { font-size: .97rem; font-weight: 680; }
.dw-meta {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: .68rem; color: rgba(232,232,236,.38);
}
.dw-sub { font-size: .76rem; color: rgba(232,232,236,.62); margin-top: .06rem; }
.dw-sub code {
  font-size: .72rem; background: rgba(255,255,255,.055);
  padding: .04rem .3rem; border-radius: 3px;
}
/* A flag in the sub-line that must not read as incidental detail: REPLAYED FROM
   CASSETTE and FAILED. Both change what the row *means*, so they keep weight and
   colour rather than sitting in the dim run of facts beside the token counts. */
.dw-flag {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: .64rem; font-weight: 700; letter-spacing: .06em;
  padding: .06rem .34rem; border-radius: 3px; margin-right: .3rem;
}
.dw-flag-replay { color: #121419; background: #E0A245; }
.dw-flag-failed { color: #FFF; background: #C65B5B; }

.dw-because {
  font-size: .82rem; color: rgba(232,232,236,.88);
  background: rgba(224,162,69,.09);
  border-radius: 4px; padding: .34rem .55rem; margin-top: .22rem;
}

/* ---- metric strip ------------------------------------------------------ */
/* The defaults are sized for a dashboard tile. Here they sit above a dense
   timeline and were the loudest thing on the page. */
[data-testid="stMetricValue"] { font-size: 1.32rem; font-weight: 640; }
[data-testid="stMetricLabel"] p { font-size: .72rem; color: rgba(232,232,236,.46); }

/* ---- expanders --------------------------------------------------------- */
/* The trace has one per tool call and one per decision, so their default weight
   dominated the rows they belong to. */
[data-testid="stExpander"] summary p { font-size: .78rem; }
[data-testid="stExpander"] details { border-color: rgba(255,255,255,.08); }

/* ---- pick cards -------------------------------------------------------- */
.dw-pick-head { display: flex; align-items: baseline; gap: .55rem; margin-bottom: .1rem; }
.dw-rank {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: .72rem; font-weight: 700; letter-spacing: .04em;
  color: #121419; background: #E0A245;
  padding: .1rem .42rem; border-radius: 3px;
}
.dw-rank-fallback { background: rgba(232,232,236,.3); color: #121419; }
.dw-pick-name { font-size: 1.22rem; font-weight: 660; letter-spacing: -.01em; }
.dw-pick-facts { font-size: .83rem; color: rgba(232,232,236,.66); }
.dw-pick-address { font-size: .76rem; color: rgba(232,232,236,.42); margin-top: .05rem; }
.dw-contact { display: flex; flex-wrap: wrap; gap: 1.2rem; margin: .5rem 0 .2rem 0; }
.dw-contact span { font-size: .84rem; }
.dw-contact .dw-contact-label {
  font-size: .68rem; text-transform: uppercase; letter-spacing: .07em;
  color: rgba(232,232,236,.42); margin-right: .32rem;
}

/* ---- sidebar ----------------------------------------------------------- */
section[data-testid="stSidebar"] { border-right: 1px solid rgba(255,255,255,.07); }
section[data-testid="stSidebar"] div.block-container { padding-top: 1.4rem; }
</style>
"""


def inject_theme() -> None:
    """Install the stylesheet. Call once, before anything renders.

    Idempotent in practice - Streamlit reruns the script top to bottom on every interaction,
    so this re-emits the same `<style>` each time and the browser collapses the duplicates.
    """
    st.markdown(_STYLESHEET, unsafe_allow_html=True)


def pane_heading(title: str, subtitle: str = "") -> str:
    """A pane title with an optional dim subtitle, as one HTML block.

    Replaces `st.subheader`, which gives the trace pane and the picks pane the same weight as
    every other heading on the page and no rule beneath them. The two panes are the page.
    """
    sub = f'<span class="dw-pane-sub">{html.escape(subtitle)}</span>' if subtitle else ""
    return f'<div class="dw-pane-head"><h2>{html.escape(title)}</h2>{sub}</div>'


def short_url(url: str, *, limit: int = 38) -> str:
    """A URL as a person reads it: host and a hint of path, scheme dropped.

    The full URL stays in the `href`. Printing it as the link text is how the picks pane ended
    up with `https://www.sushirrito.com/` wrapping across two lines in a column that also has
    to hold a phone number - the information a reader wants from a restaurant's website link
    is which site it is.
    """
    trimmed = url.removeprefix("https://").removeprefix("http://").removesuffix("/")
    if len(trimmed) <= limit:
        return trimmed
    return trimmed[: limit - 1] + "…"


def link_html(href: str, text: str) -> str:
    """An anchor with both halves escaped.

    `href` as well as `text`: these URLs come from the knowledge base and from pages fetched
    off the live web, and an unescaped quote in one would end the attribute and put whatever
    follows into the tag.
    """
    return f'<a href="{html.escape(href, quote=True)}" target="_blank">{html.escape(text)}</a>'


def event_row_html(
    *,
    kind: EventKind,
    badge: str,
    headline: str,
    meta: str,
    node: str | None = None,
    detail_html: str = "",
    emphasis: bool = False,
) -> str:
    """One timeline row.

    `detail_html` is the only parameter that is *not* escaped here, because the callers that
    pass it assemble it from already-escaped parts - they have to, since the detail lines carry
    inline `<code>`. Every caller in `trace_pane.py` is written that way and the escaping tests
    cover each of them.
    """
    accent = ACCENT.get(kind, "#555")
    head_class = "dw-head dw-head-strong" if emphasis else "dw-head"
    bits = [
        f'<span class="dw-badge">{html.escape(badge)}</span>',
        f'<span class="{head_class}">{html.escape(headline)}</span>',
        f'<span class="dw-meta">{html.escape(meta)}</span>',
    ]
    if node:
        bits.append(f'<span class="dw-meta">· {html.escape(node)}</span>')
    row_class = "dw-row dw-row-step" if kind is EventKind.STEP_START else "dw-row"
    return (
        f'<div class="{row_class}" style="--dw-accent:{accent}">'
        f'<div style="display:flex;align-items:baseline;gap:.5rem;flex-wrap:wrap">'
        + "".join(bits)
        + "</div>"
        + detail_html
        + "</div>"
    )
