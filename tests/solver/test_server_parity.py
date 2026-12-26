"""Mirror-image frames (opposite parity) solve, and a wrong match is not reported as solved.

astroalign fits rotation, scale and shift, never a reflection. Until 2026-12-25 a left-right
mirrored copy of a solvable frame failed (MObs: every match attempt ran to its 60 s timeout,
102 s in all) or came back "ok" with a wrong WCS (M 15 at radius 0.5: 94 px RMS). Frames from
software that stores rows top-down, or a train with a star diagonal, have the other parity.
Through the real `solve.py --server` path. The reference is the same server's solve of the
unmirrored copy (a header's own WCS isn't always one: an MObs header holds PC and CD matrices
from different software)."""
import glob
import os
import time
import unittest

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS

from _support import TempDir, env_dir, frame_by_number, need, run_server
import solve  # after _support, which puts PySolver on the path


def copies(src, folder):
    """The image as it is and mirrored left-right, every WCS keyword removed from both."""
    with fits.open(src) as h:
        data, header = h[0].data, h[0].header.copy()
    solve.remove_wcs_keywords(header)
    plain, mirror = os.path.join(folder, "plain.fits"), os.path.join(folder, "mirror.fits")
    fits.PrimaryHDU(data, header).writeto(plain)
    fits.PrimaryHDU(np.fliplr(data), header).writeto(mirror)
    return plain, mirror


def max_offset_arcsec(plain, mirror):
    """Largest sky distance, at the centre and near three corners, between the plain copy's
    solved WCS at pixel (x, y) and the mirrored copy's at (nx-1-x, y)."""
    ref, got = WCS(fits.getheader(plain)), WCS(fits.getheader(mirror))
    h = fits.getheader(mirror)
    nx, ny = h["NAXIS1"], h["NAXIS2"]
    xs = np.array([nx / 2, 0.1 * nx, 0.9 * nx, 0.1 * nx])
    ys = np.array([ny / 2, 0.1 * ny, 0.1 * ny, 0.9 * ny])
    return ref.pixel_to_world(xs, ys).separation(got.pixel_to_world(nx - 1 - xs, ys)).arcsec.max()


@need("STARFIX_GAIA_CATALOG_DIR")
class MirrorImage(unittest.TestCase):
    def check(self, src, limit_arcsec):
        with TempDir() as t:
            plain, mirror = copies(src, t.path)
            # Separate server processes: the mirror must solve without the plain copy's seed.
            p = run_server([{"file": plain, "radius": 0.5}])[0]
            r = run_server([{"file": mirror, "radius": 0.5}])[0]
            self.assertTrue(p["ok"], p)
            self.assertTrue(r["ok"], r)
            self.assertLess(r["rms_pixels"], solve.FULL_SOLVE_MAX_RMS_PX)
            self.assertNotEqual(p["summary"]["parity"], r["summary"]["parity"])
            off = max_offset_arcsec(plain, mirror)
            self.assertLess(off, limit_arcsec, f"{off:.1f} arcsec from the reference")

    @need("STARFIX_TEST_M15")
    def test_mirrored_m15(self):
        self.check(frame_by_number("STARFIX_TEST_M15", "0030"), 1.0)

    @need("STARFIX_TEST_M15")
    def test_wrong_match_is_a_failure(self):
        # Without the mirrored attempts the only matches astroalign finds on a mirrored frame
        # are chance ones. Measured 2026-12-25 over 8 runs: unrefined 103-11299 px, and refined
        # by refine_wcs to 4.75-5.64 px with 19-52 stars in about half the runs. Which one wins
        # varies, so five runs. Each must fail, not come back "ok" with that WCS in the file.
        with TempDir() as t:
            _, mirror = copies(frame_by_number("STARFIX_TEST_M15", "0030"), t.path)
            for run in range(5):
                r = run_server([{"file": mirror, "radius": 0.5}], env_extra={"STARFIX_MIRROR": "0"})[0]
                self.assertFalse(r["ok"], f"run {run}: wrong match reported as solved: "
                                          f"RMS {r.get('rms_pixels')}, {r.get('num_matched')} stars")
                self.assertNotIn("CTYPE1", fits.getheader(mirror))

    @need("STARFIX_TEST_M15")
    def test_batch_tries_the_previous_frames_parity_first(self):
        # A batch worker's first frame after the meridian flip drops to the full solve with one
        # race slot. Measured 2026-12-25 on mirrored M 15 copies: 39-49 s while the as-is
        # attempts failed first, 12 s with the previous frame's parity tried first.
        with TempDir() as t:
            seed_src, post_src = (frame_by_number("STARFIX_TEST_M15", n) for n in ("0000", "0030"))
            os.makedirs(os.path.join(t.path, "a")); os.makedirs(os.path.join(t.path, "b"))
            _, seed_frame = copies(seed_src, os.path.join(t.path, "a"))
            _, post_frame = copies(post_src, os.path.join(t.path, "b"))
            s0 = run_server([{"file": seed_frame, "radius": 0.5}])[0]
            self.assertTrue(s0["ok"], s0)
            seed = {k: s0["summary"][k] for k in
                    ("rotation_deg", "parity", "center_ra_deg", "center_dec_deg", "pixel_scale_arcsec")}
            start = time.time()
            r = run_server([{"file": post_frame, "radius": 0.5, "seed": seed, "race_workers": 1}])[0]
            took = time.time() - start
            self.assertTrue(r["ok"], r)
            self.assertLess(took, 25.0)

    @need("STARFIX_TEST_MOBS")
    def test_mirrored_mobs(self):
        src = sorted(glob.glob(os.path.join(env_dir("STARFIX_TEST_MOBS"), "HATP-32*.FITS")))[1]
        self.check(src, 2.0)  # 5.2 arcsec pixels


if __name__ == "__main__":
    unittest.main()
