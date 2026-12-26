using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using StarFix.Models;

namespace StarFix.Services;

/// <summary>Runs a batch across a pool of persistent BatchSolverSession processes (issue #13),
/// each kept alive for the whole run so gaia_catalog_lookup.py's module-level catalog cache
/// stays warm. The pool size and each session's internal candidate-race width are both derived
/// from one "Max workers" budget so that files-in-flight × per-file race width never exceeds it
/// — outer and inner parallelism sharing a single CPU budget, which is the whole point: letting
/// them both run unbounded oversubscribes the CPU and is slower, not faster (see solve.py's
/// _run_one_race_attempt and _apply_race_cap_env). With budget 1 (or a single pending file) this
/// degrades to exactly the previous one-session, one-file-at-a-time behaviour.
///
/// NOTE: an earlier version of the batch runner also (a) narrowed the catalog search radius
/// after the first successful solve, and (b) carried the previous file's winning FWHM/match-cap
/// forward as a hint. Both were rolled back after real-world testing — see solve.py's
/// run_server() docstring for (b), and git history / plate_solver.md for (a). Both shared one
/// root cause: the validating test data was identical copies of one file, which can never expose
/// "a guess from file N is actively wrong for file N+1". Neither is reintroduced here.</summary>
public record BatchSolveSummary(int Solved, int Failed, int Skipped, double? MeanRmsPixels, int CalibrationSkipped = 0);

public static class BatchSolveService
{
    public static string CalibrationText(int n) => n > 0 ? $", {n} calibration file(s) skipped" : "";

    public static async Task<BatchSolveSummary> RunAsync(
        IReadOnlyList<string> filePaths, double radiusDeg, bool overwriteExisting,
        string? catalogDir, int maxWorkers, IProgress<string> progress,
        Action<SolveOutcome>? onResult, CancellationToken ct, bool resolveAlreadySolved = false)
    {
        // Pre-scan: already-solved files are reported and dropped up front, so the worker pool
        // only ever sees files that actually need solving. Covers both overwrite mode (source's
        // own PLTSOLVD header) and new-file mode (a "_solved_N" copy already exists alongside the
        // untouched source).
        var pending = new List<string>();
        int skipped = 0, calibration = 0;
        foreach (var path in filePaths)
        {
            ct.ThrowIfCancellationRequested();
            // Darks, flats, bias, master frames and bad-pixel masks are never solvable — skip
            // them rather than report them as failures (CalibrationFrameService).
            if (CalibrationFrameService.CalibrationKind(path) is { } kind)
            {
                calibration++;
                progress.Report($"{Path.GetFileName(path)} — calibration file ({kind}), skipping");
                continue;
            }
            // resolveAlreadySolved: the user chose "Continue anyway (they'll be re-solved)" in
            // the already-solved popup. Before, this check still skipped them all regardless.
            if (!resolveAlreadySolved && AlreadySolvedService.IsAlreadySolved(path))
            {
                skipped++;
                progress.Report($"{Path.GetFileName(path)} — already solved, skipping");
            }
            else pending.Add(path);
        }

        if (pending.Count == 0)
        {
            progress.Report($"Batch complete — 0 solved, 0 failed, {skipped} already solved (skipped){CalibrationText(calibration)}.");
            return new BatchSolveSummary(0, 0, skipped, null, calibration);
        }

        // One CPU budget, split between parallel sessions and each session's internal race.
        int budget = maxWorkers > 0 ? maxWorkers : Math.Min(Environment.ProcessorCount, 8);
        int sessionCount = Math.Max(1, Math.Min(budget, pending.Count));
        int racePerSession = Math.Max(1, budget / sessionCount);

        progress.Report($"Solving {pending.Count} file(s) across {sessionCount} parallel worker(s)" +
                        (racePerSession > 1 ? $", {racePerSession} race slots each" : "") +
                        (sessionCount > 1 ? "; the first file is solved with all of them and its solution shared" : "") + "…");

        var batchWatch = System.Diagnostics.Stopwatch.StartNew();
        int solved = 0, failed = 0, completed = 0;
        double rmsSum = 0;
        var accLock = new object();
        // Each session works through its own run of CONSECUTIVE files, so the previous file it
        // solved is usually the frame just before — the solver's seeded shortcut starts from
        // that previous solution. Handing files out in turn (session k got k, k+n, k+2n...)
        // made each session's "previous" frame n frames back: on 3-minute M 15 subs that is
        // 12+ minutes of drift, and the shortcut fell back to a full solve on most frames
        // (measured 2026-12-22: 5 of 24 seeded with 4 sessions). A session that finishes its
        // run takes the back half of the largest run still left, so none sits idle.
        var runs = new List<(int Next, int End)>();
        for (int s = 0; s < sessionCount; s++)
            runs.Add((pending.Count * s / sessionCount, pending.Count * (s + 1) / sessionCount));
        var runLock = new object();

        int TakeNext(int sessionIndex)
        {
            lock (runLock)
            {
                var (next, end) = runs[sessionIndex];
                if (next < end)
                {
                    runs[sessionIndex] = (next + 1, end);
                    return next;
                }
                // Own run finished: split the largest remaining run, keeping its front for its
                // owner and taking the back half (needs at least 2 files left to be worth it).
                int victim = -1, most = 1;
                for (int v = 0; v < runs.Count; v++)
                {
                    int left = runs[v].End - runs[v].Next;
                    if (left > most) { most = left; victim = v; }
                }
                if (victim < 0) return -1;
                var (vNext, vEnd) = runs[victim];
                int mid = vNext + (vEnd - vNext + 1) / 2;
                runs[victim] = (vNext, mid);
                runs[sessionIndex] = (mid + 1, vEnd);
                return mid;
            }
        }

        // Shared first solve: the first frame is solved by session 0 with the WHOLE worker budget
        // as its race width, while the other sessions wait; they then start from that solution
        // (the seeded shortcut) instead of each doing a full solve of its own first frame on one
        // core. Measured 2026-12-22 on the AstroPC (Intel N100, 4 cores): four parallel one-core
        // full solves took ~69 s, one four-core full solve 10.7 s. A seed that doesn't fit a
        // session's first frame (another target, a meridian flip, too much drift) is rejected by
        // the solver's own gates and that frame gets a normal full solve.
        bool shareFirst = sessionCount > 1;
        var firstSolution = new TaskCompletionSource<SolveSummary?>(TaskCreationOptions.RunContinuationsAsynchronously);
        if (!shareFirst) firstSolution.TrySetResult(null);

        var sessions = new List<BatchSolverSession>();
        try
        {
            for (int s = 0; s < sessionCount; s++)
            {
                // Every session starts at its share of the budget. The shared first frame gets the
                // whole budget as a one-request override (raceWorkers below): starting session 0
                // with the whole budget kept it for the entire batch, so with 4 workers on 4
                // cores up to 7 match workers ran at once (code review 2026-12-25).
                var session = new BatchSolverSession();
                session.Start(catalogDir, racePerSession);
                sessions.Add(session);
            }

            // Each session takes files from its own run (TakeNext) until none are left anywhere.
            // The real solving runs in the Python subprocesses (truly parallel); the C# side just
            // awaits each process's JSON reply. All await continuations marshal back to the UI
            // sync-context captured by the caller, so onResult (which mutates the results
            // ObservableCollection) and the accounting below stay single-threaded in practice —
            // the lock/Interlocked are belt-and-suspenders in case that ever changes.
            async Task RunSession(BatchSolverSession session, int sessionIndex)
            {
                SolveSummary? seed = null;
                if (sessionIndex != 0)
                    seed = await firstSolution.Task.WaitAsync(ct);
                try
                {
                    await RunSessionFiles(session, sessionIndex, seed);
                }
                finally
                {
                    // Session 0 sets this after its first file; this covers it ending early
                    // (cancel, error) so the other sessions never wait forever.
                    if (sessionIndex == 0) firstSolution.TrySetResult(null);
                }
            }

            async Task RunSessionFiles(BatchSolverSession session, int sessionIndex, SolveSummary? seed)
            {
                bool first = true;
                while (true)
                {
                    ct.ThrowIfCancellationRequested();
                    int i = TakeNext(sessionIndex);
                    if (i < 0) return;

                    var path = pending[i];
                    var name = Path.GetFileName(path);

                    double? ra = null, dec = null;
                    try
                    {
                        var header = FitsHeaderService.Read(path);
                        ra = header?.GetAngleDeg("RA", hours: true);
                        dec = header?.GetAngleDeg("DEC", hours: false);
                    }
                    catch (Exception ex)
                    {
                        progress.Report($"  ⚠  Could not read header from {name}: {ex.Message}");
                    }

                    // A solver process that died (an earlier file crashed it) is replaced, so the
                    // rest of this session's files are still solved.
                    if (!session.IsRunning)
                    {
                        progress.Report("  ⚠  A solver process stopped; starting a new one.");
                        await session.StopAsync();
                        session = new BatchSolverSession();
                        session.Start(catalogDir, racePerSession);
                        lock (sessions) sessions[sessionIndex] = session;
                    }

                    var fileWatch = System.Diagnostics.Stopwatch.StartNew();
                    SolveOutcome outcome;
                    try
                    {
                        outcome = await session.SolveOneAsync(path, ra, dec, radiusDeg, overwriteExisting, ct, seed,
                            raceWorkers: first && shareFirst && sessionIndex == 0 ? budget : 0);
                    }
                    catch (OperationCanceledException) when (ct.IsCancellationRequested)
                    {
                        throw;
                    }
                    catch (Exception ex)
                    {
                        // One file's error (locked file, a crashed solver, an unreadable reply)
                        // is that file's failure; it used to end the whole batch with "Batch
                        // failed" and drop the file from the report.
                        SessionLogService.Write($"[Batch] FAILED — {name} — {ex}");
                        outcome = new SolveOutcome { SourcePath = path, SolvedPath = path, Success = false, ErrorMessage = ex.Message };
                    }
                    seed = null; // only for this session's first file
                    first = false;
                    outcome.Elapsed = fileWatch.Elapsed;
                    if (sessionIndex == 0)
                        firstSolution.TrySetResult(outcome.Success ? outcome.Result?.Summary : null);
                    var took = DurationFormat.Format(fileWatch.Elapsed);

                    int done;
                    lock (accLock)
                    {
                        completed++;
                        done = completed;
                        if (outcome.Success) { solved++; rmsSum += outcome.Result?.RmsPixels ?? 0; }
                        else failed++;
                    }

                    progress.Report(outcome.Success
                        ? $"[{done}/{pending.Count}] ✓  {name} — {outcome.Result?.NumMatched}/{outcome.Result?.NumDetected} matched, RMS {outcome.Result?.RmsPixels:F2}px{outcome.Result?.DistortionLogSuffix}, {took}"
                        : $"[{done}/{pending.Count}] ✗  {name} — {outcome.ErrorMessage} ({took})");

                    onResult?.Invoke(outcome);
                }
            }

            // A shared cancellation token means a Cancel fires every active session's own
            // kill-the-process registration at once, so all in-flight solves abort promptly.
            await Task.WhenAll(sessions.Select((session, index) => RunSession(session, index)));
        }
        finally
        {
            List<BatchSolverSession> toStop;
            lock (sessions) toStop = sessions.ToList();
            foreach (var session in toStop)
                await session.StopAsync();
        }

        double? meanRms = solved > 0 ? rmsSum / solved : null;
        var meanRmsText = meanRms.HasValue ? $", mean RMS {meanRms:F2}px" : "";
        progress.Report($"Batch complete in {DurationFormat.Format(batchWatch.Elapsed)} — {solved} solved, {failed} failed, {skipped} already solved (skipped){CalibrationText(calibration)}{meanRmsText}.");
        return new BatchSolveSummary(solved, failed, skipped, meanRms, calibration);
    }
}
