using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using StarFix.Models;
using StarFix.Services;

namespace StarFix.Tests;

/// <summary>Batch Solve end to end through BatchSolveService.RunAsync, the real solve.exe
/// --server sessions and their stdout reader (Windows CR LF lines), on copies of real frames.</summary>
[Collection("solver")]
public class BatchSolveTests
{
    sealed class Log : IProgress<string>
    {
        public readonly List<string> Lines = new();
        public void Report(string value) { lock (Lines) Lines.Add(value); }
    }

    [DataFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655", "STARFIX_TEST_CALIB")]
    public async Task CalibrationSkippedLightsSolvedDistortionRead()
    {
        Assert.True(SolverRuntimeService.IsAvailable, "solve.exe not found at " + SolverRuntimeService.ExePath);
        var lights = Directory.GetFiles(TestData.Dir("STARFIX_TEST_HD260655")!, "*_LIGHT_*.fits").OrderBy(f => f).ToArray();
        var dark = Directory.GetFiles(TestData.Dir("STARFIX_TEST_CALIB")!, "master_dark_*.fits", SearchOption.AllDirectories).OrderBy(f => f).First();
        var tmp = TestData.TempDir();
        bool sip = SolverOptions.FitDistortion;
        try
        {
            var files = new List<string>();
            foreach (var src in new[] { lights[1], lights[2], dark })
            {
                var dst = Path.Combine(tmp, Path.GetFileName(src));
                File.Copy(src, dst);
                files.Add(dst);
            }
            SolverOptions.FitDistortion = true;
            var outcomes = new List<SolveOutcome>();
            var log = new Log();
            var summary = await BatchSolveService.RunAsync(files, 0.5, overwriteExisting: true,
                TestData.Dir("STARFIX_GAIA_CATALOG_DIR"), maxWorkers: 2, log,
                o => { lock (outcomes) outcomes.Add(o); }, CancellationToken.None, resolveAlreadySolved: true);

            Assert.Equal(1, summary.CalibrationSkipped);
            Assert.Equal(2, summary.Solved);
            Assert.Equal(0, summary.Failed);
            Assert.Contains(log.Lines, l => l.Contains("calibration file (dark), skipping"));
            Assert.All(outcomes, o =>
            {
                Assert.True(o.Success, o.ErrorMessage);
                Assert.NotNull(o.Result!.Summary.DistortionOrder);         // read from the solver's JSON
                Assert.Contains("Distortion:", o.Result.DisplayText);      // what the Results card shows
            });
        }
        finally
        {
            SolverOptions.FitDistortion = sip;
            Directory.Delete(tmp, true);
        }
    }
}
