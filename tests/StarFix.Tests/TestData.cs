using System;
using System.IO;
using System.Linq;
using System.Runtime.CompilerServices;

namespace StarFix.Tests;

/// <summary>Real frames for the tests, from environment variables (the same names the solver
/// tests in tests/solver use). A test whose data is missing is reported as skipped, never as
/// passed.
///   STARFIX_GAIA_CATALOG_DIR  the Gaia catalog folder
///   STARFIX_TEST_HD260655     HD 260655 2026-12-16 SR NINA lights
///   STARFIX_TEST_CALIB        NINA master calibration frames (master_bias_*, master_dark_*,
///                             master_flat_*; IMAGETYP 'BIAS' / 'DARK' / 'FLAT')
///   STARFIX_TEST_M15          M 15 2026-10-29 calibrated frames *_CAL_WCS.fits
///   STARFIX_TEST_ASTAP        folder holding astap_cli.exe with its star database
///   STARFIX_TEST_HATP11       HAT-P-11 b 2025-09-07 SR NINA lights 0000, 0520-0535, 0604-0615 (C11,
///                             SIP order 3 field)
///   STARFIX_TEST_MOBS         a MObs night folder: lights (no IMAGETYP), Darks\Dark-C-*.FITS,
///                             and a results folder holding MasterDark.fits and
///                             working_artifacts\BadPixelMask*.fits</summary>
public static class TestData
{
    /// <summary>Runs before any test: StarFix's config, results history and session logs go to
    /// a temporary folder, never the real %AppData%\StarFix.</summary>
    [ModuleInitializer]
    public static void Init()
    {
        var dir = Path.Combine(Path.GetTempPath(), "starfix_tests_appdata_" + Environment.ProcessId);
        Directory.CreateDirectory(dir);
        Environment.SetEnvironmentVariable("STARFIX_DATA_DIR", dir);
        StarFix.Services.SessionLogService.Initialize("tests");
    }

    public static string? Dir(string name)
    {
        var d = Environment.GetEnvironmentVariable(name);
        return !string.IsNullOrWhiteSpace(d) && Directory.Exists(d) ? d : null;
    }

    public static string[] Frames(string env, string pattern) =>
        Directory.GetFiles(Dir(env)!, pattern).OrderBy(f => f).ToArray();

    public static string CopyTo(string dir, string src, string? name = null)
    {
        var dst = Path.Combine(dir, name ?? Path.GetFileName(src));
        File.Copy(src, dst);
        return dst;
    }

    public static string TempDir()
    {
        var d = Path.Combine(Path.GetTempPath(), "starfix_test_" + Guid.NewGuid().ToString("N")[..8]);
        Directory.CreateDirectory(d);
        return d;
    }
}

/// <summary>[AvaloniaFact] (runs on the headless Avalonia UI thread) that is skipped when any
/// of the named data folders is not set.</summary>
[Xunit.Sdk.XunitTestCaseDiscoverer("Avalonia.Headless.XUnit.AvaloniaUIFactDiscoverer", "Avalonia.Headless.XUnit")]
public sealed class DataAvaloniaFactAttribute : FactAttribute
{
    public DataAvaloniaFactAttribute(params string[] envNames)
    {
        foreach (var n in envNames)
            if (TestData.Dir(n) is null) { Skip = $"needs {n}"; break; }
    }
}

/// <summary>[Fact] that is skipped when any of the named data folders is not set.</summary>
public sealed class DataFactAttribute : FactAttribute
{
    public DataFactAttribute(params string[] envNames)
    {
        foreach (var n in envNames)
            if (TestData.Dir(n) is null) { Skip = $"needs {n}"; break; }
    }
}
