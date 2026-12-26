using System;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using StarFix.Services;

namespace StarFix.Tests;

/// <summary>StarFix.exe --astap-compat against the real astap_cli on the same frames, normal parity
/// end to end, mirrored on ASTAP's own solution: the .ini sidecar's CDELT/CROTA must follow ASTAP's convention.</summary>
[Collection("solver")]
public class AstapCompatTests
{
    static System.Collections.Generic.Dictionary<string, double> ReadIni(string path) =>
        File.ReadAllLines(path).Where(l => l.Contains('=') && !l.StartsWith("CMDLINE") && !l.StartsWith("PLTSOLVD"))
            .Select(l => l.Split('=', 2))
            .ToDictionary(p => p[0].Trim(), p => double.Parse(p[1].Trim(), CultureInfo.InvariantCulture));

    static void Run(string exe, string args, string workDir)
    {
        var psi = new ProcessStartInfo(exe, args) { WorkingDirectory = workDir, UseShellExecute = false, CreateNoWindow = true,
            RedirectStandardOutput = true, RedirectStandardError = true };
        using var p = Process.Start(psi)!;
        p.StandardOutput.ReadToEnd(); p.StandardError.ReadToEnd();
        Assert.True(p.WaitForExit(300_000));
    }

    static System.Collections.Generic.Dictionary<string, double> ReadSolved(string fits)
    {
        var ini = Path.ChangeExtension(fits, ".ini");
        Assert.True(File.Exists(ini) && File.ReadAllText(ini).Contains("PLTSOLVD=T"), $"not solved: {ini}");
        return ReadIni(ini);
    }

    static void Compare(System.Collections.Generic.Dictionary<string, double> astap,
        System.Collections.Generic.Dictionary<string, double> starfix, string label)
    {
        Assert.True(Math.Sign(astap["CDELT1"]) == Math.Sign(starfix["CDELT1"]), $"{label}: CDELT1 sign");
        Assert.Equal(astap["CDELT1"], starfix["CDELT1"], 1e-6);
        Assert.Equal(astap["CDELT2"], starfix["CDELT2"], 1e-6);
        foreach (var k in new[] { "CROTA1", "CROTA2" })
        {
            var d = Math.Abs(((astap[k] - starfix[k]) % 360 + 540) % 360 - 180);
            Assert.True(d < 0.1, $"{label}: {k} ASTAP {astap[k]:F3} StarFix {starfix[k]:F3}");
        }
    }

    [DataFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_M15", "STARFIX_TEST_ASTAP")]
    public void IniMatchesAstapInBothParities()
    {
        var cfg = ConfigService.Load();
        cfg.GaiaCatalogPath = TestData.Dir("STARFIX_GAIA_CATALOG_DIR")!;
        ConfigService.Save(cfg);   // the temporary STARFIX_DATA_DIR, which StarFix.exe inherits
        var starfix = Path.Combine(AppContext.BaseDirectory, "StarFix.exe");
        var astap = Path.Combine(TestData.Dir("STARFIX_TEST_ASTAP")!, "astap_cli.exe");
        var src = TestData.Frames("STARFIX_TEST_M15", "*_0030_CAL_WCS.fits")[0];   // ASTAP can't solve the sparse HD 260655 frames
        var h = FitsHeaderService.Read(src);
        string ra = (h.GetDouble("RA")!.Value / 15).ToString(CultureInfo.InvariantCulture);
        string spd = (h.GetDouble("DEC")!.Value + 90).ToString(CultureInfo.InvariantCulture);

        var tmp = TestData.TempDir();
        try
        {
            // Normal parity, end to end: ASTAP and StarFix.exe --astap-compat on the same frame.
            var a = TestData.CopyTo(tmp, src, "a.fits");
            var s = TestData.CopyTo(tmp, src, "s.fits");
            Run(astap, $"-f \"{a}\" -ra {ra} -spd {spd} -r 2", tmp);
            Run(starfix, $"--astap-compat -f \"{s}\" -ra {ra} -spd {spd} -r 2", tmp);
            Compare(ReadSolved(a), ReadSolved(s), "normal");

            // Mirrored: StarFix's solver can't match a mirror-image frame yet (found 2026-12-25),
            // so the .ini formula is checked on ASTAP's own solution: its CD matrix through
            // AstapIniConvention (what --astap-compat writes) must give ASTAP's CDELT/CROTA.
            var am = TestData.CopyTo(tmp, src, "am.fits");
            Fits.MirrorAndStripWcs(am);
            Run(astap, $"-f \"{am}\" -ra {ra} -spd {spd} -r 2", tmp);
            var ai = ReadSolved(am);
            Assert.True(ai["CD1_1"] * ai["CD2_2"] - ai["CD1_2"] * ai["CD2_1"] < 0, "setup: the mirrored copy should have det(CD) < 0");
            var (c1, c2, r1, r2) = AstapIniConvention.From(ai["CD1_1"], ai["CD1_2"], ai["CD2_1"], ai["CD2_2"]);
            Compare(ai, new() { ["CDELT1"] = c1, ["CDELT2"] = c2, ["CROTA1"] = r1, ["CROTA2"] = r2 }, "mirrored");
        }
        finally { Directory.Delete(tmp, true); }
    }
}
