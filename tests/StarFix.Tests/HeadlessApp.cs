using Avalonia;
using Avalonia.Headless;

[assembly: AvaloniaTestApplication(typeof(StarFix.Tests.HeadlessApp))]

namespace StarFix.Tests;

/// <summary>StarFix's own App (styles and resources) on Avalonia's headless platform. With no
/// desktop lifetime, App doesn't open its main window; the tests open what they need.</summary>
public static class HeadlessApp
{
    public static AppBuilder BuildAvaloniaApp() =>
        AppBuilder.Configure<App>().UseHeadless(new AvaloniaHeadlessPlatformOptions());
}
