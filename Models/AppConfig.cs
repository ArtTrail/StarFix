namespace StarFix.Models;

public class AppConfig
{
    // Req #3: overwrite the source FITS in place, or write into a new auto-numbered copy.
    // Default false (non-destructive) — matches VariLab's own unconditionally-additive philosophy.
    public bool OverwriteExisting { get; set; } = false;

    // Solve defaults (mirror solve.py's own CLI defaults).
    public double DefaultSearchRadiusDeg { get; set; } = 0.5;
    public int    DefaultMaxStars        { get; set; } = 2000;
    public double DefaultThresholdSigma  { get; set; } = 6.0;

    // Last-used paths (UX convenience).
    public string LastInputDirectory  { get; set; } = "";
    public string LastBatchResultsDir { get; set; } = "";
    public string LastImportFileDir   { get; set; } = "";

    // Req #7: Gaia catalog install location/status.
    public string GaiaCatalogPath      { get; set; } = "";
    public bool   GaiaCatalogInstalled { get; set; } = false;
    public long   GaiaCatalogBytesOnDisk { get; set; } = 0;

    // Issue #13: total CPU budget for Batch Solve. This is the maximum number of concurrent
    // match-worker processes across the whole batch, split between files solved in parallel and
    // each solve's own internal candidate race, so the two can't jointly oversubscribe the CPU.
    // 0 = auto (min(logical cores, 8)). Lower it on a low-RAM machine or for very large frames
    // (each in-flight file loads its own catalog pixels + image into memory).
    public int MaxWorkers { get; set; } = 0;

    // Batch Solve: Add folder / dropped folders also take FITS files from every subfolder
    // (so picking a target's LIGHT folder adds all its filter folders at once).
    public bool BatchIncludeSubfolders { get; set; } = true;

    // Fit SIP distortion terms when the field needs them (see SolverOptions). Off by default
    // while TransitLab 2.10.4 and VariLab 1.6.0 (the current releases) don't read SIP;
    // TransitLab 3.0.0 and VariLab 2.0.0 do, and their users are told to turn it on.
    public bool FitDistortion { get; set; } = false;

    // The last version whose "What's New" popup was shown; a newer version shows its own once.
    public string LastSeenWhatsNewVersion { get; set; } = "";
}
