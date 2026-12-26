using System;
using System.Threading.Tasks;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using StarFix.Models;
using StarFix.Services;

namespace StarFix.ViewModels;

public partial class SolveViewModel : ViewModelBase
{
    private readonly AppConfig _cfg;

    public SolveViewModel(AppConfig cfg)
    {
        _cfg = cfg;
        RadiusDeg = cfg.DefaultSearchRadiusDeg;
        RefreshCatalogStatus();
    }

    /// <summary>Re-checks whether the Gaia catalog folder holds the whole catalog — a real
    /// directory check, not just trusting the cached AppConfig.GaiaCatalogInstalled flag, so a
    /// manually deleted/moved folder is caught too. Call after the catalog download window
    /// closes (it may have just installed the catalog). Every one of the 192 sky pixels must be
    /// there: one file used to count as installed, so a cancelled or failed download left
    /// most of the sky without stars, and solves there failed with no reason given.</summary>
    public void RefreshCatalogStatus()
    {
        var missing = GaiaCatalogService.MissingPixelCount(_cfg.GaiaCatalogPath);
        var installed = missing == 0;
        CatalogWarning = missing == GaiaCatalogService.PixelCount
            ? "Gaia catalog not installed. Use Tools → Download Gaia Catalog first."
            : $"Gaia catalog incomplete: {missing} of {GaiaCatalogService.PixelCount} files are missing. " +
              "Use Tools → Download Gaia Catalog to finish it.";

        if (installed != _cfg.GaiaCatalogInstalled)
        {
            _cfg.GaiaCatalogInstalled = installed;
            ConfigService.Save(_cfg);
        }
        IsCatalogInstalled = installed;

        // Issue #17: start the warm solver process now, so the first Solve click doesn't pay
        // process startup either.
        if (installed)
            WarmSolverService.Prewarm(_cfg.GaiaCatalogPath);
    }

    /// <summary>Set by MainWindowViewModel; called with the outcome of every completed solve.</summary>
    public Action<SolveOutcome>? OnSolved { get; set; }

    /// <summary>Set by MainWindowViewModel to Results.Clear — fired right before a solve
    /// starts, per the user's explicit request that a new job clears the panel rather than
    /// mixing with whatever an earlier job left behind.</summary>
    public Action? OnJobStarting { get; set; }

    /// <summary>Set by MainWindow (code-behind, not the ViewModel layer — opening a Window
    /// needs an owner reference) to open the Batch Solve window. The button lives here in
    /// the Solve pane's header instead of under Tools, per the user's explicit request.</summary>
    public Action? OnBatchSolveRequested { get; set; }

    [RelayCommand]
    private void BatchSolve() => OnBatchSolveRequested?.Invoke();

    /// <summary>Set by MainWindow to show the Cancel/Continue popup — same dialog and same
    /// already-solved definition (AlreadySolvedService) Batch Solve uses. Returns true to
    /// proceed anyway, false to cancel without solving.</summary>
    public Func<Task<bool>>? ConfirmAlreadySolvedFunc { get; set; }

    [ObservableProperty] private string _filePath = "";
    [ObservableProperty] private string _raText = "";
    [ObservableProperty] private string _decText = "";
    [ObservableProperty] private double _radiusDeg;
    [ObservableProperty] private bool _isBusy;
    [ObservableProperty] private string _statusText = "";
    [ObservableProperty] private bool _statusIsError;
    [ObservableProperty] private bool _isCatalogInstalled;
    [ObservableProperty] private string _catalogWarning = "";

    partial void OnFilePathChanged(string value)
    {
        SolveCommand.NotifyCanExecuteChanged();

        if (string.IsNullOrWhiteSpace(value)) return;
        try
        {
            var header = FitsHeaderService.Read(value);
            var ra  = header.GetAngleDeg("RA", hours: true);
            var dec = header.GetAngleDeg("DEC", hours: false);
            if (ra.HasValue)  RaText  = ra.Value.ToString("F6");
            if (dec.HasValue) DecText = dec.Value.ToString("F6");
        }
        catch (Exception ex)
        {
            SessionLogService.Write($"[Solve] Could not read header from {value}: {ex.Message}");
        }
    }

    partial void OnIsBusyChanged(bool value) => SolveCommand.NotifyCanExecuteChanged();
    partial void OnIsCatalogInstalledChanged(bool value) => SolveCommand.NotifyCanExecuteChanged();

    private bool CanSolve => !IsBusy && !string.IsNullOrWhiteSpace(FilePath) && IsCatalogInstalled;

    [RelayCommand(CanExecute = nameof(CanSolve))]
    private async Task SolveAsync()
    {
        if (AlreadySolvedService.IsAlreadySolved(FilePath) && ConfirmAlreadySolvedFunc is not null)
        {
            var proceed = await ConfirmAlreadySolvedFunc();
            if (!proceed)
            {
                StatusIsError = false;
                StatusText = "Cancelled — this file already appears solved.";
                return;
            }
        }

        double? ra  = AngleParseService.Parse(RaText, hours: true);
        double? dec = AngleParseService.Parse(DecText, hours: false);
        // A typed position that can't be read stops here instead of being dropped quietly
        // (the solver would then fall back to the header's position without saying so).
        var bad = (!string.IsNullOrWhiteSpace(RaText) && ra is null) ? "RA"
                : (!string.IsNullOrWhiteSpace(DecText) && dec is null) ? "Dec" : null;
        if (bad is not null)
        {
            StatusIsError = true;
            StatusText = bad == "RA"
                ? $"RA \"{RaText}\" not understood: give degrees (0-360) or hours minutes seconds (10 01 00)."
                : $"Dec \"{DecText}\" not understood: give degrees (-90 to +90) or degrees minutes seconds (+20 15 00).";
            return;
        }
        OnJobStarting?.Invoke();
        IsBusy = true;
        StatusIsError = false;

        // Live elapsed time while the solve runs, so the user can see it is still working.
        var stopwatch = System.Diagnostics.Stopwatch.StartNew();
        StatusText = "Solving… 0.0 s";
        var timer = new Avalonia.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        timer.Tick += (_, _) => StatusText = $"Solving… {DurationFormat.Format(stopwatch.Elapsed)}";
        timer.Start();
        try
        {

            var catalogDir = string.IsNullOrWhiteSpace(_cfg.GaiaCatalogPath) ? null : _cfg.GaiaCatalogPath;
            var outcome = await WarmSolverService.SolveOneAsync(
                FilePath, ra, dec, RadiusDeg, _cfg.OverwriteExisting, catalogDir, default);

            timer.Stop();
            outcome.Elapsed = stopwatch.Elapsed;
            var took = DurationFormat.Format(stopwatch.Elapsed);
            StatusIsError = !outcome.Success;
            StatusText = outcome.Success
                ? $"Solved in {took} — {outcome.Result?.NumMatched}/{outcome.Result?.NumDetected} matched"
                : $"Failed after {took} — {outcome.ErrorMessage}";

            OnSolved?.Invoke(outcome);
        }
        catch (Exception ex)
        {
            // Anything the solve path throws (the file locked by another program when it is
            // copied or renamed, the solver process dying mid-request) used to escape the
            // command, and with no handler above it, close StarFix.
            SessionLogService.Write($"[Solve] FAILED — {System.IO.Path.GetFileName(FilePath)} — {ex}");
            StatusIsError = true;
            StatusText = $"Failed after {DurationFormat.Format(stopwatch.Elapsed)} — {ex.Message}";
            OnSolved?.Invoke(new SolveOutcome
            {
                SourcePath = FilePath, SolvedPath = FilePath, Success = false,
                ErrorMessage = ex.Message, Elapsed = stopwatch.Elapsed,
            });
        }
        finally
        {
            timer.Stop();
            IsBusy = false;
        }
    }
}
