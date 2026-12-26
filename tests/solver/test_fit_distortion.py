"""fit_distortion with a batch hint, on star positions from a real frame's SIP solution."""
import unittest

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from astropy.wcs.utils import fit_wcs_from_points

from _support import frame_by_number, need
from solve import fit_distortion


@need("STARFIX_TEST_M15")
class HintedFit(unittest.TestCase):
    def test_hint_order_is_not_a_ceiling(self):
        """Code review 2026-12-25: a hint of order 2 (from a frame with only 25-59 stars) capped
        the following frames at order 2 even with hundreds of stars. The M 15 frame's real
        solution is order 3; 120 stars through it must fit order 3 with a hint of 2."""
        h = fits.getheader(frame_by_number("STARFIX_TEST_M15", "0030"))
        true = WCS(h)
        self.assertEqual(true.sip.a_order, 3, "setup: the frame's solution should be SIP order 3")
        rng = np.random.default_rng(1)
        xy = np.column_stack([rng.uniform(0, h["NAXIS1"] - 1, 120), rng.uniform(0, h["NAXIS2"] - 1, 120)])
        world = true.pixel_to_world(xy[:, 0], xy[:, 1])
        linear = fit_wcs_from_points((xy[:, 0], xy[:, 1]), world)
        _, _, degree = fit_distortion(linear, world, xy, h["NAXIS1"], h["NAXIS2"], order_hint=2)
        self.assertEqual(degree, 3)

    def test_no_order_3_from_noise_above_the_hint(self):
        """Code review 2026-12-25: with a hint the fit was checked only on the stars it was
        fitted to, and order 3's 14 extra coefficients lower 60-80 stars' residuals ~5% from
        noise alone. Stars through the frame's LINEAR solution plus 1.3 px of centroid noise
        (the HD 260655 frames' linear RMS) have no distortion to find."""
        h = fits.getheader(frame_by_number("STARFIX_TEST_M15", "0030"))
        flat = WCS(h)
        flat.sip = None
        flat.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        degrees = []
        for seed in range(10):
            rng = np.random.default_rng(seed)
            xy = np.column_stack([rng.uniform(0, h["NAXIS1"] - 1, 62), rng.uniform(0, h["NAXIS2"] - 1, 62)])
            world = flat.pixel_to_world(xy[:, 0], xy[:, 1])
            noisy = xy + rng.normal(0, 1.3 / np.sqrt(2), xy.shape)
            linear = fit_wcs_from_points((noisy[:, 0], noisy[:, 1]), world)
            degrees.append(fit_distortion(linear, world, noisy, h["NAXIS1"], h["NAXIS2"], order_hint=2)[2])
        self.assertNotIn(3, degrees)


if __name__ == "__main__":
    unittest.main()
