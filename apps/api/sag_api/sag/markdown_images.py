"""Read the exact image inputs consumed by the installed SAG Markdown parser."""

from collections.abc import Iterator
from re import Pattern

from aimlab.sag.pipeline import markdown_image_references


def required_image_references(markdown: str, *, examples: Pattern[str]) -> Iterator[str]:
    return markdown_image_references(markdown, exclude=examples)
