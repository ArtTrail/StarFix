"""SIP fixes of 2026-12-27, on real frames from the C11 at 1925 mm, where a linear fit is ~11 px
off in the frame corners:

  A. track and seeded solves start from the previous frame's distortion (solve.py, note above
     _sip_model), and a batch's other workers get the first frame's through the seed;
  B. the distortion fit tries order 3 from 30 matched stars, and a worker never carries "linear"
     for a field it has found distortion in (_distortion_hint field_has_distortion);
  C. a full-solve match from fewer than 8 stars is refused (FULL_SOLVE_MIN_STARS).

Data (copies of real NINA lights; their headers hold the solutions StarFix 2.0.0 wrote before
these fixes, which the solver replaces):
  STARFIX_TEST_V1298   V1298 Tau 2026-12-20 SR, 36 frames 0047-0082 *.fits.fz (GZIP_2), 93 s
  STARFIX_TEST_HATP11  HAT-P-11 b 2025-09-07 SR: frames 0000, 0520-0535, 0604-0615, 7.5 s
"""
import glob
import json
import os
import unittest

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS

from _support import TempDir, env_dir, need, run_server
from astropy.wcs.utils import fit_wcs_from_points
from solve import (_distort, _seed_hints, _sip_model, _sip_model_from_json, _undistort, _update_carry,
                   compute_solution_summary, fit_distortion)


def _frames(env, pattern):
    return sorted(glob.glob(os.path.join(env_dir(env), pattern)))


def _hatp11(number):
    return [f for f in _frames("STARFIX_TEST_HATP11", "*.fits") if f"_{number}_" in os.path.basename(f)][0]


def _req(path, **extra):
    return dict({"file": path, "ra": None, "dec": None, "radius": 0.5}, **extra)


@need("STARFIX_TEST_HATP11")
class SipModel(unittest.TestCase):
    def test_matches_astropy_on_a_real_header(self):
        """The model's own SIP evaluation must agree with astropy's (wcslib) on a SIP header
        StarFix wrote: the linear part at the undistorted position gives the same sky position
        as the full WCS at the raw one. Read from the file, through JSON as a seed travels."""
        h = fits.getheader(_hatp11("0000"))
        full = WCS(h)
        self.assertEqual(full.sip.a_order, 3, "setup: frame 0000's header should hold SIP order 3")
        model = _sip_model_from_json(json.loads(json.dumps(_sip_model(full, h["NAXIS1"], h["NAXIS2"]))),
                                     h["NAXIS1"], h["NAXIS2"])
        self.assertIsNotNone(model)
        linear = full.deepcopy()
        linear.sip = None
        linear.wcs.ctype = ["RA---TAN", "DEC--TAN"]
        gx, gy = np.meshgrid(np.linspace(0, h["NAXIS1"] - 1, 12), np.linspace(0, h["NAXIS2"] - 1, 9))
        raw = np.column_stack([gx.ravel(), gy.ravel()])
        want = full.pixel_to_world(raw[:, 0], raw[:, 1])
        u = _undistort(model, raw)
        got = linear.pixel_to_world(u[:, 0], u[:, 1])
        self.assertLess(want.separation(got).arcsec.max(), 0.01)
        # and back: the inverse terms return the raw position, to their own fit accuracy
        # (_fit_sip_inverse, a least-squares grid fit: 0.065 px at worst on this header)
        self.assertLess(np.abs(_distort(model, u) - raw).max(), 0.1)
        # the corners really are distorted, or this test would show nothing
        self.assertGreater(np.abs(u - raw).max(), 5.0)

    def test_malformed_seed_is_ignored(self):
        n = [100, 80]
        good = {"naxis": n, "crpix": [1, 2], "a": [[2, 0, 1e-6]], "b": [[0, 2, 1.0e-6]],
                "ap": [[1, 0, 1.0e-6]], "bp": [[0, 1, 1.0e-6]]}
        self.assertIsNotNone(_sip_model_from_json(good, *n), "setup: a well-formed model is read")
        for bad in (None, {}, dict(good, crpix=[1]), dict(good, crpix="x"), dict(good, a=[]),
                    dict(good, a=[[2, 0, "nan"]]), dict(good, b=[[12, 0, 1.0]]), dict(good, naxis=None)):
            self.assertIsNone(_sip_model_from_json(bad, *n), bad)

    def test_model_of_another_frame_size_is_ignored(self):
        """A frame of the same field with another size (binning, a crop) has another pixel grid:
        the full frame's terms would move its stars to wrong places. Found 2026-12-27 when a
        1300 px crop of HD 260655, seeded with the full frame's terms, failed to solve."""
        n = [100, 80]
        good = {"naxis": n, "crpix": [1, 2], "a": [[2, 0, 1e-6]], "b": [[0, 2, 1.0e-6]],
                "ap": [[1, 0, 1.0e-6]], "bp": [[0, 1, 1.0e-6]]}
        self.assertIsNone(_sip_model_from_json(good, 50, 40))
        self.assertIsNone(_sip_model_from_json(good, 80, 100))

    def test_order_3_needs_stars_across_the_frame(self):
        """Code review 2026-12-27: from 30-59 stars bunched in part of the frame, order 3 can win
        the cross-validation (which holds back stars from the same area) and run off in the empty
        corners. Real C11 distortion (frame 0000's order-3 terms, ~11 px at the corners), 40 stars
        with 0.5 px of noise: spread over the frame they get order 3; inside its central 60% x
        60% (36% of the frame) they don't."""
        h = fits.getheader(_hatp11("0000"))
        full = WCS(h)
        nx, ny = h["NAXIS1"], h["NAXIS2"]
        rng = np.random.default_rng(1)

        def order_for(x0, x1, y0, y1):
            xy = np.column_stack([rng.uniform(x0, x1, 40), rng.uniform(y0, y1, 40)])
            world = full.pixel_to_world(xy[:, 0], xy[:, 1])
            meas = xy + rng.normal(0, 0.5, xy.shape)
            lin = fit_wcs_from_points((meas[:, 0], meas[:, 1]), world)
            return fit_distortion(lin, world, meas, nx, ny)[2]
        self.assertEqual(order_for(0, nx - 1, 0, ny - 1), 3, "setup: spread stars should get order 3")
        self.assertLess(order_for(0.2 * nx, 0.8 * nx, 0.2 * ny, 0.8 * ny), 3)


@need("STARFIX_TEST_HATP11")
class CarryState(unittest.TestCase):
    """run_server's carried distortion, on real solution summaries: HAT-P-11 frame 0000's order-3
    solution as StarFix wrote it, and linear frames as measured 2026-12-27 on V1298 Tau SR (scale
    0.27-0.62% below the SIP frames' linear part)."""

    def setUp(self):
        h = fits.getheader(_hatp11("0000"))
        self.sip3 = compute_solution_summary(WCS(h), h, h["NAXIS1"], h["NAXIS2"], 1.0)
        self.assertEqual(self.sip3["sip"]["naxis"], [h["NAXIS1"], h["NAXIS2"]], "setup")

    def linear(self, scale_factor=1 - 0.0062, turn=0.0):
        return dict(self.sip3, sip=None, pixel_scale_arcsec=self.sip3["pixel_scale_arcsec"] * scale_factor,
                    rotation_deg=(self.sip3["rotation_deg"] + turn + 180.0) % 360.0 - 180.0)

    def test_seed_after_a_linear_frame_uses_the_terms_own_scale(self):
        """Code review 2026-12-27: the stars are paired with the carried distortion removed, so the
        seed's scale must be that of the solution the terms came from, not a later linear frame's
        (0.62% off on V1298 0069; the seeded gate allows 0.5%)."""
        carry = _update_carry(None, self.sip3, True)
        lin = self.linear()
        carry = _update_carry(carry, lin, True)
        self.assertIsNotNone(carry, "a linear frame keeps the terms")
        scale, rot = _seed_hints(carry, lin["pixel_scale_arcsec"], lin["rotation_deg"])
        self.assertEqual(scale, self.sip3["pixel_scale_arcsec"])
        # the rotation follows the last frame (a slowly turning field; the gates allow 0.5 deg)
        self.assertEqual(_seed_hints(carry, 1.5, self.sip3["rotation_deg"] + 0.4)[1], self.sip3["rotation_deg"] + 0.4)
        self.assertEqual(_seed_hints(None, 1.5, 20.0), (1.5, 20.0))

    def test_meridian_flip_drops_the_terms(self):
        """After a flip the field is turned 180 deg: the terms no longer fit the pixel grid, and the
        seed must come from the new frame."""
        carry = _update_carry(_update_carry(None, self.sip3, True), self.linear(1.0, 180.0), True)
        self.assertIsNone(carry)
        self.assertIsNotNone(_update_carry(_update_carry(None, self.sip3, True), self.linear(1.0, 0.1), True))

    def test_another_size_or_scale_drops_the_terms(self):
        """Code review 2026-12-27: a binned frame of the same target, decided linear, kept the full
        frame's terms and scale, and every later binned frame was seeded at half its scale."""
        carry = _update_carry(None, self.sip3, True)
        binned = dict(self.linear(2.0), naxis1=self.sip3["naxis1"] // 2, naxis2=self.sip3["naxis2"] // 2)
        self.assertIsNone(_update_carry(carry, binned, True))
        self.assertIsNone(_update_carry(carry, self.linear(1.03), True), "a reducer: same size, 3% scale")
        self.assertIsNone(_update_carry(carry, dict(self.linear(1.0), naxis1=1300, naxis2=1300), True),
                          "a crop: same scale, another size")
        self.assertIsNotNone(_update_carry(carry, self.linear(1 - 0.0062), True))

    def test_lower_order_does_not_replace_but_another_size_does(self):
        carry = _update_carry(None, self.sip3, True)
        order2 = dict(self.sip3, sip=dict(self.sip3["sip"], a=[[2, 0, 1e-7]], b=[[0, 2, 1e-7]]))
        self.assertIs(_update_carry(carry, order2, True)["sip"], self.sip3["sip"])
        other = dict(order2, sip=dict(order2["sip"], naxis=[1300, 1300]))
        self.assertIs(_update_carry(carry, other, True)["sip"], other["sip"])
        self.assertIsNone(_update_carry(carry, self.linear(1.0), False), "another field starts afresh")


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_V1298")
class V1298Batch(unittest.TestCase):
    def test_one_worker_keeps_distortion(self):
        """All 36 frames through one solver process, in order. Before the fixes: 14 SIP frames
        (1 order 3), the rest linear at 0.63-1.06" from Gaia; frames 0071/0072 from 11 and 7
        stars. After them (2026-12-27): 33 order 3; 0047 (the first, 26 stars) and two frames
        the cross-validation refused stay linear."""
        with TempDir() as t:
            files = [t.copy(f, os.path.basename(f)) for f in _frames("STARFIX_TEST_V1298", "*.fits.fz")]
            self.assertEqual(len(files), 36, "setup: 36 frames 0047-0082")
            res = run_server([_req(f) for f in files], sip=True)
        self.assertTrue(all(r["ok"] for r in res), [r.get("error") for r in res if not r["ok"]])
        orders = [r["summary"]["distortion_order"] for r in res]
        self.assertGreaterEqual(sum(o > 0 for o in orders), SIP_FRAMES_MIN, orders)
        self.assertGreaterEqual(sum(o == 3 for o in orders), ORDER3_FRAMES_MIN, orders)
        self.assertGreaterEqual(min(r["num_matched"] for r in res), 20, [r["num_matched"] for r in res])


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HATP11")
class HatP11Seed(unittest.TestCase):
    def test_workers_first_frame_starts_from_the_field_distortion(self):
        """Like BatchSolveService: frame 0000 solved first, its summary seeds another worker
        whose first frame is 0526. In the 2026-12-26 batch 0526 came out linear (44/51 stars,
        0.58" from Gaia; order 3 gives 0.14"). Order 3 here comes from fix B (44 stars); the
        flag shows the seed's SIP terms reached the solve (fix A)."""
        with TempDir() as t:
            first = run_server([_req(t.copy(_hatp11("0000"), "f0000.fits"))], sip=True)[0]
            self.assertTrue(first["ok"], first.get("error"))
            self.assertEqual(first["summary"]["distortion_order"], 3)
            self.assertIsNotNone(first["summary"]["sip"])
            r = run_server([_req(t.copy(_hatp11("0526"), "f0526.fits"), seed=first["summary"])], sip=True)[0]
        self.assertTrue(r["ok"], r.get("error"))
        self.assertEqual(r["summary"]["distortion_order"], 3)
        self.assertTrue(r["distortion_model_used"])


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_V1298")
class V1298Seed(unittest.TestCase):
    def test_seed_distortion_keeps_workers_first_frames_at_order_3(self):
        """A worker's first frame seeded with the field's SIP terms. The terms are read from
        frame 0048's header, an order-3 solution StarFix wrote: on this field the batch's first
        frame solved alone comes out linear (25 stars), so the terms a batch passes on are
        those of a frame that had them. Measured 2026-12-27 on 9 frames: with them 9 order 3
        (33-52 stars), without them 6 linear from 18-25 stars."""
        src = {os.path.basename(f).split("_1x1_")[1][:4]: f for f in _frames("STARFIX_TEST_V1298", "*.fits.fz")}
        with fits.open(src["0048"]) as hd:
            terms = _sip_model(WCS(hd[1].header), hd[1].header["NAXIS1"], hd[1].header["NAXIS2"])
        self.assertIsNotNone(terms, "setup: frame 0048's header should hold SIP terms")
        with TempDir() as t:
            first = run_server([_req(t.copy(src["0048"], "f0048.fits.fz"))], sip=True)[0]
            self.assertTrue(first["ok"], first.get("error"))
            seed = dict(first["summary"], sip=terms)
            for n in ("0049", "0070", "0075"):
                r = run_server([_req(t.copy(src[n], f"f{n}.fits.fz"), seed=seed)], sip=True)[0]
                self.assertTrue(r["ok"], r.get("error"))
                self.assertTrue(r["distortion_model_used"], n)
                self.assertEqual(r["summary"]["distortion_order"], 3, (n, r["num_matched"]))


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HATP11")
class HatP11Sequence(unittest.TestCase):
    def test_carried_model_writes_no_unchecked_linear_fit(self):
        """All 29 frames through one solver process. Code review 2026-12-27: a solve paired with
        the carried distortion model passes its 3.5 px gate in distortion-free pixels; if the frame
        then gets no SIP terms, the linear fit written is refit on raw positions, and was not
        checked. Frame 0534 (smeared, 55 detected) was written that way at 4.02 px. Checked
        again, it goes on to a full solve: order 2 at 2.87 px, as before the carried model."""
        fs = _frames("STARFIX_TEST_HATP11", "*.fits")
        with TempDir() as t:
            r = run_server([_req(t.copy(f, os.path.basename(f))) for f in fs], sip=True)
        self.assertTrue(all(x["ok"] for x in r), [x.get("error") for x in r if not x["ok"]])
        for f, x in zip(fs, r):
            if x["distortion_model_used"] and x["summary"]["distortion_order"] == 0:
                self.assertLessEqual(x["rms_pixels"], 3.5, os.path.basename(f))
        self.assertGreaterEqual(sum(x["summary"]["distortion_order"] == 3 for x in r), 27)


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_V1298")
class FewStarMatch(unittest.TestCase):
    def test_no_solution_from_fewer_than_8_stars(self):
        """V1298 frame 0072 solved alone (no batch hints) was written from 7 stars, its scale
        0.9% off its neighbours (0.25535 vs 0.2576 "/px). Refused, the race goes on to a match
        with more stars (31 measured 2026-12-27); a failure would also pass this test."""
        src = [f for f in _frames("STARFIX_TEST_V1298", "*.fits.fz") if "_0072_" in f][0]
        with TempDir() as t:
            r = run_server([_req(t.copy(src, "f0072.fits.fz"))], sip=True)[0]
        if r["ok"]:
            self.assertGreaterEqual(r["num_matched"], 8)


# Measured 2026-12-27: 33 SIP frames, all order 3. With a fix taken out: 22 (A), 25 (B, two
# folds), 0 (B, order 3 only from 60 stars). A margin of 2-3 frames for run-to-run variation.
SIP_FRAMES_MIN = 31
ORDER3_FRAMES_MIN = 30

if __name__ == "__main__":
    unittest.main()
