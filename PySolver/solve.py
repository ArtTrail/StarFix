"""Directed plate solver MVP.

Pipeline: detect stars (photutils) -> fetch nearby Gaia stars (live TAP query)
-> project catalog stars to a local tangent plane -> match star patterns via
astroalign (asterism/triangle matching) -> fit a TAN WCS from the matched
pixel<->sky pairs (astropy) -> report fit quality, optionally write to header.

Directed solving (an RA/Dec hint + search radius, like ASTAP's -r mode) is
the only mode supported — an undirected/blind mode (no hint at all) was
prototyped and rejected: a brute-force whole-sky grid search using the
existing 192-pixel HEALPix catalog partitioning doesn't work for any real
narrow-field image (confirmed directly — the grid cells are tens of times
wider than a typical telescope FOV, so the top-N-brightest-stars-per-cell
subset used for matching essentially never contains the actual field's
stars). A real blind solve needs a proper geometric-hash index like
Astrometry.net/ASTAP use, which is out of scope for now.
"""
import argparse
import json
import os
import pickle
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, FIRST_COMPLETED, wait as futures_wait

import numpy as np
from astropy.io import fits
from astropy.time import Time, TimeDelta
from astropy.coordinates import SkyCoord
from astropy.wcs import WCS
from astropy.wcs.utils import fit_wcs_from_points
from scipy.spatial import ConvexHull, cKDTree
import astroalign

import gaia_catalog_lookup as catalog
import detect
import projection


def _run_match_worker(in_path: str, out_path: str) -> None:
    """The actual body of the match-worker subprocess — invoked either as
    `solve.py --_match-worker <in> <out>` (dev) or `solve.exe --_match-worker
    <in> <out>` (frozen). Dispatched from the bottom of this file rather than
    shelling out to a separate _match_worker.py script, because a frozen
    PyInstaller exe's sys.executable IS the exe itself (there is no separate
    python.exe to hand a .py path to) — confirmed directly: the original
    subprocess.run([sys.executable, _WORKER_SCRIPT, ...]) approach failed
    every time under the frozen build with "unrecognized arguments", since
    solve.exe's own argparse tried (and failed) to parse the worker script's
    path as its normal CLI args. Re-invoking this same exe with a distinct
    leading flag sidesteps that entirely and works identically frozen or not.
    """
    with open(in_path, "rb") as f:
        source, target, max_control_points = pickle.load(f)

    try:
        t, (s, tg) = astroalign.find_transform(source, target, max_control_points=max_control_points)
        result = ("ok", t, s, tg)
    except astroalign.MaxIterError as e:
        # Bare astroalign text alone doesn't say whether this failed because almost nothing
        # was detected (thin cloud, sparse field, short exposure) or because plenty of stars
        # were found but still didn't geometrically match (crowding, trailing, a bad position
        # hint) — those point to very different problems. Surfacing the actual counts lets
        # whoever reads the log tell the two apart at a glance instead of guessing.
        result = ("maxiter", f"{e} ({len(source)} detected star(s) vs {len(target)} catalog star(s) considered)")
    except Exception as e:
        result = ("error", type(e).__name__, str(e))

    with open(out_path, "wb") as f:
        pickle.dump(result, f)


def _match_worker_cmd():
    # Frozen: sys.executable IS solve.exe, no script path needed. Unfrozen: sys.executable
    # is a real python.exe, which needs this script's own path as its first argument.
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, os.path.abspath(__file__)]


def _decode_match_result(result):
    if result[0] == "ok":
        return result[1], (result[2], result[3])
    elif result[0] == "maxiter":
        raise astroalign.MaxIterError(result[1])
    else:
        raise RuntimeError(f"{result[1]}: {result[2]}")


def find_transform_with_timeout(source, target, max_control_points, timeout_sec=30.0):
    """Single blocking attempt — kept for any caller that just wants one plain attempt
    (used by find_transform_race below for the single-candidate case, and available for
    tests/tools). See find_transform_race for the normal multi-candidate path used by solve().
    """
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, "in.pkl")
        out_path = os.path.join(tmpdir, "out.pkl")
        with open(in_path, "wb") as f:
            pickle.dump((source, target, max_control_points), f)

        cmd = _match_worker_cmd() + ["--_match-worker", in_path, out_path]
        try:
            subprocess.run(cmd, timeout=timeout_sec, capture_output=True, check=True)
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"find_transform exceeded {timeout_sec}s (control_points={max_control_points})")
        except subprocess.CalledProcessError as e:
            raise RuntimeError(f"match worker crashed: {e.stderr.decode(errors='replace')}")

        with open(out_path, "rb") as f:
            result = pickle.load(f)

    return _decode_match_result(result)


def _apply_race_cap_env(auto_cap):
    """Caps the per-process candidate-race width by STARFIX_RACE_MAX_WORKERS when it is set.

    StarFix's batch runner (Services/BatchSolveService.cs, issue #13) runs several solve.exe
    --server processes in parallel and sets this env var on each so that the TOTAL number of
    concurrent match-worker subprocesses across all of them stays within the user's "Max
    workers" budget — outer parallelism (files in flight) and inner parallelism (this race)
    must not both be left unbounded, or they oversubscribe the CPU (see _run_one_race_attempt).
    Unset (one-shot CLI solve, or a single-session batch) → the auto value is used unchanged."""
    env = os.environ.get("STARFIX_RACE_MAX_WORKERS")
    if env:
        try:
            v = int(env)
            if v >= 1:
                return max(1, min(auto_cap, v))
        except ValueError:
            pass
    return auto_cap


class _RaceStopped(Exception):
    """Raised by a race attempt that was told to stop because another candidate already won."""


def _run_one_race_attempt(item, attempt_timeout_sec, handles, key, stop_event=None):
    """One (fwhm, match_cap) candidate's worker process, run inside a ThreadPoolExecutor
    thread — the thread just blocks on subprocess I/O (the real CPU work happens in the
    child process), so plain threads are fine here, no GIL concern. Stores its own Popen
    handle in the shared `handles` dict (keyed by `key`) as its first action, so the
    orchestrator can kill it early the moment a different candidate wins the race.

    `stop_event` closes a race the handle-kill sweep alone can't: an attempt whose thread
    was already running but hadn't spawned its worker yet when the winner was found would
    register its handle AFTER the sweep and then run its worker to completion (up to
    attempt_timeout_sec) — measured 2026-12-18 as 1.8-2.7s of pure waste per solve. The
    orchestrator sets the event BEFORE sweeping; this function checks it before spawning
    and again right after registering its handle, so every worker is killed by one side
    or the other.
    """
    if stop_event is not None and stop_event.is_set():
        raise _RaceStopped()
    source, target, max_control_points, label = item
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, "in.pkl")
        out_path = os.path.join(tmpdir, "out.pkl")
        with open(in_path, "wb") as f:
            pickle.dump((source, target, max_control_points), f)

        cmd = _match_worker_cmd() + ["--_match-worker", in_path, out_path]
        # Cap each worker's own BLAS/OpenMP thread pool to 1 — without this, several
        # concurrent match-worker subprocesses each try to use every core for their own numpy/
        # scipy linear algebra by default, and the resulting oversubscription (N processes x
        # each spawning up to `cpu_count` threads) makes even a single easy candidate far
        # SLOWER under the race than it was running alone sequentially — confirmed directly:
        # an easy sparse-field solve that used to take a few seconds took 27s once several
        # candidates started racing on this 24-core machine, before this fix. Outer
        # parallelism (multiple processes, which this module controls) and inner parallelism
        # (each process's own BLAS threading, uncontrolled) must not both be left unbounded.
        env = dict(os.environ)
        for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS",
                    "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"):
            env[var] = "1"
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env)
        handles[key] = proc
        if stop_event is not None and stop_event.is_set():
            proc.kill()
            proc.communicate()
            raise _RaceStopped()
        try:
            _, stderr = proc.communicate(timeout=attempt_timeout_sec)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise TimeoutError(f"find_transform exceeded {attempt_timeout_sec}s ({label})")

        if proc.returncode != 0:
            raise RuntimeError(f"match worker crashed ({label}): {stderr.decode(errors='replace')}")

        with open(out_path, "rb") as f:
            result = pickle.load(f)

    try:
        transform, matched = _decode_match_result(result)
    except astroalign.MaxIterError as e:
        raise astroalign.MaxIterError(f"{e}, fwhm={label[0]:.1f} match_cap={label[1]}")
    return label, transform, matched


def find_transform_race(work_items, attempt_timeout_sec=60.0, overall_budget_sec=180.0, max_workers=None):
    """Races several (source, target, max_control_points, label) candidates concurrently
    instead of trying them strictly one at a time — confirmed via direct testing that a
    single hard attempt can burn most of a minute, and the old sequential design paid that
    cost once per candidate, in priority order, even when a later candidate would have
    succeeded quickly. `work_items` should already be in priority order (cheapest/likeliest
    first) — ThreadPoolExecutor's own FIFO queue means only `max_workers` run at a time and
    the next queued item starts as a slot frees, so priority order is preserved even though
    several candidates are in flight at once; the win is that a slow candidate no longer
    blocks a fast one from starting.

    Returns the first candidate to *succeed*. Every other still-running worker process is
    killed immediately once a winner is found (or the overall budget expires) — a losing
    subprocess left running would otherwise keep burning CPU in the background, which matters
    in the persistent --server session where it would contend with the *next* file's solve.
    """
    if not work_items:
        raise RuntimeError("No candidates to try.")

    max_workers = max_workers or _apply_race_cap_env(max(1, min(len(work_items), os.cpu_count() or 4, 8)))
    handles = {}
    last_error = None
    winner = None
    stop_event = threading.Event()

    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {
            ex.submit(_run_one_race_attempt, item, attempt_timeout_sec, handles, i, stop_event): i
            for i, item in enumerate(work_items)
        }
        pending = set(futures)
        deadline = time.time() + overall_budget_sec
        try:
            while pending and winner is None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    last_error = TimeoutError(f"Gave up after {overall_budget_sec:.0f}s across candidates")
                    break
                done, pending = futures_wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
                for fut in done:
                    try:
                        winner = fut.result()
                        break
                    except Exception as e:
                        last_error = e
        finally:
            # Kill every still-running worker — both losers after a win, and everything if
            # we're bailing out on the overall budget. Event first, then sweep (see
            # _run_one_race_attempt); list() because attempt threads may still be adding.
            stop_event.set()
            for f in pending:
                f.cancel()
            for proc in list(handles.values()):
                if proc.poll() is None:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    if winner is None:
        raise last_error or RuntimeError("No successful match found among candidates.")
    return winner


def find_transform_race_interleaved(fwhm_candidates, detect_fn, match_cap_candidates,
                                     match_catalog_full, attempt_timeout_sec=60.0,
                                     overall_budget_sec=180.0, max_workers=None, accept_fn=None,
                                     mirrored_first=False):
    """Like find_transform_race, but detection for each FWHM candidate is submitted to the
    same executor as the match attempts instead of running serially up front. Confirmed
    directly on real data that eager up-front detection for every FWHM candidate (up to
    ~15s total across 4 values on a real field, since a larger FWHM kernel costs more) was
    serializing ahead of the race and regressing easy sparse fields that used to finish in
    a few seconds by only ever detecting fwhm0. Now fwhm0's detection (typically fastest)
    finishes first, its match attempts start racing immediately, and any later FWHM's
    detection/matching only actually costs wall-clock time if the earlier ones don't win.

    `detect_fn(fwhm)` must return (detected, detected_xy) or raise on failure (e.g. too
    few stars) — same contract as a match attempt failing.

    Returns (label, transform, matched, detected_by_fwhm) — detected_by_fwhm only contains
    entries for FWHM candidates whose detection actually completed (a winner found early
    means later candidates' detections may never even be looked at).

    label is (fwhm, match_cap, mirrored). astroalign fits rotation, scale and shift only, never
    a reflection, so a frame whose parity is opposite to the catalog projection's can't match
    as it is: found 2026-12-25, a left-right mirrored copy of a solvable M 15 or MObs frame
    failed (MObs: every attempt to the 60 s timeout) or came out wrong. Each detected list is
    therefore also tried with x negated. The less likely parity's attempts are held back until
    every FWHM's detection has finished and its likely-parity attempts are queued (the executor
    runs in submission order): queued per FWHM, a dense field's wrong-parity attempts (up to 60 s
    each) would sit ahead of the next FWHM's right-parity ones and could use up the budget
    (code review 2026-12-25). The likely parity is the as-is one, or the mirrored one with
    mirrored_first (the previous frame of the batch needed them: with one or
    two race slots, a mirrored frame otherwise waits 39-49 s for the as-is attempts to fail,
    measured 2026-12-25 on mirrored M 15 copies).
    For a mirrored winner the matched source points are in that negated frame: the caller
    negates x back.

    accept_fn(label, transform, matched), if given, checks a successful match before it wins
    (returns its value, which becomes the race's result, or raises to reject it): a chance
    astroalign match in a dense field must not stop the race.
    """
    if not fwhm_candidates:
        raise RuntimeError("No candidates to try.")

    max_workers = max_workers or _apply_race_cap_env(max(
        1, min(len(fwhm_candidates) * (1 + len(match_cap_candidates)), os.cpu_count() or 4, 8)))
    # One line per full solve in the session log (StarFix logs the solver's stderr), so the CPU
    # budget split between batch workers can be checked.
    print(f"[race] {max_workers} workers", file=sys.stderr, flush=True)

    handles = {}
    detected_by_fwhm = {}
    winner = None
    last_error = None
    stop_event = threading.Event()
    likely = True if mirrored_first else False
    # STARFIX_MIRROR=0 leaves the mirrored attempts out (tests of the RMS gate).
    try_both = os.environ.get("STARFIX_MIRROR", "1") != "0"
    deferred = []          # the less likely parity's items, submitted after the last detection
    detections_left = len(fwhm_candidates)

    def _items(candidate_fwhm, detected_xy, mirrored):
        for match_cap in match_cap_candidates:
            match_detected = detected_xy[:match_cap]
            if mirrored:
                match_detected = match_detected * np.array([-1.0, 1.0])
            match_catalog = match_catalog_full[:match_cap]
            control_points = max(len(match_detected), len(match_catalog))
            label = (candidate_fwhm, match_cap, mirrored)
            yield (match_detected, match_catalog, control_points, label)

    def _submit(item):
        key = ("match",) + item[3]
        pending.add(ex.submit(_run_one_race_attempt, item, attempt_timeout_sec, handles, key, stop_event))

    def _detect_unless_stopped(fwhm):
        if stop_event.is_set():
            raise _RaceStopped()
        return detect_fn(fwhm)

    ex = ThreadPoolExecutor(max_workers=max_workers)
    try:
        detect_futures = {ex.submit(_detect_unless_stopped, fwhm): fwhm for fwhm in fwhm_candidates}
        pending = set(detect_futures)
        deadline = time.time() + overall_budget_sec

        while pending and winner is None:
            remaining = deadline - time.time()
            if remaining <= 0:
                last_error = TimeoutError(f"Gave up after {overall_budget_sec:.0f}s across candidates")
                break
            done, pending = futures_wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
            for fut in done:
                if fut in detect_futures:
                    candidate_fwhm = detect_futures[fut]
                    detections_left -= 1
                    try:
                        detected, detected_xy = fut.result()
                        detected_by_fwhm[candidate_fwhm] = (detected, detected_xy)
                        for item in _items(candidate_fwhm, detected_xy, likely):
                            _submit(item)
                        if try_both:
                            deferred.extend(_items(candidate_fwhm, detected_xy, not likely))
                    except Exception as e:
                        last_error = e
                    if detections_left == 0:
                        for item in deferred:
                            _submit(item)
                        deferred.clear()
                else:
                    try:
                        result = fut.result()
                        winner = accept_fn(*result) if accept_fn is not None else result
                        break
                    except Exception as e:
                        last_error = e
    finally:
        # Kill every still-running match subprocess. Any detection thread still in flight
        # can't be force-killed (plain Python threads), so it's abandoned to finish on its
        # own in the background — harmless (read-only numpy work, no side effects) and far
        # cheaper than blocking the caller's return on it via shutdown(wait=True).
        # Event first, then sweep — see _run_one_race_attempt for why both are needed.
        stop_event.set()
        for proc in list(handles.values()):
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        ex.shutdown(wait=False, cancel_futures=True)

    if winner is None:
        raise last_error or RuntimeError("No successful match found among candidates.")
    if accept_fn is not None:
        return winner, detected_by_fwhm
    label, transform, matched = winner
    return label, transform, matched, detected_by_fwhm


def estimate_pixel_scale_arcsec(header):
    """Estimate arcsec/pixel from FOCALLEN/XPIXSZ header keywords, if present.

    XPIXSZ already reports the effective (post-binning) pixel size in this
    pipeline's headers — confirmed against a real 2x2-binned frame's own
    CD-matrix-derived scale (0.515"/px measured vs 1.03"/px if XBINNING were
    applied again here). Do not multiply by XBINNING.
    """
    focallen_mm = header.get("FOCALLEN")
    xpixsz_um = header.get("XPIXSZ")
    if focallen_mm is None or xpixsz_um is None:
        return None
    return 206265.0 * (xpixsz_um / 1000.0) / focallen_mm


def estimate_fov_radius_deg(header, naxis1: int, naxis2: int):
    """Estimate the image's angular half-diagonal. Returns None if the header
    lacks FOCALLEN/XPIXSZ — callers should fall back to treating the
    position-uncertainty radius as the catalog search radius in that case.
    """
    arcsec_per_px = estimate_pixel_scale_arcsec(header)
    if arcsec_per_px is None:
        return None
    width_deg = naxis1 * arcsec_per_px / 3600.0
    height_deg = naxis2 * arcsec_per_px / 3600.0
    return 0.5 * np.hypot(width_deg, height_deg)


_TZ_OFFSET_RE = re.compile(r"^(?P<naive>.+?)(?P<sign>[+-])(?P<hh>\d{2}):?(?P<mm>\d{2})$")


# Issue: per-session catalog cache. In a batch the same field is queried for every frame; the
# hint position moves only by mount jitter and dithering (arcseconds), so the previous frame's
# catalog (after proper motion) is reused when the new query is the same size, centred within
# 2% of the cone radius of the cached one, and the epoch is within a day. Against a cone of
# FOV + 0.5 deg margin, that shift is far inside the margin. STARFIX_CATALOG_CACHE=0 disables it.
_catalog_cache = None


def _catalog_stars(ra_hint, dec_hint, cone_radius_deg, max_stars, obs_epoch):
    """(ids, ra, dec, world SkyCoord, n_stars) for the cone, proper motion applied — from the
    cache when the previous query covers it, else from the Gaia catalog."""
    global _catalog_cache
    use_cache = os.environ.get("STARFIX_CATALOG_CACHE", "1") != "0"
    c = _catalog_cache
    if use_cache and c is not None and c["max_stars"] == max_stars \
            and abs(c["radius"] - cone_radius_deg) < 1e-6 \
            and ((c["epoch"] is None and obs_epoch is None)
                 or (c["epoch"] is not None and obs_epoch is not None
                     and abs(c["epoch"] - obs_epoch) < 1.0 / 365.25)):
        sep = SkyCoord(c["ra0"], c["dec0"], unit="deg").separation(
            SkyCoord(ra_hint, dec_hint, unit="deg")).deg
        if sep <= 0.02 * cone_radius_deg:
            return c["ids"], c["ra"], c["dec"], c["world"], c["n"]

    stars = catalog.query_region(ra_hint, dec_hint, cone_radius_deg, max_stars=max_stars)
    if len(stars) < 3:
        raise RuntimeError(f"Only {len(stars)} Gaia stars found in the search region — need at least 3.")
    cat_ids = np.array([s[0] for s in stars])
    cat_ra = np.array([s[1] for s in stars])
    cat_dec = np.array([s[2] for s in stars])
    if obs_epoch is not None:
        cat_pmra = np.array([s[3] for s in stars])
        cat_pmdec = np.array([s[4] for s in stars])
        cat_ra, cat_dec = projection.apply_proper_motion(cat_ra, cat_dec, cat_pmra, cat_pmdec, obs_epoch)
    world = SkyCoord(ra=cat_ra, dec=cat_dec, unit="deg", frame="icrs")
    if use_cache:
        _catalog_cache = dict(ra0=ra_hint, dec0=dec_hint, radius=cone_radius_deg, max_stars=max_stars,
                              epoch=obs_epoch, ids=cat_ids, ra=cat_ra, dec=cat_dec, world=world,
                              n=len(stars))
    return cat_ids, cat_ra, cat_dec, world, len(stars)


def parse_obs_epoch(header):
    """Return the observation epoch as a decimal year, or None if no usable
    date field is present. A date it can't read gives None too (no proper-motion
    correction, a few milliarcseconds), never a failed solve: the FITS Standard
    4.0 section 4.4.2.1 still allows the pre-2000 'DD/MM/YY' form in old files,
    which astropy's Time rejects ("Input values did not match any of the
    formats", checked 2026-12-25 with astropy 6.1.7).

    MObs headers append a timezone offset to DATE-OBS (e.g. "...-0700"),
    which astropy.time.Time's ISO parser rejects outright — confirmed
    directly (ValueError on every MObs file tested). MObs also provides
    UT-OBS, already UTC-converted but with a trailing "-0000" marker for the
    same reason. Preferring UT-OBS avoids needing to trust the offset math
    for the non-UTC field; either way, any trailing +/-HHMM (or HH:MM) is
    stripped and applied as an explicit shift rather than assumed away.
    """
    date_str = header.get("UT-OBS") or header.get("DATE-OBS")
    if not date_str:
        return None
    try:
        return _parse_obs_epoch(str(date_str).strip())
    except Exception as e:
        print(f"Observation date {date_str!r} not readable ({str(e).splitlines()[0]}); solving without proper motion.",
              file=sys.stderr, flush=True)
        return None


def _parse_obs_epoch(date_str):
    """parse_obs_epoch's parsing; raises on a date it can't read."""
    m = _TZ_OFFSET_RE.match(date_str)
    if not m:
        return Time(date_str).decimalyear

    t = Time(m.group("naive"), format="isot", scale="utc")
    offset_hours = int(m.group("hh")) + int(m.group("mm")) / 60.0
    if m.group("sign") == "-":
        offset_hours = -offset_hours
    # DATE-OBS/UT-OBS express local = UTC + offset, so UTC = local - offset.
    t = t - TimeDelta(offset_hours / 24.0, format="jd")
    return t.decimalyear


def refine_wcs(initial_wcs, all_world: SkyCoord, detected_xy: np.ndarray,
                max_iterations: int = 5, match_tolerance_px: float = 8.0):
    """Grow the match set beyond astroalign's initial asterism matches.

    Projects every catalog star through the current WCS, finds its nearest
    detected star, keeps only mutual-nearest pairs (closest catalog match per
    detected star, to avoid one detected star absorbing several catalog
    stars in a crowded region), refits, and repeats until the match set
    stops growing/changing.

    Returns (wcs, keep_cat_idx, keep_det_idx) — indices into all_world and
    detected_xy respectively for the final match set.
    """
    detected_tree = cKDTree(detected_xy)
    current_wcs = initial_wcs
    prev_match_count = -1
    keep_cat = keep_det = None

    for _ in range(max_iterations):
        px, py = current_wcs.world_to_pixel(all_world)
        cat_pix = np.column_stack([px, py])
        dist, nearest_det = detected_tree.query(cat_pix, k=1)

        within_tol = np.where(dist < match_tolerance_px)[0]
        if len(within_tol) < 3:
            break

        order = within_tol[np.argsort(dist[within_tol])]
        seen_det = set()
        cat_idx_list, det_idx_list = [], []
        for ci in order:
            di = nearest_det[ci]
            if di in seen_det:
                continue
            seen_det.add(di)
            cat_idx_list.append(ci)
            det_idx_list.append(di)

        if len(cat_idx_list) < 3:
            break

        keep_cat = np.array(cat_idx_list)
        keep_det = np.array(det_idx_list)

        if len(keep_cat) == prev_match_count:
            break
        prev_match_count = len(keep_cat)

        # 0-based, like the centroids and world_to_pixel (see the note in solve()).
        px_fit = detected_xy[keep_det, 0]
        py_fit = detected_xy[keep_det, 1]
        current_wcs = fit_wcs_from_points((px_fit, py_fit), all_world[keep_cat])

    return current_wcs, keep_cat, keep_det


def _estimate_seed_offset(seed_wcs, all_world, detected_xy, naxis1, naxis2,
                          max_shift_px=100.0, bin_px=4.0, n_bright=300, min_votes=6):
    """Finds how far the stars have moved since the previous frame in the batch (tracking drift,
    dithering), so the seed can be shifted before refine_wcs's tight 8px pairing. Measured
    2026-12-22 on 28 M 15 frames (3-minute subs, C11): the field center moves a median 6.8px
    between consecutive frames (max 28px) and 18.8px four frames apart (max 41px), so without
    this the seed was rejected on most frames and every one paid a full solve.

    Method: project the brightest catalog stars through the seed WCS, take every pairwise
    offset (detected - projected) within +/- max_shift_px, and find the densest bin — the
    common shift that the true matches all share, while random pairs spread out. Returns
    (dx, dy) in pixels, or None if no bin stands out (too few votes or not clearly above the
    rest), in which case the caller uses the unshifted seed.
    """
    px, py = seed_wcs.world_to_pixel(all_world)
    margin = max_shift_px
    inside = np.where((px > -margin) & (px < naxis1 + margin) &
                      (py > -margin) & (py < naxis2 + margin))[0][:n_bright]
    det = detected_xy[:n_bright]
    if len(inside) < min_votes or len(det) < min_votes:
        return None
    cat = np.column_stack([px[inside], py[inside]])
    d = det[:, None, :] - cat[None, :, :]            # (n_det, n_cat, 2)
    d = d.reshape(-1, 2)
    d = d[(np.abs(d[:, 0]) <= max_shift_px) & (np.abs(d[:, 1]) <= max_shift_px)]
    if len(d) < min_votes:
        return None
    nb = int(np.ceil(2 * max_shift_px / bin_px))
    hist, xe, ye = np.histogram2d(d[:, 0], d[:, 1], bins=nb,
                                  range=[[-max_shift_px, max_shift_px], [-max_shift_px, max_shift_px]])
    # Sum each bin with its neighbours so a shift falling on a bin edge isn't split in two.
    padded = np.pad(hist, 1)
    smooth = sum(padded[1 + i:1 + i + nb, 1 + j:1 + j + nb] for i in (-1, 0, 1) for j in (-1, 0, 1))
    i, j = np.unravel_index(np.argmax(smooth), smooth.shape)
    peak = smooth[i, j]
    background = np.median(smooth) + 3.0 * np.std(smooth)
    if peak < min_votes or peak < background:
        return None
    cx, cy = (xe[i] + xe[i + 1]) / 2.0, (ye[j] + ye[j + 1]) / 2.0
    near = d[(np.abs(d[:, 0] - cx) <= 1.5 * bin_px) & (np.abs(d[:, 1] - cy) <= 1.5 * bin_px)]
    if len(near) < min_votes:
        return None
    return float(np.median(near[:, 0])), float(np.median(near[:, 1]))


def try_header_seeded_wcs(ra_hint, dec_hint, naxis1, naxis2, pixel_scale_arcsec,
                           rotation_hint_deg, parity_hint, all_world, detected_xy,
                           min_matches=8, max_rms_px=3.5,
                           max_rotation_change_deg=0.5, max_scale_change_frac=0.005):
    """Builds a candidate WCS directly from already-known values — position hint, known
    pixel scale, and a previous file's rotation/parity in the same batch session — instead
    of always starting refine_wcs's bootstrap from nothing (a full blind astroalign
    triangle search). Skips straight to refine_wcs's proven nearest-neighbor growth/refit
    loop; only ever used when it clearly worked.

    The CD-matrix construction below is the algebraic inverse of
    compute_solution_summary's own rotation_deg/parity formulas (rotation_deg =
    degrees(atan2(cd2_1, cd1_1)); parity from the CD determinant's sign) — verified to
    round-trip a real solved file's own CD matrix exactly (isotropic pixel scale assumed,
    same as every other value this function is fed).

    Returns (wcs, keep_cat, keep_det, rms_px) on success, or None if the seed doesn't clear
    the quality gate (>= min_matches stars, RMS below max_rms_px) — rotation/parity are
    physically stable within a session, but a rejected seed (e.g. after an undetected
    meridian flip) must never be returned as a degraded result, only as None, so the caller
    always falls through to the normal (unmodified) retry ladder untouched.

    max_rms_px lowered from 5.0 to 3.5 (2026-12-23): in a real M 15 batch the workers' first
    frames after a meridian flip were seeded with the pre-flip rotation (from the shared first
    solve) and refined to a WRONG WCS — 57-77 of 276-443 stars at 4.5-5.0 px RMS, i.e. chance
    pairs inside refine_wcs's 8 px tolerance in a dense field, which passed every gate — and
    the following frames inherited it. Correct seeded solves on all 10 test sets peaked at
    2.95 px (median 0.25-1.9). A rejected seed falls through to the full ladder.

    min_matches default lowered from an initial 15 to 8 after a real 138-file WASP-52
    session log showed 56% of files land at a final matched-star count below 15 on the full
    ladder (floor observed: 11) — the field itself doesn't have 15 matchable stars on the
    sparser half, so the old threshold was unsatisfiable there and the shortcut never fired
    (flat ~8s/file the whole batch, no fast files at all). RMS stayed healthy throughout
    (mean 1.72px, max 2.58px, well under max_rms_px) confirming the RMS gate was never the
    bottleneck — only the match-count floor was too high for this field's real density.
    """
    s = pixel_scale_arcsec / 3600.0  # deg/px
    theta = np.radians(rotation_hint_deg)
    k = 1.0 if parity_hint == "flipped/mirrored" else -1.0

    cd1_1 = s * np.cos(theta)
    cd2_1 = s * np.sin(theta)
    cd1_2 = -k * s * np.sin(theta)
    cd2_2 = k * s * np.cos(theta)

    seed_wcs = WCS(naxis=2)
    seed_wcs.wcs.crval = [ra_hint, dec_hint]
    seed_wcs.wcs.crpix = [(naxis1 + 1) / 2.0, (naxis2 + 1) / 2.0]
    seed_wcs.wcs.cd = [[cd1_1, cd1_2], [cd2_1, cd2_2]]
    seed_wcs.wcs.ctype = ["RA---TAN", "DEC--TAN"]

    # Shift the seed by the measured drift since the previous frame (see
    # _estimate_seed_offset). If the shifted seed doesn't refine to a good match set, the
    # unshifted seed is tried too, exactly as before this step existed.
    seeds = []
    offset = _estimate_seed_offset(seed_wcs, all_world, detected_xy, naxis1, naxis2)
    if offset is not None and np.hypot(*offset) > 1.0:
        shifted = seed_wcs.deepcopy()
        shifted.wcs.crpix = [seed_wcs.wcs.crpix[0] + offset[0], seed_wcs.wcs.crpix[1] + offset[1]]
        seeds.append(shifted)
    seeds.append(seed_wcs)

    for candidate in seeds:
        result = _check_seed(candidate, all_world, detected_xy, pixel_scale_arcsec, rotation_hint_deg,
                             min_matches, max_rms_px, max_rotation_change_deg, max_scale_change_frac)
        if result is not None:
            return result
    return None


def _check_seed(seed_wcs, all_world, detected_xy, pixel_scale_arcsec, rotation_hint_deg,
                min_matches, max_rms_px, max_rotation_change_deg, max_scale_change_frac):
    """refine_wcs from one seed, then the quality gates below. Returns
    (wcs, keep_cat, keep_det, rms_px) or None."""
    refined_wcs, keep_cat, keep_det = refine_wcs(seed_wcs, all_world, detected_xy)
    if keep_cat is None or len(keep_cat) < min_matches:
        return None

    # Consistency gate (added 2026-12-18): a seed only a few arcsec from the truth must refine
    # to essentially the same rotation and scale it started from. A refit that wanders off
    # has locked onto a partial/false match set — seen on a real MObs frame: the seed
    # (built from the header's 3%-wrong scale) refined to a WCS 1.6 deg off in rotation with
    # 89/171 matched at 4.2px RMS, which the count/RMS gate alone still accepted; the full
    # solve of the same frame gives 165/171 at 1.44px. Frame-to-frame rotation within a
    # session varies by ~0.1 deg on real data, so these bounds leave a wide margin.
    m = refined_wcs.pixel_scale_matrix
    refined_scale_arcsec = float(np.sqrt(abs(np.linalg.det(m)))) * 3600.0
    refined_rot_deg = float(np.degrees(np.arctan2(m[1, 0], m[0, 0])))
    rot_diff = abs((refined_rot_deg - rotation_hint_deg + 180.0) % 360.0 - 180.0)
    if rot_diff > max_rotation_change_deg:
        return None
    if abs(refined_scale_arcsec / pixel_scale_arcsec - 1.0) > max_scale_change_frac:
        return None

    fit_x, fit_y = refined_wcs.world_to_pixel(all_world[keep_cat])
    residual_px = np.hypot(fit_x - detected_xy[keep_det, 0], fit_y - detected_xy[keep_det, 1])
    rms_px = float(np.sqrt(np.mean(residual_px ** 2)))
    if rms_px > max_rms_px:
        return None

    return refined_wcs, keep_cat, keep_det, rms_px


def _sip_terms(degree, low):
    """(p, q) exponent pairs with low <= p+q <= degree."""
    return [(p, q) for p in range(degree + 1) for q in range(degree + 1) if low <= p + q <= degree]


def _fit_sip_inverse(wcs, naxis1, naxis2, degree):
    """astropy's fit_wcs_from_points fits only the forward SIP (A/B, pixel -> sky) and leaves
    AP/BP zero. Readers that go sky -> pixel with the inverse polynomial (ASTAP, wcslib users,
    other apps) need AP/BP, so fit them here by linear least squares on a pixel grid: for
    u = x - CRPIX1, f = u + A(u, v), find AP with u = f + AP(f, g) (same for v/B/BP)."""
    gx, gy = np.meshgrid(np.linspace(1, naxis1, 40), np.linspace(1, naxis2, 30))
    u = gx.ravel() - wcs.wcs.crpix[0]
    v = gy.ravel() - wcs.wcs.crpix[1]
    a, b = wcs.sip.a, wcs.sip.b
    fu = u + sum(a[p, q] * u ** p * v ** q for p, q in _sip_terms(degree, 2))
    fv = v + sum(b[p, q] * u ** p * v ** q for p, q in _sip_terms(degree, 2))
    inv_deg = degree + 1
    terms = _sip_terms(inv_deg, 1)
    m = np.column_stack([fu ** p * fv ** q for p, q in terms])
    cu, *_ = np.linalg.lstsq(m, u - fu, rcond=None)
    cv, *_ = np.linalg.lstsq(m, v - fv, rcond=None)
    ap = np.zeros((inv_deg + 1, inv_deg + 1))
    bp = np.zeros((inv_deg + 1, inv_deg + 1))
    for (p, q), x, y in zip(terms, cu, cv):
        ap[p, q], bp[p, q] = x, y
    from astropy.wcs import Sip
    wcs.sip = Sip(a, b, ap, bp, wcs.wcs.crpix)
    return wcs


# Distortion carried from one frame to the next of the same field (track and seeded solves; the
# batch's other workers get the first frame's through StarFix's seed, SolveSummary.Sip).
# Before 2026-12-27 those solves started from a linear prediction and paired stars within 8 px
# (refine_wcs) or gated on a 3.5 px linear RMS. On the C11 at 1925 mm a linear fit is ~11 px off
# in the frame corners (HAT-P-11 2025-09-07, V1298 Tau 2026-12-20), so corner stars were dropped
# or whole frames fell back to paths with half the stars, too few to fit distortion. With the
# previous frame's distortion removed from the measured positions first, pairing and the gates
# work in distortion-free pixels; the WCS written is refit on the raw positions as before.
#
# SIP convention (Shupe et al. 2005, "The SIP Convention for Representing Distortion in FITS
# Image Headers", ASP Conf. Ser. 347, 491): with u = x - CRPIX1, v = y - CRPIX2 in 1-based FITS
# pixels, "U = u + f(u, v)" with f(u, v) = sum A_p_q u^p v^q (same for V with B), and the
# inverse "u = U + F(U, V)" with F = sum AP_p_q U^p V^q (same for v with BP). Evaluated here
# directly, not with astropy's WCS.sip_pix2foc: with origin=0 that returns U - 1 (measured
# 2026-12-27, astropy 6.1.7: CRPIX1 100, A_2_0 1e-3, 0-based x 109 -> 9.1), an easy offset to
# get wrong.

def _sip_model(wcs, naxis1, naxis2):
    """A solved WCS's SIP terms as JSON-safe lists, or None for a linear WCS:
    {"naxis": [NAXIS1, NAXIS2], "crpix": [CRPIX1, CRPIX2], "a"/"b"/"ap"/"bp": [[p, q, c], ...]}.
    The frame size says which frames the terms fit: a frame of the same field with another size
    (binning, a crop) has another pixel grid (found 2026-12-27: a 1300 px crop seeded with a full
    frame's terms failed to solve)."""
    sip = getattr(wcs, "sip", None)
    if sip is None or sip.a is None or sip.b is None or sip.ap is None or sip.bp is None:
        return None

    def terms(m):
        return [[int(p), int(q), float(m[p, q])] for p in range(m.shape[0]) for q in range(m.shape[1])
                if m[p, q] != 0.0]
    return {"naxis": [int(naxis1), int(naxis2)],
            "crpix": [float(wcs.wcs.crpix[0]), float(wcs.wcs.crpix[1])],
            "a": terms(sip.a), "b": terms(sip.b), "ap": terms(sip.ap), "bp": terms(sip.bp)}


def _sip_model_from_json(m, naxis1, naxis2):
    """A model as _sip_model makes it, checked, for a frame of naxis1 x naxis2 pixels; None for
    anything else (a missing seed field, null from an older StarFix, a malformed request, a
    frame of another size)."""
    try:
        if [int(m["naxis"][0]), int(m["naxis"][1])] != [int(naxis1), int(naxis2)]:
            return None
        crpix = [float(m["crpix"][0]), float(m["crpix"][1])]
        out = {"naxis": [int(naxis1), int(naxis2)], "crpix": crpix}
        for k in ("a", "b", "ap", "bp"):
            out[k] = [[int(p), int(q), float(c)] for p, q, c in m[k]]
            if not out[k] or not all(np.isfinite(c) and 0 <= p <= 9 and 0 <= q <= 9 for p, q, c in out[k]):
                return None
        return out if all(np.isfinite(crpix)) else None
    except (TypeError, KeyError, ValueError, IndexError):
        return None


def _sip_model_order(m):
    """The order of a model's forward terms (A/B), 0 for None or anything malformed."""
    try:
        return max(int(p) + int(q) for k in ("a", "b") for p, q, _ in m[k])
    except (TypeError, KeyError, ValueError):
        return 0


def _carry_from(summary):
    """What a batch worker carries from a solution with SIP terms: the terms, and the scale,
    rotation and parity of the same solution's linear part. None for a linear solution."""
    if not isinstance(summary, dict) or not summary.get("sip"):
        return None
    return {"sip": summary["sip"], "scale": summary.get("pixel_scale_arcsec"),
            "rotation": summary.get("rotation_deg"), "parity": summary.get("parity")}


# A frame turned more than this from the frame the carried terms came from (a meridian flip turns
# the field 180 deg) has its distortion elsewhere on its pixel grid: the terms are dropped.
CARRY_MAX_ROTATION_DEG = 1.0
# Nor do they fit a frame of another size, or with a scale this far off theirs (binning, a
# reducer, another camera of the same target). A frame written linear on a distorted field has a
# scale up to 0.62% below the SIP solution's (V1298 Tau SR, 2026-12-27), so 2% keeps those.
CARRY_MAX_SCALE_CHANGE = 0.02


def _update_carry(carry, summary, same_field):
    """run_server's carried distortion after one solved frame (see the note above _sip_model).

    Kept across a later linear frame (too few stars to fit distortion: the optics haven't
    changed), and not replaced by a later frame's terms of a lower order (a frame whose stars
    could only support order 2): measured 2026-12-27 on V1298 Tau SR, one frame's order-2 terms,
    carried, paired fewer corner stars on the frames after it, and 6 of the next 18 went from
    order 3 (0.2-0.3" from Gaia) to order 2 or linear (0.7-1.6"). Dropped for a frame of another
    field, for one turned more than CARRY_MAX_ROTATION_DEG or of the other parity, and for one
    of another size or a scale more than CARRY_MAX_SCALE_CHANGE off."""
    if not same_field:
        carry = None
    if carry is not None:
        rot = summary.get("rotation_deg")
        scale = summary.get("pixel_scale_arcsec")
        size = [summary.get("naxis1"), summary.get("naxis2")]
        if (carry.get("parity") != summary.get("parity") or rot is None or carry.get("rotation") is None
                or abs((rot - carry["rotation"] + 180.0) % 360.0 - 180.0) > CARRY_MAX_ROTATION_DEG
                or not scale or not carry.get("scale")
                or abs(scale / carry["scale"] - 1.0) > CARRY_MAX_SCALE_CHANGE
                or not isinstance(carry.get("sip"), dict) or carry["sip"].get("naxis") != size):
            carry = None
    new = _carry_from(summary)
    if new is not None and (carry is None
                            or _sip_model_order(new["sip"]) >= _sip_model_order(carry["sip"])
                            or not isinstance(carry["sip"], dict)
                            or carry["sip"].get("naxis") != new["sip"].get("naxis")):
        carry = new
    return carry


def _seed_hints(carry, last_scale, last_rotation):
    """Scale and rotation for the next frame's seed. With carried terms, the scale is that of the
    solution the terms came from: the stars are paired with that distortion removed, and a frame
    written linear on a distorted field has its distortion folded into its scale (measured
    2026-12-27 on V1298 Tau SR: linear frames' scales 0.27-0.62% below the SIP frames' linear
    part, the seeded gate allowing 0.5%; code review 2026-12-27). The rotation is always the last
    frame's, which follows a slowly turning field (gate 0.5 deg); a linear frame's rotation was
    within 0.1 deg of the SIP frames' on that night."""
    if carry is not None and carry.get("scale") is not None:
        return carry["scale"], last_rotation
    return last_scale, last_rotation


def _sip_shift(model, xy, kx, ky):
    x0 = np.asarray(xy, dtype=float)
    u = x0[:, 0] + 1.0 - model["crpix"][0]
    v = x0[:, 1] + 1.0 - model["crpix"][1]
    dx = np.zeros(len(x0))
    dy = np.zeros(len(x0))
    for p, q, c in model[kx]:
        dx += c * u ** p * v ** q
    for p, q, c in model[ky]:
        dy += c * u ** p * v ** q
    return np.column_stack([x0[:, 0] + dx, x0[:, 1] + dy])


def _undistort(model, xy):
    """Raw 0-based pixel positions -> distortion-free ones (x + f(u, v)); unchanged without a
    model."""
    return np.asarray(xy, dtype=float) if model is None else _sip_shift(model, xy, "a", "b")


def _distort(model, xy):
    """Distortion-free 0-based positions -> raw ones (U + F(U, V)); unchanged without a model."""
    return np.asarray(xy, dtype=float) if model is None else _sip_shift(model, xy, "ap", "bp")


def _raw_linear_fit(world, xy):
    """Linear WCS fitted on raw positions, and its RMS (px): what a track or seeded solve
    returns, as before 2026-12-27, once its pairs were found in distortion-free pixels."""
    w = fit_wcs_from_points((xy[:, 0], xy[:, 1]), world)
    fx, fy = w.world_to_pixel(world)
    return w, float(np.sqrt(np.mean((fx - xy[:, 0]) ** 2 + (fy - xy[:, 1]) ** 2)))


# Fewer matched stars than this and fit_distortion fits no distortion at all: that frame says
# nothing about the optics, so a batch worker doesn't record it as a decision (run_server).
MIN_SIP_STARS = 25
# From this many matched stars the cross-validation also tries order 3 (before 2026-12-27: from
# 60). Measured on 2026-12-27 on C11 frames at 1925 mm: order 2 rarely beats a linear fit on this
# optics, order 3 does. HAT-P-11 frame 0526 with 44 stars: held-out RMS linear 2.95 px, order 2
# 3.21, order 3 1.40; written as linear it was 0.58" from Gaia (median), as order 3 0.14".
SIP_ORDER3_MIN_STARS = 30
# The in-sample shortcut (order_hint) for order 3 needs this many stars: order 3's 14 extra
# coefficients lower the residuals of 60-80 stars by ~5% from noise alone (code review
# 2026-12-25), and more with fewer stars, so 30-59 stars always get the cross-validation.
SIP_ORDER3_SHORTCUT_MIN_STARS = 60
# With fewer than SIP_ORDER3_SHORTCUT_MIN_STARS stars, order 3 also needs the matched stars to
# span this fraction of the frame (convex hull area / frame area). The cross-validation holds
# back stars from the same area it trains on, so it can't see a cubic that runs off where there
# are no stars, and the terms are written for the whole frame and carried to the next frame
# (code review 2026-12-27). Measured 2026-12-27 on the C11 nights: V1298 Tau frames 0064 and
# 0068 were fitted order 3 from 32 and 30 stars spanning 45% and 44%, and had the night's worst
# corners (0.79" and 1.71" from Gaia, the other order-3 frames 0.20-0.63"); every other order-3
# frame of both nights, 34-59 stars, spanned 69-84%.
SIP_ORDER3_MIN_COVER = 0.6
# Cross-validation folds (2 before 2026-12-27). With 30-60 stars, two folds train order 3's 20
# parameters on 15-30 stars and the held-out errors scatter wildly (V1298 Tau SR frame 0058:
# 14.3 px for order 3 against 6.8 linear). Compared 2026-12-27 on the matched star sets of the
# 36 V1298 Tau SR frames, plus 30 sets each of 30/45/62 random positions through a real M 15
# order-3 solution and through its linear part, with 1.3 px of noise:
#   folds  SR frames given SIP  noise sets given SIP  M 15 distorted sets given SIP
#     2        32 (20 order 3)        1 of 30                 17 of 30
#     4        33 (26 order 3)        0 of 30                 27 of 30
#     5        34 (28 order 3)        1 of 30                 27 of 30
SIP_CV_FOLDS = 4
# A full solve whose linear fit is worse than this is a wrong match, not a poor frame.
# Measured 2026-12-25 on real frames, before SIP. Correct full solves 0.18-2.76 px (HD 260655
# sparse C11 2.21-2.76, M 15 1.28-2.44, MObs 0.18-0.68); correct seeded solves peak at 2.95
# (try_header_seeded_wcs). Wrong matches: refined by refine_wcs 4.75-5.64 px (19-52 stars,
# M 15 mirrored copy without the mirrored attempts), seeded 4.5-5.0 px, unrefined 22-11299 px.
FULL_SOLVE_MAX_RMS_PX = 4.0
# A full-solve match needs at least this many stars, in either parity, as a seeded solve does
# (try_header_seeded_wcs min_matches): a few chance pairs fit almost exactly (6 free parameters),
# so RMS alone can't tell. Before 2026-12-27 only unrefined mirrored matches were held to it.
# Found 2026-12-27: V1298 Tau frame 0072 (44 stars detected) was written from a 7-star match at
# 1.63 px whose scale was 0.9% off its neighbours; 35% of its stars lay within 4" of a Gaia star
# (80-90% on the other frames). refine_wcs kept the same 7 pairs, so it counted as "refined":
# not growing the match set is no confirmation.
FULL_SOLVE_MIN_STARS = 8
# A track or seeded solve paired with a carried distortion model passes its 3.5 px RMS gate in
# distortion-free pixels. If the frame then gets no distortion terms, the linear WCS written is
# the one refit on raw positions, so its RMS is checked again against the same limit (the gates'
# max_rms_px), or the frame goes on to a full solve (code review 2026-12-27). Before carried
# models that raw RMS was the gated one.
CARRIED_LINEAR_MAX_RMS_PX = 3.5


def _cover(xy, naxis1, naxis2):
    """Fraction of the frame inside the convex hull of the positions (0 if they span no area)."""
    try:
        return float(ConvexHull(np.asarray(xy, dtype=float)).volume) / float(naxis1 * naxis2)
    except Exception:
        return 0.0


def fit_distortion(wcs_linear, world, xy, naxis1, naxis2, min_gain=0.05, order_hint=None):
    """Adds SIP distortion terms to a solved WCS when the field measurably needs them.

    Measured 2026-12-23 against ASTAP -sip on the same frames: on the C11 at 1925 mm (comet
    C/2025 K1) ASTAP's distortion terms beat StarFix's linear fit by ~40% (0.58 vs 0.94 px
    median), and on GJ 3470 / HD 260655 by ~0.1 px — real optical distortion a linear WCS
    can't represent.

    Orders tried: 2 and 3 with >= SIP_ORDER3_MIN_STARS (30) matched stars (below 60 only if they
    span SIP_ORDER3_MIN_COVER of the frame), 2 alone with >= 25, none below. Guard against fitting noise (few stars, or a field without distortion):
    SIP_CV_FOLDS-fold cross-validation — fit on the other folds, measure each fold in turn —
    for linear and each order tried; the order with the best held-out RMS is kept only if it
    predicts the held-out stars at least min_gain (5%) better than a linear fit does.
    Returns (wcs, rms_px, degree) — the input WCS and degree 0 when distortion isn't kept.
    xy is 0-based like every other position here.

    order_hint (batch sessions): the previous frame's decision. A camera's distortion doesn't
    change between frames, so with a hint the cross-validation (~0.1-0.2 s on a 20 MP frame on
    the ROG) is skipped where an in-sample check is safe: hint 0 = no distortion; hint 3 with
    >= 60 stars, or hint 2-3 with 25-29 stars (only order 2 possible) = fit that order directly,
    kept only if it beats the linear fit's own residuals by min_gain. Every other frame is
    cross-validated, as without a hint: in-sample, order 3 on 30-59 stars beats linear from
    noise alone (SIP_ORDER3_SHORTCUT_MIN_STARS), and a hint of 2 is no ceiling (a frame with
    few stars decides order 2 because it can't support order 3, not because the optics need
    less: V1298 Tau 2026-12-20 SR stayed at order 2 for the rest of a batch after one such
    frame, 0.5-0.7" from Gaia where order 3 gives 0.2").
    """
    n = len(xy)
    if n < MIN_SIP_STARS:
        return wcs_linear, None, 0
    top = 3 if n >= SIP_ORDER3_MIN_STARS else 2
    if top == 3 and n < SIP_ORDER3_SHORTCUT_MIN_STARS and _cover(xy, naxis1, naxis2) < SIP_ORDER3_MIN_COVER:
        top = 2
    if order_hint == 0:
        return wcs_linear, None, 0
    shortcut = order_hint is not None and order_hint > 0 and (
        top == 2 or (order_hint >= 3 and n >= SIP_ORDER3_SHORTCUT_MIN_STARS))
    if shortcut:
        degree = top
        lx, ly = wcs_linear.world_to_pixel(world)
        lin_rms = float(np.sqrt(np.mean((lx - xy[:, 0]) ** 2 + (ly - xy[:, 1]) ** 2)))
        try:
            w = fit_wcs_from_points((xy[:, 0], xy[:, 1]), world, sip_degree=degree)
            w = _fit_sip_inverse(w, naxis1, naxis2, degree)
        except Exception:
            return wcs_linear, None, 0
        px, py = w.world_to_pixel(world)
        rms = float(np.sqrt(np.mean((px - xy[:, 0]) ** 2 + (py - xy[:, 1]) ** 2)))
        if not np.isfinite(rms) or rms > (1.0 - min_gain) * lin_rms:
            return wcs_linear, None, 0
        return w, rms, degree
    folds = np.arange(n) % SIP_CV_FOLDS

    def held_out(sip_deg):
        se, cnt = 0.0, 0
        for f in range(SIP_CV_FOLDS):
            test = folds == f
            train = ~test
            w = fit_wcs_from_points((xy[train, 0], xy[train, 1]), world[train], sip_degree=sip_deg)
            px, py = w.world_to_pixel(world[test])
            se += float(np.sum((px - xy[test, 0]) ** 2 + (py - xy[test, 1]) ** 2))
            cnt += int(test.sum())
        return np.sqrt(se / cnt)

    try:
        lin = held_out(None)
    except Exception:
        return wcs_linear, None, 0
    scores = {}
    for d in range(2, top + 1):
        try:
            scores[d] = held_out(d)
        except Exception:
            continue  # one order failing to fit doesn't rule out the other
    scores = {d: s for d, s in scores.items() if np.isfinite(s)}
    if not scores:
        return wcs_linear, None, 0
    degree = min(scores, key=scores.get)
    if scores[degree] > (1.0 - min_gain) * lin:
        return wcs_linear, None, 0
    w = fit_wcs_from_points((xy[:, 0], xy[:, 1]), world, sip_degree=degree)
    w = _fit_sip_inverse(w, naxis1, naxis2, degree)
    px, py = w.world_to_pixel(world)
    rms = float(np.sqrt(np.mean((px - xy[:, 0]) ** 2 + (py - xy[:, 1]) ** 2)))
    return w, rms, degree


def _build_seed_wcs(ra_deg, dec_deg, naxis1, naxis2, pixel_scale_arcsec, rotation_deg, parity):
    """Same CD-matrix construction as try_header_seeded_wcs (see its docstring)."""
    s = pixel_scale_arcsec / 3600.0
    theta = np.radians(rotation_deg)
    k = 1.0 if parity == "flipped/mirrored" else -1.0
    w = WCS(naxis=2)
    w.wcs.crval = [ra_deg, dec_deg]
    w.wcs.crpix = [(naxis1 + 1) / 2.0, (naxis2 + 1) / 2.0]
    w.wcs.cd = [[s * np.cos(theta), -k * s * np.sin(theta)], [s * np.sin(theta), k * s * np.cos(theta)]]
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    return w


def _smoothed_peak(cut):
    """(row, col, value) of the brightest 3x3-mean in a background-subtracted cutout. The 3x3
    mean keeps a lone hot pixel or cosmic-ray hit (common on raw, uncalibrated frames) from
    beating a real star, whose light covers many pixels."""
    from scipy.ndimage import uniform_filter
    sm = uniform_filter(cut, size=3, mode="nearest")
    r, c = np.unravel_index(np.argmax(sm), sm.shape)
    return int(r), int(c), float(sm[r, c])


def _cutout(data, x, y, half):
    """Integer-bounded cutout around (x, y) (0-based) and its origin, or None if it would
    leave the frame."""
    xi, yi = int(round(x)), int(round(y))
    x0, x1, y0, y1 = xi - half, xi + half + 1, yi - half, yi + half + 1
    if x0 < 0 or y0 < 0 or x1 > data.shape[1] or y1 > data.shape[0]:
        return None, 0, 0
    return data[y0:y1, x0:x1], x0, y0


def try_tracked_wcs(data, ra_deg, dec_deg, pixel_scale_arcsec, rotation_deg, parity, all_world,
                    fwhm_px, n_stars=500, search_half_px=50, min_matches=8, max_rms_px=3.5,
                    max_rotation_change_deg=0.5, max_scale_change_frac=0.005, distortion=None):
    """Track mode: solves a frame of the same field as the previous one WITHOUT detecting
    every star in it. Profiled 2026-12-22 on the AstroPC (N100, 20 MP C11 frames): full-frame
    DAOStarFinder took 4.5 s of a 5.4 s seeded solve, while the seed check itself took 0.1 s.

    1. Build the seed WCS from the previous solve (center, rotation, parity, measured scale).
    2. Coarse shift: for the brightest catalog stars inside the frame, find the brightest
       (3x3-smoothed) spot within +/- search_half_px of where the seed puts each one, and
       take the shift most of them agree on (2-D vote, 4 px bins). This is the drift since
       the previous frame (tracking, dithering, a re-center within the box).
    3. Fine: centroid each of those stars in a small box at seed + shift.
    4. Fit with the same refine_wcs + quality gates as the seeded path (_check_seed: match
       count, rotation and scale consistent with the previous solve, RMS), then drop pairs
       whose residual is far above the rest and refit once.

    Every centroid is a measured star matched to Gaia, so the result is checked against the
    catalog, not copied from the previous frame — errors can't accumulate along a sequence.
    Returns (wcs, keep_world, keep_xy, rms_px, n_measured) or None (caller falls back to the
    seeded solve, then the full ladder): e.g. after a meridian flip (rotation 180 deg off),
    clouds, a slew to another target, or too few stars.

    distortion: the previous frame's SIP model (_sip_model), or None. The seed describes the
    distortion-free pixels, so each star is looked for at its distorted (raw) position, and the
    measured centroids are undistorted before the gates; the WCS returned is refit on the raw
    centroids, linear as before (see the note above _sip_model).
    """
    ny, nx = data.shape
    seed = _build_seed_wcs(ra_deg, dec_deg, nx, ny, pixel_scale_arcsec, rotation_deg, parity)
    px, py = seed.world_to_pixel(all_world)
    if distortion is not None:
        # Every catalog star, also those far off the frame: the inverse terms are fitted on the
        # frame's own grid, but checked 2026-12-27 (code reviews) with the order-3 terms of
        # HAT-P-11 0000 and V1298 Tau 0048, none of 2 million positions out to a 2 deg search
        # cone (27,800 px on the C11) was thrown into the frame.
        raw = _distort(distortion, np.column_stack([px, py]))
        px, py = raw[:, 0], raw[:, 1]
    edge = search_half_px + 2
    inside = np.where((px > edge) & (px < nx - 1 - edge) & (py > edge) & (py < ny - 1 - edge))[0]
    # 500, not fewer: fitting only the brightest ~50 (often saturated, or red giants in a
    # cluster) gave scales 0.1% off a full solve on M 15 (3-5 px at the corners); 300-500
    # stars brought it within ~1 px, at ~0.3 s per 20 MP frame on the ROG (measured 2026-12-22).
    chosen = inside[:n_stars]  # catalog is sorted brightest first
    if len(chosen) < min_matches:
        return None

    # 2. coarse shift — voted by the brightest stars only: a faint star's +/-50 px box often
    # holds a brighter neighbour (on MObs at 5"/px the box is 8' wide), whose peak then
    # votes for a random shift.
    offsets = []
    for i in chosen[:60]:
        cut, x0, y0 = _cutout(data, px[i], py[i], search_half_px)
        if cut is None:
            continue
        cut = cut - np.median(cut)
        r, c, _ = _smoothed_peak(cut)
        offsets.append((x0 + c - px[i], y0 + r - py[i]))
    if len(offsets) < min_matches:
        return None
    d = np.array(offsets)
    bin_px = 4.0
    nb = int(np.ceil(2 * search_half_px / bin_px)) + 1
    lim = search_half_px + bin_px / 2
    hist, xe, ye = np.histogram2d(d[:, 0], d[:, 1], bins=nb, range=[[-lim, lim], [-lim, lim]])
    padded = np.pad(hist, 1)
    smooth = sum(padded[1 + a:1 + a + nb, 1 + b:1 + b + nb] for a in (-1, 0, 1) for b in (-1, 0, 1))
    a, b = np.unravel_index(np.argmax(smooth), smooth.shape)
    cx, cy = (xe[a] + xe[a + 1]) / 2.0, (ye[b] + ye[b + 1]) / 2.0
    agree = d[(np.abs(d[:, 0] - cx) <= 1.5 * bin_px) & (np.abs(d[:, 1] - cy) <= 1.5 * bin_px)]
    # Random peaks spread over a 100x100 px box; the true shift must be clearly shared.
    if len(agree) < max(min_matches, 0.3 * len(d)):
        return None
    dx, dy = float(np.median(agree[:, 0])), float(np.median(agree[:, 1]))

    # 3. fine centroids
    half = int(max(6, np.ceil(2.0 * fwhm_px)))
    rad = max(2.0, 1.5 * fwhm_px)
    xs, ys, world_idx = [], [], []
    for i in chosen:
        cut, x0, y0 = _cutout(data, px[i] + dx, py[i] + dy, half)
        if cut is None:
            continue
        bg = np.median(cut)
        noise = 1.4826 * np.median(np.abs(cut - bg))
        sub = cut - bg
        r, c, peak = _smoothed_peak(sub)
        if noise <= 0 or peak < 5.0 * noise / 3.0:  # 3x3 mean of noise has std noise/3
            continue
        if r < 2 or c < 2 or r > sub.shape[0] - 3 or c > sub.shape[1] - 3:
            continue
        # Windowed centroid (SExtractor XWIN-style): Gaussian-weighted first moment,
        # iterated from the peak. Less biased by neighbours and noise than a plain
        # thresholded center of mass.
        yy, xx = np.mgrid[0:sub.shape[0], 0:sub.shape[1]]
        # Window = 0.7x the FWHM guess: tested 0.5/0.7/1.0/1.4/2.0x on M 15, GJ 3470 and raw
        # HD 260655 frames (2026-12-22). 0.7x fit independent star positions better than the
        # seeded path on all three; larger windows were worse, 0.5x lost sparse frames.
        sig2 = 2.0 * (0.7 * fwhm_px / 2.3548) ** 2
        cx_, cy_ = float(c), float(r)
        ok = True
        for _ in range(10):
            g = np.exp(-((xx - cx_) ** 2 + (yy - cy_) ** 2) / sig2) * sub
            gs = g.sum()
            if gs <= 0:
                ok = False
                break
            nx_, ny_ = float((g * xx).sum() / gs), float((g * yy).sum() / gs)
            moved = np.hypot(nx_ - cx_, ny_ - cy_)
            cx_, cy_ = nx_, ny_
            if moved < 0.01:
                break
        if not ok or np.hypot(cx_ - c, cy_ - r) > rad:
            continue
        xs.append(x0 + cx_)
        ys.append(y0 + cy_)
        world_idx.append(i)
    if len(xs) < min_matches:
        return None
    meas_xy = np.column_stack([xs, ys])
    meas_world = all_world[np.array(world_idx)]
    # Gates and outlier rejection in distortion-free pixels (the raw centroids without a model).
    fit_xy = _undistort(distortion, meas_xy)

    shifted = seed.deepcopy()
    shifted.wcs.crpix = [seed.wcs.crpix[0] + dx, seed.wcs.crpix[1] + dy]
    result = _check_seed(shifted, meas_world, fit_xy, pixel_scale_arcsec, rotation_deg,
                         min_matches, max_rms_px, max_rotation_change_deg, max_scale_change_frac)
    if result is None:
        return None
    wcs, keep_cat, keep_det, rms_px = result
    # A centroid pulled by a neighbour or a cosmic ray: drop pairs far above the typical
    # residual and refit once (same gates).
    fx, fy = wcs.world_to_pixel(meas_world[keep_cat])
    res = np.hypot(fx - fit_xy[keep_det, 0], fy - fit_xy[keep_det, 1])
    good = res <= max(1.0, 3.0 * np.median(res))
    if good.sum() < len(res) and good.sum() >= min_matches:
        keep_cat, keep_det = keep_cat[good], keep_det[good]
        wcs = fit_wcs_from_points((fit_xy[keep_det, 0], fit_xy[keep_det, 1]),
                                  meas_world[keep_cat])
        fx, fy = wcs.world_to_pixel(meas_world[keep_cat])
        res = np.hypot(fx - fit_xy[keep_det, 0], fy - fit_xy[keep_det, 1])
        rms_px = float(np.sqrt(np.mean(res ** 2)))
    # The match set must cover most of what was measured, not a lucky subset.
    if len(keep_cat) < 0.5 * len(meas_xy):
        return None
    if distortion is not None:
        wcs, rms_px = _raw_linear_fit(meas_world[keep_cat], meas_xy[keep_det])
    return wcs, meas_world[keep_cat], meas_xy[keep_det], rms_px, len(meas_xy)


# Issue #19: tile-compressed FITS (.fz) types StarFix reads — the same set every ArtTrail app
# reads. HCOMPRESS_1 and PLIO_1 are deliberately not supported (decided 2026-12-19): astropy
# could decode HCOMPRESS, but every app supports the same set; PLIO only holds integers
# 0..2^24 (a mask format), so a raw camera frame can't be stored in it anyway.
SUPPORTED_COMPRESSION = ("RICE_1", "GZIP_1", "GZIP_2")
_UNSUPPORTED_COMPRESSION_NAMES = {"HCOMPRESS_1": "HCOMPRESS", "PLIO_1": "PLIO"}
COMPRESSION_LABELS = {
    "RICE_1": "RICE_1 (NASA-preferred: HEASARC's recommended standard (fpack default))",
    "GZIP_1": "GZIP_1",
    "GZIP_2": "GZIP_2",
}


class UnsupportedCompressionError(ValueError):
    pass


def compression_type(hdu):
    """The tile-compression type of an image HDU (e.g. "RICE_1"), or None if uncompressed."""
    if isinstance(hdu, fits.CompImageHDU):
        return str(hdu.compression_type).strip().upper()
    return None


def _find_image_hdu_index(hdul) -> int:
    """Index of the first 2D image HDU — handles both a plain single-HDU FITS file (index 0)
    and a .fz tile-compressed file transparently: a .fz file's primary HDU is just an empty
    NAXIS=0 shell, with the real image living in a CompImageHDU at index 1, which astropy
    decompresses on access to .data exactly like an ordinary image HDU.
    Returns -1 if no 2D image HDU is found.

    Decided from the headers alone, never by touching .data (issue #19): reading .data of a
    CompImageHDU opened in update mode makes astropy re-compress the pixels when the file is
    flushed, which re-quantizes a quantized float frame (measured: pixel changes up to
    0.6 ADU) every time a WCS is written. A header-only update leaves the compressed tiles
    byte-for-byte identical.

    Raises UnsupportedCompressionError for HCOMPRESS / PLIO (or any other unknown type).
    """
    for i, hdu in enumerate(hdul):
        if not hdu.is_image or hdu.header.get("NAXIS") != 2:
            continue
        ctype = compression_type(hdu)
        if ctype is not None and ctype not in SUPPORTED_COMPRESSION:
            name = _UNSUPPORTED_COMPRESSION_NAMES.get(ctype, ctype)
            raise UnsupportedCompressionError(
                f"{name} compression is not supported. StarFix reads compressed FITS (.fz) "
                f"files that use RICE_1, GZIP_1 or GZIP_2.")
        return i
    return -1


def _maybe_distortion(wcs, rms_px, world, xy, shape, order_hint=None):
    """fit_distortion on a finished solution's matched stars. Off unless STARFIX_SIP=1 (the
    StarFix app sets it from Settings > Fit lens distortion): VariLab, TransitLab and TOI
    Factory read only the linear CD part of a WCS, which for a distortion solution is worse at
    the frame edges than a plain linear fit. Returns (wcs, rms_px, sip_order)."""
    if os.environ.get("STARFIX_SIP", "0") != "1":
        return wcs, rms_px, 0
    w, rms, order = fit_distortion(wcs, world, np.asarray(xy, dtype=float), shape[1], shape[0],
                                   order_hint=order_hint)
    return (w, rms, order) if order else (wcs, rms_px, 0)


def solve(filepath: str, ra_hint: float, dec_hint: float, radius_deg: float,
          max_stars: int = 2000, fwhm: float = None, threshold_sigma: float = 6.0,
          assumed_seeing_arcsec: float = 1.5, fwhm_hint: float = None, match_cap_hint: int = None,
          rotation_hint_deg: float = None, parity_hint: str = None,
          center_hint_ra_deg: float = None, center_hint_dec_deg: float = None,
          scale_hint_arcsec: float = None, distortion_hint: int = None,
          distortion_model: dict = None):
    with fits.open(filepath) as hdul:
        data = None
        header = None
        compression = None
        idx = _find_image_hdu_index(hdul)
        if idx >= 0 and hdul[idx].data is not None:
            data = hdul[idx].data.astype(float)
            header = hdul[idx].header
            compression = compression_type(hdul[idx])
        if data is None:
            raise ValueError(f"No 2D image data found in {filepath}")

    pixel_scale = estimate_pixel_scale_arcsec(header)

    if fwhm is None:
        base_fwhm = 6.0 if pixel_scale is None else np.clip(assumed_seeing_arcsec / pixel_scale, 3.0, 20.0)
        # A single fixed-seeing estimate doesn't hold across every field —
        # confirmed empirically (a sparse field failed to match at the
        # estimated FWHM but succeeded at ~1.2x it) — so retry progressively
        # larger FWHM values rather than trusting one guess.
        fwhm_candidates = [base_fwhm * m for m in (1.0, 1.3, 1.7, 2.2)]
        # A batch server session (StarFix's --server mode) passes the FWHM that worked for
        # the previous file in the same run as a head-start — same equipment/seeing usually
        # means it works again immediately, skipping the ladder entirely. It's tried FIRST,
        # never as a replacement for the ladder: seeing does genuinely vary between frames
        # (that's the whole reason the ladder exists), so if the hint fails, every candidate
        # above still runs as a fallback exactly as before.
        if fwhm_hint is not None:
            fwhm_candidates = [fwhm_hint] + fwhm_candidates
    else:
        fwhm_candidates = [fwhm]

    fov_radius_deg = estimate_fov_radius_deg(header, data.shape[1], data.shape[0])
    cone_radius_deg = radius_deg if fov_radius_deg is None else fov_radius_deg + radius_deg

    obs_epoch = parse_obs_epoch(header)
    cat_ids, cat_ra, cat_dec, all_world, n_catalog = _catalog_stars(
        ra_hint, dec_hint, cone_radius_deg, max_stars, obs_epoch)

    xi, eta = projection.gnomonic_project(cat_ra, cat_dec, ra_hint, dec_hint)
    catalog_xy = np.column_stack([xi, eta])

    # astroalign's triangle matching is O(n^3) in list size — cap what's fed
    # to it. The catalog query circle is wider than the real FOV (it has to
    # be, to cover position-hint uncertainty), so capping catalog_xy by raw
    # brightness rank mostly keeps stars outside the actual frame (this was
    # the original max_control_points bug, just reintroduced by a naive cap
    # here) — filter to stars actually near the hint position first, THEN
    # cap by brightness within that geometric subset.
    dist_from_hint = np.hypot(xi, eta) / 3600.0  # degrees
    near_hint = np.where(dist_from_hint < fov_radius_deg * 1.2)[0] if fov_radius_deg else np.arange(len(catalog_xy))
    match_catalog_full = catalog_xy[near_hint]

    # A small cap (60) is fast and enough for typical sparse fields, but on
    # a dense field the true overlap between the brightest-N catalog stars
    # (Gaia G-band) and brightest-N detected stars (instrumental flux, a
    # different bandpass) can be a small, diluted fraction of each list —
    # confirmed directly on a real dense MObs field (only 11/60 overlapped)
    # — so escalate the cap when a smaller one fails, rather than assuming
    # 60 is always enough.
    match_cap_candidates = [60, 120, 200, 300]
    if match_cap_hint is not None and match_cap_hint not in match_cap_candidates:
        match_cap_candidates = [match_cap_hint] + match_cap_candidates

    # Confirmed directly on real data: a single (fwhm, cap) attempt can take minutes on a
    # dense-but-poorly-overlapping field, and astroalign gives no way to bound that from the
    # calling side — so every attempt runs under a hard per-attempt subprocess timeout, AND
    # the whole retry matrix (up to 4 fwhm x 4 cap = 16 attempts) is bounded by an overall
    # wall-clock budget so one stubborn frame can't stall a batch for arbitrarily long.
    #
    # All candidates race concurrently (find_transform_race_interleaved) instead of running
    # strictly one at a time — the old sequential design paid the full cost of each
    # candidate, in priority order, even when a later candidate would have succeeded
    # quickly. Detection is interleaved with the race rather than run eagerly for every
    # FWHM up front — confirmed directly that up-front detection for all 4 candidates (up
    # to ~15s combined on a real field) regressed easy sparse fields that used to finish in
    # a few seconds by only ever detecting fwhm0.
    attempt_timeout_sec = 60.0
    overall_budget_sec = 180.0

    # Memoized per FWHM: the header-seeded shortcut below detects at fwhm_candidates[0] first,
    # and when the seed is rejected the race used to detect at that same FWHM again from
    # scratch — ~4s wasted on a 20 MP frame (measured 2026-12-18). Failures are cached too.
    _detect_cache = {}

    def _detect_for_fwhm(candidate_fwhm):
        if candidate_fwhm not in _detect_cache:
            try:
                _detect_cache[candidate_fwhm] = ("ok", _detect_for_fwhm_uncached(candidate_fwhm))
            except Exception as e:
                _detect_cache[candidate_fwhm] = ("err", e)
        kind, value = _detect_cache[candidate_fwhm]
        if kind == "err":
            raise value
        return value

    # Background statistics don't depend on FWHM — computed once (lazily, on first detection)
    # instead of once per FWHM candidate. ~2s each on a 20 MP frame before sampling.
    _stats_holder = []
    _stats_lock = threading.Lock()

    def _background_stats():
        with _stats_lock:
            if not _stats_holder:
                _stats_holder.append(detect.background_stats(data))
            return _stats_holder[0]

    def _detect_for_fwhm_uncached(candidate_fwhm):
        detected = detect.detect_stars(data, fwhm=candidate_fwhm, threshold_sigma=threshold_sigma,
                                       stats=_background_stats())
        if len(detected) < 3:
            raise RuntimeError(f"Only {len(detected)} stars detected at fwhm={candidate_fwhm:.1f}")
        detected = detected[:max_stars]
        detected_xy = np.array([(x, y) for x, y, _ in detected])
        return detected, detected_xy

    # Header-seeded shortcut: needs a rotation/parity hint (physically stable within a
    # session), a known pixel scale, AND a center hint — all carried forward by run_server()
    # from a previous successful solve. The center hint deliberately comes from the previous
    # file's own *solved* position, not the raw ra_hint/dec_hint position-uncertainty hint —
    # confirmed directly on real data that ra_hint/dec_hint can be off by ~70 arcsec (a
    # mount-pointing-level hint), while refine_wcs's first-pass match tolerance is only 8px
    # (~2 arcsec at this file's pixel scale) — nowhere close enough to bootstrap from.
    # Consecutive frames of the same target stay far closer than that, so the previous
    # solve's actual center is a tight enough anchor without loosening refine_wcs's proven
    # tolerance (which stays tight to avoid absorbing false matches in dense fields).
    #
    # Detection for this seed reuses fwhm_candidates[0] (the same first guess the ladder
    # would try anyway) — if it fails outright (<3 stars), the seed attempt is simply
    # skipped and the ladder proceeds exactly as if no hint had been given.
    #
    # The seed is skipped outright when the previous solve's center lies outside this file's
    # own search area (position margin + half-diagonal FOV) — i.e. the previous solve was a
    # different target. That happens routinely once single GUI solves share one warm server
    # process, and a seed from an unrelated field can never be right.
    seed_in_range = False
    if center_hint_ra_deg is not None and center_hint_dec_deg is not None:
        r1, d1, r2, d2 = np.radians([ra_hint, dec_hint, center_hint_ra_deg, center_hint_dec_deg])
        sep_deg = np.degrees(np.arccos(np.clip(
            np.sin(d1) * np.sin(d2) + np.cos(d1) * np.cos(d2) * np.cos(r1 - r2), -1.0, 1.0)))
        seed_in_range = sep_deg <= radius_deg + (fov_radius_deg or 0.0)
    # The distortion hint is the previous frame's decision about ITS optics. A frame of
    # another field may come from another telescope (a batch of several folders, or the
    # GUI's warm server between single solves), so it gets the full check instead. Found
    # 2026-12-25: two sparse linear frames of one target made the next target, an M 15
    # frame that needs SIP order 3 (1.04 px), come out linear at 1.27 px.
    if not seed_in_range:
        distortion_hint = None
    # The previous frame's distortion terms (see the note above _sip_model), for the same field
    # only, for the same reason.
    dist_model = (_sip_model_from_json(distortion_model, data.shape[1], data.shape[0])
                  if seed_in_range else None)
    # The seed's scale is the previous solve's MEASURED scale when available, not the
    # FOCALLEN/XPIXSZ estimate — measured 2026-12-18 the header estimate is off by 3% on MObs
    # (5.009 vs 5.160 "/px) and 0.5% on the C11 (0.2572 vs 0.2586), i.e. 12-17px at the
    # frame edges, beyond refine_wcs's 8px pairing tolerance. With the header scale the seed
    # either failed on every C11 frame (paying the full ladder anyway) or, on MObs, refined
    # to a degraded WCS from a partial match set.
    seed_scale = scale_hint_arcsec if scale_hint_arcsec is not None else pixel_scale
    have_seed = (rotation_hint_deg is not None and parity_hint is not None and seed_scale is not None
                 and seed_in_range)

    # Track mode first (try_tracked_wcs): no full-frame detection. STARFIX_TRACK=0 turns it
    # off (used by the test harness to compare against the seeded path).
    if have_seed and os.environ.get("STARFIX_TRACK", "1") != "0":
        tracked = try_tracked_wcs(data, center_hint_ra_deg, center_hint_dec_deg, seed_scale,
                                  rotation_hint_deg, parity_hint, all_world, fwhm_candidates[0],
                                  distortion=dist_model)
        if tracked is not None:
            t_wcs, t_world, t_xy, t_rms, t_measured = tracked
            t_wcs, t_rms, t_sip = _maybe_distortion(t_wcs, t_rms, t_world, t_xy, data.shape, distortion_hint)
            if dist_model is not None and t_sip == 0 and t_rms > CARRIED_LINEAR_MAX_RMS_PX:
                tracked = None
        if tracked is not None:
            # Gaia IDs of the matched stars, for the same result shape as the other paths.
            t_ids = []
            if len(t_world):
                tree = cKDTree(np.column_stack([all_world.ra.deg, all_world.dec.deg]))
                _, ix = tree.query(np.column_stack([t_world.ra.deg, t_world.dec.deg]), k=1)
                t_ids = cat_ids[ix].tolist()
            summary = compute_solution_summary(t_wcs, header, data.shape[1], data.shape[0], t_rms)
            summary["compression"] = compression
            summary["distortion_order"] = t_sip
            return {
                "wcs": t_wcs,
                "num_detected": t_measured,
                "num_catalog": n_catalog,
                "num_matched": len(t_world),
                "matched_gaia_ids": t_ids,
                "rms_pixels": t_rms,
                "summary": summary,
                "fwhm_used": fwhm_candidates[0],
                "match_cap_used": None,
                "method": "track",
                "same_field": seed_in_range,
                "distortion_hint_used": distortion_hint,
                "distortion_model_used": dist_model is not None,
            }

    if have_seed:
        try:
            seed_detected, seed_detected_xy = _detect_for_fwhm(fwhm_candidates[0])
        except Exception:
            seed_detected = None
        if seed_detected is not None:
            seed = try_header_seeded_wcs(
                center_hint_ra_deg, center_hint_dec_deg, data.shape[1], data.shape[0], seed_scale,
                rotation_hint_deg, parity_hint, all_world, _undistort(dist_model, seed_detected_xy))
            if seed is not None:
                seed_wcs, seed_keep_cat, seed_keep_det, seed_rms_px = seed
                if dist_model is not None:
                    # Paired in distortion-free pixels; refit on the raw positions (see the note
                    # above _sip_model).
                    seed_wcs, seed_rms_px = _raw_linear_fit(all_world[seed_keep_cat],
                                                            seed_detected_xy[seed_keep_det])
                seed_wcs, seed_rms_px, seed_sip = _maybe_distortion(
                    seed_wcs, seed_rms_px, all_world[seed_keep_cat], seed_detected_xy[seed_keep_det], data.shape,
                    distortion_hint)
                if dist_model is not None and seed_sip == 0 and seed_rms_px > CARRIED_LINEAR_MAX_RMS_PX:
                    seed = None
            if seed is not None:
                matched_ids = cat_ids[seed_keep_cat]
                summary = compute_solution_summary(
                    seed_wcs, header, data.shape[1], data.shape[0], seed_rms_px)
                summary["compression"] = compression
                summary["distortion_order"] = seed_sip
                return {
                    "wcs": seed_wcs,
                    "num_detected": len(seed_detected),
                    "num_catalog": n_catalog,
                    "num_matched": len(seed_keep_cat),
                    "matched_gaia_ids": matched_ids.tolist(),
                    "rms_pixels": seed_rms_px,
                    "summary": summary,
                    "fwhm_used": fwhm_candidates[0],
                    "match_cap_used": None,
                    "same_field": seed_in_range,
                    "distortion_hint_used": distortion_hint,
                    "distortion_model_used": dist_model is not None,
                }

    tree = cKDTree(catalog_xy)

    def _fit_match(label, transform, matched):
        """WCS from one successful astroalign match; raises if the fit shows it was wrong."""
        fwhm_used, match_cap_used, mirrored = label
        src_matched, tgt_matched = matched
        if mirrored:
            src_matched = src_matched * np.array([-1.0, 1.0])
        detected, detected_xy = _detect_for_fwhm(fwhm_used)
        dist, idx = tree.query(tgt_matched, k=1)
        if np.any(dist > 1e-6):
            raise RuntimeError("Matched target points did not map cleanly back to catalog entries.")

        matched_ra = cat_ra[idx]
        matched_dec = cat_dec[idx]
        matched_ids = cat_ids[idx]

        # photutils centroids are 0-based, and so is astropy's fit_wcs_from_points (like
        # world_to_pixel/pixel_to_world; the FITS 1-based CRPIX is handled inside astropy).
        # Until 2026-12-22 a +1 was added here and in refine_wcs, which shifted every written
        # WCS by 1 px in x and y: residuals on real C11 frames fell from ~1.95 to ~1.3 px RMS
        # once removed (M 15, GJ 3470).
        px = src_matched[:, 0]
        py = src_matched[:, 1]

        world_coords = SkyCoord(ra=matched_ra, dec=matched_dec, unit="deg", frame="icrs")
        wcs = fit_wcs_from_points((px, py), world_coords)

        refined_wcs, keep_cat, keep_det = refine_wcs(wcs, all_world, detected_xy)

        refined = keep_cat is not None and len(keep_cat) >= len(idx)
        if refined:
            wcs = refined_wcs
            matched_ids = cat_ids[keep_cat]
            fit_x, fit_y = wcs.world_to_pixel(all_world[keep_cat])
            residual_px = np.hypot(fit_x - detected_xy[keep_det, 0], fit_y - detected_xy[keep_det, 1])
            num_matched = len(keep_cat)
            fit_world, fit_xy = all_world[keep_cat], detected_xy[keep_det]
        else:
            fit_x, fit_y = wcs.world_to_pixel(world_coords)
            residual_px = np.hypot(fit_x - src_matched[:, 0], fit_y - src_matched[:, 1])
            num_matched = len(idx)
            fit_world, fit_xy = world_coords, src_matched

        rms_px = float(np.sqrt(np.mean(residual_px**2)))
        # Every fit is checked, refined or not: chance matches that refine_wcs grew came back at
        # 4.75-5.6 px with 19-52 stars (see FULL_SOLVE_MAX_RMS_PX). A distorted field does not
        # reach this before SIP: refinement keeps only stars within 8 px, and a real M 15 frame
        # warped with 150 px of barrel distortion at the corners refined to 1.7-2.1 px.
        if rms_px > FULL_SOLVE_MAX_RMS_PX:
            raise RuntimeError(f"Match rejected: fit RMS {rms_px:.1f} px over {FULL_SOLVE_MAX_RMS_PX} px "
                               f"({num_matched} stars, fwhm={fwhm_used:.1f} match_cap={match_cap_used}"
                               f"{', mirrored' if mirrored else ''})")
        if num_matched < FULL_SOLVE_MIN_STARS:
            # See FULL_SOLVE_MIN_STARS.
            raise RuntimeError(f"Match rejected: {num_matched} stars, fewer than {FULL_SOLVE_MIN_STARS} "
                               f"(fwhm={fwhm_used:.1f} match_cap={match_cap_used}"
                               f"{', mirrored' if mirrored else ''})")
        return (fwhm_used, match_cap_used, detected, wcs, matched_ids, num_matched, rms_px, fit_world, fit_xy)

    (fwhm_used, match_cap_used, detected, wcs, matched_ids, num_matched, rms_px, fit_world, fit_xy), _ = \
        find_transform_race_interleaved(
            fwhm_candidates, _detect_for_fwhm, match_cap_candidates, match_catalog_full,
            attempt_timeout_sec=attempt_timeout_sec, overall_budget_sec=overall_budget_sec,
            accept_fn=_fit_match,
            # Frames whose parity matches the catalog projection as-is are "flipped/mirrored"
            # in compute_solution_summary's terms (det CD > 0: every C11, MObs frame tested);
            # the other parity needs the mirrored attempts.
            # Only for the same field: the GUI's warm server carries the parity from an earlier,
            # unrelated image, which may come from another camera.
            mirrored_first=(parity_hint == "normal (not mirrored)" and seed_in_range))

    wcs, rms_px, full_sip = _maybe_distortion(wcs, rms_px, fit_world, fit_xy, data.shape, distortion_hint)

    summary = compute_solution_summary(wcs, header, data.shape[1], data.shape[0], rms_px)
    summary["compression"] = compression
    summary["distortion_order"] = full_sip

    return {
        "wcs": wcs,
        "num_detected": len(detected),
        "num_catalog": n_catalog,
        "num_matched": num_matched,
        "matched_gaia_ids": matched_ids.tolist(),
        "rms_pixels": rms_px,
        "summary": summary,
        "fwhm_used": fwhm_used,
        "match_cap_used": match_cap_used,
        "same_field": seed_in_range,
        "distortion_hint_used": distortion_hint,
    }


def compute_solution_summary(wcs, header, naxis1: int, naxis2: int, rms_px: float) -> dict:
    """Derive a human/machine-readable summary of a solved WCS: center
    coordinates, pixel scale, field of view, rotation/parity, and focal
    length — both as reported in the header and as back-derived from the
    actual solved pixel scale (a useful cross-check: a real mismatch between
    the two indicates the header's FOCALLEN/XPIXSZ don't match reality).
    """
    center_x, center_y = (naxis1 + 1) / 2.0, (naxis2 + 1) / 2.0
    center_ra, center_dec = wcs.wcs_pix2world(center_x, center_y, 1)
    center_ra, center_dec = float(center_ra), float(center_dec)
    center_coord = SkyCoord(ra=center_ra, dec=center_dec, unit="deg", frame="icrs")

    cd = wcs.wcs.cd if hasattr(wcs.wcs, "cd") and np.any(wcs.wcs.cd) else wcs.pixel_scale_matrix
    cd1_1, cd1_2 = cd[0, 0], cd[0, 1]
    cd2_1, cd2_2 = cd[1, 0], cd[1, 1]

    scale_x_arcsec = float(np.hypot(cd1_1, cd2_1)) * 3600.0
    scale_y_arcsec = float(np.hypot(cd1_2, cd2_2)) * 3600.0
    pixel_scale_arcsec = (scale_x_arcsec + scale_y_arcsec) / 2.0

    rotation_deg = float(np.degrees(np.arctan2(cd2_1, cd1_1)))
    determinant = cd1_1 * cd2_2 - cd1_2 * cd2_1
    parity = "flipped/mirrored" if determinant > 0 else "normal (not mirrored)"

    fov_width_arcmin = naxis1 * pixel_scale_arcsec / 60.0
    fov_height_arcmin = naxis2 * pixel_scale_arcsec / 60.0

    focal_length_header_mm = header.get("FOCALLEN")
    xpixsz_um = header.get("XPIXSZ")
    focal_length_derived_mm = None
    if xpixsz_um is not None:
        focal_length_derived_mm = 206265.0 * (xpixsz_um / 1000.0) / pixel_scale_arcsec

    return {
        "center_ra_deg": center_ra,
        "center_dec_deg": center_dec,
        "center_ra_hms": center_coord.ra.to_string(unit="hourangle", sep=":", precision=2, pad=True),
        "center_dec_dms": center_coord.dec.to_string(unit="deg", sep=":", precision=1, alwayssign=True, pad=True),
        "pixel_scale_arcsec": pixel_scale_arcsec,
        "pixel_scale_x_arcsec": scale_x_arcsec,
        "pixel_scale_y_arcsec": scale_y_arcsec,
        "fov_width_arcmin": fov_width_arcmin,
        "fov_height_arcmin": fov_height_arcmin,
        "rotation_deg": rotation_deg,
        "parity": parity,
        "focal_length_header_mm": focal_length_header_mm,
        "focal_length_derived_mm": focal_length_derived_mm,
        "rms_arcsec": rms_px * pixel_scale_arcsec,
        # Raw WCS terms, straight from the fitted solution rather than re-derived from the
        # rounded summary fields above — added for ASTAP-compatible mode's .ini sidecar,
        # which needs these exact values, not an approximation reconstructed from them.
        "crpix1": center_x,
        "crpix2": center_y,
        "cd1_1": float(cd1_1),
        "cd1_2": float(cd1_2),
        "cd2_1": float(cd2_1),
        "cd2_2": float(cd2_2),
        # SIP terms (None for a linear WCS): the next frame of a batch worker starts from them,
        # and StarFix passes the batch's first frame's to its other workers (SolveSummary.Sip).
        # See the note above _sip_model. An extra key, so other callers of solve.exe's JSON
        # are unaffected.
        "sip": _sip_model(wcs, naxis1, naxis2),
        "naxis1": int(naxis1),
        "naxis2": int(naxis2),
    }


def format_solution_summary(result: dict) -> str:
    s = result["summary"]
    lines = [
        "=== Plate Solve Summary ===",
        f"Center (RA, Dec):    {s['center_ra_hms']}  {s['center_dec_dms']}",
        f"                     ({s['center_ra_deg']:.6f}, {s['center_dec_deg']:.6f}) deg",
        f"Pixel scale:         {s['pixel_scale_arcsec']:.4f} \"/px "
        f"(x={s['pixel_scale_x_arcsec']:.4f}, y={s['pixel_scale_y_arcsec']:.4f})",
        f"Field of view:       {s['fov_width_arcmin']:.2f}' x {s['fov_height_arcmin']:.2f}'",
        f"Rotation:            {s['rotation_deg']:.2f} deg   Parity: {s['parity']}",
    ]
    if s["focal_length_header_mm"] is not None:
        lines.append(f"Focal length (header): {s['focal_length_header_mm']:.1f} mm")
    if s["focal_length_derived_mm"] is not None:
        lines.append(f"Focal length (derived from solve): {s['focal_length_derived_mm']:.1f} mm")
    if s.get("compression"):
        lines.append(f"Compressed FITS:     {COMPRESSION_LABELS.get(s['compression'], s['compression'])}")
    lines.extend([
        f"Detected / Catalog / Matched: {result['num_detected']} / {result['num_catalog']} / {result['num_matched']}",
        f"RMS residual:        {result['rms_pixels']:.3f} px  ({s['rms_arcsec']:.3f}\")",
    ])
    return "\n".join(lines)


def write_wcs_to_file(filepath: str, wcs):
    """Write a solved WCS into a FITS file's image header, in place.

    Sets PLTSOLVD=True alongside the WCS keywords — the same flag ASTAP
    writes and the rest of this pipeline (FITS Calibrator, TransitLab) reads
    to determine solved status, so downstream tools recognize the result.

    Writes into whichever HDU actually holds the 2D image data, not blindly HDU 0 — for
    an ordinary single-HDU FITS file that's the same thing, but for a .fz tile-compressed
    file HDU 0 is just an empty shell and the real image (where these keywords need to
    actually live to be found again) is in a CompImageHDU at index 1. Writing to the empty
    shell would silently "succeed" while never actually recording the solve anywhere a
    reader would look.
    """
    hdul = fits.open(filepath, mode="update", memmap=False)
    try:
        # Every HDU is located before the header changes: astropy finds the next HDU from the
        # current header's size, so locating it after a header grew read from the wrong place
        # ("Header missing END card").
        hdul.readall()
        idx = _find_image_hdu_index(hdul)
        if idx < 0:
            raise ValueError(f"No 2D image data found in {filepath}")
        header = hdul[idx].header
        replaced = remove_wcs_keywords(header)
        for key, value, comment in wcs_cd_cards(wcs):
            header[key] = (value, comment)
        header["PLTSOLVD"] = (True, "StarFix plate solution")
        stamp = Time.now().utc.isot[:19]
        header.add_history(f"StarFix solve {stamp}Z" + (": replaced previous WCS" if replaced else ""))
        if not hdul._wasresized():
            hdul.close()            # the header fits its blocks: rewritten in place
            return
        _write_resized(hdul, filepath)
    except BaseException:
        if not hdul._file.closed:
            hdul._file.close()      # don't let close() flush a half-done change
        raise


def _write_resized(hdul, filepath):
    """The header no longer fits its blocks, so the whole file has to be rewritten. astropy's
    own flush (astropy 6.1.7 HDUList._flush_resize) writes a temporary file, then
    `os.remove(self._file.name)` and `os.rename(name, old_name)`: a solver killed between
    those two lines (Cancel in Batch Solve kills it at once) leaves the frame only under the
    temporary name. Here the new file is written completely first and then swapped in with
    os.replace, a single rename over the original, so at every moment the frame exists under
    its own name, old or new. The HDUs are copied the way astropy's flush copies them
    (_writeto(inplace=True, copy=True)), so compressed tiles stay byte-identical (#19)."""
    tmp = filepath + ".starfix-tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    try:
        with fits.HDUList.fromfile(tmp, mode="append") as out:
            for hdu in hdul:
                hdu._writeto(out._file, inplace=True, copy=True)
        mode = os.stat(filepath).st_mode
        hdul._file.close()          # Windows can't replace an open file; close() then skips its flush
        hdul.close()
        os.replace(tmp, filepath)
        os.chmod(filepath, mode)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# Issue #15: every keyword that describes the image's celestial WCS (or distortion on top of
# it). All of them are removed before a new solution is written, so the header carries exactly
# one description. EQUINOX/EPOCH are deliberately kept: capture software writes them for its
# own RA/DEC pointing keywords, and with RADESYS = 'ICRS' they don't affect the WCS.
_WCS_KEY_RE = re.compile(
    r"^(CD[12]_[12]|PC[12]_[12]|CDELT[12]|CROTA[12]|CRPIX[12]|CRVAL[12]|CTYPE[12]|CUNIT[12]"
    r"|CRDER[12]|CSYER[12]|LONPOLE|LATPOLE|WCSAXES|RADESYS|RADECSYS|MJDREF"
    r"|A_ORDER|B_ORDER|AP_ORDER|BP_ORDER|A_DMAX|B_DMAX"
    r"|A_\d+_\d+|B_\d+_\d+|AP_\d+_\d+|BP_\d+_\d+|PV[12]_\d+)$")


def remove_wcs_keywords(header) -> bool:
    """Removes every WCS/SIP keyword (see _WCS_KEY_RE). Returns True if any were present."""
    keys = [k for k in header.keys() if _WCS_KEY_RE.match(k)]
    for k in dict.fromkeys(keys):
        while k in header:
            del header[k]
    return bool(keys)


def wcs_cd_cards(wcs):
    """The solution as (key, value, comment) cards in CD-matrix form, the convention ASTAP,
    N.I.N.A., FITS Calibrator, TransitLab and VariLab read — plus ASTAP-style informational
    CDELT1/2 and CROTA1/2. With CDi_j present, FITS readers (wcslib/astropy included) take the
    matrix from CD and ignore CDELT/CROTA, so the informational values can't conflict."""
    cd = wcs.pixel_scale_matrix  # CD if the WCS has one, else PC x CDELT — same matrix either way
    crpix = wcs.wcs.crpix
    crval = wcs.wcs.crval
    # ASTAP's own convention, derived 2026-12-18 from ASTAP 'astap_cli -update' output on the
    # same frame in both parities (as-is, and mirrored left-right) and cross-checked against
    # ASTAP-written C11 frames: s = +1 if det(CD) > 0 else -1;
    # CDELT1 = s*|row 1|, CDELT2 = |row 2|, CROTA1 = atan2(-CD1_2, s*CD1_1),
    # CROTA2 = atan2(s*CD2_1, CD2_2). Matches ASTAP's values to the digits it writes.
    a, b, c, d = cd[0, 0], cd[0, 1], cd[1, 0], cd[1, 1]
    s = 1.0 if (a * d - b * c) > 0 else -1.0
    cdelt1 = float(s * np.hypot(a, b))
    cdelt2 = float(np.hypot(c, d))
    crota1 = float(np.degrees(np.arctan2(-b, s * a)))
    crota2 = float(np.degrees(np.arctan2(s * c, d)))
    return [
        ("WCSAXES", 2, "Number of WCS axes"),
        ("CTYPE1", "RA---TAN", "TAN (gnomonic) projection"),
        ("CTYPE2", "DEC--TAN", "TAN (gnomonic) projection"),
        ("CUNIT1", "deg", "Unit of CRVAL1 and CD1_*"),
        ("CUNIT2", "deg", "Unit of CRVAL2 and CD2_*"),
        ("RADESYS", "ICRS", "Gaia DR3 reference frame"),
        ("CRPIX1", float(crpix[0]), "Reference pixel X"),
        ("CRPIX2", float(crpix[1]), "Reference pixel Y"),
        ("CRVAL1", float(crval[0]), "RA at reference pixel (deg)"),
        ("CRVAL2", float(crval[1]), "Dec at reference pixel (deg)"),
        ("CD1_1", float(cd[0, 0]), "Transformation matrix"),
        ("CD1_2", float(cd[0, 1]), "Transformation matrix"),
        ("CD2_1", float(cd[1, 0]), "Transformation matrix"),
        ("CD2_2", float(cd[1, 1]), "Transformation matrix"),
        ("CDELT1", cdelt1, "Pixel scale X (deg/px), informational"),
        ("CDELT2", cdelt2, "Pixel scale Y (deg/px), informational"),
        ("CROTA1", crota1, "Image rotation (deg), informational"),
        ("CROTA2", crota2, "Image rotation (deg), informational"),
    ] + _sip_cards(wcs)


def _sip_cards(wcs):
    """SIP distortion cards (forward A/B and inverse AP/BP) when the solution has them; the
    CTYPEs become RA---TAN-SIP / DEC--TAN-SIP, the standard every SIP-aware reader looks for.
    Readers that ignore SIP still get the CD matrix, which is the linear part at CRPIX."""
    sip = getattr(wcs, "sip", None)
    if sip is None:
        return []
    cards = [("CTYPE1", "RA---TAN-SIP", "TAN projection + SIP distortion"),
             ("CTYPE2", "DEC--TAN-SIP", "TAN projection + SIP distortion")]
    for name, m, comment in (("A", sip.a, "forward"), ("B", sip.b, "forward"),
                             ("AP", sip.ap, "inverse"), ("BP", sip.bp, "inverse")):
        if m is None:
            continue
        order = m.shape[0] - 1
        cards.append((f"{name}_ORDER", order, f"SIP {comment} polynomial order"))
        for p in range(order + 1):
            for q in range(order + 1):
                if p + q <= order and m[p, q] != 0.0:
                    cards.append((f"{name}_{p}_{q}", float(m[p, q]), f"SIP {comment} coefficient"))
    return cards


def header_angle_deg(value, hours):
    """A header RA (hours=True) or DEC value in degrees, or None. Takes a number, a numeric
    string, or a sexagesimal string with spaces or colons ('05 34 31.94', '+22:00:52.2'): a
    sexagesimal RA is in hours by convention (FITS WCS Paper II and every catalog), a
    sexagesimal DEC in degrees, with a decimal point or comma. NINA and MObs write decimal
    degrees (checked 2026-12-25). Out of range (RA 0-360, DEC -90..90) gives None. The same rule
    as the app's AngleParseService."""
    def in_range(v):
        return v if (0.0 <= v < 360.0 if hours else -90.0 <= v <= 90.0) else None

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return in_range(float(value))
    text = str(value).strip()
    try:
        return in_range(float(text))
    except ValueError:
        pass
    parts = re.split(r"[\s:]+", text)
    if not 2 <= len(parts) <= 3:
        return None
    try:
        sign = -1.0 if parts[0].startswith("-") else 1.0
        nums = [abs(float(x.replace(",", ".").rstrip("."))) if i == 0 else float(x.replace(",", ".").rstrip("."))
                for i, x in enumerate(parts)]
    except ValueError:
        return None
    if any(x < 0 for x in nums[1:]) or any(x >= 60 for x in nums[1:]):
        return None
    v = sign * (nums[0] + sum(x / 60.0 ** (i + 1) for i, x in enumerate(nums[1:])))
    return in_range(v * 15.0 if hours else v)


def _resolve_ra_dec(filepath: str, ra: float, dec: float):
    """Returns (ra, dec) as floats, falling back to the file's own RA/DEC header
    keywords when either is not given. Raises ValueError if neither is available —
    shared by one-shot CLI mode and --server mode so both fall back identically.

    Checks the actual image HDU's header first, then the primary as a fallback — for an
    ordinary single-HDU file those are the same header, but for a .fz file the primary is
    an empty shell and RA/DEC (copied through unchanged by fpack, since they don't collide
    with any of its reserved Z-prefixed keywords) live on the compressed image HDU instead.
    """
    if ra is None or dec is None:
        with fits.open(filepath) as hdul:
            idx = _find_image_hdu_index(hdul)
            header = hdul[idx].header if idx >= 0 else hdul[0].header
            if ra is None:
                ra = header_angle_deg(header.get("RA", hdul[0].header.get("RA")), hours=True)
            if dec is None:
                dec = header_angle_deg(header.get("DEC", hdul[0].header.get("DEC")), hours=False)
        if ra is None or dec is None:
            raise ValueError("No RA/Dec hint given and none readable in the header (RA/DEC keywords).")
    return float(ra), float(dec)


def _build_json_envelope(result: dict, text: str) -> dict:
    return {
        "summary": result["summary"],
        "text": text,
        "num_detected": result["num_detected"],
        "num_catalog": result["num_catalog"],
        "num_matched": result["num_matched"],
        "rms_pixels": result["rms_pixels"],
        "fwhm_used": result["fwhm_used"],
        "match_cap_used": result["match_cap_used"],
        # Whether this frame paired its stars with a previous frame's distortion removed (track
        # or seeded solve with a carried SIP model; see the note above _sip_model).
        "distortion_model_used": bool(result.get("distortion_model_used", False)),
    }


def _distortion_hint(last, prev, since_check, recheck_every=20, field_has_distortion=False):
    """order_hint for the next frame of a batch worker (see fit_distortion), from the decisions
    of its last two frames. None = run the full cross-validation.

    "SIP order N" is carried forward after one frame. "Linear" only after two frames in a row:
    one weak frame (few matched stars, where SIP can't prove itself) must not lock the worker
    into linear fits. Measured 2026-12-24 on 102 HD 260655 frames: carrying a single linear
    decision left 15-20 frames linear at mean RMS 1.3 px; checking again after it, 1 frame
    (the weak one) and 1.00 px, at the same batch time. A field that really has no distortion
    still skips the check on 18 of every 20 frames.

    field_has_distortion: this worker carries SIP terms for the field (run_server's carry).
    Then "linear" is never carried: the optics have distortion, so a linear decision says the
    frame's stars were too few or too noisy to show it, not that it went away. Found 2026-12-27
    on V1298 Tau 2026-12-20 SR: two such frames (36-39 stars) locked a worker linear for 20
    frames at 0.75-0.97" from Gaia, where the cross-validation would have chosen SIP.
    """
    if last is None or since_check >= recheck_every:
        return None
    if last > 0:
        return last
    if field_has_distortion:
        return None
    return 0 if prev == 0 else None


def run_server():
    """Persistent batch mode for StarFix's BatchSolverSession (Services/BatchSolverSession.cs):
    reads one JSON request per line from stdin ({"file","ra","dec","radius"}), solves it,
    writes one JSON response per line to stdout, flushing immediately so the caller sees each
    result without waiting for the whole batch to finish. Keeping this one process alive across
    an entire batch (instead of StarFix launching a fresh solve.exe per file, as it did before)
    is what lets gaia_catalog_lookup.py's module-level _pixel_cache actually pay off across a
    same-target batch — that part is a pure, unconditional win with no downside.

    NOTE: this used to also carry the previous file's winning FWHM/match-cap forward as a hint
    (solve()'s fwhm_hint/match_cap_hint params still support this). Rolled back after a real
    batch showed 20-40s (once 99s) gaps between otherwise-3-8s files. Root cause: unlike
    match_cap_hint (drawn from a small fixed set, deduped against the existing candidates),
    fwhm is a continuous value with no such guard — a hint that doesn't suit the next frame can
    still detect >=3 stars (looking plausible) and then burn through *all 4* match_cap attempts
    (each up to attempt_timeout_sec=60s) failing before the code ever falls through to the
    frame's own correct fwhm candidate — up to ~240s wasted on one bad guess, dwarfing whatever
    a good guess would have saved. The test data used to validate hint-carrying was identical
    copies of one file, which by construction always wants the identical hint — this failure
    mode (a hint that's actively wrong for the next real, different frame) could never have
    shown up there. Every request now gets solve()'s full, independent, unmodified ladder,
    exactly like one-shot CLI mode always has.

    Rotation/parity hint-carrying (below) is a different kind of shortcut and doesn't repeat
    that mistake: unlike FWHM, rotation/parity are physically stable camera+mount properties
    within a session (that stability is *why* the FWHM ladder exists but a rotation ladder
    doesn't need to), and solve()'s try_header_seeded_wcs has an explicit quality gate — a
    wrong hint (e.g. right after an undetected meridian flip) is rejected outright and falls
    through to the full ladder, never returned as a degraded result. Rejection is also cheap
    (one quick nearest-neighbor pass), unlike a bad FWHM guess which could burn a full
    60s-per-attempt ladder before falling back.

    A single bad file must never kill the whole session — unlike one-shot CLI mode (where an
    uncaught exception crashing the process is fine, since there's only ever one file), every
    exception here is caught and reported as {"ok": false, "error": ...} instead of propagating.
    """
    last_rotation_deg = None
    last_parity = None
    last_center_ra_deg = None
    last_center_dec_deg = None
    last_scale_arcsec = None
    # Distortion decisions of the last two frames (see _distortion_hint); re-checked with full
    # cross-validation every 20 frames in case conditions change.
    last_distortion = None
    prev_distortion = None
    since_distortion_check = 0
    # The SIP terms this worker carries for the current field, with their solution's scale,
    # rotation and parity (_update_carry, _seed_hints).
    carry = None
    base_race_env = None

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            ra, dec = _resolve_ra_dec(req["file"], req.get("ra"), req.get("dec"))
            # A batch's other workers start from the solution of the batch's first frame,
            # solved once with every core (BatchSolveService), instead of each paying a full
            # solve for its own first frame. Used only before this process has solved anything
            # itself; solve() still skips it if it's a different target, and its quality gates
            # reject it (falling back to a full solve) if it doesn't fit this frame.
            # Race width for this request only (BatchSolveService gives the shared first frame
            # the whole CPU budget; every later request uses the width the process started
            # with). _apply_race_cap_env reads the variable at each solve.
            if base_race_env is None:
                base_race_env = os.environ.get("STARFIX_RACE_MAX_WORKERS", "")
            if req.get("race_workers"):
                os.environ["STARFIX_RACE_MAX_WORKERS"] = str(int(req["race_workers"]))
            elif base_race_env:
                os.environ["STARFIX_RACE_MAX_WORKERS"] = base_race_env
            else:
                os.environ.pop("STARFIX_RACE_MAX_WORKERS", None)
            seed = req.get("seed")
            if seed and last_rotation_deg is None:
                last_rotation_deg = seed.get("rotation_deg")
                last_parity = seed.get("parity")
                last_center_ra_deg = seed.get("center_ra_deg")
                last_center_dec_deg = seed.get("center_dec_deg")
                last_scale_arcsec = seed.get("pixel_scale_arcsec")
                # The batch's first frame's SIP terms (StarFix 2.0.0 from 2026-12-27; absent or
                # null from older callers). solve() checks them and ignores anything malformed.
                carry = _carry_from(seed)
            hint = _distortion_hint(last_distortion, prev_distortion, since_distortion_check,
                                    field_has_distortion=carry is not None)
            seed_scale, seed_rotation = _seed_hints(carry, last_scale_arcsec, last_rotation_deg)
            result = solve(req["file"], ra, dec, float(req["radius"]),
                            rotation_hint_deg=seed_rotation, parity_hint=last_parity,
                            center_hint_ra_deg=last_center_ra_deg, center_hint_dec_deg=last_center_dec_deg,
                            scale_hint_arcsec=seed_scale, distortion_hint=hint,
                            distortion_model=carry["sip"] if carry else None)
            # solve() drops the hint for a frame of another field; that frame starts this
            # worker's distortion history afresh (its own two-in-a-row for "linear").
            if not result.get("same_field", True):
                last_distortion = prev_distortion = None
            carry = _update_carry(carry, result["summary"], result.get("same_field", True))
            if result.get("distortion_hint_used") is None:
                since_distortion_check = 0
            since_distortion_check += 1
            # A frame with too few matched stars to fit distortion (thin cloud, a sparse
            # field) decided nothing and is not recorded: before 2026-12-25 its "linear"
            # counted towards switching distortion off for the frames after it.
            if result["num_matched"] >= MIN_SIP_STARS:
                prev_distortion = last_distortion
                last_distortion = result["summary"].get("distortion_order", 0)

            write_wcs_to_file(req["file"], result["wcs"])
            text = format_solution_summary(result)
            response = {"ok": True, **_build_json_envelope(result, text)}
            last_rotation_deg = result["summary"]["rotation_deg"]
            last_parity = result["summary"]["parity"]
            last_center_ra_deg = result["summary"]["center_ra_deg"]
            last_center_dec_deg = result["summary"]["center_dec_deg"]
            last_scale_arcsec = result["summary"]["pixel_scale_arcsec"]
        except Exception as e:
            response = {"ok": False, "error": str(e)}

        print(json.dumps(response), flush=True)


def main():
    parser = argparse.ArgumentParser(description="Directed plate solver (MVP, Gaia DR3 + astroalign)")
    parser.add_argument("file", nargs="?", help="Path to FITS file (omit with --server)")
    parser.add_argument("--ra", type=float, help="Hint RA in degrees (defaults to header RA)")
    parser.add_argument("--dec", type=float, help="Hint Dec in degrees (defaults to header DEC)")
    parser.add_argument("-r", "--radius", type=float, default=0.5,
                         help="Position-uncertainty margin in degrees, added to the image's own FOV "
                              "(computed from FOCALLEN/XPIXSZ if present) to size the catalog search")
    parser.add_argument("--dry-run", action="store_true",
                         help="Solve only, do NOT write the WCS back into the file (default: writes "
                              "in place, like ASTAP)")
    parser.add_argument("--fwhm", type=float, default=None,
                         help="Expected stellar FWHM in pixels for detection (default: retry ladder "
                              "auto-estimated from pixel scale, starting at 1.5\" assumed seeing)")
    parser.add_argument("--threshold", type=float, default=6.0, help="Detection threshold in sigma above background")
    parser.add_argument("--json", action="store_true",
                         help="Print one JSON line to stdout instead of the human-readable summary "
                              "(used by StarFix's GUI, which parses stdout) — "
                              '{"summary": {...}, "text": "...", "num_detected", "num_catalog", '
                              '"num_matched", "rms_pixels"}')
    parser.add_argument("--server", action="store_true",
                         help="Persistent batch mode — read JSON requests from stdin, one file "
                              "per line, until EOF (see run_server's docstring). Used by StarFix's "
                              "Batch Solve instead of relaunching this exe per file.")
    sip = parser.add_mutually_exclusive_group()
    sip.add_argument("--sip", action="store_true",
                     help="Fit SIP lens-distortion terms when the field measurably needs them "
                          "(same as STARFIX_SIP=1). Only for software that reads SIP: a reader "
                          "that uses only the CD matrix is less accurate at the frame edges with "
                          "a SIP solution than with a linear one.")
    sip.add_argument("--no-sip", action="store_true",
                     help="Never fit distortion terms, overriding STARFIX_SIP (the default).")
    args = parser.parse_args()
    if args.sip:
        os.environ["STARFIX_SIP"] = "1"
    elif args.no_sip:
        os.environ["STARFIX_SIP"] = "0"

    if args.server:
        run_server()
        return

    if not args.file:
        print("A FITS file path is required unless --server is given.", file=sys.stderr)
        sys.exit(1)

    try:
        ra_hint, dec_hint = _resolve_ra_dec(args.file, args.ra, args.dec)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        sys.exit(1)

    try:
        result = solve(args.file, ra_hint, dec_hint, args.radius,
                        fwhm=args.fwhm, threshold_sigma=args.threshold)
    except UnsupportedCompressionError as e:
        print(str(e), file=sys.stderr)   # a plain message, not a traceback (issue #19)
        sys.exit(1)

    text = format_solution_summary(result)

    if not args.dry_run:
        write_wcs_to_file(args.file, result["wcs"])

    if args.json:
        print(json.dumps(_build_json_envelope(result, text)))
    else:
        print(text)
        if not args.dry_run:
            print(f"\nWCS written to {args.file}")
        else:
            print("\n[dry run] WCS NOT written to file")


if __name__ == "__main__":
    # Dispatched to before normal argparse-based main() — see _run_match_worker's docstring
    # for why this exe/script re-invokes itself this way instead of shelling out to a
    # separate worker script.
    if len(sys.argv) >= 4 and sys.argv[1] == "--_match-worker":
        _run_match_worker(sys.argv[2], sys.argv[3])
    else:
        # One-shot and server modes both end with os._exit instead of a normal interpreter
        # exit. A normal exit joins every ThreadPoolExecutor thread, including a detection
        # pass for a losing FWHM that was already running when the race was won — measured
        # 2026-12-18 at ~2s on a 20 MP frame, spent after the answer was already written.
        # Detection threads are read-only numpy work and every match worker is already
        # killed by then, so there is nothing left that needs to finish.
        exit_code = 0
        try:
            main()
        except SystemExit as e:
            if isinstance(e.code, int):
                exit_code = e.code
            elif e.code is not None:
                print(e.code, file=sys.stderr)
                exit_code = 1
        except BaseException:
            import traceback
            traceback.print_exc()
            exit_code = 1
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
        os._exit(exit_code)
