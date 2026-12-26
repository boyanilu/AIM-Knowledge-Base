"""Read the exact image inputs consumed by the installed SAG Markdown parser."""

from collections.abc import Iterator
from re import Pattern

from aimlab.sag.modules.load.chunking import BlockType, MarkdownBlockParser, MarkdownInputNormalizer


def required_image_references(markdown: str, *, examples: Pattern[str]) -> Iterator[str]:
    normalized = MarkdownInputNormalizer().normalize(markdown)
    excluded = examples.finditer(normalized.content)
    span = next(excluded, None)
    for block in MarkdownBlockParser(parse_images=True).parse_blocks(normalized):
        if block.block_type != BlockType.IMAGE:
            continue
        # Check the marker in the parser's coordinate space. Literal filenames
        # may themselves contain backticks and punctuation.
        while span and span.end() <= block.start_index:
            span = next(excluded, None)
        if span is None or block.start_index < span.start():
            yield block.metadata["image_src"]
