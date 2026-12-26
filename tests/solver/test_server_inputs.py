"""Header values the solver must cope with, through the real `solve.py --server` path."""
import re
import unittest

import numpy as np
from astropy.coordinates import Angle
from astropy.io import fits

from _support import TempDir, frame_by_number, frames, need, run_server


def set_cards(path, **cards):
    with fits.open(path, mode="update") as h:
        for k, v in cards.items():
            if v is None:
                h[0].header.remove(k, ignore_missing=True)
            else:
                h[0].header[k] = v


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655")
class HeaderInputs(unittest.TestCase):
    def test_unreadable_date_does_not_fail_the_solve(self):
        """FITS Standard 4.0 4.4.2.1 allows the old 'DD/MM/YY' date; astropy's Time rejects it
        and that failed the whole solve. It now only skips the proper-motion correction."""
        with TempDir() as t:
            f = t.copy(frames("STARFIX_TEST_HD260655")[3], "old_date.fits")
            set_cards(f, **{"DATE-OBS": "16/12/26", "UT-OBS": None})
            r = run_server([{"file": f, "radius": 0.5}])[0]
        self.assertTrue(r["ok"], r)

    def test_sexagesimal_ra_dec_header(self):
        """A header RA/DEC written as '06 38 42.31' / '+02 14 05.5' (no ra/dec in the request:
        the solver reads the header itself). float() of such a string used to raise."""
        with TempDir() as t:
            f = t.copy(frames("STARFIX_TEST_HD260655")[3], "sexa.fits")
            h = fits.getheader(f)
            ra_deg, dec_deg = float(h["RA"]), float(h["DEC"])
            set_cards(f, RA=Angle(ra_deg, "deg").to_string(unit="hourangle", sep=" ", precision=2, pad=True),
                      DEC=Angle(dec_deg, "deg").to_string(unit="deg", sep=" ", precision=1, alwayssign=True, pad=True))
            r = run_server([{"file": f, "radius": 0.5}])[0]
        self.assertTrue(r["ok"], r)
        s = r["summary"]
        self.assertLess(abs(s["center_dec_deg"] - dec_deg), 0.3)
        self.assertLess(abs((s["center_ra_deg"] - ra_deg) * np.cos(np.radians(dec_deg))), 0.3)


@need("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655", "STARFIX_TEST_M15")
class RaceWidth(unittest.TestCase):
    def test_race_workers_applies_to_one_request(self):
        """BatchSolveService starts every session at its share of the CPU budget and gives
        only the shared first frame the whole budget (race_workers). The next full solve in
        the same process must go back to the process's own width. Two different fields, so
        both are full solves."""
        with TempDir() as t:
            a = t.copy(frames("STARFIX_TEST_HD260655")[3], "a.fits")
            b = t.copy(frame_by_number("STARFIX_TEST_M15", "0030"), "b.fits")
            r, err = run_server([{"file": a, "radius": 0.5, "race_workers": 4}, {"file": b, "radius": 0.5}],
                                env_extra={"STARFIX_RACE_MAX_WORKERS": "1"}, with_stderr=True)
        self.assertTrue(all(x["ok"] for x in r), r)
        self.assertEqual(re.findall(r"\[race\] (\d+) workers", err), ["4", "1"])


if __name__ == "__main__":
    unittest.main()
