using System.Linq;

namespace StarFix.Services;

/// <summary>
/// The first-launch "What's New" popup's short list for a version: the headline features first
/// (shown emphasized), then a few other one-liners. Kept deliberately brief — Help → Revision
/// History has the details. A version with no entry here shows no popup.
/// </summary>
public sealed record WhatsNewEntry(string Version, string[] Highlights, string[] Other);

public static class WhatsNewData
{
    public static readonly WhatsNewEntry[] All =
    [
        new("2.0.1",
        [
            "Updates now install themselves on Mac and Linux too",
        ],
        [
            "Every update is checked against the StarFix release signature",
        ]),
        new("2.0.0",
        [
            "Much faster batches: frame-to-frame tracking, several files at once",
            "Single solves in about 1 second",
            "Lens distortion (SIP) fit for sharper corners (Settings, off by default)",
            "Using TransitLab 3.0.0 or VariLab 2.0.0? Turn the SIP fit on",
            "More accurate: a 1-pixel offset in every solution fixed",
            "Mirror-image frames now solve",
            "Reads compressed .fz frames (RICE_1, GZIP_1, GZIP_2)",
            "One clean WCS: earlier solutions (e.g. ASTAP's) removed first",
            "New look: a more compact, cleaner layout",
            "Help → Support, and Help → Save User Guide as PDF",
        ],
        [
            "Drag and drop files and folders",
            "Batch skips calibration files (darks, flats, bias)",
            "A bad file or crashed solver no longer stops a batch",
            "Wrong solves after a meridian flip are rejected",
            "A solve now needs at least 8 matched stars",
            "Solve timers and a running solved/failed tally",
            "Buttons in the same place in every window",
            "Submit Feedback no longer asks for your email",
        ]),
    ];

    public static WhatsNewEntry? For(string version) =>
        All.FirstOrDefault(e => e.Version == version);
}
