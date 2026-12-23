using System;
using System.Diagnostics;
using Avalonia.Controls;
using Avalonia.Interactivity;

namespace StarFix.Views;

/// <summary>#22: Help → Support — how to get help (email, clickable mailto: link + Copy).</summary>
public partial class SupportView : UserControl
{
    public const string SupportEmail = "art.trail@icloud.com";

    public SupportView()
    {
        InitializeComponent();
        VersionText.Text = $"Version {AppVersion.Version}";
    }

    private void OnEmailClick(object? sender, RoutedEventArgs e)
    {
        var subject = Uri.EscapeDataString($"StarFix {AppVersion.Version} support");
        try { Process.Start(new ProcessStartInfo($"mailto:{SupportEmail}?subject={subject}") { UseShellExecute = true }); }
        catch { CopiedText.Text = "No mail program answered. Use Copy and paste the address into your email."; }
    }

    private async void OnCopyClick(object? sender, RoutedEventArgs e)
    {
        try
        {
            if (TopLevel.GetTopLevel(this)?.Clipboard is { } cb)
            {
                await cb.SetTextAsync(SupportEmail);
                CopiedText.Text = "✓ Copied.";
            }
        }
        catch { CopiedText.Text = "Couldn't copy. Select the address by hand."; }
    }
}
