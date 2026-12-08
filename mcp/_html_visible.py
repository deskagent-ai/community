# Copyright (C) 2026 realvirtual GmbH
# This file is part of DeskAgent.
# AGPL-3.0-or-later - see LICENSE for details.


"""
Visible text from untrusted HTML (plan-2697 P4)
===============================================

Converts a mail's HTML body to the text a human reader actually sees, using the
stdlib ``html.parser`` instead of regular expressions. Content a reader cannot see
is dropped and counted, because hidden text is the classic carrier for prompt
injection in mails:

- comments, <style>, <script>, <head>, <template>, <title>, <noscript>, <object>,
  <embed>, <iframe>, <svg>, <math>
- elements with the ``hidden`` attribute or ``aria-hidden="true"``
- inline styles: display:none, visibility:hidden/collapse, font-size:0 (any unit),
  width:0 / height:0 / max-width:0 / max-height:0 (any unit), opacity:0,
  color:transparent, and text colour equal to the background colour of the
  element or its nearest ancestor that sets one (as far as inline styles tell)

Only inline styles are evaluated; CSS classes from <style> blocks are not
(the blocks themselves are removed). The result is not meant to be a faithful
rendering - it is a conservative "what would a reader see" for the AI.

``visible_text(html) -> (text, removed_chars)``
"""

import re
from html.parser import HTMLParser

_SKIP_TAGS = {
    "style", "script", "head", "template", "title", "noscript",
    "object", "embed", "iframe", "svg", "math",
}
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}
_BLOCK_TAGS = {
    "p", "div", "tr", "li", "ul", "ol", "table", "blockquote", "section",
    "article", "header", "footer", "pre", "h1", "h2", "h3", "h4", "h5", "h6",
}
_ZERO_RE = re.compile(r"^[+-]?0*(\.0*)?([a-z%]*)$")

_NAMED_COLORS = {
    "white": "#ffffff", "black": "#000000", "red": "#ff0000", "green": "#008000",
    "blue": "#0000ff", "yellow": "#ffff00", "gray": "#808080", "grey": "#808080",
    "silver": "#c0c0c0", "lightgray": "#d3d3d3", "lightgrey": "#d3d3d3",
    "whitesmoke": "#f5f5f5", "snow": "#fffafa", "ivory": "#fffff0",
}


def _parse_style(style: str) -> dict:
    result = {}
    for decl in (style or "").split(";"):
        if ":" in decl:
            key, _, value = decl.partition(":")
            value = value.replace("!important", "").strip().lower()
            result[key.strip().lower()] = value
    return result


def _is_zero(value: str) -> bool:
    return bool(value) and _ZERO_RE.match(value.replace(" ", "")) is not None


def _norm_color(value: str):
    if not value:
        return None
    v = value.strip().lower().replace(" ", "")
    if v in ("transparent", "rgba(0,0,0,0)"):
        return "transparent"
    if v in _NAMED_COLORS:
        return _NAMED_COLORS[v]
    m = re.fullmatch(r"#([0-9a-f]{3})", v)
    if m:
        return "#" + "".join(c * 2 for c in m.group(1))
    if re.fullmatch(r"#[0-9a-f]{6}", v):
        return v
    m = re.fullmatch(r"rgba?\((\d{1,3}),(\d{1,3}),(\d{1,3})(?:,([\d.]+))?\)", v)
    if m:
        if m.group(4) is not None and float(m.group(4)) == 0:
            return "transparent"
        return "#" + "".join(f"{min(int(x), 255):02x}" for x in m.group(1, 2, 3))
    return v


def _background(style: dict):
    if "background-color" in style:
        return _norm_color(style["background-color"])
    bg = style.get("background")
    if bg:
        first = bg.split()[0] if bg.split() else ""
        color = _norm_color(first)
        if color and (color.startswith("#") or color == "transparent"):
            return color
    return None


class _VisibleTextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        # stack entries: (tag, hidden, background)
        self.stack = []
        self.parts = []
        self.removed = 0

    # -- helpers -------------------------------------------------------------
    def _hidden(self) -> bool:
        return any(entry[1] for entry in self.stack)

    def _inherited_bg(self):
        for _tag, _hidden, bg in reversed(self.stack):
            if bg:
                return bg
        return "#ffffff"  # mail clients render on white by default

    def _element_hidden(self, tag, attrs) -> tuple:
        attr = {k.lower(): (v or "") for k, v in attrs}
        bg_inherited = self._inherited_bg()
        if tag in _SKIP_TAGS:
            return True, None
        if "hidden" in attr:
            return True, None
        if attr.get("aria-hidden", "").strip().lower() == "true":
            return True, None
        style = _parse_style(attr.get("style", ""))
        own_bg = _background(style) or _norm_color(attr.get("bgcolor", "")) or None
        if style.get("display", "").startswith("none"):
            return True, own_bg
        if style.get("visibility", "").split()[:1] in (["hidden"], ["collapse"]):
            return True, own_bg
        if _is_zero(style.get("font-size", "")):
            return True, own_bg
        for key in ("width", "height", "max-width", "max-height"):
            if _is_zero(style.get(key, "")):
                return True, own_bg
        if _is_zero(style.get("opacity", "")):
            return True, own_bg
        color = _norm_color(style.get("color", "")) or _norm_color(attr.get("color", ""))
        if color == "transparent":
            return True, own_bg
        if color and color == (own_bg or bg_inherited):
            return True, own_bg
        return False, own_bg

    # -- parser callbacks ----------------------------------------------------
    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag == "br":
            if not self._hidden():
                self.parts.append("\n")
            return
        if tag in _VOID_TAGS:
            if tag == "img" and not self._hidden():
                alt = dict(attrs).get("alt")
                if alt:
                    self.parts.append(alt)
            return
        hidden, bg = self._element_hidden(tag, attrs)
        self.stack.append((tag, hidden, bg))

    def handle_startendtag(self, tag, attrs):
        if tag.lower() == "br" and not self._hidden():
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _VOID_TAGS:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        else:
            return
        if not self._hidden():
            if tag in ("p",) or re.fullmatch(r"h[1-6]", tag):
                self.parts.append("\n\n")
            elif tag in _BLOCK_TAGS:
                self.parts.append("\n")
            elif tag in ("td", "th"):
                self.parts.append(" ")

    def handle_data(self, data):
        if self._hidden():
            self.removed += len(data.strip())
        else:
            self.parts.append(data)

    def handle_comment(self, data):
        self.removed += len(data.strip())


def visible_text(html_content: str) -> tuple:
    """Return (visible_text, removed_chars) for an HTML string."""
    if not html_content:
        return "", 0
    parser = _VisibleTextParser()
    parser.feed(html_content)
    parser.close()
    text = "".join(parser.parts)
    lines = [" ".join(line.split()) for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, parser.removed
