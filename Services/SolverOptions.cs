using System.Diagnostics;

namespace StarFix.Services;

/// <summary>Solver options that apply to every solver process StarFix starts (single solves,
/// the warm solver, batch sessions, headless and ASTAP-compatible command lines). Set from the
/// config at startup and when Settings are saved.</summary>
public static class SolverOptions
{
    /// <summary>Fit SIP distortion terms when the field needs them (solve.py fit_distortion).
    /// Off by default: TransitLab 2.10.4 and VariLab 1.6.0 read only the linear CD part of a WCS
    /// (TransitLab 3.0.0 and VariLab 2.0.0 read SIP),
    /// and the linear part of a distortion solution is worse at the frame edges than a plain
    /// linear fit (measured 2026-12-23: comet C/2025 K1 corners 3.7 px vs 1.0 px).</summary>
    public static bool FitDistortion { get; set; }

    public static void Apply(ProcessStartInfo psi) =>
        psi.EnvironmentVariables["STARFIX_SIP"] = FitDistortion ? "1" : "0";
}
