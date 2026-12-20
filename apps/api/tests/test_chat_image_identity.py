"""Local, publication-bound image verification in chat."""

import asyncio
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from sag_api.db.models import Source
from sag_api.sag import image_candidates
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services import image_evidence, image_identity
from tests.test_document_image_artifacts import _job, _sidecar
from tests.test_document_image_artifacts import publication as publication

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")


@pytest.fixture
async def book(publication, tmp_path, monkeypatch):
    session, doc, raw, get_sag, _, _ = publication
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    monkeypatch.setattr(image_identity, "SessionLocal", factory)
    monkeypatch.setattr(image_evidence, "SessionLocal", factory)
    source = await session.get(Source, doc.source_id)
    manager = SimpleNamespace(get_document_markdown=get_sag)
    parsed = Path(f"{raw}.parsed.v1.md")
    _, assets, jpg = _sidecar(parsed)
    session.add(_job(parsed))
    await session.commit()
    query = tmp_path / "clipboard.png"
    hit = ImageSearchHit(
        id="match", source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
        image_url="/unused", assets_dir=assets, image_path="figure.jpg", caption="", heading="", score=0.3,
    )

    async def check(hits, **options):
        return await image_identity.compare_image_pixels(
            manager, [source], hits, str(query), upload_dir=str(tmp_path), **options,
        )

    return check, hit, query, Path(jpg)


async def test_exact_pixels_across_formats_require_current_document_and_sidecar(publication, book):
    session, doc, _, get_sag, _, _ = publication
    check, hit, query, jpg = book
    image = Image.new("RGB", (134, 99), "white")
    image.putpixel((15, 8), (0, 0, 0))
    image.save(jpg)
    with Image.open(jpg) as decoded:
        decoded.save(query)
        other = decoded.convert("RGBA")
        other.putpixel((0, 0), (*decoded.getpixel((0, 0)), 0))
        other.save(Path(jpg).with_name("other.png"))
    Path(jpg).with_name("broken.png").write_bytes(b"not an image")
    matches = await check([
        replace(hit, id="broken", image_path="broken.png"),
        replace(hit, id="different alpha", image_path="other.png"),
        replace(hit, id="stale", publication_id="prior"),
        replace(hit, id="wrong document", document_id="another"),
        replace(hit, id="wrong source", source_id="another"),
        hit,
    ])
    assert matches.exact == {hit} and not matches.duplicate_neighbours
    assert {h.id: matches.reasons[h] for h in matches.invalid} == {
        "broken": "decode_error", "stale": "invalid_publication", "wrong document": "invalid_publication",
        "wrong source": "invalid_publication",
    }
    another = replace(hit, id="unrelated", image_path="other.png")
    repeated = replace(another, id="repeated")
    duplicate = replace(hit, id="copy")
    matches = await check([hit, another, duplicate, repeated])
    assert matches.exact == {hit, duplicate} and matches.duplicate_neighbours == {repeated}
    sibling = Path(jpg).parents[2] / "sibling.assets" / "images" / "figure.jpg"
    sibling.parent.mkdir(parents=True)
    sibling.write_bytes(Path(jpg).read_bytes())
    assert not (await check([replace(hit, assets_dir="sibling.assets")])).exact
    doc.sag_source_id = "replaced"
    await session.commit()
    assert not (await check([hit])).exact
    get_sag.assert_not_awaited()


def test_pixel_bounds_orientation_and_invalid_frames(tmp_path, monkeypatch):
    plain, rotated = tmp_path / "plain.png", tmp_path / "rotated.png"
    frame = Image.new("RGB", (40, 20), "white")
    frame.putpixel((2, 1), (50, 6, 7))
    frame.save(plain)
    exif = Image.Exif()
    exif[274] = 6  # Rotate clockwise when displaying the stored image.
    frame.transpose(Image.Transpose.ROTATE_90).save(rotated, exif=exif)
    assert image_identity._pixels(str(plain)) == image_identity._pixels(str(rotated))
    animated = tmp_path / "animated.gif"
    frame.save(animated, save_all=True, append_images=[Image.new("RGB", frame.size)])
    with pytest.raises(image_identity._ImageError, match="animated"):
        image_identity._pixels(str(animated))
    monkeypatch.setattr(image_identity, "_MAX_PIXELS", 10)
    with pytest.raises(image_identity._ImageError, match="pixel_limit"):
        image_identity._pixels(str(plain))
    monkeypatch.setattr(image_candidates, "_MAX_IMAGE_BYTES", 8)
    with pytest.raises(OSError):
        image_candidates.read_image_bytes(str(plain))


def _diagram():
    image = Image.new("RGB", (400, 300), "white")
    brush = ImageDraw.Draw(image)
    brush.polygon([(18, 89), (302, 24), (350, 110), (148, 270)], fill="slategray")
    brush.rectangle((95, 94, 187, 175), fill="firebrick")
    brush.line([(10, 17), (105, 139), (245, 85), (372, 242)], fill="black", width=5)
    brush.ellipse((143, 70, 251, 172), fill="orange", outline="black", width=3)
    return image


async def test_local_scores_reuse_pixels_but_require_opt_in_and_a_distinct_winner(book, monkeypatch):
    check, hit, query, jpg = book
    original = _diagram()
    original.save(jpg, quality=88)
    original.resize((300, 225)).save(query)
    legacy = await check([hit])
    assert legacy.kinds[hit] == "similar" and not legacy.scores
    read = Mock(wraps=image_identity._pixels)
    resolve = AsyncMock(wraps=image_identity.published_image_assets)
    compare = Mock(wraps=image_identity._compare)
    monkeypatch.setattr(image_identity, "_pixels", read)
    monkeypatch.setattr(image_identity, "published_image_assets", resolve)
    monkeypatch.setattr(image_identity, "_compare", compare)
    alias = replace(hit, id="other route", score=0.9)
    twin = replace(hit, image_path="twin.jpg")
    jpg.with_name("twin.jpg").write_bytes(jpg.read_bytes())
    cache = {}
    for mode in ("shadow", "rank", "graded"):
        result = await check([hit, alias, twin], mode=mode, cache=cache)
        assert set(result.kinds.values()) == ({"near_duplicate"} if mode == "graded" else {"similar"})
        assert result.comparisons[hit].whole > 0.97 and result.scores[hit] > 0.97
        assert not result.exact
    assert read.call_count == 3 and compare.call_count == 1
    assert resolve.await_count == 3  # one publication lookup per call, regardless of the number of hits
    competitor = replace(hit, image_path="another.jpg")
    original.save(jpg.with_name("another.jpg"), quality=92)
    result = await check([hit, competitor], mode="graded", cache=cache)
    assert result.comparisons[hit].margin < 0.1
    assert set(result.kinds.values()) == {"similar"}
    assert read.call_count == 4 and compare.call_count == 2


async def test_local_windows_cannot_prove_full_identity_or_changed_labels(book):
    check, hit, query, jpg = book
    original = _diagram()
    original.save(jpg, quality=96)
    original.crop((40, 30, 340, 255)).save(query)
    result = await check([hit], mode="graded")
    assert result.kinds[hit] == "partial_match"
    assert result.comparisons[hit].window == pytest.approx((0.1, 0.1, 0.75, 0.75), abs=0.02)
    original.crop((40, 30, 240, 180)).save(query)
    result = await check([hit], mode="graded")
    assert result.comparisons[hit].local > 0.9 and result.kinds[hit] == "similar"
    ImageDraw.Draw(original).rectangle((120, 140, 140, 165), fill="navy")
    original.save(query)
    result = await check([hit], mode="graded")
    assert result.comparisons[hit].whole > 0.98 and result.kinds[hit] == "similar"
    Image.new("RGB", original.size, "white").save(query)
    result = await check([hit], mode="graded")
    assert result.kinds[hit] == "similar" and result.scores[hit] == 0


@pytest.mark.parametrize("edit", ["concentrated", "colour"])
async def test_small_label_or_colour_change_vetoes_both_strong_grades(book, edit):
    check, hit, query, jpg = book
    hit = replace(hit, image_path="original.png")
    library, changed = _diagram(), _diagram()
    if edit == "concentrated":
        ImageDraw.Draw(library).text((108, 32), "R=1", fill="black", font_size=16)
        ImageDraw.Draw(changed).text((108, 32), "R=7", fill="black", font_size=16)
    else:
        ImageDraw.Draw(library).rectangle((47, 44, 51, 49), fill="#285375")
        ImageDraw.Draw(changed).rectangle((47, 44, 51, 49), fill="#b72138")
    library.save(jpg.with_name(hit.image_path))
    changed.save(query)
    result = await check([hit], mode="graded")
    score = result.comparisons[hit]
    assert score.proposed_kind == "near_duplicate" and score.veto == edit
    assert score.score > 0.99 and result.kinds[hit] == "similar"


async def test_jpeg_with_one_shifted_mark_is_not_a_near_duplicate(book):
    check, hit, query, jpg = book
    hit = replace(hit, image_path="original.png")
    library = _diagram()
    ImageDraw.Draw(library).line((96, 40, 96, 51), fill="black")
    library.save(jpg.with_name(hit.image_path))
    library.save(query, format="JPEG", quality=75)
    assert (await check([hit], mode="graded")).kinds[hit] == "near_duplicate"

    # Both strokes lie in one downsampled cell and fit the one-pixel edge tolerance.
    changed = _diagram()
    ImageDraw.Draw(changed).line((97, 40, 97, 51), fill="black")
    changed.save(query, format="JPEG", quality=75)
    result = await check([hit], mode="graded")
    assert result.comparisons[hit].veto == "isolated_change"
    assert result.kinds[hit] == "similar"


async def test_repeating_grid_with_one_dominant_window_is_ambiguous_but_exact_is_preserved(book):
    check, hit, query, jpg = book
    grid = Image.new("RGB", (400, 300), "white")
    brush = ImageDraw.Draw(grid)
    brush.rectangle((4, 4, 395, 295), outline="black", width=3)
    for x in range(8, 395, 28):
        brush.line((x, 5, x, 295), fill="black", width=3)
    for y in range(8, 295, 28):
        brush.line((5, y, 395, y), fill="black", width=3)
    hit = replace(hit, image_path="grid.png")
    grid.save(jpg.with_name(hit.image_path))
    grid.crop((40, 30, 340, 255)).save(query)
    result = await check([hit], mode="graded")
    score = result.comparisons[hit]
    assert score.proposed_kind == "partial_match" and score.veto == "periodic"
    assert result.kinds[hit] == "similar"
    grid.save(query)
    assert (await check([hit], mode="graded")).kinds[hit] == "exact"


async def test_unverified_images_are_distinct_from_missing_assets_and_query_failures(book, monkeypatch):
    check, hit, query, jpg = book
    missing = replace(hit, image_path="missing.jpg")
    result = await check([hit, missing])
    assert result.kinds[hit] == "unverified" and result.reasons[hit] == "query_read_error"
    assert not result.complete and result.invalid == {missing}
    assert result.reasons[missing] == "asset_missing"
    _diagram().save(query)
    Image.new("RGB", (20, 20)).save(jpg, format="GIF", save_all=True, append_images=[Image.new("RGB", (20, 20), "red")])
    result = await check([hit, missing])
    assert result.invalid == {missing} and not result.complete
    assert result.reasons == {hit: "animated", missing: "asset_missing"}
    monkeypatch.setattr(image_candidates, "_MAX_IMAGE_BYTES", 8)
    assert (await check([hit])).reasons == {hit: "query_byte_limit"}


async def test_unavailable_publication_cannot_authorize_candidate_or_trigger_decode(book, monkeypatch):
    check, hit, _, _ = book
    read = Mock()
    monkeypatch.setattr(image_identity, "_pixels", read)
    monkeypatch.setattr(image_identity, "published_image_assets", AsyncMock(side_effect=RuntimeError))
    result = await check([hit])
    assert not result.complete and result.invalid == {hit}
    assert result.reasons == {hit: "asset_unavailable"}
    read.assert_not_called()


async def test_timeout_and_cancellation_stop_new_work_and_discard_late_pixels(book, monkeypatch):
    check, hit, _, _ = book
    started, release = threading.Event(), threading.Event()

    def wait_for_release(*args):
        started.set()
        release.wait(3)

    monkeypatch.setattr(image_identity, "_pixels", wait_for_release)
    cache = {}
    try:
        result = await check([hit], timeout_seconds=0.1, cache=cache)
        assert result.kinds[hit] == "unverified" and result.reasons[hit] == "timeout"
        assert not result.complete and not result.invalid
        started.clear()
        task = asyncio.create_task(check([hit], cache=cache))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert not any(key[0] == "query" for key in cache)
