"""_distortion_hint: the rule a batch worker uses to skip SIP cross-validation (solve.py)."""
import unittest

import _support  # noqa: F401  (puts PySolver on sys.path)
from solve import _distortion_hint


class DistortionHint(unittest.TestCase):
    def test_no_history_checks(self):
        self.assertIsNone(_distortion_hint(None, None, 0))

    def test_sip_carried_after_one_frame(self):
        self.assertEqual(_distortion_hint(3, None, 1), 3)
        self.assertEqual(_distortion_hint(2, 0, 1), 2)

    def test_one_linear_frame_is_not_carried(self):
        # 2026-12-24: one weak frame (52/78 matched) locked a worker linear for 19 frames.
        self.assertIsNone(_distortion_hint(0, None, 1))
        self.assertIsNone(_distortion_hint(0, 3, 1))

    def test_two_linear_frames_are_carried(self):
        self.assertEqual(_distortion_hint(0, 0, 2), 0)

    def test_linear_not_carried_for_a_field_with_distortion(self):
        # 2026-12-27: V1298 Tau SR, two linear frames (36-39 stars) locked a worker linear for
        # 20 frames although earlier frames of the field had SIP terms.
        self.assertIsNone(_distortion_hint(0, 0, 2, field_has_distortion=True))
        self.assertEqual(_distortion_hint(3, 0, 2, field_has_distortion=True), 3)
        self.assertEqual(_distortion_hint(0, 0, 2, field_has_distortion=False), 0)

    def test_recheck_every_20(self):
        self.assertIsNone(_distortion_hint(3, 3, 20))
        self.assertIsNone(_distortion_hint(0, 0, 20))
        self.assertEqual(_distortion_hint(3, 3, 19), 3)


if __name__ == "__main__":
    unittest.main()
