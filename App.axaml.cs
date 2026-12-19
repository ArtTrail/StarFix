using Avalonia;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Markup.Xaml;
using StarFix.Services;
using StarFix.ViewModels;

namespace StarFix;

public partial class App : Application
{
    public override void Initialize()
    {
        AvaloniaXamlLoader.Load(this);
    }

    public override void OnFrameworkInitializationCompleted()
    {
        if (ApplicationLifetime is IClassicDesktopStyleApplicationLifetime desktop)
        {
            SessionLogService.Initialize($"v{AppVersion.Version}");

            // Issue #14: record the user's own actions ([UI] lines) in the session log.
            UiActivityLogger.Start();

            var mainWindow = new MainWindow
            {
                DataContext = new MainWindowViewModel(),
            };
            desktop.MainWindow = mainWindow;

            // Issue #8: clear the persisted results panel on normal exit so a fresh launch
            // starts empty instead of reloading the previous session's solves.
            desktop.ShutdownRequested += (_, _) => ResultsHistoryService.Clear();

            // Issue #17: close the warm single-solve process.
            desktop.Exit += (_, _) => WarmSolverService.Shutdown();
        }

        base.OnFrameworkInitializationCompleted();
    }
}
