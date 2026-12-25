"""write_wcs_to_file on a copy of a real frame: exactly one WCS description afterwards
(issue #15), and the written cards reproduce the solution, linear and SIP."""
import unittest

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS

from _support import TempDir, frame_by_number, need
from solve import write_wcs_to_file

STALE = {"PC1_1": 1.0, "PC1_2": 0.0, "PC2_1": 0.0, "PC2_2": 1.0, "CDELT1": 1e-4, "PV1_1": 0.0,
         "A_ORDER": 2, "A_2_0": 1e-6, "A_1_1": 2e-6, "B_ORDER": 2, "B_0_2": 3e-6,
         "AP_ORDER": 3, "AP_3_0": 1e-9, "LONPOLE": 180.0}


def grid(w, h):
    x, y = np.meshgrid(np.linspace(0, w - 1, 9), np.linspace(0, h - 1, 7))
    return x.ravel(), y.ravel()


@need("STARFIX_TEST_M15")
class WriteWcs(unittest.TestCase):
    def _roundtrip(self, keep_sip):
        src = frame_by_number("STARFIX_TEST_M15", "0030")
        ref = WCS(fits.getheader(src))  # the frame's existing SIP solution
        if not keep_sip:
            ref.sip = None
        with TempDir() as t:
            f = t.copy(src, "w.fits")
            with fits.open(f, mode="update") as h:          # a messy previous solution
                for k, v in STALE.items():
                    h[0].header[k] = v
            write_wcs_to_file(f, ref)
            hdr = fits.getheader(f)
        return ref, hdr

    def test_linear_replaces_everything(self):
        ref, hdr = self._roundtrip(keep_sip=False)
        self.assertEqual(hdr["CTYPE1"], "RA---TAN")
        for k in ("PC1_1", "PC2_2", "PV1_1", "A_ORDER", "A_2_0", "B_0_2", "AP_3_0", "LONPOLE"):
            self.assertNotIn(k, hdr, k)
        self.assertEqual(list(hdr.keys()).count("CD1_1"), 1)
        self.assertIs(hdr["PLTSOLVD"], True)
        w = WCS(hdr)
        x, y = grid(hdr["NAXIS1"], hdr["NAXIS2"])
        self.assertLess(ref.pixel_to_world(x, y).separation(w.pixel_to_world(x, y)).arcsec.max(), 1e-3)

    def test_sip_written_and_read_back(self):
        ref, hdr = self._roundtrip(keep_sip=True)
        self.assertEqual(hdr["CTYPE1"], "RA---TAN-SIP")
        self.assertNotIn("PC1_1", hdr)
        self.assertEqual(hdr["A_ORDER"], ref.sip.a_order)
        w = WCS(hdr)
        x, y = grid(hdr["NAXIS1"], hdr["NAXIS2"])
        self.assertLess(ref.pixel_to_world(x, y).separation(w.pixel_to_world(x, y)).arcsec.max(), 1e-3)


if __name__ == "__main__":
    unittest.main()
