"""Government context from curated .gov pages (expansion plan section 8, grounded explanations).

get_context(source, fetcher) fetches one page from govtools/sources.json and returns exact
excerpts from it. The model may cite an excerpt by ID; code shows the excerpt text itself.

Rules:
- Only pages on the curated list, https on a .gov host, through Fetcher.get (no redirects, a
  timeout, a size cap). A question, a model reply or a page cannot add a source.
- The page is verified before any excerpt is used: its title must contain the curated title and
  every 'expect' phrase must appear in its text. Otherwise it is refused as the wrong page.
- Text comes from the page's <main> element. Scripts, styles, navigation, forms and hidden
  elements are dropped. Each excerpt is an exact piece of that text (a whole block, or its first
  whole sentences when the block is long), so code can quote it without changing a word.
- Page text is untrusted data. A block that looks like instructions to an AI is dropped, and the
  model is told that excerpts are data. Figures inside an excerpt are the agency's words: they are
  shown in quotation marks and never used in a calculation.
- 'explains' entries (checked by a person) mark the passages that state the reason for a specific
  change. Only those let an explanation say why a figure changed.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

from .http import Fetcher, ToolError, is_gov_https

SOURCES_FILE = Path(__file__).with_name("sources.json")
MAX_EXCERPTS_PER_PAGE = 4
MAX_EXCERPT_CHARS = 600
MIN_EXCERPT_CHARS = 40
PROGRAM_WORDS = {"66.468": ("drinking water", "dwsrf"), "66.458": ("clean water", "cwsrf")}
INSTRUCTION_LIKE = re.compile(
    r"ignore (all |any )?(the )?(previous|prior|above|earlier) (instructions|rules)|disregard (the|all|your)|"
    r"system prompt|you are (now )?(an? )?(ai|assistant|chatgpt|language model)|as an ai\b|new instructions|"
    r"respond with|reply with|<\s*/?\s*(system|assistant|instructions?)\s*>", re.I)


@dataclass(frozen=True)
class Source:
    id: str
    agency: str
    title: str
    url: str
    programs: tuple[str, ...]
    topics: tuple[str, ...]
    expect: tuple[str, ...]
    keywords: tuple[str, ...]
    explains: tuple[dict, ...] = ()


def load_sources(path: Path = SOURCES_FILE) -> dict[str, Source]:
    """The curated list. Every URL must be https on a .gov host."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    out = {}
    for s in raw["sources"]:
        src = Source(id=s["id"], agency=s["agency"], title=s["title"], url=s["url"],
                     programs=tuple(s["programs"]), topics=tuple(s["topics"]), expect=tuple(s["expect"]),
                     keywords=tuple(s["keywords"]), explains=tuple(s.get("explains", [])))
        if not is_gov_https(src.url):
            raise ValueError(f"source {src.id} is not an https .gov page")
        out[src.id] = src
    return out


def choose_sources(sources: dict[str, Source], listing: str, topic: str, limit: int) -> list[Source]:
    """Up to `limit` sources for a program and topic ("change", "places" or "program"), in list order."""
    fits = [s for s in sources.values() if listing in s.programs and topic in s.topics]
    return fits[:max(0, limit)]


# ---------------------------------------------------------------- page text

SKIP = {"script", "style", "nav", "noscript", "svg", "form", "header", "footer", "aside", "button", "template",
        "select", "iframe"}
VOID = {"br", "img", "input", "meta", "link", "hr", "area", "base", "col", "embed", "source", "track", "wbr"}
BLOCK = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "td", "th", "blockquote", "div", "section",
         "article", "ul", "ol", "table", "tr", "figcaption", "br"}


def _hidden(attrs: list[tuple[str, str | None]]) -> bool:
    a = {k: (v or "") for k, v in attrs}
    style = a.get("style", "").replace(" ", "").lower()
    cls = a.get("class", "").lower()
    return ("hidden" in a or a.get("aria-hidden", "").lower() == "true" or "display:none" in style
            or "visibility:hidden" in style or any(w in cls for w in ("hidden", "sr-only", "invisible")))


class _PageText(HTMLParser):
    """Collects the <title> and the visible text blocks of <main>."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.blocks = "", []
        self._in_title = False
        self._main_depth = 0  # >0 while inside <main>
        self._skip: list[str] = []  # open tags whose content is dropped
        self._buf: list[str] = []
        self._links = 0  # >0 while inside <a>
        self._plain = False  # the current block has text outside links

    def _flush(self):
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        if text and self._plain:  # a block made only of link labels (a list of documents) is not prose
            self.blocks.append(text)
        self._buf, self._plain = [], False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag == "main":
            self._main_depth += 1
        if tag in VOID:
            if tag in BLOCK and self._main_depth and not self._skip:
                self._flush()
            return
        if self._skip or tag in SKIP or _hidden(attrs):
            self._skip.append(tag)
            return
        if tag in BLOCK and self._main_depth:
            self._flush()
        if tag == "a":
            self._links += 1

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if self._skip:
            if self._skip[-1] == tag:
                self._skip.pop()
            return
        if tag == "a" and self._links:
            self._links -= 1
        if tag in BLOCK and self._main_depth:
            self._flush()
        if tag == "main" and self._main_depth:
            self._flush()
            self._main_depth -= 1

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif self._main_depth and not self._skip:
            self._buf.append(data)
            if not self._links and data.strip():
                self._plain = True


def page_text(raw: bytes) -> tuple[str, list[str]]:
    """(title, visible text blocks of <main>) from a page's raw bytes."""
    parser = _PageText()
    parser.feed(raw.decode("utf-8", errors="replace"))
    parser.close()
    return re.sub(r"\s+", " ", unescape(parser.title)).strip(), parser.blocks


def _trim(block: str) -> str:
    """The block, or its first whole sentences up to MAX_EXCERPT_CHARS: always an exact prefix."""
    if len(block) <= MAX_EXCERPT_CHARS:
        return block
    cut = ""
    for m in re.finditer(r"[^.!?]*[.!?](\s|$)", block):
        if len(block[:m.end()].rstrip()) > MAX_EXCERPT_CHARS:
            break
        cut = block[:m.end()].rstrip()
    return cut


# ---------------------------------------------------------------- the tool

@dataclass
class ContextPage:
    """One verified page and the excerpts offered from it. Saved with the report (as a dict)."""
    source_id: str
    agency: str
    title: str
    url: str
    retrieved_at_utc: str
    response_sha256: str
    replayed: bool
    excerpts: list[dict] = field(default_factory=list)  # {"text", "explains": [...]}
    dropped_instructions: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def excerpts_from(source: Source, blocks: list[str], listing: str) -> tuple[list[dict], int]:
    """Relevant exact excerpts for one program, and how many instruction-like blocks were dropped."""
    keys = [k.lower() for k in source.keywords]
    own = PROGRAM_WORDS.get(listing, ())
    chosen, dropped = [], 0
    for block in blocks:
        low = block.lower()
        if (len(block) < MIN_EXCERPT_CHARS or "(pdf)" in low or low == source.title.lower()
                or not any(k in low for k in keys)):
            continue
        if len(source.programs) > 1 and not any(w in low for w in own):
            continue  # on a page covering both programs, only passages that name this one
        if INSTRUCTION_LIKE.search(block):
            dropped += 1
            continue
        text = _trim(block)
        if not text:
            continue
        explains = [e for e in source.explains if e.get("passage") and e["passage"] in text and listing in e.get("programs", [])]
        chosen.append({"text": text, "explains": explains})
        if len(chosen) == MAX_EXCERPTS_PER_PAGE:
            break
    return chosen, dropped


def get_context(source: Source, fetcher: Fetcher, listing: str) -> ContextPage:
    """Fetch and verify one curated page; raise ToolError with a code-written reason otherwise."""
    raw, retrieved = fetcher.get(source.url)
    title, blocks = page_text(raw)
    if source.title.lower() not in title.lower():
        raise ToolError(f"the page at {source.url} is not '{source.title}', so it was refused")
    text = " ".join(blocks).lower()
    missing = [p for p in source.expect if p.lower() not in text]
    if missing:
        raise ToolError(f"the page '{source.title}' no longer contains the expected passage, so it was refused")
    excerpts, dropped = excerpts_from(source, blocks, listing)
    if not excerpts:
        raise ToolError(f"the page '{source.title}' has no relevant passage, so it was not used")
    return ContextPage(source.id, source.agency, source.title, source.url, retrieved,
                       hashlib.sha256(raw).hexdigest(), bool(getattr(fetcher.transport, "replayed", False)),
                       excerpts, dropped)


__all__ = ["ContextPage", "Source", "choose_sources", "excerpts_from", "get_context", "load_sources", "page_text"]
