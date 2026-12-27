"""Cut a markdown page into units of understanding.

A unit covers one concept, whatever it takes to cover it: the idea, a diagram, a procedure, the
code, the step that checks it worked, the conclusion. The page is read as a tree of headings,
and units are planned to a token budget:

- A branch that fits is one unit, so a section stays with its parent.
- A branch that doesn't fit is split between its children. Each unit then carries its heading
  path and the parent's opening words.
- A section that finishes the one before it (verify, test, clean up, next steps, conclusion)
  stays with it, even if that takes the unit somewhat over budget.
- A unit ends when its idea is complete, not when the budget is full. Where a branch is split, the
  next section starts a new unit once this one has an explanation and something to do or see.
- Code, tables, images and lists stay with the prose before them, and with a sentence after
  them that points back ("In this example…").
- Code is never cut in two. A table or list too long for one unit is cut between rows or
  items, and every piece gets the sentence that explains it and the table's header.
- A small piece left over joins the one before it.

Units never cross a branch that was split, so an edit moves the units around it and not the
rest of the page. Tokens are estimated as four characters each.

This is a rough cut that needs only the page's structure. It doesn't know what the text means.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

BUDGET, SMALL, LEAD, WHOLE = 2000, 120, 80, 300
STRETCH = 1.5  # how far over budget a unit may go to keep its ending

_FENCE = re.compile(r"^\s{0,12}(`{3,}|~{3,})")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_LEANS = re.compile(r"^\s*(?:!\[|<img|\||[-*+]\s|\d+[.)]\s|>|:::|<table)", re.I)
_POINTS_BACK = re.compile(
    r"^(?:in (?:this|the (?:above|preceding|previous)) |the (?:above|preceding|previous) |this (?:example|code|command|"
    r"policy|query|script|snippet|returns|prints|creates)|these |where\b|here[, ]|note that|the (?:output|result|response)\b)", re.I)


_ENDING = re.compile(
    r"^(?:(?:step )?\d+[.:)]?\s*)?(?:verify|verif|validat|test(?:ing)?\b|check|confirm|clean(?:ing)? ?-?up|delete the|remove the|"
    r"expected|output\b|result|conclusion|summary|recap|next steps?|what'?s next|see also|related|troubleshoot)", re.I)


_SHOWN = re.compile(r"^\s*(?:`{3,}|~{3,}|\|.*\||\d+[.)]\s|!\[|<img)", re.M | re.I)
_PROSE = re.compile(r"^[A-Za-z*_\[`][^\n]{60,}", re.M)


def tokens(text: str) -> int:
    return (len(text) + 3) // 4


@dataclass
class Section:
    title: str = ""
    level: int = 0
    blocks: list[str] = field(default_factory=list)
    children: list[Section] = field(default_factory=list)

    def text(self) -> str:
        head = [f"{'#' * self.level} {self.title}"] if self.level else []
        return "\n\n".join([*head, *self.blocks, *(c.text() for c in self.children)])


def parse(page: str) -> Section:
    """A page as a tree of headings, with each section's text in groups that belong together."""
    root = Section()
    path, lines, kinds = [root], [], []
    fence = ""

    def close() -> None:
        text = "\n".join(lines).strip("\n")
        lines.clear()
        if text.strip():
            blocks = path[-1].blocks
            leans = bool(_FENCE.match(text) or _LEANS.match(text) or text.startswith("    "))
            back = bool(kinds and kinds[-1] and _POINTS_BACK.match(text))
            if blocks and (leans or back):
                blocks[-1] += "\n\n" + text
            else:
                blocks.append(text)
            kinds.append(leans)

    for line in page.splitlines():
        mark = _FENCE.match(line)
        if fence:
            lines.append(line)
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not line.strip().strip(fence[0]):
                fence = ""
                close()
        elif mark:
            close()
            fence = mark[1]
            lines.append(line)
        elif head := _HEADING.match(line):
            close()
            kinds.clear()
            level = len(head[1])
            if "](#tab/" in head[2]:  # a language tab, written as a heading: it belongs to the section it is in
                level = next((p.level for p in reversed(path) if "](#tab/" not in p.title), 0) + 1
            while path[-1].level >= level:
                path.pop()
            section = Section(head[2], level)
            path[-1].children.append(section)
            path.append(section)
        elif line.strip():
            lines.append(line)
        else:
            close()
    close()
    return root


def _complete(text: str) -> bool:
    """An explanation, with something to do or to look at: often just a concept and its code."""
    return tokens(text) >= WHOLE and bool(_SHOWN.search(text)) and bool(_PROSE.search(text))


def _parts(text: str) -> list[str]:
    """A block's paragraphs, tables and code, with code kept with what precedes it."""
    parts: list[str] = []
    lines: list[str] = []
    fence = ""

    def close() -> None:
        if lines:
            t = "\n".join(lines)
            if parts and _FENCE.match(t):
                parts[-1] += "\n\n" + t
            else:
                parts.append(t)
            lines.clear()

    for line in text.splitlines():
        mark = _FENCE.match(line)
        if fence:
            lines.append(line)
            if mark and mark[1][0] == fence[0] and len(mark[1]) >= len(fence) and not line.strip().strip(fence[0]):
                fence = ""
                close()
        elif mark:
            close()
            fence = mark[1]
            lines.append(line)
        elif line.strip():
            lines.append(line)
        else:
            close()
    close()
    return parts


def _split(block: str, room: int) -> list[str]:
    """Cut one block that is too long on its own, where it can be cut."""
    pieces: list[str] = []
    for part in _parts(block):
        rows = part.splitlines()
        if tokens(part) <= room or any(_FENCE.match(x) for x in rows):
            if pieces and _LEANS.match(part) and tokens(pieces[-1] + part) <= room:
                pieces[-1] += "\n\n" + part
            else:
                pieces.append(part)
            continue
        # The sentence that explains a table or list goes with every piece of it.
        lead = pieces.pop() + "\n\n" if pieces and tokens(pieces[-1]) <= LEAD else ""
        table = len(rows) > 3 and rows[0].lstrip().startswith("|") and set(rows[1].strip()) <= set("|-: ")
        head, body = (rows[:2], rows[2:]) if table else ([], rows)
        start = tokens(lead + "\n".join(head))
        group: list[str] = []
        size = start
        for row in body:
            if group and size + tokens(row) + 1 > room and (table or not row.startswith(" ")):
                pieces.append(lead + "\n".join(head + group))
                group, size = [], start
            group.append(row)
            size += tokens(row) + 1
        pieces.append(lead + "\n".join(head + group))
    return pieces


def units(page: str, budget: int = BUDGET) -> list[str]:
    """The page's units, in order. The same page always gives the same units."""
    out: list[str] = []
    front = ""
    if page.startswith("---\n") and (end := page.find("\n---", 4)) > 0:  # settings: only the first unit needs them
        front, page = page[:end + 4] + "\n\n", page[end + 4:]

    def pack(pieces: list[str], room: int) -> list[str]:
        windows: list[list[str]] = []
        for piece in (p for whole in pieces for p in ([whole] if tokens(whole) <= room * STRETCH else _split(whole, room))):
            done = windows and piece.startswith("#") and _complete("\n\n".join(windows[-1]))
            if windows and not done and tokens("\n\n".join([*windows[-1], piece])) <= room:
                windows[-1].append(piece)
            else:
                windows.append([piece])
        if len(windows) > 1 and tokens("\n\n".join(windows[-1])) < SMALL:
            windows[-2:] = [windows[-2] + windows[-1]]
        return ["\n\n".join(w) for w in windows]

    def walk(s: Section, above: str) -> None:
        whole = s.text()
        if tokens(above + whole) <= budget:
            if whole.strip():
                out.append(above + whole)
            return
        head = f"{'#' * s.level} {s.title}\n\n" if s.level else ""
        own = "\n\n".join(s.blocks)
        opening = own if tokens(own) <= LEAD else s.blocks[0] if tokens(s.blocks[0]) <= LEAD else ""
        below = above + head + (opening + "\n\n" if opening else "")
        # The section's own text, and the children small enough to share a window with it.
        run = list(s.blocks)

        def flush(first: bool) -> None:
            if first and s.children and run == s.blocks and opening == own:
                run.clear()  # the children carry all of it
            elif not first and out and run and tokens("\n\n".join(run)) < SMALL:
                out[-1] += "\n\n" + "\n\n".join(run)
                run.clear()
            if run:
                start = above + head if first else below
                out.extend((start if i == 0 else below) + w for i, w in enumerate(pack(run, budget - tokens(below))))
                run.clear()

        first = True
        for child in s.children:
            text = child.text()
            if _ENDING.match(child.title):
                if run and tokens(run[-1] + text) <= (budget - tokens(below)) * STRETCH:
                    run[-1] += "\n\n" + text
                    continue
                if not run and not first and tokens(out[-1] + text) <= budget * STRETCH:
                    out[-1] += "\n\n" + text
                    continue
            if tokens(below + child.text()) <= budget:
                run.append(child.text())
            else:
                flush(first)
                first = False
                walk(child, below)
        flush(first)

    walk(parse(page), "")
    if front:
        out[:1] = [front + (out[0] if out else "")]
    return out
