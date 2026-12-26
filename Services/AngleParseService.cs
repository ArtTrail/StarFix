using System;
using System.Globalization;
using System.Text.RegularExpressions;

namespace StarFix.Services;

/// <summary>Reads an RA or DEC value in degrees: a plain number (what NINA and MObs write,
/// checked 2026-12-25) or sexagesimal with spaces or colons ("05 34 31.94", "+22:00:52.2").
/// A sexagesimal RA is in hours by convention, a sexagesimal DEC in degrees. The same rule as
/// solve.py's header_angle_deg, so the app and the solver read a header the same way.
/// NumericParseService alone removes every space, which turned "05 34 31.94" into 53431.94.</summary>
public static class AngleParseService
{
    // Numbers take a decimal point or a decimal comma, and may end in a bare separator ("31.").
    private static readonly Regex Sexagesimal = new(
        @"^\s*([+-]?)(\d+(?:[.,]\d*)?)[\s:]+(\d+(?:[.,]\d*)?)(?:[\s:]+(\d+(?:[.,]\d*)?))?\s*$",
        RegexOptions.Compiled);
    private static readonly Regex InnerSeparator = new(@"\d[\s:]+[\d+-]", RegexOptions.Compiled);

    static double Num(string s) => double.Parse(s.Replace(',', '.').TrimEnd('.'), CultureInfo.InvariantCulture);

    /// <summary>False for text that isn't a position, or one out of range (RA 0-360 degrees,
    /// i.e. under 24 h; Dec -90 to +90).</summary>
    public static bool TryParse(string? text, bool hours, out double degrees)
    {
        degrees = 0;
        if (string.IsNullOrWhiteSpace(text)) return false;
        var m = Sexagesimal.Match(text);
        if (m.Success)
        {
            double a = Num(m.Groups[2].Value), b = Num(m.Groups[3].Value);
            double c = m.Groups[4].Success ? Num(m.Groups[4].Value) : 0;
            if (b >= 60 || c >= 60) return false;
            double v = a + b / 60 + c / 3600;
            if (m.Groups[1].Value == "-") v = -v;
            degrees = hours ? v * 15 : v;
        }
        // Groups separated by spaces or colons that aren't sexagesimal are not a number either:
        // NumericParseService would remove the spaces and join the groups into one.
        else if (InnerSeparator.IsMatch(text.Trim()) || !NumericParseService.TryParse(text, out degrees))
            return false;
        return hours ? degrees >= 0 && degrees < 360 : degrees >= -90 && degrees <= 90;
    }

    public static double? Parse(string? text, bool hours) => TryParse(text, hours, out var d) ? d : null;
}
