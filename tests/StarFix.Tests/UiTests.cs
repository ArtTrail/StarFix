using System;
using System.IO;
using System.Linq;
using System.Threading.Tasks;
using Avalonia.Headless.XUnit;
using Avalonia.Threading;
using StarFix.Models;
using StarFix.Services;
using StarFix.ViewModels;
using StarFix.Views;

namespace StarFix.Tests;

/// <summary>StarFix's real windows and view models on the headless Avalonia platform.</summary>
[Collection("solver")]
public class UiTests
{
    static AppConfig Config(bool overwrite) => new()
    {
        GaiaCatalogPath = TestData.Dir("STARFIX_GAIA_CATALOG_DIR")!,
        OverwriteExisting = overwrite,
        DefaultSearchRadiusDeg = 0.5,
    };

    static async Task Until(Func<bool> done, int seconds = 300)
    {
        var end = DateTime.Now.AddSeconds(seconds);
        while (!done())
        {
            if (DateTime.Now > end) throw new TimeoutException();
            Dispatcher.UIThread.RunJobs();
            await Task.Delay(50);
        }
    }

    [DataAvaloniaFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655")]
    public async Task SingleSolveErrorIsReportedNotThrown()
    {
        // New-file mode, the frame held open exclusively by another program: copying it throws.
        // The exception used to escape the Solve command and, with no handler above it, close
        // StarFix.
        var tmp = TestData.TempDir();
        try
        {
            var f = TestData.CopyTo(tmp, TestData.Frames("STARFIX_TEST_HD260655", "*_LIGHT_*.fits")[1]);
            var vm = new SolveViewModel(Config(overwrite: false));
            SolveOutcome? reported = null;
            vm.OnSolved = o => reported = o;
            vm.FilePath = f;
            using (new FileStream(f, FileMode.Open, FileAccess.Read, FileShare.None))
                await vm.SolveCommand.ExecuteAsync(null);
            Assert.True(vm.StatusIsError);
            Assert.StartsWith("Failed", vm.StatusText);
            Assert.NotNull(reported);
            Assert.False(reported!.Success);
        }
        finally { WarmSolverService.Shutdown(); Directory.Delete(tmp, true); }
    }

    [DataAvaloniaFact("STARFIX_GAIA_CATALOG_DIR", "STARFIX_TEST_HD260655")]
    public async Task ClosingTheBatchWindowStopsTheBatch()
    {
        // Closing the window used to leave the batch running with no Cancel button anywhere.
        var tmp = TestData.TempDir();
        try
        {
            var src = TestData.Frames("STARFIX_TEST_HD260655", "*_LIGHT_*.fits");
            var files = Enumerable.Range(1, 30).Select(i => TestData.CopyTo(tmp, src[i])).ToList();
            var vm = new BatchSolveViewModel(Config(overwrite: true)) { FilePathsText = string.Join("\n", files) };
            var win = new BatchSolveWindow { DataContext = vm };
            win.Show();
            vm.ConfirmAlreadySolvedFunc = (_, _) => System.Threading.Tasks.Task.FromResult(true); // copies of solved frames
            _ = vm.StartCommand.ExecuteAsync(null);
            await Until(() => vm.IsRunning && vm.LogLines.Any(l => l.Text.Contains("✓")));

            bool closed = false;
            win.Closed += (_, _) => closed = true;
            win.Close();
            await Until(() => win.OwnedWindows.OfType<ConfirmDialog>().Any(), 10);
            Assert.False(closed);                                   // asked first
            win.OwnedWindows.OfType<ConfirmDialog>().Single().Close(true);   // "Stop and close"
            await Until(() => closed, 60);
            Assert.False(vm.IsRunning);
            Assert.True(vm.LogLines.Count(l => l.Text.Contains("✓")) < files.Count, "the batch ran to the end instead of stopping");
        }
        finally { Directory.Delete(tmp, true); }
    }

    [AvaloniaFact]
    public void OnlyOneBatchWindow()
    {
        var mw = new MainWindow { DataContext = new MainWindowViewModel() };
        mw.Show();
        var vm = (MainWindowViewModel)mw.DataContext!;
        vm.Solve.BatchSolveCommand.Execute(null);
        vm.Solve.BatchSolveCommand.Execute(null);
        Assert.Single(mw.OwnedWindows.OfType<BatchSolveWindow>());
        foreach (var w in mw.OwnedWindows.ToList()) w.Close();
        vm.Solve.BatchSolveCommand.Execute(null);                   // closed → opens again
        Assert.Single(mw.OwnedWindows.OfType<BatchSolveWindow>());
        mw.Close();
    }
    /// <summary>What's New: shown by the real MainWindow the first time this version runs, once,
    /// with a short list (every item brief, as Art asked 2026-12-23).</summary>
    [AvaloniaFact]
    public async Task WhatsNewShownOncePerVersion()
    {
        var entry = WhatsNewData.For(AppVersion.Version);
        Assert.NotNull(entry);
        Assert.NotEmpty(entry!.Highlights);
        foreach (var item in entry.Highlights.Concat(entry.Other))
            Assert.True(item.Length <= 75, $"What's New item too long ({item.Length}): {item}");

        var cfg = ConfigService.Load();
        cfg.LastSeenWhatsNewVersion = "1.1.1";                    // as after an upgrade
        ConfigService.Save(cfg);

        var mw = new MainWindow { DataContext = new MainWindowViewModel() };
        mw.Show();
        await Until(() => mw.OwnedWindows.Any(w => w.Title == $"What's New in StarFix v{AppVersion.Version}"), 10);
        foreach (var w in mw.OwnedWindows.ToList()) w.Close();
        mw.Close();
        Assert.Equal(AppVersion.Version, ConfigService.Load().LastSeenWhatsNewVersion);

        var mw2 = new MainWindow { DataContext = new MainWindowViewModel() };
        mw2.Show();
        for (int i = 0; i < 20; i++) { Dispatcher.UIThread.RunJobs(); await Task.Delay(10); }
        Assert.DoesNotContain(mw2.OwnedWindows, w => w.Title.StartsWith("What's New"));
        mw2.Close();
    }
}
