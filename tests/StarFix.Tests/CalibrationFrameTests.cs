using System.IO;
using System.Linq;
using StarFix.Services;

namespace StarFix.Tests;

/// <summary>CalibrationFrameService on real files. NINA writes IMAGETYP (checked 2026-12-25 on
/// the master frames: 'BIAS', 'DARK', 'FLAT'; lights 'LIGHT'). MObs writes no frame-type keyword
/// at all (checked on HAT-P-32 2026-11-30: Dark-C-*.FITS, MasterDark.fits, BadPixelMask.fits
/// have no IMAGETYP/FRAMETYP/FRAME/OBSTYPE), so for MObs the file name decides.</summary>
public class CalibrationFrameTests
{
    static string First(string dir, string pattern) =>
        Directory.EnumerateFiles(dir, pattern, SearchOption.AllDirectories).OrderBy(f => f).First();

    [DataFact("STARFIX_TEST_CALIB")]
    public void NinaMastersAreSkipped()
    {
        var d = TestData.Dir("STARFIX_TEST_CALIB")!;
        Assert.Equal("bias", CalibrationFrameService.CalibrationKind(First(d, "master_bias_*.fits")));
        Assert.Equal("dark", CalibrationFrameService.CalibrationKind(First(d, "master_dark_*.fits")));
        Assert.Equal("flat", CalibrationFrameService.CalibrationKind(First(d, "master_flat_*.fits")));
    }

    [DataFact("STARFIX_TEST_HD260655")]
    public void NinaLightIsSolved()
    {
        var d = TestData.Dir("STARFIX_TEST_HD260655")!;
        Assert.Null(CalibrationFrameService.CalibrationKind(First(d, "*_LIGHT_*.fits")));
    }

    [DataFact("STARFIX_TEST_MOBS")]
    public void MobsCalibrationFilesAreSkippedByName()
    {
        var d = TestData.Dir("STARFIX_TEST_MOBS")!;
        Assert.Equal("dark", CalibrationFrameService.CalibrationKind(First(d, "Dark-C-*.FITS")));
        Assert.Equal("dark", CalibrationFrameService.CalibrationKind(First(d, "MasterDark.fits")));
        Assert.Equal("bad-pixel mask", CalibrationFrameService.CalibrationKind(First(d, "BadPixelMask.fits")));
        Assert.Equal("bad-pixel mask", CalibrationFrameService.CalibrationKind(First(d, "BadPixelMask_dark_hot.fits")));
    }

    [DataFact("STARFIX_TEST_MOBS")]
    public void MobsLightIsSolved()
    {
        var d = TestData.Dir("STARFIX_TEST_MOBS")!;
        var light = Directory.EnumerateFiles(d, "*.FITS").OrderBy(f => f).First(); // top level: lights
        Assert.Null(CalibrationFrameService.CalibrationKind(light));
    }

    [DataFact("STARFIX_TEST_HD260655")]
    public void HeaderLightWinsOverACalibrationLikeName()
    {
        var d = TestData.Dir("STARFIX_TEST_HD260655")!;
        var tmp = TestData.TempDir();
        try
        {
            var copy = Path.Combine(tmp, "Dark Nebula LDN 1622_0001.fits"); // IMAGETYP 'LIGHT'
            File.Copy(First(d, "*_LIGHT_*.fits"), copy);
            Assert.Null(CalibrationFrameService.CalibrationKind(copy));
        }
        finally { Directory.Delete(tmp, true); }
    }
}
