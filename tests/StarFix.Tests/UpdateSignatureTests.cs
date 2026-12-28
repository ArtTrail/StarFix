using System;
using System.IO;
using System.Threading.Tasks;
using StarFix.Services;

namespace StarFix.Tests;

/// <summary>The updater runs a downloaded installer only if it carries the maintainer's signature.
/// Inputs are real: GitHub "latest release" JSON captured from the API (StarFix v1.1.1, unsigned;
/// TransitLab v2.10.4, with its .exe.sig asset), and a file signed by the real SignRelease tool
/// with the real release key ("sign &lt;priv.pem&gt; &lt;file&gt;" → &lt;file&gt;.sig, 71-byte DER).</summary>
public class UpdateSignatureTests
{
    static string Fx(string name) => Path.Combine(AppContext.BaseDirectory, "fixtures", "update", name);

    [Fact]
    public void ReleaseWithSignatureIsPaired()
    {
        var json = File.ReadAllText(Fx("transitlab-v2.10.4-release.json"));
        var info = UpdateService.ParseRelease(json, "2.10.3", v => $"TransitLab-Setup-v{v}.exe");
        Assert.NotNull(info);
        Assert.Equal("TransitLab-Setup-v2.10.4.exe", info!.AssetName);
        Assert.EndsWith("/TransitLab-Setup-v2.10.4.exe.sig", info.SignatureUrl);
    }

    [Fact]
    public async Task UnsignedReleaseIsRefused()
    {
        var json = File.ReadAllText(Fx("starfix-v1.1.1-release.json"));
        var info = UpdateService.ParseRelease(json, "1.1.0", v => $"StarFix-Setup-v{v}.exe");
        Assert.NotNull(info);
        Assert.Equal("StarFix-Setup-v1.1.1.exe", info!.AssetName);
        Assert.Null(info.SignatureUrl);
        var (ok, _) = await UpdateService.VerifyInstallerAsync(Fx("signed-sample.bin"), info.SignatureUrl, info.Version);
        Assert.False(ok);
    }

    [Fact]
    public void NotNewerIsNoUpdate() =>
        Assert.Null(UpdateService.ParseRelease(File.ReadAllText(Fx("starfix-v1.1.1-release.json")), "2.0.0", v => $"StarFix-Setup-v{v}.exe"));

    [Fact]
    public void SignedFileIsAccepted()
    {
        var (ok, reason) = UpdateService.VerifyInstaller(Fx("signed-sample.bin"), File.ReadAllBytes(Fx("signed-sample.bin.sig")));
        Assert.True(ok, reason);
    }

    [Fact]
    public void ChangedFileIsRefused()
    {
        var tmp = Path.Combine(Path.GetTempPath(), "sf_sig_" + Guid.NewGuid().ToString("N") + ".bin");
        try
        {
            var bytes = File.ReadAllBytes(Fx("signed-sample.bin"));
            bytes[100] ^= 0x01;                                   // one bit changed
            File.WriteAllBytes(tmp, bytes);
            var (ok, _) = UpdateService.VerifyInstaller(tmp, File.ReadAllBytes(Fx("signed-sample.bin.sig")));
            Assert.False(ok);
        }
        finally { File.Delete(tmp); }
    }

    static string Inst(string name) => Path.Combine(TestData.Dir("STARFIX_TEST_INSTALLERS")!, name);

    /// <summary>Real installers: StarFix 2.0.0 built by installer\StarFix.iss and signed by
    /// SignRelease, and TransitLab 2.10.4 with its genuine .sig from its GitHub release.</summary>
    [DataFact("STARFIX_TEST_INSTALLERS")]
    public void InstallerIdentity()
    {
        var sf = Inst("StarFix-Setup-v2.0.0.exe");
        Assert.True(UpdateService.VerifyInstaller(sf, File.ReadAllBytes(sf + ".sig")).Ok);
        Assert.True(UpdateService.CheckInstallerIdentity(sf, "2.0.0").Ok);
        Assert.False(UpdateService.CheckInstallerIdentity(sf, "2.0.1").Ok);       // older build under a newer tag
        var tl = Inst("TransitLab-Setup-v2.10.4.exe");
        Assert.True(UpdateService.VerifyInstaller(tl, File.ReadAllBytes(tl + ".sig")).Ok);   // same key: signature alone passes
        var (ok, reason) = UpdateService.CheckInstallerIdentity(tl, "2.10.4");
        Assert.False(ok);
        Assert.Contains("TransitLab", reason);
    }

    /// <summary>Each platform picks its own asset from the real StarFix v2.0.0 release JSON
    /// (installer, both DMGs and the tarball, as the release build names them).</summary>
    [Fact]
    public void EachPlatformPicksItsOwnAsset()
    {
        var json = File.ReadAllText(Fx("starfix-v2.0.0-release.json"));
        Assert.Equal("StarFix-Setup-v2.0.0.exe", UpdateService.ParseRelease(json, "1.1.1", v => $"StarFix-Setup-v{v}.exe")!.AssetName);
        foreach (var n in new[] { "StarFix-v{0}-osx-arm64.dmg", "StarFix-v{0}-osx-x64.dmg", "StarFix-v{0}-linux-x64.tar.gz" })
        {
            var info = UpdateService.ParseRelease(json, "1.1.1", v => string.Format(n, v));
            Assert.NotNull(info);
            Assert.Equal(string.Format(n, "2.0.0"), info!.AssetName);
            Assert.Null(info.SignatureUrl);                              // 2.0.0 signed only the installer
            Assert.Equal("https://github.com/ArtTrail/StarFix/releases/tag/v2.0.0", info.ReleasePageUrl);
        }
        Assert.Equal("StarFix-Setup-v2.0.0.exe", UpdateService.AssetNameFor("2.0.0"));   // this test runs on Windows
    }

    /// <summary>A macOS/Linux update's StarFix.dll must be StarFix at the announced version:
    /// the app built from this source (csproj Version = AppVersion.Version).</summary>
    [Fact]
    public void AppIdentityFromStarFixDll()
    {
        var dll = typeof(StarFix.AppVersion).Assembly.Location;
        Assert.True(UpdateService.CheckAppIdentity(dll, StarFix.AppVersion.Version).Ok);
        Assert.False(UpdateService.CheckAppIdentity(dll, "9.9.9").Ok);
        var test = typeof(UpdateSignatureTests).Assembly.Location;     // another program's .dll
        Assert.False(UpdateService.CheckAppIdentity(test, StarFix.AppVersion.Version).Ok);
        Assert.False(UpdateService.CheckAppIdentity(Path.Combine(Path.GetTempPath(), "no-such", "StarFix.dll"), "2.0.1").Ok);
    }

    /// <summary>A newer release without this system's file still counts as an update (the button
    /// then opens the release page); it must not read as "up to date".</summary>
    [Fact]
    public void NewerReleaseWithoutThisSystemsFileIsStillAnUpdate()
    {
        var info = UpdateService.ParseRelease(File.ReadAllText(Fx("starfix-v2.0.0-release.json")), "1.1.1",
                                              v => $"StarFix-v{v}-freebsd-x64.tar.gz");
        Assert.NotNull(info);
        Assert.Equal("", info!.DownloadUrl);
        Assert.Null(info.SignatureUrl);
        Assert.Equal("https://github.com/ArtTrail/StarFix/releases/tag/v2.0.0", info.ReleasePageUrl);
    }

    /// <summary>One version everywhere: AppVersion, the csproj Version the macOS/Linux updater
    /// reads from StarFix.dll, and the installer (installer\StarFix.iss MyAppVersion).</summary>
    [Fact]
    public void VersionsAgree()
    {
        var root = Path.GetFullPath(Path.Combine(AppContext.BaseDirectory, "..", "..", "..", "..", ".."));
        var iss = File.ReadAllText(Path.Combine(root, "installer", "StarFix.iss"));
        Assert.Contains($"#define MyAppVersion \"{StarFix.AppVersion.Version}\"", iss);
        Assert.True(UpdateService.CheckAppIdentity(typeof(StarFix.AppVersion).Assembly.Location, StarFix.AppVersion.Version).Ok);
    }

    /// <summary>The Linux swap replaces the whole folder StarFix runs from, so a folder holding
    /// anything but StarFix's own files (StarFix unpacked into ~/Downloads, say) is refused,
    /// using the real release folder's names (publish/win-x64 stands in for the flat tarball).</summary>
    [Fact]
    public void FolderWithOtherFilesIsRefused()
    {
        var root = Path.Combine(Path.GetTempPath(), "sf-target-" + Guid.NewGuid().ToString("N")[..8]);
        var app = Path.Combine(root, "StarFix");
        try
        {
            Directory.CreateDirectory(Path.Combine(app, "PySolver"));
            Directory.CreateDirectory(Path.Combine(app, "docs"));
            foreach (var f in new[] { "StarFix", "createdump", "LICENSE", "StarFix.dll", "libSkiaSharp.so", "StarFix.deps.json", "StarFix.pdb" })
                File.WriteAllText(Path.Combine(app, f), "");
            Assert.Null(UpdateInstaller.CheckTarget(app));
            File.WriteAllText(Path.Combine(app, "holiday photos.zip"), "");
            Assert.Contains("holiday photos.zip", UpdateInstaller.CheckTarget(app));
            File.Delete(Path.Combine(app, "holiday photos.zip"));
            // A user's own .json beside the program would be deleted by the swap (#24).
            File.WriteAllText(Path.Combine(app, "StarFix.runtimeconfig.json"), "");
            Assert.Null(UpdateInstaller.CheckTarget(app));
            File.WriteAllText(Path.Combine(app, "m42 results.json"), "{}");
            Assert.Contains("m42 results.json", UpdateInstaller.CheckTarget(app));
        }
        finally { Directory.Delete(root, true); }
    }

    /// <summary>The restart script runs in bash, so it has LF line endings whatever this
    /// checkout's are (#24).</summary>
    [Fact]
    public void RestartScriptHasLfLineEndings()
    {
        var script = UpdateInstaller.Script(1234, "/opt/sf", "/tmp/w/app", "/tmp/w", true, "/usr/bin/flock");
        Assert.StartsWith("#!/bin/bash\n", script);
        Assert.DoesNotContain('\r', script);
    }

    [Fact]
    public void GarbageSignatureIsRefused()
    {
        var (ok, _) = UpdateService.VerifyInstaller(Fx("signed-sample.bin"), new byte[71]);
        Assert.False(ok);
    }
}

/// <summary>The real update button (MainWindowViewModel.DownloadAndInstallUpdate) against a local
/// web server serving the installer and its signature: a signed installer is launched; one whose
/// signature does not match, or with none, is deleted and never launched.</summary>
public class UpdateButtonTests
{
    static string Fx(string name) => Path.Combine(AppContext.BaseDirectory, "fixtures", "update", name);

    static async Task<(string? launched, string status)> Run(byte[] installer, byte[]? sig, string version = "9.9.9",
                                                             Action<StarFix.ViewModels.MainWindowViewModel>? whenSigAsked = null)
    {
        StarFix.ViewModels.MainWindowViewModel? running = null;
        // A random port can already be taken by another test's server: try others until one starts.
        System.Net.HttpListener http = null!;
        string prefix = "";
        for (int attempt = 0; ; attempt++)
        {
            prefix = $"http://localhost:{Random.Shared.Next(40000, 60000)}/";
            http = new System.Net.HttpListener();
            http.Prefixes.Add(prefix);
            try { http.Start(); break; }
            catch (System.Net.HttpListenerException) when (attempt < 20) { http.Close(); }
        }
        using var _listener = http;
        _ = Task.Run(async () =>
        {
            while (http.IsListening)
            {
                System.Net.HttpListenerContext ctx;
                try { ctx = await http.GetContextAsync(); } catch { return; }
                var body = ctx.Request.Url!.AbsolutePath.EndsWith(".sig") ? sig : installer;
                if (body == sig && running is not null) whenSigAsked?.Invoke(running);
                if (body is null) ctx.Response.StatusCode = 404;
                else { ctx.Response.ContentLength64 = body.Length; await ctx.Response.OutputStream.WriteAsync(body); }
                ctx.Response.Close();
            }
        });

        var name = $"StarFix-Setup-test-{Guid.NewGuid():N}.exe";
        var info = new UpdateInfo(version, name, prefix + name, sig is null ? null : prefix + name + ".sig");
        var vm = new StarFix.ViewModels.MainWindowViewModel();
        running = vm;
        typeof(StarFix.ViewModels.MainWindowViewModel)
            .GetField("_pendingUpdate", System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Instance)!
            .SetValue(vm, info);
        string? launched = null;
        vm.LaunchInstallerAndExit = p => launched = p;
        await vm.DownloadAndInstallUpdateCommand.ExecuteAsync(null);
        http.Stop();
        var left = Directory.GetFiles(Path.GetTempPath(), name, SearchOption.AllDirectories);
        if (launched is null) Assert.Empty(left);                        // a refused download is deleted
        else Directory.Delete(Path.GetDirectoryName(launched)!, true);
        return (launched, vm.UpdateStatusText);
    }

    static string Inst(string name) => Path.Combine(TestData.Dir("STARFIX_TEST_INSTALLERS")!, name);

    [DataFact("STARFIX_TEST_INSTALLERS")]
    public async Task SignedInstallerIsLaunched()
    {
        var sf = Inst("StarFix-Setup-v2.0.0.exe");
        var (launched, status) = await Run(File.ReadAllBytes(sf), File.ReadAllBytes(sf + ".sig"), "2.0.0");
        Assert.True(launched is not null, status);
    }

    /// <summary>The review's case: a genuinely signed TransitLab installer and its real .sig,
    /// uploaded as a StarFix update.</summary>
    [DataFact("STARFIX_TEST_INSTALLERS")]
    public async Task OtherAppsSignedInstallerIsNotLaunched()
    {
        var tl = Inst("TransitLab-Setup-v2.10.4.exe");
        var (launched, status) = await Run(File.ReadAllBytes(tl), File.ReadAllBytes(tl + ".sig"), "9.9.9");
        Assert.Null(launched);
        Assert.Contains("TransitLab", status);
    }

    /// <summary>An older (here: this) signed StarFix installer re-uploaded under a newer tag.</summary>
    [DataFact("STARFIX_TEST_INSTALLERS")]
    public async Task OlderSignedInstallerUnderNewerTagIsNotLaunched()
    {
        var sf = Inst("StarFix-Setup-v2.0.0.exe");
        var (launched, status) = await Run(File.ReadAllBytes(sf), File.ReadAllBytes(sf + ".sig"), "2.0.1");
        Assert.Null(launched);
        Assert.StartsWith("Update not installed", status);
    }

    [Fact]
    public async Task TamperedInstallerIsNotLaunched()
    {
        var bytes = File.ReadAllBytes(Fx("signed-sample.bin")); bytes[0] ^= 0x01;
        var (launched, status) = await Run(bytes, File.ReadAllBytes(Fx("signed-sample.bin.sig")));
        Assert.Null(launched);
        Assert.StartsWith("Update not installed", status);
    }

    /// <summary>Closing the window while the update downloads stops it: nothing is launched, the
    /// download is deleted (Run checks), and StarFix then quits.</summary>
    [Fact]
    public async Task ClosingDuringUpdateStopsItAndQuits()
    {
        bool? heldOpen = null, secondHeld = null; var quits = 0;
        StarFix.ViewModels.MainWindowViewModel? seen = null;
        var (launched, _) = await Run(File.ReadAllBytes(Fx("signed-sample.bin")), File.ReadAllBytes(Fx("signed-sample.bin.sig")),
            whenSigAsked: vm => { seen = vm; vm.QuitForUpdate = () => quits++; heldOpen = vm.StopUpdateBeforeClosing(); secondHeld = vm.StopUpdateBeforeClosing(); });
        Assert.Null(launched);
        Assert.True(heldOpen);
        Assert.Equal(1, quits);
        Assert.False(secondHeld);                       // a second close goes ahead (unpacking may hang)
        Assert.True(seen!.IsUpdateAvailable);            // the banner is back if the close is then cancelled
        Assert.False(seen.IsUpdateDownloading);
        Assert.False(new StarFix.ViewModels.MainWindowViewModel().StopUpdateBeforeClosing());
    }

    [Fact]
    public async Task UnsignedInstallerIsNotLaunched()
    {
        var (launched, status) = await Run(File.ReadAllBytes(Fx("signed-sample.bin")), null);
        Assert.Null(launched);
        Assert.StartsWith("Update not installed", status);
    }
}
