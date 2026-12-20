"""Read figure titles and explicitly labelled panels next to a verified image reference."""

from __future__ import annotations

import re
from dataclasses import dataclass

from sag_api.parsing.mineru_artifacts import iter_asset_image_references, legacy_asset_name

_FIGURE = re.compile(r"^(?:图|Figure|Fig\.?)\s*[\d一二三四五六七八九十]", re.IGNORECASE)
_PANEL = re.compile(r"[（(]\s*([a-zA-Z]|\d{1,2})\s*[）)]")


@dataclass(frozen=True)
class FigureCaption:
    title: str = ""
    panel: str = ""


def _caption(lines: list[str], index: int, siblings: set[int]) -> FigureCaption:
    # Only a standalone marker directly below this image can identify its panel.
    # A second image may share the title, but its marker never labels this one.
    title = marker = ""
    labels: list[str] = []
    after_image = True
    shared = False
    for pos in range(index + 1, min(len(lines), index + 17)):
        line = lines[pos].strip()
        if not line:
            continue
        if pos in siblings:
            if not marker or title or after_image:
                break
            shared = True
            after_image = True
            continue
        if len(line) > 240 or line.startswith("#"):
            break
        if after_image and (match := _PANEL.fullmatch(line)):
            if not marker:
                marker = match[1]
            elif match[1] == marker:
                return FigureCaption()
            after_image = False
            continue
        if not title and _FIGURE.match(line):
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
            if label[1] == marker and len(entry) > len(label[0]):
                labels.append(entry)
    if shared and not labels:
        # A nearby image may start another figure. Require an explicit common legend.
        return FigureCaption()
    if not title:
        # A title immediately above the image is also common in parsed books.
        prior = next((s.strip() for s in reversed(lines[max(0, index - 2):index]) if s.strip()), "")
        if len(prior) <= 240 and _FIGURE.match(prior):
            title = prior
    return FigureCaption(title, labels[0] if len(labels) == 1 else "")


def image_captions(markdown: str, assets_dir: str, image_path: str) -> list[FigureCaption]:
    """Return one entry per exact reference, including references without a clear title."""
    if not markdown or not assets_dir or not image_path:
        return []
    allowed = {assets_dir, legacy_asset_name(assets_dir)}
    siblings: set[int] = set()
    matches: list[int] = []
    for ref in iter_asset_image_references(markdown):
        if ref.parts and ref.parts[0] in allowed:
            siblings.add(ref.line_index)
            if ref.parts[1] == image_path:
                matches.append(ref.line_index)
    if not matches:
        return []
    lines = markdown.split("\n")
    return [_caption(lines, index, siblings) for index in matches]
