"""Local, publication-bound exact image verification in chat."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from sag_api.db.models import Source
from sag_api.sag import image_candidates
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services import image_evidence, image_identity
from tests.test_document_image_artifacts import _job, _sidecar
from tests.test_document_image_artifacts import publication as publication

Image = pytest.importorskip("PIL.Image")


async def test_exact_pixels_across_formats_require_current_document_and_sidecar(publication, tmp_path, monkeypatch):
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
    image = Image.new("RGB", (134, 99), "white")
    image.putpixel((15, 8), (0, 0, 0))
    image.save(jpg)
    with Image.open(jpg) as decoded:
        decoded.save(query)
        other = decoded.convert("RGBA")
        other.putpixel((0, 0), (*decoded.getpixel((0, 0)), 0))
        other.save(Path(jpg).with_name("other.png"))
    Path(jpg).with_name("broken.png").write_bytes(b"not an image")
    hit = ImageSearchHit(
        id="match", source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
        image_url="/unused", assets_dir=assets, image_path="figure.jpg", caption="", heading="", score=0.3,
    )

    async def check(hits):
        return await image_identity.compare_image_pixels(manager, [source], hits, str(query), upload_dir=str(tmp_path))

    matches = await check([
        replace(hit, id="broken", image_path="broken.png"),
        replace(hit, id="different alpha", image_path="other.png"),
        replace(hit, id="stale", publication_id="prior"),
        replace(hit, id="wrong document", document_id="another"),
        replace(hit, id="wrong source", source_id="another"),
        hit,
    ])
    assert matches.exact == {hit} and not matches.duplicate_neighbours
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
    assert image_identity._pixels(str(animated)) is None
    monkeypatch.setattr(image_identity, "_MAX_PIXELS", 10)
    assert image_identity._pixels(str(plain)) is None
    monkeypatch.setattr(image_candidates, "_MAX_IMAGE_BYTES", 8)
    with pytest.raises(OSError):
        image_candidates.read_image_bytes(str(plain))
