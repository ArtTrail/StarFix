using System;
using System.Globalization;

namespace StarFix.Services;

/// <summary>One format for every solve timer in the app: "4.2 s" under a minute,
/// "1:05" under an hour, "1:02:05" beyond that.</summary>
public static class DurationFormat
{
    public static string Format(TimeSpan t)
    {
        if (t.TotalSeconds < 60)
            return t.TotalSeconds.ToString("F1", CultureInfo.InvariantCulture) + " s";
        if (t.TotalHours < 1)
            return $"{(int)t.TotalMinutes}:{t.Seconds:00}";
        return $"{(int)t.TotalHours}:{t.Minutes:00}:{t.Seconds:00}";
    }

    public static string Format(double seconds) => Format(TimeSpan.FromSeconds(seconds));
}
