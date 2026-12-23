using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Avalonia.Media;
using StarFix.Models;
using StarFix.Services;

namespace StarFix.ViewModels;

/// <summary>Issue #9: the batch progress log is a collection of coloured lines rather than one
/// plain text block, so a solved file shows a green ✓ and a failed one a red ✗ at a glance.</summary>
public enum BatchLogKind { Info, Success, Failure, Warning, Skipped }

public class BatchLogLine
{
    public required string Text { get; init; }
    public required BatchLogKind Kind { get; init; }

    public IBrush Brush => Kind switch
    {
        BatchLogKind.Success => SuccessBrush,
        BatchLogKind.Failure => FailureBrush,
        BatchLogKind.Warning => WarningBrush,
        BatchLogKind.Skipped => SkippedBrush,
        _ => InfoBrush,
    };

    // Nord aurora/frost palette, matching the rest of the app's styling.
    private static readonly IBrush SuccessBrush = new SolidColorBrush(Color.Parse("#A3BE8C")); // nord14 green
    private static readonly IBrush FailureBrush = new SolidColorBrush(Color.Parse("#BF616A")); // nord11 red
    private static readonly IBrush WarningBrush = new SolidColorBrush(Color.Parse("#EBCB8B")); // nord13 yellow
    private static readonly IBrush SkippedBrush = new SolidColorBrush(Color.Parse("#81A1C1")); // nord9 frost
    private static readonly IBrush InfoBrush    = new SolidColorBrush(Color.Parse("#D8DEE9")); // nord4 text
}

/// <summary>Batch Solve window (Tools menu) — runs PlateSolveService across a list of files
/// via BatchSolveService, one at a time, adapted from VariLab's BatchViewModel (targets ->
/// file paths).</summary>
public partial class BatchSolveViewModel : ViewModelBase
{
    private readonly AppConfig _cfg;

    public BatchSolveViewModel(AppConfig cfg)
    {
        _cfg = cfg;
        RadiusDeg = cfg.DefaultSearchRadiusDeg;
        IncludeSubfolders = cfg.BatchIncludeSubfolders;
    }

    /// <summary>Set by MainWindowViewModel; called with the outcome of every completed solve.</summary>
    public Action<SolveOutcome>? OnResult { get; set; }

    /// <summary>Set by MainWindowViewModel to Results.Clear — fired right before the batch
    /// starts, same as SolveViewModel's OnJobStarting.</summary>
    public Action? OnJobStarting { get; set; }

    [ObservableProperty] private string _filePathsText = "";
    [ObservableProperty] private double _radiusDeg;
    [ObservableProperty] private bool _isRunning;
    [ObservableProperty] private string _status = "Not run yet.";

    /// <summary>Add folder and dropped folders also take files from every subfolder. Saved.</summary>
    [ObservableProperty] private bool _includeSubfolders;

    partial void OnIncludeSubfoldersChanged(bool value)
    {
        if (_cfg.BatchIncludeSubfolders == value) return;
        _cfg.BatchIncludeSubfolders = value;
        ConfigService.Save(_cfg);
    }

    /// <summary>Issue #9: one coloured entry per progress line (green ✓ / red ✗).</summary>
    public ObservableCollection<BatchLogLine> LogLines { get; } = new();

    private CancellationTokenSource? _cts;

    /// <summary>Returns the folders picked (several allowed), or an empty list if cancelled.</summary>
    public Func<Task<IReadOnlyList<string>>>? FolderPickerFunc { get; set; }
    public Func<Task<string?>>? FilePickerFunc { get; set; }

    private static readonly string[] FitsExtensions = [".fits", ".fit", ".fts", ".fz"];

    // Excludes StarFix's own "_solved_N" output copies — see BrowseFolder for the rationale.
    private static readonly System.Text.RegularExpressions.Regex SolvedCopyPattern =
        new(@"_solved_\d+\.(fits|fit|fts|fz)$", System.Text.RegularExpressions.RegexOptions.IgnoreCase);

    /// <summary>Adds folders and/or FITS files to the list (Add folder, drag and drop).
    /// Folders are expanded to their FITS files — including every subfolder when Include
    /// subfolders is ticked, so one pick of a target's LIGHT folder brings in all its filter
    /// folders. Files are appended to what is already listed, never replacing it; duplicates
    /// (case-insensitive) and StarFix's own "_solved_N" output copies are left out, and the
    /// order is kept (each folder's files sorted by path). Already-solved source files are
    /// still listed: Start checks the whole list and asks whether to re-solve them.</summary>
    public void AddPaths(IEnumerable<string> paths)
    {
        var search = IncludeSubfolders ? System.IO.SearchOption.AllDirectories : System.IO.SearchOption.TopDirectoryOnly;
        var collected = new System.Collections.Generic.List<string>();
        int folders = 0;
        foreach (var p in paths)
        {
            if (System.IO.Directory.Exists(p))
            {
                folders++;
                try
                {
                    // Enumerate everything and filter by extension, rather than one pattern
                    // per extension: Windows matches "*.fit" against ".fits" too.
                    collected.AddRange(System.IO.Directory.EnumerateFiles(p, "*", search)
                        .Where(IsFitsFile)
                        .OrderBy(f => f, StringComparer.OrdinalIgnoreCase));
                }
                catch (Exception ex)
                {
                    SessionLogService.Write($"[Batch] Could not read folder {p}: {ex.Message}");
                }
            }
            else if (System.IO.File.Exists(p) && IsFitsFile(p))
            {
                collected.Add(p);
            }
        }

        var existing = FilePathsText
            .Split('\n')
            .Select(t => t.Trim())
            .Where(t => t.Length > 0)
            .ToList();
        var seen = new System.Collections.Generic.HashSet<string>(existing, StringComparer.OrdinalIgnoreCase);

        int added = 0;
        foreach (var f in collected)
        {
            if (SolvedCopyPattern.IsMatch(System.IO.Path.GetFileName(f))) continue;
            if (seen.Add(f)) { existing.Add(f); added++; }
        }

        FilePathsText = string.Join(Environment.NewLine, existing);
        var from = folders > 0 ? $" from {folders} folder(s)" : "";
        if (added > 0)
        {
            var alreadySolvedCount = existing.Count(AlreadySolvedService.IsAlreadySolved);
            Status = $"Added {added} file(s){from} — {existing.Count} in the list" +
                     (alreadySolvedCount > 0 ? $", {alreadySolvedCount} already appear solved." : ".");
        }
        else
        {
            Status = $"No new FITS files were added{from} — {existing.Count} in the list.";
        }
    }

    private static bool IsFitsFile(string path) =>
        FitsExtensions.Contains(System.IO.Path.GetExtension(path).ToLowerInvariant());

    /// <summary>Set by BatchSolveWindow to show the Cancel/Continue popup. Args are
    /// (already-solved count, total count); returns true to proceed with the batch as listed
    /// (re-solving the already-solved files too), false to cancel and not run anything.</summary>
    public Func<int, int, Task<bool>>? ConfirmAlreadySolvedFunc { get; set; }

    /// <summary>Add folder: one or more folders (the picker allows several), appended to the
    /// list through AddPaths.</summary>
    [RelayCommand]
    private async Task BrowseFolder()
    {
        if (FolderPickerFunc is null) return;
        var dirs = await FolderPickerFunc();
        if (dirs is null || dirs.Count == 0) return;
        AddPaths(dirs);
    }

    /// <summary>Empties the file list (Add folder adds to it rather than replacing it).</summary>
    [RelayCommand(CanExecute = nameof(CanStart))]
    private void ClearList()
    {
        FilePathsText = "";
        Status = "List cleared.";
    }

    private bool CanStart() => !IsRunning;

    [RelayCommand(CanExecute = nameof(CanStart))]
    private async Task Start()
    {
        var paths = FilePathsText
            .Split('\n')
            .Select(t => t.Trim())
            .Where(t => t.Length > 0)
            .ToList();

        if (paths.Count == 0)
        {
            Status = "Add at least one file first.";
            return;
        }

        // "Add folder" already excludes these, but the list can also be typed/pasted by hand
        // (which bypasses that filter entirely) or hand-edited after an Add folder — so this
        // is the one place that reliably catches every path regardless of how it got in.
        var alreadySolvedCount = paths.Count(AlreadySolvedService.IsAlreadySolved);
        bool resolveAlreadySolved = false;
        if (alreadySolvedCount > 0 && ConfirmAlreadySolvedFunc is not null)
        {
            var proceed = await ConfirmAlreadySolvedFunc(alreadySolvedCount, paths.Count);
            resolveAlreadySolved = proceed;
            if (!proceed)
            {
                Status = "Cancelled — already-solved files were in the list.";
                return;
            }
        }

        OnJobStarting?.Invoke();
        LogLines.Clear();
        IsRunning = true;

        // Live elapsed time for the whole batch, so the user can see how long it has run.
        var stopwatch = System.Diagnostics.Stopwatch.StartNew();
        // Live tally: "x of y solved, z failed", where y counts only the files that will
        // actually be solved (already-solved files reported as skipped are taken out).
        int solvedCount = 0, failedCount = 0, skippedCount = 0;
        string Tally() => $"{solvedCount} of {paths.Count - skippedCount} solved, {failedCount} failed";
        string Running() => $"Running {paths.Count} file(s)… {DurationFormat.Format(stopwatch.Elapsed)} — {Tally()}";
        Status = Running();
        var timer = new Avalonia.Threading.DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        timer.Tick += (_, _) => Status = Running();
        timer.Start();
        _cts = new CancellationTokenSource();
        // Progress<T> marshals back onto the UI thread captured here (Start runs on it), so
        // mutating the ObservableCollection from the callback is safe.
        var progress = new Progress<string>(s =>
        {
            var kind = ClassifyLine(s);
            if (kind == BatchLogKind.Skipped) skippedCount++;
            LogLines.Add(new BatchLogLine { Text = s, Kind = kind });
        });
        // Counts each finished file (called on the UI thread, like OnResult itself).
        Action<SolveOutcome> onResult = outcome =>
        {
            if (outcome.Success) solvedCount++; else failedCount++;
            Status = Running();
            OnResult?.Invoke(outcome);
        };
        var catalogDir = string.IsNullOrWhiteSpace(_cfg.GaiaCatalogPath) ? null : _cfg.GaiaCatalogPath;

        try
        {
            var summary = await BatchSolveService.RunAsync(
                paths, RadiusDeg, _cfg.OverwriteExisting,
                catalogDir, _cfg.MaxWorkers, progress, onResult, _cts.Token, resolveAlreadySolved);
            timer.Stop();
            var meanRmsText = summary.MeanRmsPixels.HasValue ? $", mean RMS {summary.MeanRmsPixels:F2}px" : "";
            Status = $"Batch finished in {DurationFormat.Format(stopwatch.Elapsed)} — {summary.Solved} of {summary.Solved + summary.Failed} solved, {summary.Failed} failed, " +
                     $"{summary.Skipped} already solved (skipped){BatchSolveService.CalibrationText(summary.CalibrationSkipped)}{meanRmsText}.";
        }
        catch (OperationCanceledException)
        {
            timer.Stop();
            Status = $"Cancelled after {DurationFormat.Format(stopwatch.Elapsed)} — {Tally()}.";
        }
        catch (Exception ex)
        {
            timer.Stop();
            Status = $"Batch failed after {DurationFormat.Format(stopwatch.Elapsed)}: {ex.Message}";
            SessionLogService.Write($"[Batch] Run failed: {ex}");
        }
        finally
        {
            timer.Stop();
            IsRunning = false;
        }
    }

    [RelayCommand]
    private void Cancel() => _cts?.Cancel();

    partial void OnIsRunningChanged(bool value)
    {
        StartCommand.NotifyCanExecuteChanged();
        ClearListCommand.NotifyCanExecuteChanged();
    }

    /// <summary>Classifies a BatchSolveService progress line by the status glyph it already
    /// carries (✓ solved, ✗ failed, ⚠ header warning) so the view can colour it. Kept as
    /// content-sniffing rather than a structured progress channel to leave the plain-string
    /// IProgress contract (shared with the diagnostics log) untouched.</summary>
    private static BatchLogKind ClassifyLine(string s) =>
        s.Contains('✓') ? BatchLogKind.Success :
        s.Contains('✗') ? BatchLogKind.Failure :
        s.Contains('⚠') ? BatchLogKind.Warning :
        s.Contains("already solved, skipping") || s.Contains("), skipping") ? BatchLogKind.Skipped :
        BatchLogKind.Info;
}
