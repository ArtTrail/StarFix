using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using StarFix.Models;
using StarFix.Services;

namespace StarFix.Tests;

/// <summary>Batch Solve when things go wrong, through BatchSolveService.RunAsync and the real
/// solve.exe sessions, on copies of real frames.</summary>
[Collection("solver")]
public class BatchResilienceTests
{
    sealed class Log : IProgress<string>
    {
        public readonly List<string> Lines = new();
        public void Report(string value) { lock (Lines) Lines.Add(value); }
    }

    static string? Catalog => TestData.Dir("STARFIX_GAIA_CATALOG_DIR");

    static Task<BatchSolveSummary> Run(IReadOnlyList<string> files, bool overwrite, int workers,
        Log log, Action<SolveOutcome>? onResult = null) =>
        BatchSolveService.RunAsync(files, 0.5, overwrite, Catalog, workers, log, onResult,
            CancellationToken.None, resolveAlreadySolved: true);

    [DataFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655")]
    public async Task FileHeldOpenByAnotherProgramFailsAlone()
    {
        // New-file mode copies each frame first; a frame another program holds open exclusively
        // makes that copy throw inside SolveOneAsync. That used to end the batch ("Batch failed")
        // with no summary and the file missing from the report.
        var tmp = TestData.TempDir();
        try
        {
            var src = TestData.Frames("STARFIX_TEST_HD260655", "*_LIGHT_*.fits");
            var files = new[] { 1, 2, 3 }.Select(i => TestData.CopyTo(tmp, src[i])).ToList();
            var log = new Log();
            var outcomes = new List<SolveOutcome>();
            BatchSolveSummary summary;
            using (new FileStream(files[1], FileMode.Open, FileAccess.Read, FileShare.None))
                summary = await Run(files, overwrite: false, workers: 1, log, o => { lock (outcomes) outcomes.Add(o); });
            Assert.Equal(2, summary.Solved);
            Assert.Equal(1, summary.Failed);
            Assert.Equal(3, outcomes.Count);
            Assert.False(outcomes.Single(o => o.SourcePath == files[1]).Success);
        }
        finally { Directory.Delete(tmp, true); }
    }

    [DataFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655")]
    public async Task CrashedSolverIsReplaced()
    {
        // The solver process dies after the first file (killed here; in the field, a crash).
        // The session's remaining files used to throw "not running" and end the batch.
        var tmp = TestData.TempDir();
        try
        {
            var src = TestData.Frames("STARFIX_TEST_HD260655", "*_LIGHT_*.fits");
            var files = new[] { 1, 2, 3, 4 }.Select(i => TestData.CopyTo(tmp, src[i])).ToList();
            var log = new Log();
            int results = 0;
            var summary = await Run(files, overwrite: true, workers: 1, log, _ =>
            {
                if (Interlocked.Increment(ref results) != 1) return;
                foreach (var p in OurSolverProcesses()) { p.Kill(); p.WaitForExit(); }
            });
            Assert.Equal(4, summary.Solved);
            Assert.Contains(log.Lines, l => l.Contains("starting a new one"));
        }
        finally { Directory.Delete(tmp, true); }
    }

    [DataFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655", "STARFIX_TEST_M15")]
    public async Task OnlyTheSharedFirstFrameGetsTheWholeBudget()
    {
        // Budget 2 with 2 sessions: each session races 1 wide; the shared first frame 2 wide.
        // Session 0 used to be started 2 wide and stay so: its later full solves raced 2 wide
        // beside session 1, over the budget. Alternating targets force full solves; the solver
        // logs "[race] N workers" for each to stderr, which StarFix copies into the session log.
        var tmp = TestData.TempDir();
        try
        {
            var hd = TestData.Frames("STARFIX_TEST_HD260655", "*_LIGHT_*.fits");
            var m15 = TestData.Frames("STARFIX_TEST_M15", "*_CAL_WCS.fits");
            var files = new List<string>
            {
                TestData.CopyTo(tmp, hd[1]), TestData.CopyTo(tmp, m15[30]),
                TestData.CopyTo(tmp, hd[2]), TestData.CopyTo(tmp, m15[31]),
            };
            var widths = new List<string>();
            void OnLine(string l) { var m = Regex.Match(l, @"\[race\] (\d+) workers"); if (m.Success) lock (widths) widths.Add(m.Groups[1].Value); }
            SessionLogService.LineWritten += OnLine;
            try { await Run(files, overwrite: true, workers: 2, new Log()); }
            finally { SessionLogService.LineWritten -= OnLine; }
            Assert.Single(widths, "2");
            Assert.True(widths.Count >= 2, "setup: expected more than one full solve");
            Assert.All(widths.Where(w => w != "2"), w => Assert.Equal("1", w));
        }
        finally { Directory.Delete(tmp, true); }
    }

    [DataFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655")]
    public async Task SexagesimalHeaderPosition()
    {
        // RA = '06 38 ...' used to become 63800-something degrees (NumericParseService removes
        // every space) and the solve searched the wrong sky.
        var tmp = TestData.TempDir();
        try
        {
            var f = TestData.CopyTo(tmp, TestData.Frames("STARFIX_TEST_HD260655", "*_LIGHT_*.fits")[3]);
            var h = FitsHeaderService.Read(f);
            double ra = h.GetDouble("RA")!.Value, dec = h.GetDouble("DEC")!.Value;
            Fits.SetString(f, "RA", Sexa(ra / 15, false));
            Fits.SetString(f, "DEC", Sexa(dec, true));
            var read = FitsHeaderService.Read(f);
            Assert.Equal(ra, read.GetAngleDeg("RA", hours: true)!.Value, 3);
            Assert.Equal(dec, read.GetAngleDeg("DEC", hours: false)!.Value, 3);
            var summary = await Run(new[] { f }, overwrite: true, workers: 1, new Log());
            Assert.Equal(1, summary.Solved);
        }
        finally { Directory.Delete(tmp, true); }
    }

    static string Sexa(double v, bool signed)
    {
        var sign = v < 0 ? "-" : signed ? "+" : "";
        v = Math.Abs(v);
        int a = (int)v; double m = (v - a) * 60; int b = (int)m; double c = (m - b) * 60;
        return $"{sign}{a:00} {b:00} {c.ToString("00.00", System.Globalization.CultureInfo.InvariantCulture)}";
    }

    /// <summary>solve.exe processes started from this test run's own copy of the solver (never
    /// an installed StarFix's).</summary>
    static IEnumerable<Process> OurSolverProcesses()
    {
        foreach (var p in Process.GetProcessesByName("solve"))
        {
            string? path = null;
            try { path = p.MainModule?.FileName; } catch { }
            if (string.Equals(path, SolverRuntimeService.ExePath, StringComparison.OrdinalIgnoreCase)) yield return p;
        }
    }
}
