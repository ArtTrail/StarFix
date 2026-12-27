using Avalonia.Controls;
using Avalonia.Interactivity;

namespace StarFix.Views;

public partial class AboutView : UserControl
{
    public AboutView()
    {
        InitializeComponent();
        VersionText.Text = $"Version {AppVersion.Version}";
    }

    /// <summary>#23: the window's Close button.</summary>
    private void OnCloseClick(object? sender, RoutedEventArgs e) => (TopLevel.GetTopLevel(this) as Window)?.Close();
}
