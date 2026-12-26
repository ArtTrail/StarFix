// app-feedback — Cloudflare Worker, shared across multiple apps
//
// Holds the real GitHub token server-side (Wrangler secret, never shipped in any app) so
// each app's Submit Feedback form can create a real GitHub Issue without embedding a
// credential in distributed client code. Background: a token embedded directly in
// StarFix.exe was detected by GitHub's own secret scanning the moment it was pushed and
// auto-revoked within minutes — this Worker exists specifically to avoid that failure mode.
// The token this Worker holds is now scoped to "All repositories" (Issues: Read & write)
// rather than one repo, specifically so this one Worker can serve every app's feedback
// feature — deliberate, not scope creep: it never leaves Cloudflare's secret store, so the
// exposure model (Cloudflare account compromise) is unrelated to how many repos it covers.
//
// CLIENT_TOKEN (also a Wrangler secret) is NOT a real security boundary — it's shipped
// inside each app's compiled binary like any other embedded string, so a determined actor
// can extract it. Its only purpose is filtering out casual/automated discovery of this
// public endpoint. Worst case if it leaks: someone spams Issues on an allowlisted repo,
// annoying but not a credential compromise — the real GitHub token never leaves this Worker.
//
// REPO_OWNER is hardcoded and never taken from the request, so this Worker can never be
// pointed at an account other than this one. REPO_ALLOWLIST is the second guardrail: the
// client sends which repo it's reporting for, but only a name already on this list is
// accepted — a compromised/malicious caller can't route a submission to an arbitrary repo
// name, only to one of these pre-approved ones. Add a new app's repo name here when wiring
// up its own Submit Feedback feature.

const REPO_OWNER = "ArtTrail";
const REPO_ALLOWLIST = ["StarFix", "TransitLab", "VariLab", "FluxLab", "FITS-Calibrator", "SOQyT", "TOILab"];

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("Method not allowed", { status: 405 });
    }

    // .trim() guards against trailing-whitespace artifacts from however a secret was set
    // (confirmed directly: piping a string into `wrangler secret put` via PowerShell added
    // a trailing newline to the stored value even after routing through a temp file).
    // An unset CLIENT_TOKEN secret must not let an empty header through (code review
    // 2026-12-25: "" === "" accepted every request).
    const expected = (env.CLIENT_TOKEN || "").trim();
    if (!expected) {
      return new Response("Not configured", { status: 503 });
    }
    const received = (request.headers.get("X-Client-Token") || "").trim();
    if (received !== expected) {
      return new Response("Forbidden", { status: 403 });
    }

    let payload;
    try {
      payload = await request.json();
    } catch {
      return jsonResponse({ ok: false, error: "Invalid JSON body" }, 400);
    }

    if (!payload || typeof payload !== "object") {
      return jsonResponse({ ok: false, error: "Invalid JSON body" }, 400);
    }
    // Every field is text or absent; anything else is refused rather than crashing below.
    // `email` is still accepted from older app versions but never used: issues are public,
    // so a contact address must not be written into one (code review 2026-12-25).
    const fields = ["repo", "type", "summary", "description", "email", "version", "os", "github_user"];
    for (const f of fields) {
      if (payload[f] !== undefined && payload[f] !== null && typeof payload[f] !== "string") {
        return jsonResponse({ ok: false, error: `Field "${f}" must be text` }, 400);
      }
    }
    const { repo, type, summary, description, version, os, github_user } = payload;

    if (!REPO_ALLOWLIST.includes(repo)) {
      return jsonResponse({ ok: false, error: `Unknown repo "${repo}"` }, 400);
    }

    if (!description || !description.trim()) {
      return jsonResponse({ ok: false, error: "Description is required" }, 400);
    }

    const isBug = type === "Bug Report";
    const prefix = isBug ? "[Bug]" : "[Feature]";
    // "feedback" tags every user-submitted issue so it's distinguishable from issues the
    // owner (or Claude via `gh`) files directly. Both are authored by REPO_OWNER's token, so
    // the issue-notifier Worker (EXCLUDE_OWN) can't tell them apart by author — it keys on
    // this label to notify on user feedback while still ignoring the owner's own issues.
    const kindLabel = isBug ? "bug" : "enhancement";
    const labels = [kindLabel, "feedback"];
    const title = summary && summary.trim() ? `${prefix} ${noMentions(summary.trim())}` : `${prefix} User Report`;

    let body = `**Type:** ${noMentions(type || "")}\n**Version:** ${noMentions(version || "")}\n**OS:** ${noMentions(os || "")}\n`;
    // Optional GitHub username → @mention, so the submitter is subscribed to the issue and
    // gets notified when it's updated or closed. Strip a leading "@" and validate against
    // GitHub's username rules (alphanumeric/hyphen, no leading/trailing/double hyphen, ≤39);
    // anything that doesn't look like a real handle is ignored so a typo can't @mention a
    // random account or break the markdown.
    const ghUser = (github_user || "").trim().replace(/^@+/, "");
    if (/^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$/.test(ghUser)) {
      body += `**Reported by:** @${ghUser}\n`;
    }
    body += `\n**Description:**\n${noMentions(description.trim())}\n`;

    const ghResponse = await fetch(
      `https://api.github.com/repos/${REPO_OWNER}/${repo}/issues`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${(env.GITHUB_TOKEN || "").trim()}`,
          "User-Agent": "app-feedback-worker",
          Accept: "application/vnd.github+json",
          "X-GitHub-Api-Version": "2022-11-28",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ title, body, labels }),
      }
    );

    if (!ghResponse.ok) {
      const detail = await ghResponse.text();
      return jsonResponse({ ok: false, error: `GitHub API error ${ghResponse.status}: ${detail}` }, 502);
    }

    const issue = await ghResponse.json();
    return jsonResponse({ ok: true, url: issue.html_url });
  },
};

// "@name" in any text the sender controls would notify that GitHub account from the owner's
// token (the client token is in every app's binary, so anyone can send). A zero-width space
// after the "@" stops it, inside code spans and fences too, and needs no markdown parsing:
// checked 2026-12-25 with GitHub's markdown API, "@\u200Boctocat" renders as plain text with
// no user-mention link. ("&#64;octocat" still mentions; wrapping in backticks broke a code
// span the user had already written, code review 2026-12-25.) name@example.com is left as
// it is: GitHub doesn't treat an address as a mention.
export function noMentions(text) {
  return text.replace(/(^|[^\w])@(?=[A-Za-z0-9])/g, "$1@\u200B");
}

function jsonResponse(obj, status = 200) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}
