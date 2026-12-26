"""write_wcs_to_file on a copy of a real frame: exactly one WCS description afterwards
(issue #15), and the written cards reproduce the solution, linear and SIP."""
import os
import unittest
from unittest import mock

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS

from _support import TempDir, frame_by_number, need
import solve
from solve import write_wcs_to_file


class Killed(BaseException):
    """Stands in for the process being killed (Cancel in Batch Solve) at that instant."""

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


    def _bare_copy(self, t, name):
        """A copy of the real M 15 frame without any WCS, written by astropy with minimal header
        padding, so writing a SIP solution (about 60 cards) has to grow the header: the path
        where the whole file is rewritten."""
        src = frame_by_number("STARFIX_TEST_M15", "0030")
        with fits.open(src) as h:
            data, hdr = h[0].data, h[0].header.copy()
        solve.remove_wcs_keywords(hdr)
        f = os.path.join(t.path, name)
        fits.PrimaryHDU(data, hdr).writeto(f)
        return f, WCS(fits.getheader(src))

    def test_growing_header_rewrite(self):
        with TempDir() as t:
            f, ref = self._bare_copy(t, "grow.fits")
            size0 = os.path.getsize(f)
            write_wcs_to_file(f, ref)
            self.assertGreater(os.path.getsize(f), size0, "setup: the header should have grown")
            self.assertEqual(os.listdir(t.path), ["grow.fits"])          # no temporary file left
            with fits.open(f) as h, fits.open(frame_by_number("STARFIX_TEST_M15", "0030")) as o:
                self.assertTrue(np.array_equal(h[0].data, o[0].data))
                self.assertEqual(h[0].header["CTYPE1"], "RA---TAN-SIP")

    def test_killed_while_rewriting_keeps_the_original(self):
        """Code review 2026-12-25: astropy's own resize removes the original and then renames
        its temporary file; a kill in between left the frame only under the temporary name.
        A kill at the final rename must leave the original frame, unchanged, under its name."""
        with TempDir() as t:
            f, ref = self._bare_copy(t, "kill.fits")
            with open(f, "rb") as fh:
                before = fh.read()
            with mock.patch("os.replace", side_effect=Killed), mock.patch("os.rename", side_effect=Killed):
                with self.assertRaises(Killed):
                    write_wcs_to_file(f, ref)
            self.assertTrue(os.path.exists(f), "the frame is gone")
            with open(f, "rb") as fh:
                self.assertEqual(fh.read(), before)

    def test_compressed_tiles_unchanged_by_a_growing_header(self):
        """#19: a WCS write must leave .fz tiles byte-identical, also when the header grows."""
        with TempDir() as t:
            src = frame_by_number("STARFIX_TEST_M15", "0030")
            with fits.open(src) as h:
                data, hdr = h[0].data, h[0].header.copy()
            solve.remove_wcs_keywords(hdr)
            f = os.path.join(t.path, "c.fits.fz")
            fits.HDUList([fits.PrimaryHDU(), fits.CompImageHDU(data.astype(np.int32), hdr, compression_type="RICE_1")]).writeto(f)
            with fits.open(f, disable_image_compression=True) as h:
                tiles0 = h[1].data.tobytes()
            write_wcs_to_file(f, WCS(fits.getheader(src)))
            with fits.open(f, disable_image_compression=True) as h:
                self.assertEqual(h[1].data.tobytes(), tiles0)
            with fits.open(f) as h:
                self.assertEqual(h[1].header["CTYPE1"], "RA---TAN-SIP")

if __name__ == "__main__":
    unittest.main()
