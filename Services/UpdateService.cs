using System;
using System.IO;
using System.Net.Http;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;

namespace StarFix.Services;

public record UpdateInfo(string Version, string AssetName, string DownloadUrl, string? SignatureUrl = null);

/// <summary>Checks GitHub Releases for a newer StarFix version — same GitHub-API-enumeration
/// pattern as GaiaCatalogService / TransitLab's own UpdateService. Looks specifically for the
/// "StarFix-Setup-*.exe" installer asset (not the portable zip), since the point is a
/// self-installing update: download it, launch it, and let Inno Setup's own upgrade handling
/// (fixed AppId) replace the existing per-user install in place — no separate uninstall step.</summary>
public static class UpdateService
{
    private const string ApiUrl = "https://api.github.com/repos/ArtTrail/StarFix/releases/latest";

    private static readonly HttpClient Http = new()
    {
        Timeout = TimeSpan.FromMinutes(15),
        DefaultRequestHeaders = { { "User-Agent", "StarFix-UpdateChecker" } },
    };

    public static async Task<UpdateInfo?> CheckAsync(string currentVersion, CancellationToken ct = default)
    {
        try
        {
            var json = await Http.GetStringAsync(ApiUrl, ct);
            return ParseRelease(json, currentVersion);
        }
        catch (Exception ex)
        {
            SessionLogService.Write($"[Update] Check failed: {ex.Message}");
        }
        return null;
    }

    /// <summary>Reads GitHub's "latest release" JSON (GET /repos/{owner}/{repo}/releases/latest:
    /// "tag_name", and "assets" each with "name" and "browser_download_url"). Returns the
    /// installer named "{installerPrefix}*.exe" when the release is newer than currentVersion,
    /// paired with its detached signature asset "&lt;installer&gt;.exe.sig" when there is one.
    /// No signature → SignatureUrl null → VerifyInstaller refuses the update.</summary>
    public static UpdateInfo? ParseRelease(string json, string currentVersion, string installerPrefix = "StarFix-Setup-")
    {
        var root = JsonNode.Parse(json);
        var tag = root?["tag_name"]?.GetValue<string>();
        if (tag is null) return null;

        var latestVersion = tag.TrimStart('v');
        if (!IsNewer(latestVersion, currentVersion)) return null;

        var assets = root?["assets"]?.AsArray();
        if (assets is null) return null;

        string exeName = "", exeUrl = "", sigUrl = "";
        foreach (var asset in assets)
        {
            var name = asset?["name"]?.GetValue<string>() ?? "";
            var url  = asset?["browser_download_url"]?.GetValue<string>() ?? "";
            if (name.StartsWith(installerPrefix, StringComparison.OrdinalIgnoreCase) &&
                name.EndsWith(".exe", StringComparison.OrdinalIgnoreCase))
            { exeName = name; exeUrl = url; }
        }
        if (exeName.Length == 0) return null;
        foreach (var asset in assets)
        {
            var name = asset?["name"]?.GetValue<string>() ?? "";
            if (string.Equals(name, exeName + ".sig", StringComparison.OrdinalIgnoreCase))
            { sigUrl = asset?["browser_download_url"]?.GetValue<string>() ?? ""; break; }
        }
        return new UpdateInfo(latestVersion, exeName, exeUrl, sigUrl.Length == 0 ? null : sigUrl);
    }

    // Public half of the ArtTrail release-signing keypair (ECDSA P-256, SPKI base64) — the same
    // key TransitLab's updater checks. The private key is held offline by the maintainer and is
    // never in this repo. A downloaded installer runs only if its SHA-256 was signed by that key,
    // so an installer replaced on GitHub (a stolen account, say) is refused and never run.
    // Rotating this key needs a build carrying the new key, installed by hand.
    private const string SigningPublicKeyB64 =
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEZLVgEBXuKVyLb1f1b+xcG5s6PiaoP7OTd9qdhF9teMS1G2BVWe1EOsWtMBXmHDCJ3KBaqQZuQfgqc7jRTTBGQw==";

    /// <summary>Downloads the release's detached signature and checks the installer against it.
    /// A missing signature (unsigned release) is a failure: that is the case this defends against.
    /// Then checks that the signed file is the StarFix installer of the version announced: the key
    /// is shared with TransitLab, so a genuinely signed TransitLab or older StarFix installer
    /// uploaded under a new StarFix tag must still be refused.</summary>
    public static async Task<(bool Ok, string Reason)> VerifyInstallerAsync(
        string installerPath, string? signatureUrl, string expectedVersion, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(signatureUrl))
            return (false, "no signature was published with this release");
        try
        {
            byte[] sig = await Http.GetByteArrayAsync(signatureUrl, ct);
            var signed = VerifyInstaller(installerPath, sig);
            return signed.Ok ? CheckInstallerIdentity(installerPath, expectedVersion) : signed;
        }
        catch (Exception ex)
        {
            return (false, $"the signature could not be checked: {ex.Message}");
        }
    }

    /// <summary>ECDSA-P256 over the installer's SHA-256, DER (Rfc3279DerSequence) signature —
    /// the format TransitLab's SignRelease tool writes ("sign &lt;priv.pem&gt; &lt;file&gt;" → &lt;file&gt;.sig).</summary>
    public static (bool Ok, string Reason) VerifyInstaller(string installerPath, byte[] signature)
    {
        try
        {
            byte[] hash;
            using (var fs = File.OpenRead(installerPath))
                hash = System.Security.Cryptography.SHA256.HashData(fs);
            using var ec = System.Security.Cryptography.ECDsa.Create();
            ec.ImportSubjectPublicKeyInfo(Convert.FromBase64String(SigningPublicKeyB64), out _);
            bool ok = ec.VerifyHash(hash, signature,
                System.Security.Cryptography.DSASignatureFormat.Rfc3279DerSequence);
            return ok ? (true, "ok") : (false, "the installer does not match its signature");
        }
        catch (Exception ex)
        {
            return (false, $"the signature could not be checked: {ex.Message}");
        }
    }

    /// <summary>The installer's own product name and version. Inno Setup writes AppName and
    /// AppVersion (installer\StarFix.iss) into the setup .exe's version resource as ProductName
    /// and ProductVersion (padded with spaces); they are part of the signed bytes.</summary>
    public static (bool Ok, string Reason) CheckInstallerIdentity(string installerPath, string expectedVersion)
    {
        try
        {
            var vi = System.Diagnostics.FileVersionInfo.GetVersionInfo(installerPath);
            var product = vi.ProductName?.Trim() ?? "";
            var version = vi.ProductVersion?.Trim() ?? "";
            if (!string.Equals(product, "StarFix", StringComparison.Ordinal))
                return (false, product.Length == 0 ? "the download is not a StarFix installer"
                                                   : $"the download is a {product} installer, not StarFix");
            if (!Version.TryParse(version, out var v) || !Version.TryParse(expectedVersion, out var e) || v != e)
                return (false, $"the installer is StarFix {version}, not {expectedVersion}");
            return (true, "ok");
        }
        catch (Exception ex)
        {
            return (false, $"the installer could not be checked: {ex.Message}");
        }
    }

    public static async Task DownloadInstallerAsync(
        string url, string destPath, IProgress<(long done, long total)>? progress, CancellationToken ct)
    {
        using var response = await Http.GetAsync(url, HttpCompletionOption.ResponseHeadersRead, ct);
        response.EnsureSuccessStatusCode();
        var total = response.Content.Headers.ContentLength ?? -1L;
        await using var src  = await response.Content.ReadAsStreamAsync(ct);
        await using var file = new FileStream(destPath, FileMode.Create, FileAccess.Write);
        var buf = new byte[81920];
        long doneBytes = 0;
        int read;
        while ((read = await src.ReadAsync(buf, ct)) > 0)
        {
            await file.WriteAsync(buf.AsMemory(0, read), ct);
            doneBytes += read;
            progress?.Report((doneBytes, total));
        }
    }

    private static bool IsNewer(string latest, string current)
    {
        if (!Version.TryParse(latest, out var l)) return false;
        if (!Version.TryParse(current, out var c)) return false;
        return l > c;
    }
}
