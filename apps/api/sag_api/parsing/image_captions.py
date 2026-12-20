"""Read figure titles and explicitly labelled panels next to a verified image reference."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from sag_api.parsing.mineru_artifacts import iter_asset_image_references, legacy_asset_name

_FIGURE = re.compile(r"^(?:图|Figure|Fig\.?)\s*[\d一二三四五六七八九十]", re.IGNORECASE)
_PANEL = re.compile(r"[（(]\s*([a-zA-Z]|\d{1,2})\s*[）)]")


@dataclass(frozen=True)
class FigureCaption:
    title: str = ""
    panel: str = ""
    # A chunk can end after "(a)" or after the shared title, before its legend.
    # A marker alone is not a panel description and must not be displayed as one.
    marker: str = field(default="", compare=False, repr=False)


def _previous_line(lines: list[str], index: int) -> int | None:
    return next((i for i in range(index - 1, max(-1, index - 9), -1) if lines[i].strip()), None)


def _caption(lines: list[str], index: int, image_lines: dict[int, bool]) -> FigureCaption:
    # Only a standalone marker directly below this image can identify its panel.
    # A second image may share the title, but its marker never labels this one.
    if not image_lines[index]:
        return FigureCaption()
    title = marker = ""
    labels: list[str] = []
    after_image = True
    shared = False
    # Blank lines inserted by PDF parsers can separate the images from a shared
    # legend. Never cross ordinary prose or a heading to find a later caption.
    for pos in range(index + 1, min(len(lines), index + 65)):
        line = lines[pos].strip()
        if not line:
            continue
        if pos in image_lines:
            if not image_lines[pos] or not marker or title or after_image:
                break
            shared = True
            after_image = True
            continue
        if line.startswith("#") or len(line) > 1024:
            break
        if after_image and (match := _PANEL.fullmatch(line)):
            if not marker:
                marker = match[1]
            elif match[1] == marker:
                return FigureCaption()
            after_image = False
            continue
        if not title and len(line) <= 240 and _FIGURE.match(line):
            title = line
            if not marker:
                break
            after_image = False
            continue
        if not title or not _PANEL.match(line):
            break
        entries = list(_PANEL.finditer(line))
        for i, label in enumerate(entries):
            end = entries[i + 1].start() if i + 1 < len(entries) else len(line)
            entry = line[label.start():end].rstrip(" ；;，,")
            if label[1] == marker and len(label[0]) < len(entry) <= 240:
                labels.append(entry)
    if shared and not labels:
        # A nearby image may start another figure. Require an explicit common legend.
        return FigureCaption(marker=marker)
    if not title and (prior := _previous_line(lines, index)) is not None:
        # A heading above this image might instead caption the preceding image.
        candidate = lines[prior].strip()
        before = _previous_line(lines, prior)
        if len(candidate) <= 240 and _FIGURE.match(candidate) and (
            before is None or (before not in image_lines and not _PANEL.fullmatch(lines[before].strip()))
        ):
            title = candidate
    return FigureCaption(title, labels[0] if len(labels) == 1 else "", marker)


def image_captions(markdown: str, assets_dir: str, image_path: str) -> list[FigureCaption]:
    """Return one entry per exact reference, including references without a clear title."""
    if not markdown or not assets_dir or not image_path:
        return []
    allowed = {assets_dir, legacy_asset_name(assets_dir)}
    # Only one image from the same sidecar on a line can own a panel marker.
    image_lines: dict[int, bool] = {}
    matches: list[int] = []
    for ref in iter_asset_image_references(markdown):
        local = ref.parts is not None and ref.parts[0] in allowed
        image_lines[ref.line_index] = local and ref.line_index not in image_lines
        if local and ref.parts[1] == image_path:
            matches.append(ref.line_index)
    if not matches:
        return []
    lines = markdown.split("\n")
    return [_caption(lines, index, image_lines) for index in matches]
