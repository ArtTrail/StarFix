using System;
using System.Text.Json.Serialization;

namespace StarFix.Models;

/// <summary>Mirrors the JSON envelope printed by `solve.exe --json` (one line to stdout):
/// {"summary": {...}, "text": "...", "num_detected", "num_catalog", "num_matched", "rms_pixels"}.</summary>
public class SolveResultJson
{
    [JsonPropertyName("summary")]      public SolveSummary Summary { get; set; } = new();
    [JsonPropertyName("text")]         public string Text { get; set; } = "";
    [JsonPropertyName("num_detected")] public int NumDetected { get; set; }
    [JsonPropertyName("num_catalog")]  public int NumCatalog { get; set; }
    [JsonPropertyName("num_matched")]  public int NumMatched { get; set; }
    [JsonPropertyName("rms_pixels")]   public double RmsPixels { get; set; }
    [JsonPropertyName("fwhm_used")]       public double? FwhmUsed { get; set; }
    [JsonPropertyName("match_cap_used")]  public int? MatchCapUsed { get; set; }

    /// <summary>The frame's stars were paired with a previous frame's distortion removed (a
    /// batch's carried SIP terms, or the first frame's from the seed). Null from an older solver.</summary>
    [JsonPropertyName("distortion_model_used")] public bool? DistortionModelUsed { get; set; }

    /// <summary>"SIP order 3" or "linear (no SIP)"; empty when the solver didn't say.</summary>
    [JsonIgnore]
    public string DistortionText => Summary.DistortionOrder switch
    {
        null => "",
        > 0 and var n => $"SIP order {n}",
        _ => "linear (no SIP)",
    };

    /// <summary>Log suffix, e.g. ", SIP order 3"; empty when the solver didn't say.</summary>
    [JsonIgnore]
    public string DistortionLogSuffix => DistortionText.Length > 0 ? ", " + DistortionText : "";

    /// <summary>The solver's summary text plus the distortion line (the Results card).</summary>
    [JsonIgnore]
    public string DisplayText => DistortionText.Length > 0
        ? Text + "\nDistortion:          " + DistortionText
        : Text;
}

/// <summary>Outcome of a single solve attempt (success or failure), as consumed by the UI.</summary>
public class SolveOutcome
{
    public required string SourcePath { get; init; }
    public required string SolvedPath { get; init; }
    public bool Success { get; init; }
    public string? ErrorMessage { get; init; }
    public SolveResultJson? Result { get; init; }
    public DateTime CompletedAt { get; init; } = DateTime.Now;

    /// <summary>Wall-clock time the solve took, as seen by the app (set by the caller that
    /// timed it: the Solve button or the batch loop). Null if it wasn't timed.</summary>
    public TimeSpan? Elapsed { get; set; }
}
