using StarFix.Services;
using System.Collections.Specialized;
using System.Linq;
using System.Threading.Tasks;
using Avalonia.Controls;
using Avalonia.Input;
using Avalonia.Platform.Storage;
using Avalonia.Threading;
using StarFix.ViewModels;

namespace StarFix.Views;

public partial class BatchSolveWindow : Window
{
    public BatchSolveWindow()
    {
        InitializeComponent();
        AddHandler(DragDrop.DragOverEvent, OnDragOver);
        AddHandler(DragDrop.DropEvent, OnDrop);
        Closing += OnClosing;
        Opened += (_, _) =>
        {
            if (DataContext is BatchSolveViewModel vm)
            {
                vm.FolderPickerFunc = BrowseFolderAsync;
                vm.ConfirmAlreadySolvedFunc = ConfirmAlreadySolvedAsync;
                // Auto-scroll as new coloured log lines are appended (issue #9).
                vm.LogLines.CollectionChanged += OnLogLinesChanged;
            }
        };
    }

    private bool _closeConfirmed;

    /// <summary>Closing the window while a batch runs used to leave it running with no Cancel
    /// button anywhere. Now it asks, and stops the batch before the window closes.</summary>
    private async void OnClosing(object? sender, WindowClosingEventArgs e)
    {
        if (_closeConfirmed || DataContext is not BatchSolveViewModel { IsRunning: true } vm) return;
        e.Cancel = true;
        var stop = await ConfirmDialog.ShowAsync(this, "Batch Running",
            "A batch is still running. Stop it and close the window?", "Keep running", "Stop and close");
        if (!stop || !vm.IsRunning)
        {
            if (stop) { _closeConfirmed = true; Close(); }
            return;
        }
        SessionLogService.Write("[UI] Batch window closed while running: batch cancelled");
        var stopped = new TaskCompletionSource();
        void OnChanged(object? s, System.ComponentModel.PropertyChangedEventArgs a)
        {
            if (a.PropertyName == nameof(BatchSolveViewModel.IsRunning) && !vm.IsRunning) stopped.TrySetResult();
        }
        vm.PropertyChanged += OnChanged;
        vm.CancelCommand.Execute(null);
        if (vm.IsRunning) await stopped.Task;
        vm.PropertyChanged -= OnChanged;
        _closeConfirmed = true;
        Close();
    }

    // Issue #10: drag files or folders onto the window to add them to the batch list.
    private void OnDragOver(object? sender, DragEventArgs e)
    {
        e.DragEffects = (e.DataTransfer.TryGetFiles()?.Any() ?? false) ? DragDropEffects.Copy : DragDropEffects.None;
        e.Handled = true;
    }

    private void OnDrop(object? sender, DragEventArgs e)
    {
        var paths = e.DataTransfer.TryGetFiles()?.Select(f => f.Path.LocalPath).ToList();
        if (paths is { Count: > 0 } && DataContext is BatchSolveViewModel vm)
            vm.AddPaths(paths);
        e.Handled = true;
    }

    private void OnLogLinesChanged(object? sender, NotifyCollectionChangedEventArgs e)
    {
        // Posted rather than called inline — ScrollToEnd needs the layout pass triggered by the
        // new item to have already run, or Extent/Viewport are still stale.
        Dispatcher.UIThread.Post(() => LogScrollViewer.ScrollToEnd());
    }

    private async Task<System.Collections.Generic.IReadOnlyList<string>> BrowseFolderAsync()
    {
        var results = await StorageProvider.OpenFolderPickerLoggedAsync(new FolderPickerOpenOptions
        {
            Title = "Select folders of FITS files",
            AllowMultiple = true,
        });
        return results.Select(r => r.Path.LocalPath).ToList();
    }

    private Task<bool> ConfirmAlreadySolvedAsync(int alreadySolvedCount, int totalCount) =>
        ConfirmDialog.ShowAsync(this, "Already Solved Files Found",
            $"{alreadySolvedCount} of {totalCount} file(s) in this batch appear to already be solved. " +
            "Continue anyway (they'll be re-solved), or cancel?");
}
