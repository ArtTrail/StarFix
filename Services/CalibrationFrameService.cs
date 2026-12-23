using System;
using System.IO;
using System.Text.RegularExpressions;

namespace StarFix.Services;

/// <summary>Recognises calibration files (darks, flats, bias, master frames, bad-pixel masks)
/// so Batch Solve skips them instead of reporting them as failed solves. A real MObs folder
/// (Qatar-9, 2026-12-15) held 2 darks, a MasterDark and 6 BadPixelMask files beside its lights;
/// all 9 "failed". MObs writes no frame-type keyword, so the file name is checked as well as the
/// header. A header that says LIGHT always wins, so a target whose name happens to contain one
/// of these words is still solved.</summary>
public static class CalibrationFrameService
{
    private static readonly string[] TypeKeywords = { "IMAGETYP", "FRAMETYP", "FRAME", "OBSTYPE" };

    private static readonly Regex CalibrationType =
        new(@"\b(dark|flat|bias|offset|zero)", RegexOptions.IgnoreCase | RegexOptions.Compiled);

    // Name starts with the type (MObs "Dark-C-…", "MasterDark.fits", "Flat_001.fits"), or holds
    // NINA's upper-case type token ("…_DARK_…"), or is a bad-pixel mask.
    private static readonly Regex CalibrationName = new(
        @"^(master[\s_-]*)?(dark|flat|bias|offset|darkflat|flatdark)s?(?![a-z])|badpixelmask|bad[_-]pixel",
        RegexOptions.IgnoreCase | RegexOptions.Compiled);
    private static readonly Regex NinaTypeToken = new(
        @"_(DARK|FLAT|BIAS|DARKFLAT|FLATDARK)_", RegexOptions.Compiled);

    /// <summary>Returns a short reason ("dark", "flat", "bad-pixel mask"…) when the file is a
    /// calibration frame, or null when it should be solved.</summary>
    public static string? CalibrationKind(string path)
    {
        string headerType = "";
        try
        {
            var h = FitsHeaderService.Read(path);
            foreach (var k in TypeKeywords)
            {
                var v = h.Get(k).Trim().Trim('\'').Trim();
                if (v.Length > 0) { headerType = v; break; }
            }
        }
        catch { /* unreadable header: decide from the name alone */ }

        if (headerType.Length > 0)
        {
            if (headerType.Contains("light", StringComparison.OrdinalIgnoreCase)
                || headerType.Contains("object", StringComparison.OrdinalIgnoreCase)
                || headerType.Contains("science", StringComparison.OrdinalIgnoreCase))
                return null;
            var m = CalibrationType.Match(headerType);
            if (m.Success) return m.Groups[1].Value.ToLowerInvariant();
        }

        var name = Path.GetFileNameWithoutExtension(path);
        if (name.EndsWith(".fits", StringComparison.OrdinalIgnoreCase)) name = name[..^5]; // .fits.fz
        if (name.Contains("badpixelmask", StringComparison.OrdinalIgnoreCase)
            || name.Contains("bad_pixel", StringComparison.OrdinalIgnoreCase)
            || name.Contains("bad-pixel", StringComparison.OrdinalIgnoreCase))
            return "bad-pixel mask";
        var n = CalibrationName.Match(name);
        if (n.Success) return (n.Groups[2].Success ? n.Groups[2].Value : "calibration").ToLowerInvariant();
        var t = NinaTypeToken.Match(name);
        if (t.Success) return t.Groups[1].Value.ToLowerInvariant();
        return null;
    }
}
