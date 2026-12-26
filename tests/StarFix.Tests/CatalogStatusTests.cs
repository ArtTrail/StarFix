using System.IO;
using StarFix.Models;
using StarFix.Services;
using StarFix.ViewModels;

namespace StarFix.Tests;

/// <summary>The Solve panel's catalog check: all 192 HEALPix pixel files, not just any one.</summary>
public class CatalogStatusTests
{
    [Fact]
    public void PartialDownloadIsNotInstalled()
    {
        // A download cancelled after 40 of 192 files used to count as installed.
        var dir = TestData.TempDir();
        try
        {
            for (int p = 0; p < 40; p++) File.WriteAllBytes(Path.Combine(dir, $"pixel_{p:D4}.npz"), new byte[] { 0 });
            File.WriteAllBytes(Path.Combine(dir, "pixel_0040.npz.part"), new byte[] { 0 });
            var vm = new SolveViewModel(new AppConfig { GaiaCatalogPath = dir });
            Assert.False(vm.IsCatalogInstalled);
            Assert.Contains("152 of 192", vm.CatalogWarning);
        }
        finally { Directory.Delete(dir, true); }
    }

    [DataFact("STARFIX_GAIA_CATALOG_DIR")]
    public void FullCatalogIsInstalled()
    {
        Assert.Equal(0, GaiaCatalogService.MissingPixelCount(TestData.Dir("STARFIX_GAIA_CATALOG_DIR")));
    }
}
