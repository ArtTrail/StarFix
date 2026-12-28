using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
using System.Threading.Tasks;

namespace StarFix.Services;

/// <summary>What the update button does next: run the Windows installer, or run the
/// restart script that swaps in the new macOS/Linux app once StarFix has quit.</summary>
public sealed record UpdateOutcome(bool Ok, string Reason, string? InstallerPath = null, string? RestartScript = null);

/// <summary>Downloads and checks an update, then gets it ready to install. Shared by the update
/// button (MainWindowViewModel) and the headless self-test (--selftest-update), so both run
/// the same code. Nothing is installed unless the download is signed and is the StarFix
/// version the release announces.
/// - Windows: the signed Inno Setup installer; MainWindow starts it and quits.
/// - macOS: the DMG is mounted read-only (hdiutil attach -nobrowse -readonly), StarFix.app is
///   copied out (ditto) and checked; a script waits for StarFix to quit, swaps the bundle
///   (old one kept until the new one is in place) and reopens it.
/// - Linux: the tarball is unpacked (tar -xzf) and checked; a script waits for StarFix to
///   quit, copies the new files over the app folder and starts it again.
/// A folder StarFix may not write to (an admin-owned /Applications, say) is refused up front,
/// before the download, with the release page as the way to update.</summary>
public static class UpdateInstaller
{
    public static async Task<UpdateOutcome> PrepareAsync(UpdateInfo info, IProgress<(long done, long total)>? progress,
                                                         bool relaunch = true, CancellationToken ct = default)
    {
        if (string.IsNullOrEmpty(info.DownloadUrl))
            return new(false, "this release has no download for this system");
        string? work = null;
        try
        {
            string? target = null;
            if (!OperatingSystem.IsWindows())
            {
                target = OperatingSystem.IsMacOS() ? MacBundlePath() : AppDir();
                if (target is null)
                    return new(false, "StarFix is not running from its StarFix.app bundle");
                // Both systems swap the whole folder, so its parent must be writable.
                var parent = Path.GetDirectoryName(target)!;
                if (!CanWrite(parent))
                    return new(false, $"StarFix can't write to {parent}");
            }

            work = Path.Combine(Path.GetTempPath(), "StarFix-update-" + Guid.NewGuid().ToString("N")[..8]);
            Directory.CreateDirectory(work);
            var download = Path.Combine(work, info.AssetName);
            await UpdateService.DownloadInstallerAsync(info.DownloadUrl, download, progress, ct);

            if (OperatingSystem.IsWindows())
            {
                var w = await UpdateService.VerifyInstallerAsync(download, info.SignatureUrl, info.Version, ct);
                if (!w.Ok) return Fail(work, w.Reason);
                return new(true, "ok", InstallerPath: download);
            }

            var signed = await UpdateService.VerifySignatureAsync(download, info.SignatureUrl, ct);
            if (!signed.Ok) return Fail(work, signed.Reason);

            string staged, dll;
            if (OperatingSystem.IsMacOS())
            {
                var mnt = Path.Combine(work, "mnt");
                Directory.CreateDirectory(mnt);
                Run("hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", mnt, download);
                try
                {
                    staged = Path.Combine(work, "StarFix.app");
                    Run("ditto", Path.Combine(mnt, "StarFix.app"), staged);
                }
                finally { TryRun("hdiutil", "detach", mnt, "-force"); }
                dll = Path.Combine(staged, "Contents", "MacOS", "StarFix.dll");
            }
            else
            {
                staged = Path.Combine(work, "app");
                Directory.CreateDirectory(staged);
                Run("tar", "-xzf", download, "-C", staged);
                dll = Path.Combine(staged, "StarFix.dll");
            }

            var id = UpdateService.CheckAppIdentity(dll, info.Version);
            if (!id.Ok) return Fail(work, id.Reason);

            var script = Path.Combine(Path.GetTempPath(), $"StarFix-update-{Guid.NewGuid().ToString("N")[..8]}.sh");
            File.WriteAllText(script, OperatingSystem.IsMacOS()
                ? MacScript(Environment.ProcessId, target!, staged, work, relaunch)
                : LinuxScript(Environment.ProcessId, target!, staged, work, relaunch));
            return new(true, "ok", RestartScript: script);
        }
        catch (Exception ex)
        {
            return Fail(work, ex.Message);
        }
    }

    /// <summary>Starts the restart script detached (nohup, backgrounded), so it outlives StarFix,
    /// which must quit next for the script to go ahead.</summary>
    public static void StartRestartScript(string script)
    {
        var psi = new ProcessStartInfo("/bin/bash") { UseShellExecute = false };
        psi.ArgumentList.Add("-c");
        psi.ArgumentList.Add($"nohup /bin/bash {Q(script)} >/dev/null 2>&1 &");
        using var p = Process.Start(psi);
        p?.WaitForExit(5000);
    }

    /// <summary>Where the restart script writes what it did, for Diagnostics.</summary>
    public static string LogPath => Path.Combine(ConfigService.AppDataDir, "logs", "update.log");

    static string MacScript(int pid, string bundle, string staged, string work, bool relaunch) => $$"""
        #!/bin/bash
        # StarFix update: wait for StarFix to quit, swap in the new StarFix.app, reopen it.
        mkdir -p {{Q(Path.GetDirectoryName(LogPath)!)}}
        exec >> {{Q(LogPath)}} 2>&1
        {{WaitForQuit(pid, work)}}
        B={{Q(bundle)}}
        {{TakeLock("$B", work)}}
        rm -rf "$B.new" "$B.old"
        if ditto {{Q(staged)}} "$B.new" && mv "$B" "$B.old" && mv "$B.new" "$B"; then
            rm -rf "$B.old"; echo "$(date) installed $B"
            {{(relaunch ? "open \"$B\"" : "echo \"relaunch skipped\"")}}
        else
            [ -d "$B" ] || mv "$B.old" "$B"; rm -rf "$B.new"; echo "$(date) FAILED; kept the old StarFix"
        fi
        rm -rf {{Q(work)}}
        rmdir "$LOCK" 2>/dev/null
        rm -f "$0"
        """;

    static string LinuxScript(int pid, string appDir, string staged, string work, bool relaunch) => $$"""
        #!/bin/bash
        # StarFix update: wait for StarFix to quit, copy the new files over the app folder, start it.
        mkdir -p {{Q(Path.GetDirectoryName(LogPath)!)}}
        exec >> {{Q(LogPath)}} 2>&1
        {{WaitForQuit(pid, work)}}
        A={{Q(appDir)}}
        {{TakeLock("$A", work)}}
        rm -rf "$A.new" "$A.old"
        # Copy the new folder next to the old one, then swap; the old one stays until the new one is in place.
        if cp -a {{Q(staged)}} "$A.new" && mv "$A" "$A.old" && mv "$A.new" "$A"; then
            rm -rf "$A.old"; echo "$(date) installed $A"
            {{(relaunch ? "(cd \"$A\" && nohup ./StarFix >/dev/null 2>&1 &)" : "echo \"relaunch skipped\"")}}
        else
            [ -d "$A" ] || mv "$A.old" "$A"; rm -rf "$A.new"; echo "$(date) FAILED; kept the old StarFix"
        fi
        rm -rf {{Q(work)}}
        rmdir "$LOCK" 2>/dev/null
        rm -f "$0"
        """;

    /// <summary>Waits up to 5 minutes for StarFix to quit; if it is still running, installs nothing.</summary>
    static string WaitForQuit(int pid, string work) => $$"""
        echo "$(date) StarFix update: waiting for process {{pid}}"
        for i in $(seq 1 1200); do kill -0 {{pid}} 2>/dev/null || break; sleep 0.25; done
        if kill -0 {{pid}} 2>/dev/null; then echo "$(date) StarFix did not quit; update not installed"; rm -rf {{Q(work)}}; rm -f "$0"; exit 1; fi
        """;

    /// <summary>One update at a time per install (two StarFix windows can each start one):
    /// mkdir is atomic, so the second script waits for the first, then installs its own copy.
    /// A lock older than 30 minutes is left from a script that was killed, and is taken over.</summary>
    static string TakeLock(string target, string work) => $$"""
        LOCK="{{target}}.updating"
        GOT=0
        for i in $(seq 1 1200); do mkdir "$LOCK" 2>/dev/null && { GOT=1; break; }
            [ -n "$(find "$LOCK" -maxdepth 0 -mmin +30 2>/dev/null)" ] && rmdir "$LOCK" 2>/dev/null; sleep 0.25; done
        [ $GOT = 1 ] || { echo "$(date) could not lock {{target}}; update not installed"; rm -rf {{Q(work)}}; rm -f "$0"; exit 1; }
        """;

    /// <summary>The .app bundle StarFix runs from: .../StarFix.app/Contents/MacOS/ → .../StarFix.app.</summary>
    static string? MacBundlePath()
    {
        var macos = new DirectoryInfo(AppContext.BaseDirectory.TrimEnd('/'));
        var bundle = macos.Parent?.Parent;
        return bundle is not null && macos.Name == "MacOS" && bundle.Name.EndsWith(".app", StringComparison.Ordinal)
            ? bundle.FullName : null;
    }

    static string AppDir() => AppContext.BaseDirectory.TrimEnd('/');

    static bool CanWrite(string dir)
    {
        try
        {
            var probe = Path.Combine(dir, ".starfix-write-test-" + Guid.NewGuid().ToString("N")[..8]);
            File.WriteAllText(probe, "");
            File.Delete(probe);
            return true;
        }
        catch { return false; }
    }

    static UpdateOutcome Fail(string? work, string reason)
    {
        try { if (work is not null) Directory.Delete(work, true); } catch { }
        return new(false, reason);
    }

    static void Run(string file, params string[] args)
    {
        var psi = new ProcessStartInfo(file) { UseShellExecute = false, RedirectStandardError = true, RedirectStandardOutput = true };
        foreach (var a in args) psi.ArgumentList.Add(a);
        using var p = Process.Start(psi) ?? throw new InvalidOperationException($"{file} did not start");
        var err = p.StandardError.ReadToEndAsync();
        p.StandardOutput.ReadToEnd();
        p.WaitForExit();
        if (p.ExitCode != 0) throw new InvalidOperationException($"{file} failed ({p.ExitCode}): {err.Result.Trim()}");
    }

    static void TryRun(string file, params string[] args) { try { Run(file, args); } catch { } }

    /// <summary>Single-quotes a path for bash.</summary>
    static string Q(string s) => "'" + s.Replace("'", "'\\''") + "'";
}
