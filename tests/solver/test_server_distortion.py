"""SIP decisions through the real `solve.py --server` path, on real frames."""
import os
import unittest

import numpy as np
from astropy.io import fits

from _support import TempDir, frames, need, run_server, frame_by_number

WCS_PREFIXES = ("CD", "PC", "CRPIX", "CRVAL", "CTYPE", "CUNIT", "CDELT", "CROTA", "A_", "B_",
                "AP_", "BP_", "PLTSOLVD", "WCSAXES", "RADESYS")


def write_center_crop(src, dst, size):
    """A size x size crop of a real frame's centre, with its WCS removed. Its header RA/DEC
    still point at the field, so it solves; with fewer than 25 matched stars fit_distortion
    can't fit SIP, so it is decided linear (order 0) every time."""
    with fits.open(src) as h:
        data, hdr = h[0].data, h[0].header.copy()
    ny, nx = data.shape
    cut = data[ny // 2 - size // 2: ny // 2 + size // 2, nx // 2 - size // 2: nx // 2 + size // 2]
    for k in list(hdr.keys()):
        if k.startswith(WCS_PREFIXES):
            del hdr[k]
    fits.PrimaryHDU(cut, hdr).writeto(dst)
    return dst


def order(r):
    return r["summary"]["distortion_order"]


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655", "STARFIX_TEST_M15")
class DistortionDecisions(unittest.TestCase):
    """Frames used: 800 px centre crops of M 15 (120-189 matched stars over a patch too small to
    show distortion, so a real "linear" decision every time); 1300 px crops of HD 260655 (11-14
    matched, too few to fit distortion: no decision); full frames, which take SIP order 3."""

    def m15_crops(self, t, numbers=("0030", "0031")):
        return [write_center_crop(frame_by_number("STARFIX_TEST_M15", n),
                                  os.path.join(t.path, f"m15crop_{n}.fits"), 800) for n in numbers]

    def test_linear_history_of_one_field_does_not_reach_the_next(self):
        """Two linear M 15 frames, then a frame of another target in the same server process (a
        batch of two folders, or the GUI's warm server). Before the 2026-12-25 fix the M 15
        'linear' decision was carried into it and it was fitted linear."""
        hd = frames("STARFIX_TEST_HD260655")
        with TempDir() as t:
            reqs = self.m15_crops(t) + [t.copy(hd[7], "hd_7.fits")]
            r = run_server([{"file": f, "radius": 0.5} for f in reqs], sip=True)
            alone = run_server([{"file": t.copy(hd[7], "hd_7b.fits"), "radius": 0.5}], sip=True)[0]
        self.assertTrue(all(x["ok"] for x in r) and alone["ok"], (r, alone))
        self.assertEqual([order(x) for x in r[:2]], [0, 0], "setup: the M 15 crops should be linear")
        self.assertGreater(order(alone), 0, "setup: HD 260655 frame 7 should take SIP on its own")
        self.assertGreater(order(r[2]), 0)

    def test_same_field_still_skips_after_two_linear(self):
        """The shortcut must survive the fixes: within one field, after two linear frames the
        next full frame skips the check and is fitted linear, though on its own it takes SIP."""
        full = frame_by_number("STARFIX_TEST_M15", "0032")
        with TempDir() as t:
            r = run_server([{"file": f, "radius": 0.5} for f in self.m15_crops(t) + [t.copy(full, "m15_0032.fits")]],
                           sip=True)
            alone = run_server([{"file": t.copy(full, "m15_0032b.fits"), "radius": 0.5}], sip=True)[0]
        self.assertTrue(all(x["ok"] for x in r) and alone["ok"], (r, alone))
        self.assertGreater(order(alone), 0, "setup: M 15 frame 0032 should take SIP on its own")
        self.assertEqual([order(x) for x in r], [0, 0, 0])

    def test_frames_with_too_few_stars_decide_nothing(self):
        """Code review 2026-12-25: a frame with fewer than 25 matched stars (thin cloud) gets no
        distortion because it can't fit one, and that was recorded as 'linear'. Two such frames
        in a row switched SIP off for the following frames of a field that needs it."""
        hd = frames("STARFIX_TEST_HD260655")
        with TempDir() as t:
            reqs = [t.copy(hd[1], "hd_1.fits"),
                    write_center_crop(hd[2], os.path.join(t.path, "hd_2crop.fits"), 1300),
                    write_center_crop(hd[3], os.path.join(t.path, "hd_3crop.fits"), 1300),
                    t.copy(hd[4], "hd_4.fits")]
            r = run_server([{"file": f, "radius": 0.5} for f in reqs], sip=True)
        self.assertTrue(all(x["ok"] for x in r), r)
        self.assertTrue(all(x["num_matched"] < 25 for x in r[1:3]), "setup: the crops should have < 25 stars")
        self.assertGreater(order(r[0]), 0)
        self.assertGreater(order(r[3]), 0)


    def test_one_weak_frame_does_not_switch_sip_off(self):
        """The 2026-12-24 case: a weak first frame decided linear, and with that single linear
        decision carried forward the next 19 frames of the worker were fitted linear. Found on
        HD 260655 frame 0000 (52 matched); since 2026-12-27 that frame gets order 3 (0.45" from
        Gaia instead of 0.72"). A V1298 Tau frame (26 stars) was tried next, but its match comes
        from a race and gave 21 stars in one run of 2026-12-27; an M 15 crop is linear every
        time."""
        full = frame_by_number("STARFIX_TEST_M15", "0032")
        with TempDir() as t:
            r = run_server([{"file": f, "radius": 0.5}
                            for f in self.m15_crops(t, ("0030",)) + [t.copy(full, "m15_0032.fits")]], sip=True)
        self.assertTrue(all(x["ok"] for x in r), r)
        self.assertEqual(order(r[0]), 0, "setup: the M 15 crop should be linear")
        self.assertGreaterEqual(r[0]["num_matched"], 25, "setup: the crop should make a decision")
        self.assertGreater(order(r[1]), 0)


if __name__ == "__main__":
    unittest.main()
