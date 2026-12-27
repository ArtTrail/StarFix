using Avalonia;
using Avalonia.Controls;
using Avalonia.Layout;
using Avalonia.Media;
using StarFix.Services;

namespace StarFix.Views;

/// <summary>
/// The "What's New" popup shown the first time a new version runs: the version's highlights first
/// and emphasized, then the other brief items, then a pointer to Help → Revision History. Uses the
/// #23 layout: content scrolls, OK sits bottom right below a separator. Public so the UI harness
/// can render it.
/// </summary>
public static class WhatsNewWindow
{
    /// <summary>Null when the version has no entry in WhatsNewData.</summary>
    public static Window? Create(string version)
    {
        var wn = WhatsNewData.For(version);
        if (wn is null) return null;

        var panel = new StackPanel { Spacing = 6, Margin = new Thickness(16, 12, 16, 12) };
        panel.Children.Add(new TextBlock { Text = "Highlights", Classes = { "h2" } });
        foreach (var h in wn.Highlights)
            panel.Children.Add(Item(h, emphasized: true));
        if (wn.Other.Length > 0)
        {
            panel.Children.Add(new TextBlock { Text = "Also in this version", Classes = { "h2" }, Margin = new Thickness(0, 10, 0, 0) });
            foreach (var o in wn.Other)
                panel.Children.Add(Item(o, emphasized: false));
        }
        panel.Children.Add(new TextBlock
        {
            Text = "Details: Help → Revision History.",
            TextWrapping = TextWrapping.Wrap,
            FontStyle = FontStyle.Italic,
            Opacity = 0.75,
            Margin = new Thickness(0, 10, 0, 0),
        });

        var scroll = new ScrollViewer
        {
            Content = panel,
            HorizontalScrollBarVisibility = Avalonia.Controls.Primitives.ScrollBarVisibility.Disabled,
            VerticalScrollBarVisibility = Avalonia.Controls.Primitives.ScrollBarVisibility.Auto,
            Classes = { "page" },
        };
        var ok = new Button { Content = "OK", Classes = { "primary" }, HorizontalAlignment = HorizontalAlignment.Right };
        var strip = new Border { Child = ok, Classes = { "buttonstrip" } };
        var layout = new DockPanel();
        DockPanel.SetDock(strip, Dock.Bottom);
        layout.Children.Add(strip);
        layout.Children.Add(scroll);

        var win = new Window
        {
            Title = $"What's New in StarFix v{version}",
            Content = layout,
            Width = 560,
            MinWidth = 380,
            MinHeight = 260,
            MaxHeight = 760,
            SizeToContent = SizeToContent.Height,
            WindowStartupLocation = WindowStartupLocation.CenterOwner,
            CanResize = true,
            ShowInTaskbar = false,
        };
        ok.Click += (_, _) => win.Close();
        return win;
    }

    private static Control Item(string text, bool emphasized)
    {
        var grid = new Grid { ColumnDefinitions = new ColumnDefinitions("Auto,*") };
        var dot = new TextBlock { Text = "•", Margin = new Thickness(2, 0, 8, 0) };
        if (emphasized) dot.Foreground = Brushes.Gold;
        var tb = new TextBlock
        {
            Text = text,
            TextWrapping = TextWrapping.Wrap,
            FontWeight = emphasized ? FontWeight.SemiBold : FontWeight.Normal,
        };
        if (emphasized) { tb.FontSize = 15; dot.FontSize = 15; }
        Grid.SetColumn(tb, 1);
        grid.Children.Add(dot);
        grid.Children.Add(tb);
        return grid;
    }
}
