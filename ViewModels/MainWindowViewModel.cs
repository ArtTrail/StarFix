using System;
using System.Threading;
using System.IO;
using System.Threading.Tasks;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using StarFix;
using StarFix.Models;
using StarFix.Services;

namespace StarFix.ViewModels;

public partial class MainWindowViewModel : ViewModelBase
{
    private readonly AppConfig _cfg;

    public AppConfig Config => _cfg;

    public SolveViewModel Solve { get; }
    public ResultsViewModel Results { get; }

    public MainWindowViewModel()
    {
        _cfg = ConfigService.Load();
        SolverOptions.FitDistortion = _cfg.FitDistortion;
        if (string.IsNullOrWhiteSpace(_cfg.GaiaCatalogPath))
        {
            _cfg.GaiaCatalogPath = System.IO.Path.Combine(ConfigService.AppDataDir, "gaia_catalog");
            ConfigService.Save(_cfg);
        }

        Results = new ResultsViewModel();
        Solve = new SolveViewModel(_cfg) { OnSolved = Results.Add, OnJobStarting = Results.Clear };
    }

    // ── Update checker ──────────────────────────────────────────────────────────
    [ObservableProperty] private bool _isUpdateAvailable;
    [ObservableProperty] private bool _isUpdateDownloading;
    [ObservableProperty] private bool _isUpdateMessageVisible;
    [ObservableProperty] private string _updateVersionText = "";
    [ObservableProperty] private string _updateStatusText = "";
    [ObservableProperty] private double _updateProgress;

    private UpdateInfo? _pendingUpdate;

    /// <summary>Set by MainWindow — starts the downloaded installer and shuts the app down so
    /// the installer can overwrite files StarFix currently has open/locked. Inno Setup's own
    /// upgrade handling (fixed AppId) takes it from there — no separate uninstall needed.</summary>
    public Action<string>? LaunchInstallerAndExit { get; set; }

    /// <summary>Set by MainWindow (macOS/Linux) — quits StarFix once the restart script that
    /// installs the unpacked update is running; the script waits for the quit.</summary>
    public Action? QuitForUpdate { get; set; }

    public async Task RunStartupUpdateCheckAsync()
    {
        var info = await UpdateService.CheckAsync(AppVersion.Version);
        if (info is null) return;
        _pendingUpdate = info;
        UpdateVersionText = $"StarFix v{info.Version} is available";
        IsUpdateAvailable = true;
    }

    [RelayCommand]
    private async Task CheckForUpdates()
    {
        SessionLogService.Write("[Update] User clicked Check for Updates");
        var info = await UpdateService.CheckAsync(AppVersion.Version);
        if (info is null)
        {
            UpdateStatusText = "StarFix is up to date.";
            IsUpdateMessageVisible = true;
            return;
        }
        _pendingUpdate = info;
        UpdateVersionText = $"StarFix v{info.Version} is available";
        IsUpdateMessageVisible = false;
        IsUpdateAvailable = true;
    }

    [RelayCommand]
    private void SkipUpdate()
    {
        SessionLogService.Write("[Update] User clicked Later");
        IsUpdateAvailable = false;
    }

    [RelayCommand]
    private void DismissUpdateMessage() => IsUpdateMessageVisible = false;

    // Set while the update downloads and unpacks (UpdateInstaller.PrepareAsync), which runs off the UI
    // thread, so the window can be closed meanwhile. Closing then stops the update first
    // (StopUpdateBeforeClosing).
    private CancellationTokenSource? _updateCts;
    private bool _closeAfterUpdate;

    /// <summary>For the window's Closing: while the update is downloading or unpacking, stop it and
    /// return true (the window stays open until the update has cleaned up: the download deleted, a
    /// mounted DMG detached; then StarFix quits). Else false.</summary>
    public bool StopUpdateBeforeClosing()
    {
        // A second close while it stops goes ahead: unpacking (hdiutil, ditto, tar) can't be stopped part way, and
        // if it hangs the window must still close.
        if (_updateCts is null || _closeAfterUpdate) return false;
        _closeAfterUpdate = true;
        SessionLogService.Write("[Update] Window closed during the update: stopping the update first");
        UpdateStatusText = "Stopping the update — StarFix closes when it has cleaned up…";
        _updateCts.Cancel();
        return true;
    }

    [RelayCommand]
    private async Task DownloadAndInstallUpdate()
    {
        if (_pendingUpdate is null) return;
        if (string.IsNullOrEmpty(_pendingUpdate.DownloadUrl))
        {
            // The release has no download for this system: the release page has the files.
            SessionLogService.Write($"[Update] No {_pendingUpdate.AssetName} in the release; opening the release page");
            IsUpdateAvailable = false;
            OpenReleasePage();
            return;
        }
        SessionLogService.Write($"[Update] Downloading {_pendingUpdate.AssetName}");

        IsUpdateAvailable = false;
        IsUpdateDownloading = true;
        UpdateStatusText = "Downloading…";
        UpdateProgress = 0;

        var progress = new Progress<(long done, long total)>(t =>
        {
            if (t.total > 0)
            {
                UpdateProgress   = (double)t.done / t.total * 100;
                UpdateStatusText = $"Downloading… {t.done / 1_048_576.0:F1} MB / {t.total / 1_048_576.0:F1} MB";
            }
        });
        // Downloads, checks the signature and that it is the StarFix version announced, and on
        // macOS/Linux unpacks it (UpdateInstaller). Nothing is installed if any check fails.
        UpdateOutcome outcome;
        // Off the UI thread: checking the folder, hashing the download and unpacking it (hdiutil,
        // ditto, tar) block.
        var pending = _pendingUpdate;
        _updateCts = new CancellationTokenSource();
        var ct = _updateCts.Token;
        try { outcome = await Task.Run(() => UpdateInstaller.PrepareAsync(pending, progress, ct: ct)); }
        catch (Exception ex) { outcome = new UpdateOutcome(false, ex.Message); }
        finally { _updateCts.Dispose(); _updateCts = null; }
        if (_closeAfterUpdate)
        {
            UpdateInstaller.Discard(outcome);   // a refused one has already been removed
            SessionLogService.Write("[Update] Update stopped; closing");
            // The update banner is back as it was, in case the close is cancelled after all (a question about a
            // run in progress, answered Cancel).
            _closeAfterUpdate   = false;
            IsUpdateDownloading = false;
            IsUpdateAvailable   = true;
            UpdateStatusText    = "";
            QuitForUpdate?.Invoke();
            return;
        }
        if (!outcome.Ok)
        {
            IsUpdateDownloading = false;
            UpdateStatusText = $"Update not installed: {outcome.Reason}. Download it from the StarFix releases page on GitHub instead.";
            IsUpdateMessageVisible = true;
            SessionLogService.Write($"[Update] Refused {_pendingUpdate.AssetName}: {outcome.Reason}");
            return;
        }

        UpdateStatusText = "Update checked — restarting to install…";
        if (outcome.InstallerPath is not null)
        {
            SessionLogService.Write("[Update] Signature verified; launching installer and exiting.");
            LaunchInstallerAndExit?.Invoke(outcome.InstallerPath);
        }
        else
        {
            try { await Task.Run(() => UpdateInstaller.StartRestartScript(outcome.RestartScript!)); }
            catch (Exception ex)
            {
                // After a timeout the script may still start: mark the update cancelled so it
                // installs nothing and cleans up, instead of deleting files it may be using.
                if (ex is TimeoutException) UpdateInstaller.Cancel(outcome);
                else UpdateInstaller.Discard(outcome);
                IsUpdateDownloading = false;
                UpdateStatusText = $"Update not installed: {ex.Message}. Download it from the StarFix releases page on GitHub instead.";
                IsUpdateMessageVisible = true;
                SessionLogService.Write($"[Update] Could not start the install step: {ex}");
                return;
            }
            SessionLogService.Write($"[Update] Signature verified; restarting to install (log: {UpdateInstaller.LogPath}).");
            QuitForUpdate?.Invoke();
        }
    }

    private void OpenReleasePage()
    {
        var url = _pendingUpdate?.ReleasePageUrl ?? "https://github.com/ArtTrail/StarFix/releases/latest";
        try { System.Diagnostics.Process.Start(new System.Diagnostics.ProcessStartInfo(url) { UseShellExecute = true }); }
        catch (Exception ex) { SessionLogService.Write($"[Update] Could not open {url}: {ex.Message}"); }
    }
}
