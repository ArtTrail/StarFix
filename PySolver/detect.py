"""Star detection on a FITS light frame via photutils DAOStarFinder."""
import numpy as np
from astropy.stats import sigma_clipped_stats
from photutils.detection import DAOStarFinder


_STATS_MAX_SAMPLE_PIXELS = 1_000_000


def background_stats(data: np.ndarray):
    """Sigma-clipped (mean, median, std) of the image background.

    Frames over ~1 MP are sampled on a regular every-Nth-pixel grid instead of clipping every
    pixel. Measured 2026-12-18 on a real 5496x3672 C11 frame: full-frame 1.99s vs 0.12s on a
    1-in-16 sample, std 20.57 vs 20.60 (0.15%), median 59.29 vs 59.77 — negligible against
    a 6-sigma (~123 ADU) detection threshold. Frames at or under ~1 MP (MObs is 0.33 MP) use
    every pixel, exactly as before.
    """
    stride = int(np.ceil(np.sqrt(data.size / _STATS_MAX_SAMPLE_PIXELS)))
    sample = data[::stride, ::stride] if stride > 1 else data
    return sigma_clipped_stats(sample, sigma=3.0)


def detect_stars(data: np.ndarray, fwhm: float = 3.0, threshold_sigma: float = 5.0, stats=None):
    """Detect stars in a 2D image array.

    `stats` is an optional precomputed background_stats(data) result — solve() computes it
    once and reuses it for every FWHM candidate, since it doesn't depend on the FWHM.

    Returns a list of (x, y, flux) tuples, sorted brightest first.
    """
    mean, median, std = stats if stats is not None else background_stats(data)
    finder = DAOStarFinder(fwhm=fwhm, threshold=threshold_sigma * std)
    sources = finder(data - median)
    if sources is None:
        return []

    sources.sort("flux")
    sources.reverse()
    return [(float(row["xcentroid"]), float(row["ycentroid"]), float(row["flux"])) for row in sources]
