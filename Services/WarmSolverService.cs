using System;
using System.Threading;
using System.Threading.Tasks;
using StarFix.Models;

namespace StarFix.Services;

/// <summary>Issue #17: keeps one `solve.exe --server` process warm for the GUI's single-file
/// Solve button, instead of launching a fresh solve.exe per click.
///
/// Measured 2026-12-18 on real frames: a fresh process costs ~0.7s of startup before it does
/// any work, reloads the Gaia catalog pixels from disk every time, and — the bigger win — has
/// no previous solution to start from. The warm server carries the last solve's rotation,
/// parity, scale and center forward, so solving the next frame of the same target takes the
/// seeded shortcut: ~0.1-0.2s instead of ~1.9s on MObs frames, ~3s instead of ~6s on 20 MP
/// C11 frames. A file from a different target simply runs the normal full solve (solve.py
/// skips the seed when the previous center is outside the new file's search area).
///
/// Only the GUI's single solve uses this. Headless --solve and astap-compat mode are one solve
/// per process anyway and keep using PlateSolveService's one-shot path; Batch Solve runs its
/// own pool of sessions.</summary>
public static class WarmSolverService
{
    private static readonly SemaphoreSlim _gate = new(1, 1);
    private static BatchSolverSession? _session;
    private static string? _sessionCatalogDir;

    /// <summary>Starts the warm process in the background so even the first click doesn't pay
    /// process startup. Safe to call more than once; failures are only logged (the first real
    /// solve will try again and report any error properly).</summary>
    public static void Prewarm(string? catalogDir)
    {
        if (!SolverRuntimeService.IsAvailable) return;
        _ = Task.Run(async () =>
        {
            try { await GetSessionAsync(catalogDir); }
            catch (Exception ex) { SessionLogService.Write($"[WarmSolver] Prewarm failed: {ex.Message}"); }
        });
    }

    public static async Task<SolveOutcome> SolveOneAsync(
        string sourcePath, double? ra, double? dec, double radiusDeg, bool overwriteExisting,
        string? catalogDir, CancellationToken ct)
    {
        // Missing solver: let the one-shot path produce its existing, user-facing error.
        if (!SolverRuntimeService.IsAvailable)
            return await PlateSolveService.SolveOneAsync(sourcePath, ra, dec, radiusDeg, overwriteExisting, catalogDir, ct);

        var session = await GetSessionAsync(catalogDir);
        return await session.SolveOneAsync(sourcePath, ra, dec, radiusDeg, overwriteExisting, ct);
    }

    /// <summary>Returns the running session, replacing it if it has died (crash, or killed by a
    /// mid-solve Cancel) or if the Gaia catalog folder has changed since it was started — the
    /// catalog location is fixed for a process's lifetime via STARFIX_GAIA_CATALOG_DIR.</summary>
    private static async Task<BatchSolverSession> GetSessionAsync(string? catalogDir)
    {
        await _gate.WaitAsync();
        try
        {
            if (_session is not null && _session.IsRunning
                && string.Equals(_sessionCatalogDir, catalogDir, StringComparison.OrdinalIgnoreCase)
                && _session.FitDistortion == SolverOptions.FitDistortion)
                return _session;

            if (_session is not null)
            {
                SessionLogService.Write(!_session.IsRunning
                    ? "[WarmSolver] Solver process is not running — starting a new one."
                    : _session.FitDistortion != SolverOptions.FitDistortion
                        ? "[WarmSolver] Distortion setting changed — restarting the solver process."
                        : "[WarmSolver] Catalog folder changed — restarting the solver process.");
                await _session.StopAsync();
            }

            var session = new BatchSolverSession();
            session.Start(catalogDir);
            _session = session;
            _sessionCatalogDir = catalogDir;
            return session;
        }
        finally
        {
            _gate.Release();
        }
    }

    /// <summary>Closes the warm process on app exit (EOF on its stdin; it exits on its own).
    /// If StarFix itself dies without calling this, the server still exits: its stdin pipe
    /// closes with the parent process, which ends run_server()'s read loop.</summary>
    public static void Shutdown()
    {
        var session = _session;
        _session = null;
        if (session is null) return;
        // Called from the app's Exit event on the UI thread. Blocking that thread on StopAsync
        // directly deadlocked: StopAsync's awaits resume on the UI thread, which is the one
        // being blocked, so StarFix's window closed but the process never exited. Running it
        // on the thread pool (with a time limit) lets it finish.
        try { Task.Run(() => session.StopAsync()).Wait(TimeSpan.FromSeconds(5)); }
        catch { /* best-effort on exit */ }
    }
}
