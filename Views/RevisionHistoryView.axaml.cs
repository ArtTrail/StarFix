using Avalonia.Controls;
using Avalonia.Interactivity;

namespace StarFix.Views;

public partial class RevisionHistoryView : UserControl
{
    public RevisionHistoryView()
    {
        InitializeComponent();
    }

    /// <summary>#23: the window's Close button.</summary>
    private void OnCloseClick(object? sender, RoutedEventArgs e) => (TopLevel.GetTopLevel(this) as Window)?.Close();
}
