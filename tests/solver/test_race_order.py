"""Order of match attempts in find_transform_race_interleaved (code review 2026-12-25).

The executor runs attempts in submission order. Queued per FWHM, the less likely parity's
attempts (up to 60 s each on a dense field) sat ahead of the next FWHM's likely-parity ones,
so with one or two race slots a normal frame needing its second FWHM could run out of budget.
Real star lists from an M 15 frame; each attempt is recorded and fails at once."""
import unittest

import numpy as np

import _support
from _support import frame_by_number, need
import solve


@need("STARFIX_TEST_M15")
class AttemptOrder(unittest.TestCase):
    def order(self, mirrored_first):
        from astropy.io import fits
        import detect
        data = fits.getdata(frame_by_number("STARFIX_TEST_M15", "0030")).astype(np.float32)
        lists = {}
        for fwhm in (5.8, 7.6):
            stars = detect.detect_stars(data, fwhm=fwhm, threshold_sigma=6.0)
            lists[fwhm] = (stars, np.array([(x, y) for x, y, _ in stars]))
        seen = []
        real = solve._run_one_race_attempt

        def record(item, *args, **kw):
            seen.append(item[3])
            raise RuntimeError("recorded")
        solve._run_one_race_attempt = record
        try:
            with self.assertRaises(RuntimeError):
                solve.find_transform_race_interleaved(
                    list(lists), lambda f: lists[f], [60, 120], lists[5.8][1][:120],
                    max_workers=1, mirrored_first=mirrored_first)
        finally:
            solve._run_one_race_attempt = real
        return seen

    def check(self, mirrored_first):
        seen = self.order(mirrored_first)
        self.assertEqual(len(seen), 8)
        likely = [s[2] == mirrored_first for s in seen]
        self.assertEqual(likely, [True] * 4 + [False] * 4, seen)

    def test_as_is_attempts_of_every_fwhm_first(self):
        self.check(False)

    def test_mirrored_attempts_of_every_fwhm_first(self):
        self.check(True)


if __name__ == "__main__":
    unittest.main()
