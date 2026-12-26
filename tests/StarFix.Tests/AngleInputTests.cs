using StarFix.Models;
using StarFix.Services;
using StarFix.ViewModels;

namespace StarFix.Tests;

/// <summary>RA/Dec as typed in the Solve panel or written in a header (AngleParseService).</summary>
[Collection("solver")]
public class AngleInputTests
{
    [Theory]
    [InlineData("83.633", true, 83.633)]
    [InlineData("05 34 31.94", true, 83.63308)]
    [InlineData("05:34:31.94", true, 83.63308)]
    [InlineData("05 34 31,94", true, 83.63308)]    // decimal comma (code review 2026-12-25)
    [InlineData("05 34 31.", true, 83.62917)]
    [InlineData("+22 00 52.2", false, 22.0145)]
    [InlineData("-05:23:28", false, -5.39111)]
    [InlineData("-00 30 00", false, -0.5)]
    [InlineData("83,633", true, 83.633)]
    public void Reads(string text, bool hours, double expected)
    {
        Assert.True(AngleParseService.TryParse(text, hours, out var d));
        Assert.Equal(expected, d, 4);
    }

    [Theory]
    [InlineData("83 37 59", true)]      // 83 h: out of range, not 83 degrees in disguise
    [InlineData("25 00 00", true)]
    [InlineData("400", true)]
    [InlineData("12 75 00", true)]
    [InlineData("-95 00 00", false)]
    [InlineData("05 34 31,94 x", true)] // never glued into 53431.94
    [InlineData("1 2 3 4", true)]
    [InlineData("0 0 1 2", true)]      // would be glued into 12 degrees
    public void Rejects(string text, bool hours) => Assert.False(AngleParseService.TryParse(text, hours, out _));

    [DataFact("STARFIX_GAIA_CATALOG_DIR")]
    public void UnreadableTypedRaStopsTheSolve()
    {
        // The field says "degrees, or h m s"; a value that is neither used to be dropped quietly
        // (the solver then used the header's position) or read 15 times too large.
        var vm = new SolveViewModel(new AppConfig { GaiaCatalogPath = TestData.Dir("STARFIX_GAIA_CATALOG_DIR")! }) { FilePath = "x.fits", RaText = "83 37 59", DecText = "+22 00 52" };
        bool started = false;
        vm.OnJobStarting = () => started = true;
        try { vm.SolveCommand.Execute(null); }
        finally { WarmSolverService.Shutdown(); }
        Assert.True(vm.IsCatalogInstalled, "setup");
        Assert.False(started);
        Assert.True(vm.StatusIsError);
        Assert.Contains("RA \"83 37 59\" not understood", vm.StatusText);
    }
}
