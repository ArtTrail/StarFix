using System;
using System.Diagnostics;
using System.IO;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using System.Threading;
using System.Threading.Tasks;

namespace StarFix.Services;

/// <summary>A newer release: the asset this platform installs from, its detached signature
/// ("&lt;asset&gt;.sig", null when the release has none) and the release's web page.</summary>
public record UpdateInfo(string Version, string AssetName, string DownloadUrl, string? SignatureUrl = null,
                         string? ReleasePageUrl = null);

/// <summary>Checks GitHub Releases for a newer StarFix and installs it on every platform:
/// Windows runs the Inno Setup installer (fixed AppId, upgrades in place); macOS replaces the
/// StarFix.app bundle from the release's DMG; Linux replaces the app folder from the release's
/// tarball. Every download must carry the maintainer's signature and be the StarFix version
/// announced before anything is installed.</summary>
public static class UpdateService
{
    private const string ApiUrl = "https://api.github.com/repos/ArtTrail/StarFix/releases/latest";

    private static readonly HttpClient Http = new()
    {
        Timeout = TimeSpan.FromMinutes(15),
        DefaultRequestHeaders = { { "User-Agent", "StarFix-UpdateChecker" } },
    };

    /// <param name="apiUrl">Null for GitHub; the self-test points it at a local server.</param>
    public static async Task<UpdateInfo?> CheckAsync(string currentVersion, CancellationToken ct = default,
                                                     string? apiUrl = null)
    {
        try
        {
            var json = await Http.GetStringAsync(apiUrl ?? ApiUrl, ct);
            return ParseRelease(json, currentVersion);
        }
        catch (Exception ex)
        {
            SessionLogService.Write($"[Update] Check failed: {ex.Message}");
        }
        return null;
    }

    /// <summary>The release asset this platform updates from, as the release build names them
    /// (README "Download" list): the Windows installer, the macOS DMG for this Mac's processor,
    /// or the Linux tarball.</summary>
    public static string AssetNameFor(string version)
    {
        if (OperatingSystem.IsWindows()) return $"StarFix-Setup-v{version}.exe";
        if (OperatingSystem.IsMacOS())
            return RuntimeInformation.ProcessArchitecture == Architecture.Arm64
                ? $"StarFix-v{version}-osx-arm64.dmg"
                : $"StarFix-v{version}-osx-x64.dmg";
        return $"StarFix-v{version}-linux-x64.tar.gz";
    }

    /// <summary>Reads GitHub's "latest release" JSON (GET /repos/{owner}/{repo}/releases/latest:
    /// "tag_name", "html_url", and "assets" each with "name" and "browser_download_url").
    /// Returns this platform's asset (assetName(version), AssetNameFor by default) when the
    /// release is newer than currentVersion, paired with "&lt;asset&gt;.sig" when there is one.
    /// No signature → SignatureUrl null → the update is refused.</summary>
    public static UpdateInfo? ParseRelease(string json, string currentVersion, Func<string, string>? assetName = null)
    {
        var root = JsonNode.Parse(json);
        var tag = root?["tag_name"]?.GetValue<string>();
        if (tag is null) return null;

        var latestVersion = tag.TrimStart('v');
        if (!IsNewer(latestVersion, currentVersion)) return null;

        var assets = root?["assets"]?.AsArray();
        if (assets is null) return null;
        var page = root?["html_url"]?.GetValue<string>();

        var wanted = (assetName ?? AssetNameFor)(latestVersion);
        string url = "", sigUrl = "";
        foreach (var asset in assets)
        {
            var name = asset?["name"]?.GetValue<string>() ?? "";
            var u    = asset?["browser_download_url"]?.GetValue<string>() ?? "";
            if (string.Equals(name, wanted, StringComparison.OrdinalIgnoreCase)) url = u;
            else if (string.Equals(name, wanted + ".sig", StringComparison.OrdinalIgnoreCase)) sigUrl = u;
        }
        // No asset for this system (missing or misnamed): the update still exists; DownloadUrl
        // is empty and the update button opens the release page instead.
        return new UpdateInfo(latestVersion, wanted, url, url.Length == 0 || sigUrl.Length == 0 ? null : sigUrl, page);
    }

    // Public half of the ArtTrail release-signing keypair (ECDSA P-256, SPKI base64) — the same
    // key TransitLab's updater checks. The private key is held offline by the maintainer and is
    // never in this repo. A download is installed only if its SHA-256 was signed by that key, so
    // a file replaced on GitHub (a stolen account, say) is refused and never run.
    // Rotating this key needs a build carrying the new key, installed by hand.
    private const string SigningPublicKeyB64 =
        "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEZLVgEBXuKVyLb1f1b+xcG5s6PiaoP7OTd9qdhF9teMS1G2BVWe1EOsWtMBXmHDCJ3KBaqQZuQfgqc7jRTTBGQw==";

    /// <summary>Windows: signature, then the installer's own product name and version.</summary>
    public static async Task<(bool Ok, string Reason)> VerifyInstallerAsync(
        string installerPath, string? signatureUrl, string expectedVersion, CancellationToken ct = default)
    {
        var signed = await VerifySignatureAsync(installerPath, signatureUrl, ct);
        return signed.Ok ? CheckInstallerIdentity(installerPath, expectedVersion) : signed;
    }

    /// <summary>Downloads the release's detached signature and checks the file against it.
    /// A missing signature (unsigned release) is a failure: that is the case this defends against.
    /// The key is shared with TransitLab, so each platform also checks that the signed file is
    /// the StarFix version announced (CheckInstallerIdentity / CheckAppIdentity).</summary>
    public static async Task<(bool Ok, string Reason)> VerifySignatureAsync(
        string filePath, string? signatureUrl, CancellationToken ct = default)
    {
        if (string.IsNullOrWhiteSpace(signatureUrl))
            return (false, "no signature was published with this release");
        try
        {
            byte[] sig = await Http.GetByteArrayAsync(signatureUrl, ct);
            return VerifyInstaller(filePath, sig);
        }
        catch (Exception ex)
        {
            return (false, $"the signature could not be checked: {ex.Message}");
        }
    }

    /// <summary>ECDSA-P256 over the file's SHA-256, DER (Rfc3279DerSequence) signature —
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
            return ok ? (true, "ok") : (false, "the download does not match its signature");
        }
        catch (Exception ex)
        {
            return (false, $"the signature could not be checked: {ex.Message}");
        }
    }

    /// <summary>The Windows installer's own product name and version. Inno Setup writes AppName and
    /// AppVersion (installer\StarFix.iss) into the setup .exe's version resource as ProductName
    /// and ProductVersion (padded with spaces); they are part of the signed bytes.</summary>
    public static (bool Ok, string Reason) CheckInstallerIdentity(string installerPath, string expectedVersion) =>
        CheckProductVersion(installerPath, expectedVersion, "installer");

    /// <summary>macOS/Linux: the unpacked app's StarFix.dll. Its ProductName is the assembly's
    /// product ("StarFix") and its ProductVersion the csproj &lt;Version&gt; ("2.0.1", or
    /// "2.0.1+&lt;commit&gt;" with source-link info, which is stripped).</summary>
    public static (bool Ok, string Reason) CheckAppIdentity(string starFixDllPath, string expectedVersion) =>
        CheckProductVersion(starFixDllPath, expectedVersion, "update");

    private static (bool Ok, string Reason) CheckProductVersion(string path, string expectedVersion, string what)
    {
        try
        {
            if (!File.Exists(path)) return (false, $"the {what} has no StarFix program in it");
            var vi = FileVersionInfo.GetVersionInfo(path);
            var product = vi.ProductName?.Trim() ?? "";
            var version = (vi.ProductVersion ?? "").Split('+')[0].Trim();
            if (!string.Equals(product, "StarFix", StringComparison.Ordinal))
                return (false, product.Length == 0 ? $"the download is not a StarFix {what}"
                                                   : $"the download is a {product} {what}, not StarFix");
            if (!Version.TryParse(version, out var v) || !Version.TryParse(expectedVersion, out var e) || v != e)
                return (false, $"the {what} is StarFix {version}, not {expectedVersion}");
            return (true, "ok");
        }
        catch (Exception ex)
        {
            return (false, $"the {what} could not be checked: {ex.Message}");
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
