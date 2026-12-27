using System.Text.Json;
using System.Text.Json.Serialization;

namespace StarFix.Models;

/// <summary>Mirrors solve.py's compute_solution_summary() dict, field-for-field.</summary>
public class SolveSummary
{
    [JsonPropertyName("center_ra_deg")]    public double CenterRaDeg { get; set; }
    [JsonPropertyName("center_dec_deg")]   public double CenterDecDeg { get; set; }
    [JsonPropertyName("center_ra_hms")]    public string CenterRaHms { get; set; } = "";
    [JsonPropertyName("center_dec_dms")]   public string CenterDecDms { get; set; } = "";
    [JsonPropertyName("pixel_scale_arcsec")]   public double PixelScaleArcsec { get; set; }
    [JsonPropertyName("pixel_scale_x_arcsec")] public double PixelScaleXArcsec { get; set; }
    [JsonPropertyName("pixel_scale_y_arcsec")] public double PixelScaleYArcsec { get; set; }
    [JsonPropertyName("fov_width_arcmin")]  public double FovWidthArcmin { get; set; }
    [JsonPropertyName("fov_height_arcmin")] public double FovHeightArcmin { get; set; }
    [JsonPropertyName("rotation_deg")]      public double RotationDeg { get; set; }
    [JsonPropertyName("parity")]            public string Parity { get; set; } = "";
    [JsonPropertyName("focal_length_header_mm")]  public double? FocalLengthHeaderMm { get; set; }
    [JsonPropertyName("focal_length_derived_mm")] public double? FocalLengthDerivedMm { get; set; }
    [JsonPropertyName("rms_arcsec")] public double RmsArcsec { get; set; }

    /// <summary>SIP distortion order written to the file (2 or 3), 0 for a linear (TAN) solution.
    /// Null for results saved before StarFix reported it.</summary>
    [JsonPropertyName("distortion_order")] public int? DistortionOrder { get; set; }

    // Raw WCS terms, straight from the fitted solution — used to build the ASTAP-compatible
    // .ini sidecar (see astap-compat mode), which needs these exact values rather than an
    // approximation reconstructed from the derived fields above.
    [JsonPropertyName("crpix1")] public double Crpix1 { get; set; }
    [JsonPropertyName("crpix2")] public double Crpix2 { get; set; }
    [JsonPropertyName("cd1_1")]  public double Cd1_1 { get; set; }
    [JsonPropertyName("cd1_2")]  public double Cd1_2 { get; set; }
    [JsonPropertyName("cd2_1")]  public double Cd2_1 { get; set; }
    [JsonPropertyName("cd2_2")]  public double Cd2_2 { get; set; }

    /// <summary>The solution's SIP terms exactly as the solver reported them (solve.py _sip_model:
    /// crpix and the A/B/AP/BP coefficients), or null for a linear solution. Not read here: a batch
    /// passes the first frame's back to the solver in its other workers' seed, so their first
    /// frames start from the field's distortion (see BatchSolverSession.SolveTargetAsync).</summary>
    [JsonPropertyName("sip")] public JsonElement? Sip { get; set; }
}
