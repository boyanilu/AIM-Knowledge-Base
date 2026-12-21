"""Bounded, local comparison of two decoded thumbnails. Imported only for visual modes."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import cached_property

import numpy as np
from PIL import Image, ImageChops


@dataclass(frozen=True, slots=True)
class VisualMatch:
    whole: float
    local: float
    window: tuple[float, float, float, float]  # x, y, width, height relative to the library image
    consistent: bool
    distinctive: bool
    margin: float = 0.0
    veto: str | None = None

    @property
    def coverage(self) -> float:
        return self.window[2] * self.window[3]

    @property
    def score(self) -> float:
        return max(self.whole, self.local)

    @property
    def kind(self) -> str:
        # A conflicting label must not fall back to a strong local match.
        return self.proposed_kind if self.veto is None and self.margin >= 0.10 else "similar"

    @property
    def proposed_kind(self) -> str:
        if self.consistent:
            return "near_duplicate"
        if self.whole < 0.95 and self.local >= 0.80 and self.distinctive and 0.35 <= self.coverage < 0.90:
            return "partial_match"
        return "similar"


def _normalized(gray: Image.Image, size: tuple[int, int]) -> np.ndarray:
    values = np.array(gray.resize(size, Image.Resampling.BOX), dtype=np.float64)
    values -= values.mean()
    return values / max(1e-9, np.linalg.norm(values))


def _integral(values: np.ndarray) -> np.ndarray:
    return np.pad(values, ((1, 0), (1, 0))).cumsum(0).cumsum(1)


def _windows(table: np.ndarray, h: int, w: int) -> np.ndarray:
    return table[h:, w:] - table[:-h, w:] - table[h:, :-w] + table[:-h, :-w]


def _unexplained(data: np.ndarray, other: np.ndarray) -> int:
    """Find new ink or erasures outside the other image's 3x3 range, allowing one-pixel edge shifts."""
    def extrema(op):
        rows = op(op(other[:, :-2], other[:, 2:]), other[:, 1:-1])
        return op(op(rows[:-2], rows[2:]), rows[1:-1])

    centre = data[1:-1, 1:-1]
    return int(max((centre - extrema(np.maximum)).max(), (extrema(np.minimum) - centre).max()))


def _isolated_change(x: np.ndarray, y: np.ndarray) -> bool:
    """Look for a changed label even when resizing or JPEG noise affects the whole diagram."""
    # Fit translation, scale and blur on a sparse grid of the two aligned thumbnails.
    # A local edit stands out in the residual, unlike ringing along every edge.
    total = x + y
    gx = total[1:-1, 2:] - total[1:-1, :-2]
    gy = total[2:, 1:-1] - total[:-2, 1:-1]
    lap = total[2:, 1:-1] + total[:-2, 1:-1] + total[1:-1, 2:] + total[1:-1, :-2] - 4 * total[1:-1, 1:-1]
    dx = gx * np.linspace(-1, 1, gx.shape[1], dtype=np.float32)
    dy = gy * np.linspace(-1, 1, gy.shape[0], dtype=np.float32)[:, None]
    basis = gx, gy, lap, dx, dy
    residual = (x[1:-1, 1:-1] - y[1:-1, 1:-1]).astype(np.float32)
    samples = np.stack([v[::4, ::4].ravel() for v in basis], axis=1).astype(np.float32)
    try:
        weights, _, rank, _ = np.linalg.lstsq(samples, residual[::4, ::4].ravel(), rcond=0.001)
    except np.linalg.LinAlgError:
        return False
    if rank < len(basis) or np.abs(weights).max() > 0.5:
        return False
    for v, coefficient in zip(basis, weights, strict=True):
        residual -= v * coefficient
    np.abs(residual, out=residual)
    row, col = np.unravel_index(residual.argmax(), residual.shape)
    peak = float(residual[row, col])
    if peak < 60:
        return False
    # Require more than a single noisy pixel and a clear gap to the next strongest area.
    patch = residual[max(0, row - 11):row + 12, max(0, col - 11):col + 12]
    if patch.size == residual.size or np.count_nonzero(patch >= 24) < 2:
        return False
    patch[:] = 0
    return bool(peak > 2.2 * residual.max())


class VisualImage:
    """Per-turn small features. Never retain the original frame or upsample it per scale."""

    def __init__(self, thumbnail: Image.Image, size: tuple[int, int]):
        self.size = size
        self.gray = thumbnail.convert("L")
        box = self.gray.point(lambda v: 255 if v < 180 else 0).getbbox()
        self.content = thumbnail.crop(box) if box else thumbnail
        gray = self.gray.crop(box) if box else self.gray
        self.whole = _normalized(gray, (48, 48)).ravel()
        # A border or a few dark dots in white space do not identify a diagram.
        interior = np.asarray(gray.resize((48, 48), Image.Resampling.BOX))[4:-4, 4:-4]
        self.informative = (
            min(gray.size) >= 24 and gray.width * gray.height >= 0.04 * thumbnail.width * thumbnail.height
            and interior.std() >= 6 and min(interior.std(axis=i).mean() for i in (0, 1)) >= 2
        )
        self.patterns: dict[tuple[int, int], np.ndarray] = {}

    @cached_property
    def _candidate(self):
        scale = 100 / max(self.size)
        size = tuple(max(4, round(d * scale)) for d in self.size)
        values = np.array(self.gray.resize(size, Image.Resampling.BOX), dtype=np.float64)
        values -= values.mean()
        return values.shape, np.fft.rfft2(values), _integral(values), _integral(values * values)

    @cached_property
    def _periodic(self) -> bool:
        """Require strong repetition along both axes. A grid can have only one large matching window."""
        small = np.array(self.gray.resize((96, 96), Image.Resampling.BILINEAR), dtype=np.float32)[4:-4, 4:-4]
        small -= small.mean()
        for axis in (small, small.T):
            energy = np.einsum("ij,ij->i", axis, axis).cumsum()
            for lag in range(4, 36):
                overlap = np.einsum("ij,ij->", axis[:-lag], axis[lag:])
                if 2 * overlap > 0.90 * (energy[-lag - 1] + energy[-1] - energy[lag - 1]):
                    break
            else:
                return False
        return True

    def _detail_veto(self, query: VisualImage) -> str | None:
        """Check only likely full matches for local edits hidden by the coarse score."""
        a, b = self.content, query.content
        size = tuple(min(x, y) for x, y in zip(a.size, b.size, strict=True))
        cells = tuple(n // 2 for n in size)
        x, y = (im.resize(cells, Image.Resampling.BOX).convert("YCbCr") for im in (a, b))
        difference = ImageChops.difference(x, y)
        (_, peak), (_, cb), (_, cr) = difference.getextrema()
        if max(cb, cr) >= 64:
            return "colour"
        # Local label changes affect very few cells. The first 256 histogram bins are luminance.
        if peak >= 24 and sum(difference.histogram()[peak // 8:256]) < cells[0] * cells[1] / 100:
            return "concentrated"
        x, y = (np.asarray(im.convert("L").resize(size, Image.Resampling.BILINEAR), dtype=np.int16) for im in (a, b))
        if max(_unexplained(x, y), _unexplained(y, x)) >= 96:
            return "new_detail"
        return "isolated_change" if _isolated_change(x, y) else None

    def _consistent(self, query: VisualImage) -> bool:
        """Reject changed labels or colors even when the tiny gray renditions correlate."""
        a, b = self.content, query.content
        ratio = (a.width * b.height) / (a.height * b.width)
        if not 0.95 <= ratio <= 1.05:
            return False
        size = tuple(min(x, y, 256) // 8 * 8 for x, y in zip(a.size, b.size, strict=True))
        x, y = (np.asarray(im.resize(size, Image.Resampling.BILINEAR), dtype=np.int16) for im in (a, b))
        delta = np.abs(x - y).mean(axis=2)
        blocks = delta.reshape(size[1] // 8, 8, size[0] // 8, 8).mean(axis=(1, 3))
        return bool(delta.mean() <= 9 and blocks.max() <= 42)

    def compare(self, query: VisualImage) -> VisualMatch:
        empty = (0.0, 0.0, 0.0, 0.0)
        if not query.informative or not self.informative:
            return VisualMatch(0.0, 0.0, empty, False, False)
        whole = min(1.0, float(self.whole @ query.whole))
        consistent = whole >= 0.97 and self._consistent(query)
        (height, width), spectrum, sums, squares = self._candidate
        qw, qh = query.size
        scale = min(width / qw, height / qh)
        best, window, distinctive = 0.0, empty, False
        previous = None
        for step in range(10, 21):
            w, h = round(qw * scale * step / 20), round(qh * scale * step / 20)
            if min(w, h) < 9 or w * h < 0.24 * width * height or previous == (w, h):
                continue
            previous = (w, h)
            if (w, h) not in query.patterns:
                query.patterns[w, h] = _normalized(query.gray, (w, h))
            # Only fully contained windows are valid. Compute variance with two integral
            # images and the numerator via correlation, without expanding a sliding-window tensor.
            variance = _windows(squares, h, w) - _windows(sums, h, w) ** 2 / (h * w)
            template = np.fft.rfft2(query.patterns[w, h], s=(height, width), axes=(0, 1))
            corr = np.fft.irfft2(spectrum * template.conj(), s=(height, width), axes=(0, 1))
            corr = corr[:height - h + 1, :width - w + 1] / np.sqrt(np.maximum(variance, 1e-6))
            y, x = np.unravel_index(corr.argmax(), corr.shape)
            peak = min(1.0, float(corr[y, x]))
            if peak > best:
                best = peak
                window = (int(x) / width, int(y) / height, w / width, h / height)
                rows, cols = np.ogrid[:corr.shape[0], :corr.shape[1]]
                other = (abs(rows - y) >= h / 3) | (abs(cols - x) >= w / 3)
                distinctive = bool(peak - corr[other].max(initial=0) >= 0.08)
        match = VisualMatch(whole, best, window, consistent, distinctive)
        if match.proposed_kind == "similar":
            return match
        if query._periodic:
            return replace(match, veto="periodic")
        if consistent:
            return replace(match, veto=self._detail_veto(query))
        return match
