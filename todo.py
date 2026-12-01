"""Pure to-do list layout and drawing for the thermal printer. No ORM, no clock, no files.

`parse_todo` checks the JSON a caller sends; `draw_todo` draws it as a 1-bit image with real check-boxes.
This file is byte-identical to `todo.py` in thermal-printer-poller (`btprint todo`); both repos pin the same
behaviour in tests. ponytail: two copies; fold into one package if the layout starts to change.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from PIL import Image, ImageDraw, ImageOps

# ── Parties and their terms ────────────────────────────────────────────────
# The caller (an agent or `btprint todo`) sends the JSON and the date; it is bound by the input clauses.
# The reader holds the paper and a pen; the layout clauses promise them what they will see.
# The printer and its cutter consume the image; the paper clauses protect what they would lose.

# Caller: what a list may hold.
MAX_ITEMS = 60
MAX_PRIORITY = 9
SORT_KEYS = ("priority", "due", "done", "text")

# Reader: what is worth paper.
EXP_WINDOW = timedelta(days=365)  # an expiry further away than this is noise on a to-do slip

# Printer and cutter: what survives the tear.
MARGIN = 10
GAP = 10  # box to text
THRESHOLD = 128
TOTALS_TAIL = 6  # the cutter takes a pixel or two under the totals line
Measure = Callable[[str], int]


@dataclass(frozen=True)
class Row:
    text: str
    done: bool = False
    priority: str = ""  # "P1" .. "P9", or ""
    meta: str = ""  # "due 3 Dec · exp 5 Dec", or ""
    due: date | None = None
    group: str = ""  # rows of one group print under its heading


@dataclass(frozen=True)
class Todo:
    head: tuple[str, ...]  # title (upper-case) and subtitle, empty ones dropped
    rows: tuple[Row, ...]
    totals: str  # "1 of 4 done", or "" when not asked


# ── Caller clauses: the input is accepted, or refused with a reason ─────────

def items_are_acceptable(items) -> list:
    """A list of 1 to MAX_ITEMS items, or a refusal."""
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a non-empty list.")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"items is limited to {MAX_ITEMS}.")
    return items


def priority_label(value) -> str:
    """1, "1" or "P1" become "P1"; empty stays empty; anything else is refused."""
    raw = str(value if value is not None else "").strip().upper().removeprefix("P")
    if not raw:
        return ""
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_PRIORITY:
        raise ValueError(f"priority must be 1 to {MAX_PRIORITY} (or P1 to P{MAX_PRIORITY}).")
    return f"P{int(raw)}"


def iso_date(value, name: str) -> date | None:
    """Dates arrive as YYYY-MM-DD or not at all."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValueError(f"{name} must be a date like 2026-12-31.") from None


def sort_keys(sort) -> tuple[str, ...]:
    """A list drawn from SORT_KEYS; a bare string or an unknown key is refused."""
    keys = tuple(sort or ())
    if isinstance(sort, str) or any(key not in SORT_KEYS for key in keys):
        raise ValueError(f"sort must be a list of: {', '.join(SORT_KEYS)}.")
    return keys


# ── Reader clauses: what is printed, and in what order ──────────────────────

def exp_is_printed(exp: date | None, today: date | None) -> bool:
    """An expiry prints when it is EXP_WINDOW away or less. Without `today` the caller gave no clock: print it."""
    return exp is not None and (today is None or exp - today <= EXP_WINDOW)


def header_lines(title, subtitle, only_todos: bool) -> tuple[str, ...]:
    """Title upper-case, then subtitle; empty lines dropped; `only_todos` prints neither."""
    if only_todos:
        return ()
    return tuple(line for line in (str(title or "").strip().upper(), str(subtitle or "").strip()) if line)


def totals_line(rows: tuple[Row, ...], show_totals: bool, only_todos: bool) -> str:
    """"N of M done" when asked for; `only_todos` overrides the ask."""
    return f"{sum(row.done for row in rows)} of {len(rows)} done" if show_totals and not only_todos else ""


def _short(day: date) -> str:
    return f"{day.day} {day:%b}"


def date_line(due: date | None, exp: date | None, today: date | None) -> str:
    parts = [f"due {_short(due)}"] if due else []
    return " · ".join(parts + ([f"exp {_short(exp)}"] if exp_is_printed(exp, today) else []))


def _rank(row: Row, key: str):
    """(has no value, value): an item missing the key sorts below the ones that have it."""
    return {
        "priority": (not row.priority, int(row.priority[1:]) if row.priority else 0),
        "due": (row.due is None, row.due or date.min),
        "done": row.done,
        "text": row.text.casefold(),
    }[key]


def row_order(rows: tuple[Row, ...], keys: tuple[str, ...]) -> tuple[Row, ...]:
    """Groups keep the order they first appear in; inside a group rows follow `keys`, ties keep input order."""
    groups = list(dict.fromkeys(row.group for row in rows))
    return tuple(sorted(rows, key=lambda row: (groups.index(row.group), *(_rank(row, k) for k in keys))))


def _clean(value) -> str:
    return " ".join(str(value or "").split())


def _row(item, today: date | None) -> Row:
    """An item is a string (not done) or {"text", "done", "priority", "due", "exp", "group"}."""
    if isinstance(item, str):
        item = {"text": item}
    if not isinstance(item, dict):
        raise ValueError("each item must be a string or {text, done, priority, due, exp, group}.")
    if not _clean(item.get("text")):
        raise ValueError("each item needs text.")
    due = iso_date(item.get("due"), "due")
    return Row(_clean(item.get("text")), bool(item.get("done")), priority_label(item.get("priority")),
               date_line(due, iso_date(item.get("exp"), "exp"), today), due, _clean(item.get("group")))


# ── Operative clause ────────────────────────────────────────────────────────

def parse_todo(title, subtitle, items, show_totals, only_todos=False, today: date | None = None, sort=None) -> Todo:
    """The caller's JSON becomes what the reader will see. `today` comes from the caller: this file reads no clock."""
    keys = sort_keys(sort)
    rows = row_order(tuple(_row(item, today) for item in items_are_acceptable(items)), keys)
    return Todo(header_lines(title, subtitle, only_todos), rows, totals_line(rows, show_totals, only_todos))


def wrap(text: str, measure: Measure, max_width: int) -> list[str]:
    """Greedy word wrap; a word wider than the line is split by character."""
    lines, current = [], ""
    for word in text.split(" "):
        candidate = f"{current} {word}" if current else word
        if measure(candidate) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
        current = ""
        for char in word:
            if current and measure(current + char) > max_width:
                lines.append(current)
                current = ""
            current += char
    return [*lines, current]


def _box(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, done: bool) -> None:
    draw.rectangle((x, y, x + size, y + size), outline=0, width=3)
    if done:
        draw.line([(x + size * .2, y + size * .55), (x + size * .42, y + size * .8), (x + size * .85, y + size * .15)],
                  fill=0, width=4)


def _dotted(draw: ImageDraw.ImageDraw, x0: int, x1: int, y: int) -> None:
    for x in range(x0, x1, 4):
        draw.point((x, y), fill=0)


@dataclass(frozen=True)
class _Metrics:
    step: int  # body line height
    box: int
    small_step: int  # height of the priority / date line
    label_top: int  # priority label, below the box

    def row_height(self, row: Row, lines: int) -> int:
        text = lines * self.step + (self.small_step + 4 if row.meta else 0)
        label = self.label_top + self.small_step if row.priority else 0
        return max(text, label) + 18  # 18: space, the dotted rule, space


def _draw_row(draw, row: Row, lines: list[str], y: int, m: _Metrics, fonts, width: int) -> int:
    body, small = fonts
    text_x = MARGIN + m.box + GAP
    _box(draw, MARGIN, y + (m.step - m.box) // 2, m.box, row.done)
    if row.priority:
        draw.text((MARGIN + (m.box - small.getlength(row.priority)) / 2, y + m.label_top), row.priority,
                  font=small, fill=0)
    bottom = y + m.row_height(row, len(lines)) - 18
    for i, line in enumerate(lines):
        draw.text((text_x, y + i * m.step), line, font=body, fill=0)
    if row.meta:  # right-aligned, with a border on the right and below
        top, right = y + len(lines) * m.step, width - MARGIN
        draw.text((right - 6 - small.getlength(row.meta), top), row.meta, font=small, fill=0)
        line_y = top + m.small_step
        draw.line((right, top + 1, right, line_y), fill=0, width=2)
        draw.line((right - 12 - small.getlength(row.meta), line_y, right, line_y), fill=0, width=2)
    _dotted(draw, text_x, width - MARGIN, bottom + 9)
    return bottom + 18


def _draw_group(draw, name: str, y: int, small, width: int) -> int:
    draw.text((MARGIN, y + 4), name.upper(), font=small, fill=0)
    line_y = y + 4 + round(small.size * 1.3)
    draw.line((MARGIN, line_y, width - MARGIN, line_y), fill=0, width=2)
    return line_y + 8


def _group_starts(rows: tuple[Row, ...]) -> list[bool]:
    return [bool(row.group) and (i == 0 or rows[i - 1].group != row.group) for i, row in enumerate(rows)]


def draw_todo(todo: Todo, body, title, width: int = 384) -> Image.Image:
    """`body` and `title` are PIL fonts (a monospace pair). Returns a 1-bit image `width` px wide."""
    small = body.font_variant(size=round(body.size * .7))
    measure_body, measure_title = (lambda s: round(body.getlength(s))), (lambda s: round(title.getlength(s)))
    step, tstep = round(body.size * 1.3), round(title.size * 1.3)
    m = _Metrics(step, round(body.size * .85), round(small.size * 1.3), round(body.size * .85) + 8)
    text_x = MARGIN + m.box + GAP
    inner = width - 2 * MARGIN
    blocks = [(wrap(todo.head[0], measure_title, inner), title, tstep)] if todo.head else []
    blocks += [(wrap(line, measure_body, inner), body, step) for line in todo.head[1:]]
    item_lines = [wrap(row.text, measure_body, width - MARGIN - text_x) for row in todo.rows]
    height = (2 * MARGIN + sum(len(lines) * h for lines, _, h in blocks) + (16 if blocks else 0)
              + sum(m.row_height(row, len(lines)) for row, lines in zip(todo.rows, item_lines))
              + sum(_group_starts(todo.rows)) * (12 + round(small.size * 1.3))
              + (step + 16 + TOTALS_TAIL if todo.totals else 0))
    image = Image.new("L", (width, height), 255)
    draw, y = ImageDraw.Draw(image), MARGIN
    for lines, font, h in blocks:
        for line in lines:
            draw.text(((width - round(font.getlength(line))) // 2, y), line, font=font, fill=0)
            y += h
    if blocks:
        draw.line((MARGIN, y + 4, width - MARGIN, y + 4), fill=0, width=3)
        y += 16
    for row, lines, starts in zip(todo.rows, item_lines, _group_starts(todo.rows)):
        if starts:
            y = _draw_group(draw, row.group, y, small, width)
        y = _draw_row(draw, row, lines, y, m, (body, small), width)
    if todo.totals:
        draw.line((MARGIN, y + 4, width - MARGIN, y + 4), fill=0, width=3)
        draw.text(((width - round(body.getlength(todo.totals))) // 2, y + 12), todo.totals, font=body, fill=0)
    image = image.point(lambda v: 255 if v >= THRESHOLD else 0).convert("1")
    if not blocks and not todo.totals:  # a bare strip ends at its last ink: no blank paper to tear off
        image = image.crop((0, 0, width, ImageOps.invert(image.convert("L")).getbbox()[3] + 2))
    return image
