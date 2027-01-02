"""Arrow labels without a ground of their own, coloured by what is behind them.

An arrow label is normally drawn on a small white rectangle so that it reads
on any canvas. Where a provider sets ``<PROVIDER>_EDGE_LABEL_COLORS`` (Google
Cloud, whose canvas is blue), that rectangle is taken away instead, and each
label gets a colour that reads on the box it lies on. Where it lies is only
known once the diagram has been laid out, so this runs on the laid-out DOT
file, just before it is rendered.
"""

import html
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Tuple

# The cell both kinds of arrow label are drawn with: resource_classes.Edge
# for a plain one, drawing.edge_label_cell for one beside flow steps
_CELL = re.compile(
    r'<TD BGCOLOR="[^"]*"><FONT POINT-SIZE="(?P<size>\d+)" '
    r'COLOR="(?P<color>[^"]*)">(?P<text>[^<]*)</FONT></TD>'
)
_MARK = "arrow-label-"
_PAGE = "#FFFFFF"

# A colour on a ground reads from this contrast up (WCAG, large text)
_READABLE = 3.0

# Gaps in points: text to a line it must clear, and label to its own arrow
_CLEAR = 4.0
_BESIDE = 16.0
# How far a label may move along its arrow, and in what steps
_REACH = 240
_STEP = 12
# What it costs a label to lie on each thing. A label moves only for a
# cheaper place, and each point moved costs a little too.
_COST = {"card": 100, "text": 100, "border": 30, "side": 20, "arrow": 8}
_COST_ADRIFT = 200
_COST_PER_POINT = 0.05


class Box(NamedTuple):
    """An upright rectangle, in points from the bottom left of the drawing."""

    left: float
    bottom: float
    right: float
    top: float

    def moved(self, dx: float, dy: float) -> "Box":
        return Box(self.left + dx, self.bottom + dy, self.right + dx, self.top + dy)

    def holds(self, x: float, y: float) -> bool:
        return self.left <= x <= self.right and self.bottom <= y <= self.top

    def meets(self, other: "Box") -> bool:
        return (
            self.left < other.right
            and other.left < self.right
            and self.bottom < other.top
            and other.bottom < self.top
        )


Line = Tuple[Tuple[float, float], Tuple[float, float]]


class Label(NamedTuple):
    """One arrow label as laid out: its text, all of it, and its arrow."""

    text: Box
    whole: Box
    arrow: List[Line]


class Scene(NamedTuple):
    """Everything drawn that a label can lie on."""

    grounds: List[Tuple[Box, str]]
    boxes: List[Box]
    cards: List[Box]
    texts: List[Box]
    arrows: Dict[str, List[Line]]


def _around(points: List[List[float]]) -> Box:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return Box(min(xs), min(ys), max(xs), max(ys))


def _text_box(operation: Dict[str, Any], size: float) -> Box:
    x, y = operation["pt"]
    width = operation["width"]
    left = x - {"l": 0.0, "c": width / 2, "r": width}[operation["align"]]
    return Box(left, y - size * 0.25, left + width, y + size * 0.8)


def _operations(item: Dict[str, Any], *keys: str) -> Iterator[Dict[str, Any]]:
    for key in keys:
        yield from (op for op in item.get(key, []) if op.get("op"))


def _filled(item: Dict[str, Any], *keys: str) -> List[Tuple[Box, str]]:
    """The filled shapes an item is drawn with, and their colours."""
    found, fill = [], _PAGE
    for op in _operations(item, *keys):
        if op["op"] == "C":
            fill = op["color"]
        elif op["op"] in ("P", "B") and re.fullmatch(r"#[0-9a-fA-F]{6}", fill):
            found.append((_around(op["points"]), fill))
    return found


def _texts(item: Dict[str, Any], *keys: str) -> List[Box]:
    found, size = [], 0.0
    for op in _operations(item, *keys):
        if op["op"] == "F":
            size = op["size"]
        elif op["op"] == "T":
            found.append(_text_box(op, size))
    return found


def _arrow(edge: Dict[str, Any]) -> List[Line]:
    lines = []
    for op in _operations(edge, "_draw_"):
        if op["op"] == "b":
            points = [tuple(p) for p in op["points"]]
            lines += [(a, b) for a, b in zip(points, points[1:]) if a != b]
    return lines


def _mark_of(edge: Dict[str, Any]) -> Optional[str]:
    found = re.search(rf'ID="({_MARK}\d+)"', str(edge.get("xlabel", "")))
    return found.group(1) if found else None


def _read_layout(layout: Dict[str, Any]) -> Tuple[Scene, Dict[str, Label]]:
    """What the diagram draws, and where each marked label lies on it."""
    clusters, nodes = [], []
    for item in layout.get("objects", []):
        if str(item.get("name", "")).startswith("cluster"):
            clusters.append(item)
        elif "pos" in item:
            nodes.append(item)
    # The smaller box is drawn over the larger one that holds it
    grounds = [shape for c in clusters for shape in _filled(c, "_draw_")]
    grounds.sort(key=lambda g: (g[0].left - g[0].right) * (g[0].top - g[0].bottom))
    cards = [shape for n in nodes for shape in _filled(n, "_draw_", "_ldraw_")]
    labels, arrows = {}, {}
    for number, edge in enumerate(layout.get("edges", [])):
        mark = _mark_of(edge)
        arrow = _arrow(edge)
        arrows[mark or str(number)] = arrow
        texts = _texts(edge, "_ldraw_")
        if mark and texts and "xlp" in edge:
            labels[mark] = Label(texts[0], _whole_label(edge, texts[0]), arrow)
    scene = Scene(
        grounds=grounds + cards,
        boxes=[
            Box(*(float(n) for n in c["bb"].split(","))) for c in clusters if "bb" in c
        ],
        cards=[box for box, _ in cards],
        texts=[t for item in clusters + nodes for t in _texts(item, "_ldraw_")],
        arrows=arrows,
    )
    return scene, labels


def _whole_label(edge: Dict[str, Any], text: Box) -> Box:
    """All of a label: its text, and the flow step circles before it.

    Graphviz does not say where it draws those images, but the label is
    centred on its xlp, so it reaches as far to the left as to the right.
    """
    centre = float(edge["xlp"].split(",")[0])
    ground = [box for box, _ in _filled(edge, "_ldraw_")] or [text]
    return Box(
        min(text.left, 2 * centre - text.right),
        ground[0].bottom,
        text.right,
        ground[0].top,
    )


def _crosses(line: Line, box: Box) -> bool:
    """Whether a straight line runs through a box (Liang-Barsky clipping)."""
    (x0, y0), (x1, y1) = line
    start, end = 0.0, 1.0
    for delta, low, high in (
        (x1 - x0, box.left - x0, box.right - x0),
        (y1 - y0, box.bottom - y0, box.top - y0),
    ):
        if delta == 0:
            if low > 0 or high < 0:
                return False
            continue
        enter, leave = sorted((low / delta, high / delta))
        start, end = max(start, enter), min(end, leave)
    return start < end


def _sides(box: Box) -> Tuple[List[Line], List[Line]]:
    """A box's top and bottom lines, and its left and right ones."""
    left, bottom, right, top = box
    return (
        [((left, top), (right, top)), ((left, bottom), (right, bottom))],
        [((left, bottom), (left, top)), ((right, bottom), (right, top))],
    )


def _cost(label: Label, move: Tuple[float, float], scene: Scene, others: List[Box]):
    """What is wrong with a label at a place: what it covers or strays from."""
    text, whole = label.text.moved(*move), label.whole.moved(*move)
    near = Box(text.left, text.bottom - _CLEAR, text.right, text.top + _CLEAR)
    cost = _COST_PER_POINT * (abs(move[0]) + abs(move[1]))
    cost += _COST["card"] * sum(whole.meets(c) for c in scene.cards)
    cost += _COST["text"] * sum(whole.meets(t) for t in scene.texts + others)
    for box in scene.boxes:
        level, upright = _sides(box)
        cost += _COST["border"] * sum(_crosses(line, near) for line in level)
        cost += _COST["side"] * sum(_crosses(line, near) for line in upright)
    for arrow in scene.arrows.values():
        cost += _COST["arrow"] * any(_crosses(line, text) for line in arrow)
    reach = Box(
        whole.left - _BESIDE,
        whole.bottom - _BESIDE,
        whole.right + _BESIDE,
        whole.top + _BESIDE,
    )
    if not any(_crosses(line, reach) for line in label.arrow):
        cost += _COST_ADRIFT
    return cost


def _moves(label: Label) -> Iterator[Tuple[float, float]]:
    """The places to try: along the arrow, and on either side of it."""
    whole, steps = label.whole, range(-_REACH, _REACH + 1, _STEP)
    for step in steps:
        yield 0.0, float(step)
    for (x0, y0), (x1, y1) in label.arrow:
        upright = abs(x1 - x0) < 1 and abs(y1 - y0) > _STEP
        level = abs(y1 - y0) < 1 and abs(x1 - x0) > _STEP
        if upright:
            left, right = x0 - whole.right - _CLEAR, x0 - whole.left + _CLEAR
            if min(abs(whole.right - x0), abs(whole.left - x0)) < _BESIDE:
                yield from ((dx, float(dy)) for dx in (left, right) for dy in steps)
        elif level:
            under, over = y0 - whole.top - _CLEAR, y0 - whole.bottom + _CLEAR
            if min(abs(whole.top - y0), abs(whole.bottom - y0)) < _BESIDE:
                yield from ((float(dx), dy) for dy in (over, under) for dx in steps)


def _place(labels: Dict[str, Label], scene: Scene) -> Dict[str, Tuple[float, float]]:
    """How far to move each label to where it is easiest to read."""
    moves = {}
    at = {mark: label.whole for mark, label in labels.items()}
    for mark, label in labels.items():
        others = [box for other, box in at.items() if other != mark]
        best = min(_moves(label), key=lambda m: _cost(label, m, scene, others))
        if _cost(label, best, scene, others) < _cost(label, (0, 0), scene, others):
            moves[mark] = best
            at[mark] = label.whole.moved(*best)
    return moves


def _luminance(color: str) -> float:
    def linear(part: str) -> float:
        value = int(part, 16) / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(color[i : i + 2]) for i in (1, 3, 5))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(one: str, other: str) -> float:
    """The WCAG contrast between two #RRGGBB colours, from 1 to 21."""
    dark, light = sorted((_luminance(one), _luminance(other)))
    return (light + 0.05) / (dark + 0.05)


def readable_color(wanted: str, ground: str, choices: List[str]) -> str:
    """``wanted`` where it reads on the ground, else the choice that reads best."""
    if re.fullmatch(r"#[0-9a-fA-F]{6}", wanted):
        if contrast(wanted, ground) >= _READABLE:
            return wanted
    return max(choices, key=lambda choice: contrast(choice, ground))


def _ground_at(x: float, y: float, scene: Scene) -> str:
    color = _PAGE
    for box, fill in scene.grounds:
        if box.holds(x, y):
            color = fill
    return color


def _letter_width(letter: str) -> float:
    """Roughly how wide a letter is, against the others."""
    if letter in "iljtfrI.,:;|!'()[]/ ":
        return 0.5
    return 1.4 if letter in "mwMW@%" else 1.0


def _runs(text: str, box: Box, wanted: str, scene: Scene, choices: List[str]):
    """The label split where its colour changes: one run unless it lies
    across the edge of a box."""
    widths = [_letter_width(letter) for letter in text]
    scale = (box.right - box.left) / (sum(widths) or 1)
    middle, x = (box.bottom + box.top) / 2, box.left
    runs: List[List[str]] = []
    for letter, width in zip(text, widths):
        ground = _ground_at(x + width * scale / 2, middle, scene)
        color = readable_color(wanted, ground, choices)
        if runs and runs[-1][0] == color:
            runs[-1][1] += letter
        else:
            runs.append([color, letter])
        x += width * scale
    return runs


def _neato(dot: str, output: str) -> str:
    """Run Graphviz over a DOT whose nodes are already placed."""
    done = subprocess.run(
        ["neato", "-n2", "-q", f"-T{output}"],
        input=dot.encode("utf-8"),
        stdout=subprocess.PIPE,
        check=True,
    )
    return done.stdout.decode("utf-8")


def _move_label(dot: str, mark: str, move: Tuple[float, float]) -> str:
    """Shift the xlp (the centre) of the edge whose label carries the mark."""

    def shifted(found: "re.Match") -> str:
        x, y = float(found.group(2)) + move[0], float(found.group(3)) + move[1]
        return f'{found.group(1)}xlp="{x:.1f},{y:.1f}"'

    pattern = rf'(ID="{mark}"(?:(?!\bID=").)*?)\bxlp="([-\d.e+]+),([-\d.e+]+)"'
    return re.sub(pattern, shifted, dot, count=1, flags=re.DOTALL)


def color_by_background(path: Path, choices: List[str]) -> None:
    """Redraw a laid-out DOT file's arrow labels with no ground of their own.

    Args:
        path: The DOT file, changed in place
        choices: The colours a label may take (#RRGGBB) where its own, which
            is its flow's colour if the flow sets one, does not read
    """
    cells: List["re.Match"] = []

    def marked(found: "re.Match") -> str:
        cells.append(found)
        return found.group(0).replace("<TD ", f'<TD ID="{_MARK}{len(cells) - 1}" ', 1)

    dot = _CELL.sub(marked, path.read_text(encoding="utf-8"))
    if not cells:
        return
    # The first run routes the arrows and places the labels, and writes that
    # down, so that the render that follows keeps to it
    dot = _neato(dot, "dot")
    scene, labels = _read_layout(json.loads(_neato(dot, "json")))
    moves = _place(labels, scene)
    for number, cell in enumerate(cells):
        mark = f"{_MARK}{number}"
        before = cell.group(0).replace("<TD ", f'<TD ID="{mark}" ', 1)
        if mark not in labels:  # not drawn, so nothing to go by
            dot = dot.replace(before, cell.group(0), 1)
            continue
        move = moves.get(mark, (0.0, 0.0))
        if mark in moves:
            dot = _move_label(dot, mark, move)
        text = html.unescape(cell.group("text"))
        box = labels[mark].text.moved(*move)
        fonts = "".join(
            f'<FONT POINT-SIZE="{cell.group("size")}" COLOR="{color}">'
            f"{html.escape(part)}</FONT>"
            for color, part in _runs(text, box, cell.group("color"), scene, choices)
        )
        dot = dot.replace(before, f"<TD>{fonts}</TD>", 1)
    path.write_text(dot, encoding="utf-8")
