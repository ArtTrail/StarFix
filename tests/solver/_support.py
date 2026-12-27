"""Shared helpers for the solver tests.

Everything goes through `solve.py --server` on stdin/stdout, the same path StarFix's
BatchSolverSession and WarmSolverService use (Services/BatchSolverSession.cs): one JSON request
per line in, one JSON response per line out.

Real frames are needed. Set these before running, or the tests that need them are skipped:
  STARFIX_GAIA_CATALOG_DIR  the Gaia catalog folder (Settings > catalog)
  STARFIX_TEST_HD260655     HD 260655 2026-12-16 SR frames (102 NINA lights)
  STARFIX_TEST_M15          M 15 2026-10-29 calibrated frames *_CAL_WCS.fits (0000 is West of the
                            pier, 0004 onward East: the meridian flip); their existing full-solve
                            WCS is the reference
  STARFIX_TEST_MOBS         a MObs folder of HATP-32*.FITS frames (5.2"/px, the other parity)
  STARFIX_TEST_V1298        V1298 Tau 2026-12-20 SR, 36 frames 0047-0082 *.fits.fz (C11, 93 s)
  STARFIX_TEST_HATP11       HAT-P-11 b 2025-09-07 SR frames 0000, 0520-0535, 0604-0615 (C11, 7.5 s)
Run:  python -m unittest discover -s tests/solver -v      (from the repository root, with the
      solver's build venv Python, PlateSolver/.buildenv)
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SOLVER = os.path.join(REPO, "PySolver", "solve.py")
sys.path.insert(0, os.path.join(REPO, "PySolver"))


def env_dir(name):
    d = os.environ.get(name)
    return d if d and os.path.isdir(d) else None


def need(*names):
    missing = [n for n in names if not env_dir(n)]
    return unittest.skipIf(missing, "needs " + ", ".join(missing))


def frames(env_name, pattern="*.fits"):
    return sorted(glob.glob(os.path.join(env_dir(env_name), pattern)))


def frame_by_number(env_name, number, pattern="*_CAL_WCS.fits"):
    """NINA names end _<NNNN>[_CAL][_WCS].fits; picks frame <number> ('0030')."""
    for f in frames(env_name, pattern):
        if f"_{number}_" in os.path.basename(f) or os.path.basename(f).endswith(f"_{number}.fits"):
            return f
    raise FileNotFoundError(number)


class TempDir:
    def __enter__(self):
        self.path = tempfile.mkdtemp(prefix="starfix_test_")
        return self

    def copy(self, src, name):
        return shutil.copy(src, os.path.join(self.path, name))

    def __exit__(self, *exc):
        shutil.rmtree(self.path, ignore_errors=True)


def run_server(requests, sip=False, env_extra=None, with_stderr=False):
    """Feeds the requests to one `solve.py --server` process, returns the parsed responses.
    Reads stdout in binary and splits on \\n so Windows CR LF line endings reach the parser
    exactly as they reach StarFix's StreamReader.ReadLineAsync."""
    env = dict(os.environ, STARFIX_SIP="1" if sip else "0", **(env_extra or {}))
    payload = "".join(json.dumps(r) + "\n" for r in requests).encode()
    p = subprocess.run([sys.executable, SOLVER, "--server"], input=payload,
                       capture_output=True, env=env, timeout=900)
    lines = [l.rstrip(b"\r") for l in p.stdout.split(b"\n") if l.strip()]
    if len(lines) != len(requests):
        raise AssertionError(f"{len(requests)} requests, {len(lines)} responses; stderr:\n"
                             + p.stderr.decode(errors="replace")[-3000:])
    out = [json.loads(l) for l in lines]
    return (out, p.stderr.decode(errors="replace")) if with_stderr else out
