"""Lightweight HTML -> Markdown extraction for long-form article corpora.

Pure standard library (``html.parser`` + ``urllib.parse``) so the core keeps
its minimal dependency footprint and ``ygg-export`` stays lightweight. The
converter is intentionally tolerant of malformed real-world HTML and focuses on
preserving reading structure:

* drops navigation / chrome noise (``script``, ``style``, ``nav``, ``footer``,
  ``aside``, ``noscript``, ``iframe``, ``form`` ...);
* prefers an explicit ``content_selector``, then ``<article>`` / ``<main>``,
  finally falling back to ``<body>``;
* keeps headings, paragraphs, nested lists, blockquotes, fenced code blocks,
  Markdown tables and absolute links;
* protects MathJax scripts, KaTeX ``<annotation>`` TeX and literal ``$...$`` /
  ``$$...$$`` formulas from being split or mangled.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

# Entire subtrees that only add page chrome and never belong in article text.
_NOISE_TAGS = frozenset(
    {
        "aside",
        "button",
        "canvas",
        "footer",
        "form",
        "head",
        "iframe",
        "link",
        "meta",
        "nav",
        "noscript",
        "script",
        "style",
        "svg",
        "template",
        "title",
    }
)

_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "body",
        "center",
        "dd",
        "details",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hgroup",
        "hr",
        "li",
        "main",
        "nav",
        "noscript",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "ul",
    }
)

_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_MATH_CONTAINER_TAGS = frozenset({"math", "mjx-container"})

# Used as a placeholder for <br> so math-preserving whitespace collapse keeps
# explicit line breaks distinguishable from ordinary source newlines.
_BR_TOKEN = "\uE000"

_MATH_SPAN_RE = re.compile(
    r"(\$\$[\s\S]+?\$\$"
    r"|(?<!\\)\\\[[\s\S]*?(?<!\\)\\\]"
    r"|(?<!\\)\\\([\s\S]*?(?<!\\)\\\)"
    r"|(?<!\\)\$(?!\s)(?:\\.|[^$\n\\])+?(?<!\s)\$)"
)

_COMPOUND_RE = re.compile(
    r"([a-zA-Z][a-zA-Z0-9-]*)|#([A-Za-z0-9_-]+)|\.([A-Za-z0-9_-]+)"
)

_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]"
)
_WORD_RE = re.compile(r"[^\W_]+(?:['\u2019\-][^\W_]+)*", re.UNICODE)


@dataclass
class _Node:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[_Node] = field(default_factory=list)
    parent: _Node | None = None
    text: str | None = None
    excluded: bool = False


@dataclass(frozen=True)
class _Math:
    tex: str
    display: bool


@dataclass(frozen=True)
class _RenderContext:
    base_url: str | None = None
    depth: int = 0

    def child(self) -> _RenderContext:
        """Return a context one tree level deeper (for recursion guards)."""
        return _RenderContext(base_url=self.base_url, depth=self.depth + 1)


# Explicit recursion guard for pathological deeply nested HTML (e.g. 2000 divs).
MAX_RENDER_DEPTH = 80


def _math_script_mode(type_attr: str) -> str | None:
    normalized = type_attr.lower().replace(" ", "")
    if "math/tex" not in normalized:
        return None
    return "display" if "mode=display" in normalized else "inline"


def _classes(node: _Node) -> set[str]:
    return set((node.attrs.get("class") or "").split())


def _is_tex_encoding(encoding: str) -> bool:
    enc = encoding.strip().lower()
    return (
        enc in {"application/x-tex", "application/x-latex", "math/tex"}
        or enc.startswith("math/tex;")
    )


def _is_noise(node: _Node) -> bool:
    if node.tag == "#text":
        return False
    if node.excluded:
        return True
    if node.tag == "script":
        return _math_script_mode(node.attrs.get("type", "")) is None
    return node.tag in _NOISE_TAGS


class _DOMBuilder(HTMLParser):
    """Tolerant HTML -> lightweight tree builder."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node(tag="#root")
        self._stack: list[_Node] = [self.root]

    def _append(self, tag: str, attrs: list[tuple[str, str | None]]) -> _Node:
        node = _Node(
            tag=tag,
            attrs={k.lower(): (v or "") for k, v in attrs},
            parent=self._stack[-1],
        )
        self._stack[-1].children.append(node)
        return node

    def _auto_close(self, tag: str) -> None:
        top = self._stack[-1]
        if tag in _BLOCK_TAGS and top.tag == "p":
            self._stack.pop()
        elif tag == "p" and top.tag == "p":
            self._stack.pop()
        elif tag == "li":
            for i in range(len(self._stack) - 1, 0, -1):
                open_tag = self._stack[i].tag
                if open_tag in ("ul", "ol"):
                    break
                if open_tag == "li":
                    del self._stack[i:]
                    break
        elif tag in ("dt", "dd"):
            for i in range(len(self._stack) - 1, 0, -1):
                open_tag = self._stack[i].tag
                if open_tag == "dl":
                    break
                if open_tag in ("dt", "dd"):
                    del self._stack[i:]
                    break
        elif tag == "tr":
            for i in range(len(self._stack) - 1, 0, -1):
                open_tag = self._stack[i].tag
                if open_tag in ("table", "thead", "tbody", "tfoot"):
                    break
                if open_tag == "tr":
                    del self._stack[i:]
                    break
        elif tag in ("td", "th"):
            for i in range(len(self._stack) - 1, 0, -1):
                open_tag = self._stack[i].tag
                if open_tag in ("tr", "table", "thead", "tbody", "tfoot"):
                    break
                if open_tag in ("td", "th"):
                    del self._stack[i:]
                    break

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        self._auto_close(tag)
        node = self._append(tag, attrs)
        if tag in _VOID_TAGS:
            return
        self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._append(tag.lower(), attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        for i in range(len(self._stack) - 1, 0, -1):
            if self._stack[i].tag == tag:
                del self._stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if not data:
            return
        self._stack[-1].children.append(
            _Node(tag="#text", text=data, parent=self._stack[-1])
        )


# ---------------------------------------------------------------------------
# Content root selection (content_selector -> article -> main -> body)
# ---------------------------------------------------------------------------


def _parse_compound(token: str) -> tuple[str | None, str | None, frozenset[str]] | None:
    pos = 0
    tag: str | None = None
    node_id: str | None = None
    classes: set[str] = set()
    for match in _COMPOUND_RE.finditer(token):
        if match.start() != pos:
            return None
        pos = match.end()
        if match.group(1):
            tag = match.group(1).lower()
        elif match.group(2):
            node_id = match.group(2)
        elif match.group(3):
            classes.add(match.group(3))
    if pos != len(token) or (tag is None and node_id is None and not classes):
        return None
    return tag, node_id, frozenset(classes)


def _parse_selector(selector: str) -> list[list[tuple[str | None, str | None, frozenset[str]]]]:
    groups: list[list[tuple[str | None, str | None, frozenset[str]]]] = []
    for raw_group in selector.split(","):
        tokens = [t for t in raw_group.strip().split() if t not in (">", "+", "~")]
        if not tokens:
            continue
        chain: list[tuple[str | None, str | None, frozenset[str]]] = []
        valid = True
        for token in tokens:
            compound = _parse_compound(token)
            if compound is None:
                valid = False
                break
            chain.append(compound)
        if valid and chain:
            groups.append(chain)
    return groups


def _matches_compound(node: _Node, compound: tuple[str | None, str | None, frozenset[str]]) -> bool:
    tag, node_id, classes = compound
    if node.tag == "#text" or node.tag == "#root":
        return False
    if tag is not None and node.tag != tag:
        return False
    if node_id is not None and node.attrs.get("id") != node_id:
        return False
    if classes and not classes.issubset(_classes(node)):
        return False
    return True


def _matches_chain(
    node: _Node, chain: list[tuple[str | None, str | None, frozenset[str]]]
) -> bool:
    if not _matches_compound(node, chain[-1]):
        return False
    if len(chain) == 1:
        return True
    ancestor = node.parent
    while ancestor is not None and ancestor.tag != "#root":
        if _matches_chain(ancestor, chain[:-1]):
            return True
        ancestor = ancestor.parent
    return False


def _find_first(root: _Node, predicate) -> _Node | None:
    """Iterative pre-order search (safe for deeply nested documents)."""
    stack: list[_Node] = [root]
    while stack:
        node = stack.pop()
        if node.tag not in ("#root", "#text"):
            if _is_noise(node):
                continue
            if predicate(node):
                return node
        for child in reversed(node.children):
            if child.tag == "#text":
                continue
            stack.append(child)
    return None


def _mark_excluded(root: _Node, exclude_selector: str | None) -> None:
    """Flag nodes matching ``exclude_selector`` as noise before rendering."""
    if not exclude_selector:
        return
    chains = _parse_selector(exclude_selector)
    if not chains:
        return

    stack: list[_Node] = [root]
    while stack:
        node = stack.pop()
        if node.tag not in ("#root", "#text"):
            if any(_matches_chain(node, chain) for chain in chains):
                node.excluded = True
                continue
        stack.extend(reversed(node.children))


def _find_content_root(root: _Node, content_selector: str | None) -> _Node:
    if content_selector:
        for chain in _parse_selector(content_selector):
            node = _find_first(root, lambda n, c=chain: _matches_chain(n, c))
            if node is not None:
                return node
    for tag in ("article", "main"):
        node = _find_first(
            root, lambda n, t=tag: n.tag == t and bool(_raw_text(n).strip())
        )
        if node is not None:
            return node
    body = _find_first(root, lambda n: n.tag == "body")
    return body if body is not None else root


# ---------------------------------------------------------------------------
# Math extraction
# ---------------------------------------------------------------------------


def _raw_text(node: _Node) -> str:
    """Iteratively collect raw text under ``node`` (safe for deep nesting)."""
    if node.tag == "#text":
        return node.text or ""
    if _is_noise(node):
        return ""
    if node.tag == "br":
        return "\n"
    parts: list[str] = []
    stack: list[_Node] = list(reversed(node.children))
    while stack:
        current = stack.pop()
        if current.tag == "#text":
            parts.append(current.text or "")
            continue
        if _is_noise(current):
            continue
        if current.tag == "br":
            parts.append("\n")
            continue
        stack.extend(reversed(current.children))
    return "".join(parts)


def _find_tex_annotation(node: _Node) -> str | None:
    """Iterative search for a KaTeX/MathML TeX annotation."""
    stack: list[_Node] = [node]
    while stack:
        current = stack.pop()
        if (
            current.tag == "annotation"
            and _is_tex_encoding(current.attrs.get("encoding", ""))
        ):
            text = _raw_text(current).strip()
            if text:
                return text
        for child in reversed(current.children):
            if child.tag == "#text" or _is_noise(child):
                continue
            stack.append(child)
    return None


def _inside_katex_display(node: _Node) -> bool:
    parent = node.parent
    while parent is not None:
        if "katex-display" in _classes(parent):
            return True
        parent = parent.parent
    return False


def _extract_math(node: _Node) -> _Math | None:
    if node.tag == "script":
        mode = _math_script_mode(node.attrs.get("type", ""))
        if mode is None:
            return None
        tex = _raw_text(node).strip()
        return _Math(tex=tex, display=(mode == "display")) if tex else None
    if node.tag == "annotation":
        if not _is_tex_encoding(node.attrs.get("encoding", "")):
            return None
        tex = _raw_text(node).strip()
        if not tex:
            return None
        parent = node.parent
        display = False
        while parent is not None:
            if "katex-display" in _classes(parent):
                display = True
                break
            if parent.tag == "math" and parent.attrs.get("display", "").lower() in (
                "block",
                "true",
            ):
                display = True
                break
            parent = parent.parent
        return _Math(tex=tex, display=display)
    classes = _classes(node)
    is_katex = "katex" in classes or "katex-display" in classes
    is_math_tag = node.tag in _MATH_CONTAINER_TAGS
    if not (is_katex or is_math_tag):
        return None
    tex = _find_tex_annotation(node)
    if not tex:
        return None
    display = (
        "katex-display" in classes
        or node.attrs.get("display", "").lower() in ("block", "true")
        or _inside_katex_display(node)
    )
    return _Math(tex=tex, display=display)


def _render_math(math: _Math) -> str:
    tex = math.tex.strip()
    if not tex:
        return ""
    if math.display:
        return f"$$\n{tex}\n$$"
    return f"${tex}$"


# ---------------------------------------------------------------------------
# Inline rendering
# ---------------------------------------------------------------------------


def _normalize_math_span(part: str) -> str:
    """Normalize raw TeX delimiters (``\\[..\\]`` / ``\\(..\\)``) to Markdown math."""
    if part.startswith("\\[") and part.endswith("\\]"):
        tex = part[2:-2].strip()
        return f"$$\n{tex}\n$$" if tex else ""
    if part.startswith("\\(") and part.endswith("\\)"):
        tex = part[2:-2].strip()
        return f"${tex}$" if tex else ""
    return part


def _collapse_ws_preserving_math(text: str) -> str:
    parts = _MATH_SPAN_RE.split(text)
    out: list[str] = []
    for index, part in enumerate(parts):
        if index % 2 == 1:
            out.append(_normalize_math_span(part))
        else:
            out.append(re.sub(r"\s+", " ", part))
    return "".join(out)


def _clean_inline(text: str, *, breaks: str = "space") -> str:
    collapsed = _collapse_ws_preserving_math(text)
    if breaks == "newline":
        lines = [line.strip() for line in collapsed.split(_BR_TOKEN)]
        return "\n".join(line for line in lines if line)
    collapsed = collapsed.replace(_BR_TOKEN, " ")
    return _collapse_ws_preserving_math(collapsed).strip()


def _render_text(data: str) -> str:
    if not data:
        return ""
    return _collapse_ws_preserving_math(data)


def _absolute_url(href: str, base_url: str | None) -> str:
    href = href.strip()
    if not href:
        return ""
    if base_url and not href.startswith("#"):
        return urljoin(base_url, href)
    return href


def _render_inline_code(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return ""
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", cleaned)), default=0)
    fence = "`" * (max_run + 1)
    pad = " " if cleaned.startswith("`") or cleaned.endswith("`") else ""
    return f"{fence}{pad}{cleaned}{pad}{fence}"


def _wrap_emphasis(inner: str, marker: str) -> str:
    stripped = inner.strip()
    if not stripped:
        return inner
    leading = inner[: len(inner) - len(inner.lstrip())]
    trailing = inner[len(inner.rstrip()) :]
    return f"{leading}{marker}{stripped}{marker}{trailing}"


def _render_inline_children(node: _Node, ctx: _RenderContext) -> str:
    return "".join(_render_inline_node(child, ctx) for child in node.children)


def _render_inline_node(node: _Node, ctx: _RenderContext) -> str:
    if node.tag == "#text":
        return _render_text(node.text or "")
    if _is_noise(node):
        return ""
    if ctx.depth > MAX_RENDER_DEPTH:
        return _clean_inline(_raw_text(node), breaks="space")
    math = _extract_math(node)
    if math is not None:
        return _render_math(math)
    tag = node.tag
    if tag == "br":
        return _BR_TOKEN
    if tag == "img":
        src = node.attrs.get("src") or node.attrs.get("data-src") or ""
        if not src:
            return ""
        alt = node.attrs.get("alt", "")
        return f"![{alt}]({_absolute_url(src, ctx.base_url)})"
    if tag == "a":
        inner = _render_inline_children(node, ctx.child())
        href = (node.attrs.get("href") or "").strip()
        if not href or href.lower().startswith("javascript:"):
            return inner
        url = _absolute_url(href, ctx.base_url)
        label = _clean_inline(inner)
        if not label:
            return f"[{url}]({url})"
        return f"[{label}]({url})"
    if tag == "code":
        return _render_inline_code(_raw_text(node))
    if tag in ("strong", "b"):
        return _wrap_emphasis(_render_inline_children(node, ctx.child()), "**")
    if tag in ("em", "i"):
        return _wrap_emphasis(_render_inline_children(node, ctx.child()), "*")
    if tag in ("del", "s", "strike"):
        return _wrap_emphasis(_render_inline_children(node, ctx.child()), "~~")
    return _render_inline_children(node, ctx.child())


# ---------------------------------------------------------------------------
# Block rendering
# ---------------------------------------------------------------------------


def _is_block_node(node: _Node) -> bool:
    if node.tag == "#text":
        return False
    if node.tag in _BLOCK_TAGS:
        return True
    classes = _classes(node)
    if "katex-display" in classes:
        return True
    if node.tag == "script":
        return _math_script_mode(node.attrs.get("type", "")) == "display"
    if node.tag in _MATH_CONTAINER_TAGS:
        if node.attrs.get("display", "").lower() in ("block", "true"):
            return True
        return "katex-display" in classes or _inside_katex_display(node)
    return False


def _render_children_blocks(node: _Node, ctx: _RenderContext) -> list[str]:
    blocks: list[str] = []
    inline_parts: list[str] = []

    def flush_inline() -> None:
        text = _clean_inline("".join(inline_parts), breaks="newline")
        if text:
            blocks.append(text)
        inline_parts.clear()

    for child in node.children:
        if child.tag == "#text":
            inline_parts.append(_render_text(child.text or ""))
            continue
        if _is_noise(child):
            continue
        if _is_block_node(child):
            flush_inline()
            rendered = _render_block(child, ctx.child())
            if rendered.strip():
                blocks.append(rendered)
        else:
            inline_parts.append(_render_inline_node(child, ctx.child()))
    flush_inline()
    return blocks


def _parse_list_start(value: str) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return 1
    return parsed if parsed >= 0 else 1


def _render_li_item(li: _Node, ctx: _RenderContext, marker: str) -> str:
    if ctx.depth > MAX_RENDER_DEPTH:
        return marker + _clean_inline(_raw_text(li), breaks="space")
    blocks: list[str] = []
    inline_parts: list[str] = []
    nested_lists: list[str] = []

    def flush_inline() -> None:
        text = _clean_inline("".join(inline_parts), breaks="newline")
        if text:
            blocks.append(text)
        inline_parts.clear()

    for child in li.children:
        if child.tag == "#text":
            inline_parts.append(_render_text(child.text or ""))
            continue
        if _is_noise(child):
            continue
        if child.tag in ("ul", "ol"):
            flush_inline()
            nested = _render_list(child, ctx.child())
            if nested:
                nested_lists.append(nested)
            continue
        if _is_block_node(child):
            flush_inline()
            rendered = _render_block(child, ctx.child())
            if rendered.strip():
                blocks.append(rendered)
            continue
        inline_parts.append(_render_inline_node(child, ctx.child()))
    flush_inline()

    indent = " " * len(marker)
    lines: list[str] = []
    if blocks:
        first_lines = blocks[0].split("\n")
        lines.append(marker + first_lines[0])
        for line in first_lines[1:]:
            lines.append(indent + line if line else "")
        for block in blocks[1:]:
            for line in block.split("\n"):
                lines.append(indent + line if line else "")
    else:
        lines.append(marker.rstrip())
    for nested in nested_lists:
        for line in nested.split("\n"):
            lines.append(indent + line if line else "")
    return "\n".join(lines)


def _render_list(node: _Node, ctx: _RenderContext) -> str:
    if ctx.depth > MAX_RENDER_DEPTH:
        return _clean_inline(_raw_text(node), breaks="newline")
    ordered = node.tag == "ol"
    index = _parse_list_start(node.attrs.get("start", "1")) if ordered else 1
    items: list[str] = []
    for child in node.children:
        if child.tag == "#text" or _is_noise(child):
            continue
        if child.tag != "li":
            continue
        marker = f"{index}. " if ordered else "- "
        items.append(_render_li_item(child, ctx.child(), marker))
        if ordered:
            index += 1
    return "\n".join(item for item in items if item)


def _extract_language(node: _Node) -> str:
    for key in ("data-lang", "data-language", "lang"):
        value = node.attrs.get(key, "").strip()
        if value:
            return value
    classes = node.attrs.get("class", "")
    match = re.search(
        r"(?:language|lang|highlight|brush)-([A-Za-z0-9_+#.-]+)", classes, re.IGNORECASE
    )
    return match.group(1) if match else ""


def _render_code_block(node: _Node, ctx: _RenderContext) -> str:
    code_child: _Node | None = None
    for child in node.children:
        if child.tag == "code":
            code_child = child
            break
    source = code_child if code_child is not None else node
    language = _extract_language(code_child) if code_child is not None else ""
    if not language:
        language = _extract_language(node)
    content = _raw_text(source)
    content = content.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    max_run = max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(3, max_run + 1)
    header = f"{fence}{language}"
    if not content:
        return f"{header}\n{fence}"
    return f"{header}\n{content}\n{fence}"


def _render_table(node: _Node, ctx: _RenderContext) -> str:
    if ctx.depth > MAX_RENDER_DEPTH:
        return _clean_inline(_raw_text(node), breaks="newline")
    rows: list[list[str]] = []
    stack: list[_Node] = [node]
    while stack:
        current = stack.pop()
        if current is not node:
            if current.tag == "tr":
                cells: list[str] = []
                for cell in current.children:
                    if cell.tag not in ("td", "th"):
                        continue
                    content = _clean_inline(
                        _render_inline_children(cell, ctx.child()), breaks="space"
                    )
                    cells.append(content.replace("|", "\\|"))
                if cells:
                    rows.append(cells)
                continue
            if current.tag == "table":
                continue
        for child in reversed(current.children):
            if child.tag == "#text" or _is_noise(child):
                continue
            stack.append(child)
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    normalized = [row + [""] * (width - len(row)) for row in rows]
    header = normalized[0]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in normalized[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _render_blockquote(node: _Node, ctx: _RenderContext) -> str:
    if ctx.depth > MAX_RENDER_DEPTH:
        return _clean_inline(_raw_text(node), breaks="newline")
    inner = "\n\n".join(_render_children_blocks(node, ctx.child()))
    if not inner.strip():
        return ""
    return "\n".join(
        f"> {line}" if line.strip() else ">" for line in inner.split("\n")
    )


def _render_block(node: _Node, ctx: _RenderContext) -> str:
    if node.tag == "#text":
        return _render_text(node.text or "").strip()
    if _is_noise(node):
        return ""
    if ctx.depth > MAX_RENDER_DEPTH:
        # Deeply nested fallback: flatten to text instead of recursing further.
        return _clean_inline(_raw_text(node), breaks="newline")
    math = _extract_math(node)
    if math is not None:
        return _render_math(math)
    tag = node.tag
    if tag in _HEADING_TAGS:
        level = int(tag[1])
        content = _clean_inline(
            _render_inline_children(node, ctx.child()), breaks="space"
        )
        return f"{'#' * level} {content}" if content else ""
    if tag == "p":
        return _clean_inline(_render_inline_children(node, ctx.child()), breaks="newline")
    if tag == "dt":
        content = _clean_inline(
            _render_inline_children(node, ctx.child()), breaks="space"
        )
        return f"**{content}**" if content else ""
    if tag in ("ul", "ol"):
        return _render_list(node, ctx.child())
    if tag == "li":
        return _render_li_item(node, ctx.child(), "- ")
    if tag == "blockquote":
        return _render_blockquote(node, ctx.child())
    if tag == "pre":
        return _render_code_block(node, ctx)
    if tag == "table":
        return _render_table(node, ctx.child())
    if tag == "hr":
        return "---"
    return "\n\n".join(_render_children_blocks(node, ctx.child()))


def _collapse_blank_lines(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in lines:
        stripped = line.strip()
        match = re.match(r"^(`{3,}|~{3,})", stripped)
        if not in_fence and match:
            in_fence = True
            fence_char = match.group(1)[0]
            fence_len = len(match.group(1))
        elif in_fence and match and match.group(1)[0] == fence_char:
            if len(match.group(1)) >= fence_len:
                in_fence = False
        if not in_fence and stripped == "":
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(line if in_fence else line.rstrip())
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def html_to_markdown(
    html: str,
    *,
    base_url: str | None = None,
    content_selector: str | None = None,
    exclude_selector: str | None = None,
) -> str:
    """Convert an HTML document/fragment into clean Markdown.

    Parameters
    ----------
    html:
        Raw HTML text.
    base_url:
        Optional page URL used to absolutize relative ``href`` / ``src`` values.
    content_selector:
        Optional simple CSS selector (``tag``, ``#id``, ``.class`` and
        descendant combinations) pointing at the article body container. When
        omitted (or unmatched) ``<article>`` / ``<main>`` / ``<body>`` are tried
        in order.
    exclude_selector:
        Optional simple CSS selector (same syntax) marking in-article noise
        containers (share bars, promo CTA cards, newsletter boxes) to drop
        before rendering.
    """
    if not html or not html.strip():
        return ""
    builder = _DOMBuilder()
    builder.feed(html)
    builder.close()
    _mark_excluded(builder.root, exclude_selector)
    target = _find_content_root(builder.root, content_selector)
    ctx = _RenderContext(base_url=base_url)
    if target.tag == "#root":
        rendered = "\n\n".join(_render_children_blocks(target, ctx))
    else:
        rendered = _render_block(target, ctx)
    return _collapse_blank_lines(rendered)


def count_words(text: str) -> int:
    """Count English-style words plus one per CJK character."""
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    latin_text = _CJK_RE.sub(" ", text)
    words = len(_WORD_RE.findall(latin_text))
    return cjk + words
