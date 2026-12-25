"""Meridian flip: a worker seeded with the pre-flip solution must not return a wrong WCS
(commit 56089bc). Through the real `solve.py --server` path with the batch's seed request."""
import unittest

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS

from _support import TempDir, frame_by_number, need, run_server

SEED_KEYS = ("rotation_deg", "parity", "center_ra_deg", "center_dec_deg", "pixel_scale_arcsec")


def reference_center(path):
    """Image centre from the frame's own existing full-solve WCS (independent of the seed)."""
    h = fits.getheader(path)
    c = WCS(h).pixel_to_world(h["NAXIS1"] / 2 - 0.5, h["NAXIS2"] / 2 - 0.5)
    return c.ra.deg, c.dec.deg


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_M15")
class MeridianFlip(unittest.TestCase):
    # With the old 5.0 px gate these three post-flip frames came back "OK" with the pre-flip
    # rotation, 9-32 arcsec off (measured 2026-12-25: 0010 135 matched 4.94 px, 0030 106 / 4.77,
    # 0060 61 / 4.70). Frame 0000 is West of the pier, the others East.
    POST_FLIP = ("0010", "0030", "0060")

    def test_pre_flip_seed_is_rejected(self):
        with TempDir() as t:
            first = t.copy(frame_by_number("STARFIX_TEST_M15", "0000"), "f0000.fits")
            s0 = run_server([{"file": first, "radius": 0.5}])[0]
            self.assertTrue(s0["ok"], s0)
            seed = {k: s0["summary"][k] for k in SEED_KEYS}
            for n in self.POST_FLIP:
                src = frame_by_number("STARFIX_TEST_M15", n)
                with self.subTest(frame=n):
                    r = run_server([{"file": t.copy(src, f"f{n}.fits"), "radius": 0.5, "seed": seed}])[0]
                    self.assertTrue(r["ok"], r)
                    ra, dec = reference_center(src)
                    s = r["summary"]
                    off = np.hypot((s["center_ra_deg"] - ra) * np.cos(np.radians(dec)),
                                   s["center_dec_deg"] - dec) * 3600
                    self.assertLess(off, 2.0, f"centre {off:.1f} arcsec from the reference")


if __name__ == "__main__":
    unittest.main()
