"""Match answer images to the published resources actually offered by search_context."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING

from sqlalchemy import select, tuple_

from sag_api.core.db import SessionLocal
from sag_api.core.logging import get_logger
from sag_api.db.models import Document, Source
from sag_api.parsing.mineru_artifacts import (
    MARKDOWN_LINK_LABEL,
    iter_api_image_references,
    iter_asset_image_references,
    parse_source_asset_url,
    shorten_image_links,
)
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services.document_image_artifacts import published_image_assets, resolve_published_asset_path

if TYPE_CHECKING:
    from sag_api.tools import ToolContext, ToolResult

log = get_logger("answer_images")

# The tools emit inline links with encoded paths. Quoted examples and incomplete
# Markdown must never be counted as a choice of evidence, including on cancellation.
_FENCE = re.compile(r"^ {0,3}(~{3,}|`{3,})")
# Match the Web renderer's identifier boundary even after unspaced Chinese prose.
_PCD_ROW_LIST = re.compile(r"""(?<![A-Za-z0-9_])(?:row_numbers|outside_range_rows)["']?\s*[=:：]\s*$""")
_MATH_END = {r"\(": r"\)", r"\[": r"\]", "$$": "$$"}
_TOKEN = re.compile(
    r"\\(?:sqrt[ \t]*)?\[\d+\]|(?P<math>\\[()\[\]]|\$\$)|\$(?!\s)(?:\\.|[^\\$\n])+\$|\\.|(?P<ticks>`+)"
    rf'|(?P<embed>!?)\[(?P<alt>{MARKDOWN_LINK_LABEL})\]\((?P<target><[^>\n]+>|[^\s)]+)(?:[ \t]+"[^"\n]*")?[ \t]*\)'
    r"|\[(?P<number>\d+)](?!\()|［(?P<wide>\d+)］(?!\()"
)
_RELATIVE_ASSET = re.compile(r"^(?:\./)?[^/\\]+\.assets/images/")
_PLACEHOLDER = re.compile(r"^(?:https?://[^/?#]+\.(?:invalid|example)(?:[/?#]|$)|原资源URL$|完整图片地址$)", re.I)


def _lines(text: str) -> Iterator[tuple[str, list[re.Match[str]]]]:
    """Find prose citations and resource links without interpreting code or TeX as evidence."""
    fence = ticks = math_end = ""
    for line in text.splitlines(keepends=True):
        delimiter = _FENCE.match(line)
        if (delimiter and not math_end) or fence:
            ticks = ""
            if not fence:
                fence = delimiter[1]
            elif delimiter and delimiter[1].startswith(fence) and not line[delimiter.end():].strip():
                fence = ""
            yield line, []
        elif not math_end and (not line.strip() or line.startswith(("    ", "\t"))):
            ticks = ""
            yield line, []
        else:
            tokens = []
            for token in _TOKEN.finditer(line):
                if math_end:
                    if token["math"] == math_end:
                        math_end = ""
                elif token["ticks"]:
                    ticks = "" if ticks == token["ticks"] else ticks or token["ticks"]
                elif not ticks and token["math"]:
                    math_end = _MATH_END.get(token["math"], "")
                elif not ticks:
                    tokens.append(token)
            yield line, tokens


def valid_citation_numbers(text: str) -> list[int]:
    """Use the same prose spans as chat. Out-of-range markers must fail search validation."""
    return [
        int(number) if len(number) <= 12 else 0
        for _, tokens in _lines(text)
        for token in tokens
        if (number := token["number"])
    ]


def image_references_from_markdown(markdown: str) -> list[dict[str, str]]:
    references = {url: alt for alt, url in iter_api_image_references(markdown)}
    return [{"alt": alt, "url": url} for url, alt in references.items()]


def _url_lookup(urls: Iterable[str]):
    """Only allow an omitted publication or source if the entire remaining path is unique."""
    index = {}
    for url in urls:
        identity = parse_source_asset_url(url)
        if not identity:
            continue
        source, publication, directory, path = identity
        for key in (
            identity, (source, None, directory, path),
            (None, publication, directory, path), (None, None, directory, path),
        ):
            if index.setdefault(key, url) != url:
                index[key] = None
    return index


def normalize_answer(
    answer: str, urls: Iterable[str] | None, known: dict[int, dict] | None = None,
    *, aliases: dict[str, str] | None = None,
) -> tuple[str, list[int], list[str]]:
    """Repair known links, remove handwritten image-only markers, then map prose claims."""
    index = _url_lookup(urls) if urls is not None else None
    selected: dict[str, None] = {}
    explicit: dict[int, None] = {}
    pcd = known is not None and any(item.get("pcd") for item in known.values())
    output = []
    for line, tokens in _lines(answer):
        if not tokens:
            output.append(line)
            continue
        replacements = {}
        image_count = 0
        previous = 0
        only_images = True
        for token in tokens:
            if line[previous:token.start()].strip():
                only_images = False
            previous = token.end()
            if index is None or not token["target"]:
                continue
            target = token["target"].strip("<>")
            source_link = target.endswith("#source")
            url = target.removesuffix("#source")
            if aliases is not None or known is not None:
                if url.startswith(("#fig-", r"\#fig-")):
                    # Markdown may escape the hash. Only expand aliases issued for this turn.
                    url = (aliases or {}).get(url.removeprefix("\\"), "")
                    source_link = True
                if not url or _PLACEHOLDER.match(url):
                    replacements[token] = "（图源未核实）"
                    continue
            if _RELATIVE_ASSET.match(url):
                parts = parse_source_asset_url("/api/v1/sources/_/assets/" + url.removeprefix("./"))
                identity = (None, *parts[1:]) if parts else None
            elif url.startswith("/api/v1/sources/") and "/assets/" in url:
                identity = parse_source_asset_url(url)
            else:
                continue
            canonical = index.get(identity)
            if not canonical:
                replacements[token] = token["alt"]
                continue
            if token["embed"] or source_link:
                image_count += 1
                selected[canonical] = None
            fragment = "#source" if source_link and not token["embed"] else ""
            if fragment and not token["alt"].strip():
                replacements[token] = f"[查看图源]({canonical}{fragment})"
            elif canonical + fragment != target:
                start, end = token.span("target")
                replacements[token] = line[token.start():start] + canonical + fragment + line[end:token.end()]

        only_images = (
            only_images and image_count > 0 and not line[previous:].strip()
            and image_count + sum(bool(t["number"] or t["wide"]) for t in tokens) == len(tokens)
        )
        previous = 0
        for token in tokens:
            marker = token["number"] or (token["wide"] if index is not None else None)
            if marker and known is not None:
                number = int(marker) if len(marker) <= 12 else None
                if pcd and _PCD_ROW_LIST.search(line, previous, token.start()):
                    # A copied singleton row list is data, even when its number
                    # coincides with a source. Render it literally in Markdown.
                    replacements[token] = f"`{token[0]}`"
                elif only_images or number not in known:
                    replacements[token] = ""
                else:
                    explicit[number] = None
                    if index is not None:
                        replacements[token] = f"[{number}]"
            if token in replacements:
                before = line[previous:token.start()]
                if marker and not replacements[token]:
                    # Remove the separator of a discarded marker only. Global
                    # punctuation cleanup can silently change a code literal.
                    after = line[token.end():token.end() + 2]
                    if not after or (after[0] in " \t，。！？；：,.?;:!" and after != "!["):
                        before = before.rstrip(" \t")
                output.extend((before, replacements[token]))
                previous = token.end()
        output.append(line[previous:])
    return "".join(output), list(explicit), list(selected)


def repair_answer_image_urls(answer: str, references: list[dict[str, str]]) -> str:
    if not references:
        return answer
    return normalize_answer(answer, (item["url"] for item in references))[0]


def record_image_result(
    ctx: ToolContext, result: ToolResult, sources_by_config: dict[str, Source], references: list[dict[str, str]],
) -> None:
    """Remember complete, validated tool output privately, independent of the trace preview."""
    urls = {ref["url"] for ref in references}
    links = ctx.image_links
    for item in result.data.get("_image_sources", ()):
        source = sources_by_config.get(item["source_config_id"])
        resource = parse_source_asset_url(item["image_url"])
        if (
            source and source.id == item["source_id"] and item["image_url"] in urls
            and resource and resource[:2] == (source.id, item["publication_id"])
        ):
            url = item["image_url"]
            links.setdefault(url, f"#fig-{len(links) + 1}")
            ctx.image_sources.append(item)
    urls.difference_update(item["image_url"] for item in ctx.image_sources)
    body_refs = set()
    sections = result.data["sections"]
    for section, citation in zip(sections, result.citations, strict=True):
        source = sources_by_config[section.source_config_id]
        if section.chunk_id and (source.id, section.chunk_id) == (citation.get("source_id"), citation.get("chunk_id")):
            key = section.source_config_id, section.source_id, section.chunk_id
            ctx.image_section_numbers.setdefault(key, []).append(citation["n"])
        if urls and "/images/" in section.content:
            for ref in iter_asset_image_references(section.content):
                if ref.parts:
                    body_refs.add((source.id, section.source_id, *ref.parts))
    # Keep the same short link when a card also appears inside one or more passages.
    for ref in references:
        url = ref["url"]
        if url in urls and parse_source_asset_url(url) in body_refs:
            links.setdefault(url, f"#fig-{len(links) + 1}")
    if references and links:
        result.content = shorten_image_links(result.content, links)


async def resolve_answer_images(answer: str, ctx: ToolContext) -> str:
    """Only locate out-of-card images if the answer uses them. No extra vector or model call."""
    if not ctx.image_links:
        return answer
    cards = {item["image_url"] for item in ctx.image_sources}
    # Resolve omitted fields against *all* offered assets. Filtering out unused
    # passages first could accidentally make an ambiguous short path unique.
    answer, _, selected = normalize_answer(
        answer, cards | ctx.image_links.keys(), aliases={alias: url for url, alias in ctx.image_links.items()},
    )
    requested = {
        url: parts for url in selected if url not in cards and (parts := parse_source_asset_url(url)) and parts[1]
    }
    if not requested:
        return answer

    from sag_api.services.image_evidence import image_source_records, resolve_image_evidence

    by_source = {source.id: source for source in ctx.sources}
    pairs = {parts[:2] for parts in requested.values()}
    documents = {}
    hits = []
    try:
        upload_dir = ctx.engine_manager.settings.upload_dir
        async with SessionLocal() as session:
            rows = await session.execute(
                select(Document, Source.sag_source_config_id)
                .join(Source, Source.id == Document.source_id)
                .where(
                    Document.has_publication, Source.is_deleting.is_(False),
                    tuple_(Document.source_id, Document.sag_source_id).in_(pairs),
                )
            )
            for doc, config in rows:
                key = doc.source_id, doc.sag_source_id
                if config == by_source[doc.source_id].sag_source_config_id:
                    documents[key] = doc if key not in documents else None
            assets = {}
            for url, (source_id, publication, directory, path) in requested.items():
                doc = documents.get((source_id, publication))
                if not doc:
                    continue
                source = by_source[source_id]
                if doc.id not in assets:
                    assets[doc.id] = await published_image_assets(
                        session, source, publication, upload_dir=upload_dir, engine_manager=ctx.engine_manager,
                    )
                if resolve_published_asset_path(
                    assets[doc.id], source, directory, path, upload_dir=upload_dir,
                ):
                    hits.append(ImageSearchHit(
                        id=f"{doc.id}:{path}", document_id=doc.id, source_id=source_id, publication_id=publication,
                        assets_dir=directory, image_path=path, image_url=url, caption="", heading="", score=0,
                    ))
        if hits:
            evidence = await resolve_image_evidence(
                ctx.engine_manager, ctx.sources, hits, [], upload_dir=upload_dir,
                documents={doc.id: doc for doc in documents.values() if doc},
                assets_dirs={key: info.expected_assets_dir for key, info in assets.items() if info.expected_assets_dir},
            )
            for item in evidence:
                item.match_kind = "unverified"
            ctx.image_sources.extend(image_source_records(evidence, ctx.sources))
    except Exception:  # An unavailable embedded figure should not lose independent text evidence.
        log.warning("无法核实回答使用的正文图片", exc_info=True)
    return answer


def bind_image_citations(
    selected: list[str], sources: list[dict], section_numbers: dict[tuple[str, str, str], list[int]],
    known: dict[int, dict], used: list[int], next_n: int,
) -> None:
    """Add references in display order without assigning a claim to an image-only marker."""
    by_url = defaultdict(list)
    for item in sources:
        by_url[item["image_url"]].append(item)
    assigned = {}
    for url in selected:
        items = by_url[url]
        if any(item.get("context_status") == "ambiguous" for item in items) or len({
            (item["source_id"], item["source_config_id"], item["publication_id"], item.get("document_id"))
            for item in items
        }) != 1:
            continue
        located = [item for item in items if item.get("context_status") == "chunk" and item.get("chunk_id")]
        if len({(item["source_config_id"], item["publication_id"], item["chunk_id"]) for item in located}) != 1:
            continue
        src = located[-1]
        key = src["source_config_id"], src["publication_id"], src["chunk_id"]
        if key not in assigned:
            candidates = [
                n for n in section_numbers.get(key, ()) if n in known
                and (known[n]["source_id"], known[n]["chunk_id"]) == (src["source_id"], src["chunk_id"])
            ]
            if candidates:
                n = next((i for i in used if i in candidates), candidates[0])
            else:
                citation = src.get("citation")
                if not citation or (citation.get("source_id"), citation.get("chunk_id")) != (
                    src["source_id"], src["chunk_id"],
                ):
                    continue
                n, next_n = next_n, next_n + 1
                known[n] = {**citation, "n": n}
            assigned[key] = n
            if n not in used:
                used.append(n)
            known[n] = {**known[n], "image_refs": []}
        matches = {item.get("input_index"): item.get("match_kind", "unverified") for item in located}
        for index, kind in matches.items():
            ref = {"image_url": url, "match_kind": kind}
            if index is not None:
                ref["input_index"] = index
            known[assigned[key]]["image_refs"].append(ref)
