// node test/worker.test.mjs — runs the Worker's fetch handler with GitHub's API stubbed out.
import assert from "node:assert/strict";
import worker, { noMentions } from "../src/index.js";

let sent = null;
globalThis.fetch = async (url, init) => { sent = JSON.parse(init.body); return new Response(JSON.stringify({ html_url: "https://x/1" }), { status: 201 }); };
const env = { CLIENT_TOKEN: "t", GITHUB_TOKEN: "g" };
const post = (body, token = "t", e = env) => worker.fetch(new Request("https://w/", {
  method: "POST", headers: { "X-Client-Token": token }, body: typeof body === "string" ? body : JSON.stringify(body) }), e);

// Unset CLIENT_TOKEN refuses, even an empty header.
assert.equal((await post({ repo: "StarFix", description: "x" }, "", {})).status, 503);
// Wrong types and a null body are 400s, not crashes.
assert.equal((await post({ repo: "StarFix", description: 5 })).status, 400);
assert.equal((await post("null")).status, 400);
// The email never reaches the issue; mentions in the user's text don't ping anyone.
sent = null;
const r = await post({ repo: "StarFix", type: "Bug Report", summary: "hi @someone", description: "see @someuser and me@example.com", email: "me@example.com", version: "2.0.0", os: "Windows" });
assert.equal(r.status, 200);
assert.ok(!sent.body.includes("Contact"), "contact line in issue");
assert.ok(sent.body.includes("me@example.com"), "an address the user typed in the description stays as typed");
const Z = "\u200B";
assert.ok(sent.body.includes(`@${Z}someuser`) && sent.title.includes(`@${Z}someone`));
assert.equal(noMentions("@a @b-c x@y.z `npm i @types/node`"), `@${Z}a @${Z}b-c x@y.z \`npm i @${Z}types/node\``);
// type, version and os are sender-controlled too (code review 2026-12-25).
sent = null;
await post({ repo: "StarFix", type: "@t", description: "d", version: "@v", os: "@o" });
for (const n of ["t", "v", "o"]) assert.ok(sent.body.includes(`@${Z}${n}`) && !new RegExp(`(^|[^\\w])@${n}`).test(sent.body), n);
console.log("worker tests passed");
