"""Read the numbered product rows of a drilling/riveting production control sheet."""

from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
from bisect import bisect
from collections import Counter
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Literal

from sag_api.core.logging import get_logger
from sag_api.core.paths import long_path

log = get_logger("parsing.pcd")

_DASHES = str.maketrans("‐‑‒–—−﹣", "-------")
PCD_CODE = re.compile(r"(?<![A-Z0-9])PCD-[A-Z0-9]+(?:-[A-Z0-9]+)+-[A-Z]\d{0,3}(?![A-Z0-9-])")
MATERIAL_SUFFIX = r"(?:\([A-Z\u4e00-\u9fff][A-Z0-9\u4e00-\u9fff]*\)[A-Z0-9-]*)*"
MATERIAL = re.compile(rf"[A-Z0-9][A-Z0-9./+-]*{MATERIAL_SUFFIX}")
_LAYER = re.compile(rf"({MATERIAL.pattern})\(([\d.]+)\)")
_DRAWING_NUMBER = r"\d{4}C\d{5}(?:[A-Z]\d{2})?"
_DRAWING = re.compile(rf"(?<![A-Z0-9]){_DRAWING_NUMBER}(?![A-Z0-9])")
_REF = re.compile(r"(?:CPS\d{4,}|E-[A-Z0-9-]+)(?![A-Z0-9-])")
_ROW = re.compile(r"\((\d{1,3})\)")
_NUMBER = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,3})?")
_COLUMNS = ("入刀侧材料", "中间层材料", "出刀侧材料", "总厚度")


def identifier(text: str) -> str:
    """Keep meaningful punctuation, leading zeroes and material suffixes."""
    value = unicodedata.normalize("NFKC", text).strip().upper().translate(_DASHES)
    value = re.sub(r"\s*-\s*", "-", value)
    return re.sub(r"^CPS\s+(?=\d)", "CPS", value)


def microns(value: str) -> int:
    if not _NUMBER.fullmatch(value):
        raise ValueError("Thickness must be a positive mm value with at most three decimal places")
    whole, _, fraction = value.partition(".")
    result = int(whole) * 1000 + int(fraction.ljust(3, "0"))
    if not result:
        raise ValueError("Thickness must be positive")
    return result


@dataclass(frozen=True)
class Layer:
    material: str
    um: int


@dataclass(frozen=True)
class Condition:
    row_no: int
    layers: tuple[Layer, ...]
    total_um: int
    raw: str
    bbox: tuple[float, float, float, float] | None
    outside_range: bool


@dataclass
class Sheet:
    sha256: str
    method: Literal["text", "ocr", "unreadable"] = "unreadable"
    code: str = ""
    fastener: str = ""
    device: str = ""
    revision_state: Literal["current", "historical", "unknown"] = "unknown"
    simulated: bool = False
    incomplete: bool = False
    rejected_rows: list[int] = field(default_factory=list)
    drawings: set[str] = field(default_factory=set)
    references: set[tuple[str, str]] = field(default_factory=set)
    rows: list[Condition] = field(default_factory=list)


def _control_refs(value: str) -> set[str]:
    value = re.sub(r"CPS\s+(?=\d)", "CPS", identifier(value))
    return {code for code in _REF.findall(value) if len(code) <= 128} if _REF.match(value) else set()


def _check_controls(sheet: Sheet) -> Sheet:
    # The search result exposes one reference per control. Retain repeated
    # identical pairs, but never guess which of two conflicting numbers applies.
    counts = Counter(item for item, _ in sheet.references)
    if len(counts) < len(sheet.references):
        sheet.references = {(item, code) for item, code in sheet.references if counts[item] == 1}
        sheet.incomplete = True
    return sheet


def _layer(cell: str) -> Layer:
    match = _LAYER.fullmatch(cell)
    if not match or len(match[1]) > 128:
        raise ValueError("Invalid material or thickness")
    return Layer(match[1], microns(match[2]))


def _read_rows(sheet: Sheet, header: str, rows: list[tuple[list[str], str, tuple | None]]) -> None:
    middle = "中间层材料" in header
    # Some sheets print a single nominal thickness. A bad summary cell
    # cannot invalidate independently checked product rows.
    bounds = re.search(r"产品夹层厚度范围([\d.]+)(?:(?:MM)?[~∼至-]([\d.]+))?MM(?![~∼至-])", header)
    limits = None
    if bounds:
        try:
            limits = (microns(bounds[1]), microns(bounds[2] or bounds[1]))
        except ValueError:
            sheet.incomplete = True
    seen = set()
    for cells, raw, bbox in rows:
        # A slash is an explicit empty middle cell. A lost cell is not.
        match = _ROW.fullmatch(cells[0])
        if not match:
            sheet.incomplete = True
            continue
        number = int(match[1])
        if not number or number in seen:
            raise ValueError("Ambiguous row number")
        seen.add(number)
        try:
            if len(cells) != (5 if middle else 4):
                raise ValueError("Missing or ambiguous material cell")
            materials = cells[1:-1]
            if middle and materials[1] == "/":
                materials.pop(1)
            layers = tuple(_layer(cell) for cell in materials)
            total = microns(cells[-1].removesuffix("MM"))
            if sum(layer.um for layer in layers) != total:
                raise ValueError("Layer sum differs from reported total")
        except ValueError:
            sheet.incomplete = True
            sheet.rejected_rows.append(number)
            continue
        outside = limits is not None and not limits[0] <= total <= limits[1]
        sheet.rows.append(Condition(number, layers, total, raw, bbox, outside))
    if not sheet.rows:
        sheet.method = "unreadable"
        sheet.incomplete = True
    if sorted(seen) != list(range(1, len(seen) + 1)):
        sheet.incomplete = True


def _read_header(sheet: Sheet, header: str, columns: list[str], fastener: str, device: str, filename: str) -> None:
    # A text layer can put the unit on its own baseline. In an HTML table the
    # unit must still be in the same cell, even when it starts on a new line.
    labels = (identifier(cell) for cell in columns) if sheet.method == "ocr" else (header,)
    has_unit = any(re.search(r"总厚度\s*\(MM\)", label) for label in labels)
    if "生产控制文件" not in header or "适用工况" not in header or not has_unit:
        raise ValueError("Missing PCD header")
    expected = [key for key in _COLUMNS if key != "中间层材料" or key in header]
    observed = [key for column in columns for key in _COLUMNS if column.startswith(key)]
    if observed != expected:
        raise ValueError("Unsupported product column order")
    codes = set(PCD_CODE.findall(header))
    named = PCD_CODE.fullmatch(identifier(Path(filename).stem))
    if len(codes) != 1 or (named and named[0] not in codes):
        raise ValueError("Conflicting PCD numbers")
    sheet.code = codes.pop()
    if not all(re.fullmatch(r"[A-Z0-9]+(?:-[A-Z0-9]+)+", key) for key in (fastener, device)):
        raise ValueError("Missing fastener or equipment")
    sheet.fastener, sheet.device = fastener, device
    if max(map(len, (sheet.code, sheet.fastener, device))) > 128:
        raise ValueError("Oversized identifier")
    sheet.simulated = "模拟数据" in header
    sheet.drawings = set(_DRAWING.findall(header.split("紧固件牌号")[0]))


def _archive_status(pdf) -> Literal["current", "historical", "unknown"]:
    if len(pdf.pages) > 1:
        history = re.sub(r"\s+", "", identifier(pdf.pages[1].extract_text()))
        old = "历史记录(已替代)" in history
        current = "档案状态当前记录" in history
        if old != current:
            return "historical" if old else "current"
    return "unknown"


def _text_sheet(pdf, filename: str, digest: str) -> Sheet | None:
    page = pdf.pages[0]
    lines = page.extract_text_lines()
    texts = [identifier(line["text"]) for line in lines]
    # The product table ends before the specimen, even on forms where the
    # specimen and its representative thickness occupy different baselines.
    start = next((i for i, line in enumerate(texts) if _ROW.match(line)), None)
    if start is None or not any("适用工况" in line for line in texts[:start]):
        return None
    end = next((i for i, line in enumerate(texts) if "标准试件" in line or "可代表厚范围" in line), None)
    if end is None:
        return None
    words = page.extract_words()

    def adjacent(label: str, right: float) -> str | None:
        anchors = [w for w in words if w["text"] == label]
        if not anchors:
            return None
        (anchor,) = anchors
        values = [
            w["text"]
            for w in words
            if anchor["x1"] <= w["x0"] < right and abs(w["top"] - anchor["top"]) < anchor["height"]
        ]
        if not values:
            return None
        (value,) = values
        return identifier(value)

    fastener = adjacent("紧固件牌号", page.width * 0.37)
    device = adjacent("设备编号", page.width)
    if fastener is None or device is None:
        # A split label or missing cell boundary can be recovered from the
        # published table. Multiple competing values above remain ambiguous.
        return None
    sheet = Sheet(digest, "text")
    header = "\n".join(texts[:start])
    # Multi-line labels do not necessarily appear in column order in the text stream.
    columns = [w["text"] for w in sorted(words, key=lambda w: w["x0"]) if w["top"] < lines[start]["top"]]
    _read_header(sheet, header, columns, fastener, device, filename)
    rows = []
    for line, value in zip(lines[start:end], texts[start:end], strict=True):
        box = tuple(
            round(line[k] / size, 6)
            for k, size in (("x0", page.width), ("top", page.height), ("x1", page.width), ("bottom", page.height))
        )
        rows.append((value.replace(" (", "(").split(), line["text"], box))
    _read_rows(sheet, re.sub(r"\s", "", header), rows)
    # A rule crossing the reference column bounds its cell. A shorter rule
    # through the label column alone indicates two controls sharing that cell.
    borders = sorted({r["top"] for r in page.lines if r["x0"] < page.width * 0.76 < r["x1"]})
    labels = [w for w in words if w["x0"] < page.width * 0.24 and w["top"] > lines[end]["top"]]

    def slot(word):
        return bisect(borders, (word["top"] + word["bottom"]) / 2)

    for line in lines[end:]:
        value = "".join(c["text"] for c in line["chars"] if c["x0"] > page.width * 0.65)
        if not (refs := _control_refs(value)):
            continue
        band = slot(line)
        if 0 < band < len(borders):
            near = [w for w in labels if slot(w) == band]
            if len(near) == 2 and not any(
                r["x0"] < page.width * 0.2 < r["x1"] and near[0]["bottom"] < r["top"] < near[1]["top"]
                for r in page.lines
            ):
                continue
        else:
            near = [w for w in labels if abs(w["top"] - line["top"]) < 8]
            if len(near) != 1:
                continue
        if len(near) <= 2:
            for word in near:
                if 0 < len(item := identifier(word["text"])) <= 64:
                    sheet.references.update((item, ref) for ref in refs)
    sheet.revision_state = _archive_status(pdf)
    return _check_controls(sheet)


# PDFium cannot render pages concurrently in one process.
_render_lock = threading.Lock()


def page_image(page):
    with _render_lock:
        return page.to_image(resolution=72 * 1900 / max(page.width, page.height), antialias=True).original


def _scan_boxes(image, count: int, columns: int) -> list[tuple[float, float, float, float]]:
    """Validate the ruled scan against the OCR table before highlighting any row."""
    import numpy as np

    def strokes(ink):
        # Allow for skew on scans rendered at a fixed long edge of 1900 pixels.
        window = ink.copy()
        for i in range(1, 7):
            window[:-i] |= ink[i:]
            window[i:] |= ink[:-i]
        return window

    def rulings(mask, coverage):
        pixels = np.flatnonzero(mask.mean(axis=1) >= coverage)
        groups = np.split(pixels, np.flatnonzero(np.diff(pixels) > 2) + 1)
        return [int(g.mean().round()) for g in groups if len(g)]

    dark = np.asarray(image.convert("L")) < 150
    height, width = dark.shape
    vertical = strokes(dark.T)
    sides = rulings(vertical, 0.68)
    if len(sides) < 2 or sides[-1] - sides[0] < width * 0.6:
        return []
    left, right = sides[0], sides[-1]
    lines = rulings(strokes(dark[:, left:right]), 0.93)
    # Four full-width bands precede the data. The specimen has two
    # additional cells, and equipment returns to four columns.
    end = 4 + count
    if len(lines) <= end + 2 or min(np.diff(lines[: end + 3])) <= 12:
        return []

    def cells(start: int, stop: int) -> int:
        return len(rulings(vertical[:, lines[start] + 6 : lines[stop] - 6], 0.98)) - 1

    if [cells(i, i + 1) for i in range(4)] != [1, 4, 4, columns]:
        return []
    if cells(3, end) != columns or cells(end, end + 1) != columns + 2 or cells(end + 1, end + 2) != 4:
        return []
    return [(left / width, lines[i] / height, right / width, lines[i + 1] / height) for i in range(4, end)]


def _ocr_sheet(markdown: str, filename: str, digest: str, page=None) -> Sheet:
    """MinerU HTML tables preserve cells that plain flattened OCR would lose."""
    from lxml import html

    # Later tables can be revision logs or tools. Never assign those to page one.
    if not re.match(r"\s*(?:<!-- page 1 of \d+ -->\s*)?<table\b", markdown):
        raise ValueError("No leading PCD table")
    tree = html.fragment_fromstring(markdown, create_parent=True)
    (table,) = tree.xpath("./table[1]")
    cells = [tr.xpath("./td|./th") for tr in table.xpath("./tr|./tbody/tr|./thead/tr")]
    cells = [row for row in cells if row]
    rows = [[cell.text_content().strip() for cell in tr] for tr in cells]
    start = next(i for i, row in enumerate(rows) if row[0] == "适用工况")
    end = next(i for i, row in enumerate(rows) if row[0].startswith("标准试件"))

    def adjacent(label: str) -> str:
        (value,) = [row[i + 1] for row in rows for i, cell in enumerate(row[:-1]) if cell == label]
        return identifier(value)

    header = identifier("\n".join(" ".join(row) for row in rows[: start + 1]))
    sheet = Sheet(digest, "ocr")
    _read_header(sheet, header, rows[start], adjacent("紧固件牌号"), adjacent("设备编号"), filename)
    # MinerU can drop line breaks between drawings in a single cell. Only
    # recover a run if every character belongs to a complete drawing number.
    for row in rows[:start]:
        for label, value in pairwise(row):
            if label != "产品图号/工艺组件号":
                continue
            for token in re.findall(r"[A-Z0-9]+", identifier(value)):
                numbers = re.findall(_DRAWING_NUMBER, token)
                if len(numbers) > 1 and "".join(numbers) == token:
                    sheet.drawings.update(numbers)
    products = rows[start + 1 : end]
    boxes = []
    # A merged header can represent the same four physical bands in either
    # four or five HTML rows. The grid and row numbers still have to agree.
    if page is not None and start in (3, 4) and all(identifier(r[0]) == f"({i})" for i, r in enumerate(products, 1)):
        try:
            boxes = _scan_boxes(page_image(page), len(products), len(rows[start]))
        except Exception as error:
            log.warning("PCD 扫描页无法定位 (%s)", type(error).__name__)
    _read_rows(
        sheet,
        re.sub(r"\s", "", header),
        [
            ([identifier(c).replace(" (", "(") for c in row], " ".join(row), boxes[i] if boxes else None)
            for i, row in enumerate(products)
        ],
    )
    for i in range(end, len(rows)):
        row = rows[i]
        if len(row) != 4 or identifier(row[2]).replace(" ", "") != "相应CPS":
            continue
        if not (refs := _control_refs(row[3])):
            continue
        # Extend the link only across rows covered by both merged cells.
        span = cells[i][2].get("rowspan", "1")
        if span != cells[i][3].get("rowspan", "1") or not span.isdigit():
            continue
        group = rows[i : i + int(span)]
        if len(group) != int(span) or any(len(other) != 2 for other in group[1:]):
            continue
        for covered in group:
            if 0 < len(item := identifier(covered[0])) <= 64:
                sheet.references.update((item, ref) for ref in refs)
    return _check_controls(sheet)


def extract_sheet(path: str, filename: str, markdown: str, expected_sha256: str | None = None) -> Sheet | None:
    """Read only candidate PDFs. A failed optional index never blocks ordinary publication."""
    if not filename.lower().endswith(".pdf"):
        return None
    if not (
        identifier(filename).startswith("PCD-")
        or ("PCD" in markdown.upper() and "生产控制文件" in markdown and "适用工况" in markdown)
    ):
        return None
    digest = ""
    try:
        import pdfplumber

        with long_path(path).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if expected_sha256 and expected_sha256 != digest:
                raise ValueError("Source digest changed")
            stream.seek(0)
            with pdfplumber.open(stream, pages=[1, 2]) as pdf:
                sheet = _text_sheet(pdf, filename, digest)
                if sheet is not None:
                    return sheet
                page = pdf.pages[0]
                table = _ocr_sheet(markdown, filename, digest, page)
                codes = set(PCD_CODE.findall(identifier(page.extract_text())))
                if codes and codes != {table.code}:
                    raise ValueError("Conflicting PCD numbers")
                table.revision_state = _archive_status(pdf)
                return table
    except Exception as error:
        log.warning("PCD 索引未通过校验 (%s)", type(error).__name__)
        return Sheet(digest, incomplete=True)
