// What each commit message releases, and the release notes it gets: .releaserc.json's rules run through the
// commit-analyzer and release-notes-generator that the release job loads.
// CI's check job runs this with `node --test 'tests/release/*.test.mjs'`; pytest does not collect it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { test } from "node:test";
import { pathToFileURL } from "node:url";

// semantic-release looks for a plugin from inside @semantic-release/core first, so a copy nested there wins over the
// one package.json pins. Resolve both plugins from the same place, or these tests judge a copy no release uses.
const core = createRequire(createRequire(import.meta.url).resolve("@semantic-release/core"));
const load = (plugin) => import(pathToFileURL(core.resolve(plugin)).href);
const { analyzeCommits } = await load("@semantic-release/commit-analyzer");
const { generateNotes } = await load("@semantic-release/release-notes-generator");

const config = JSON.parse(readFileSync(new URL("../../.releaserc.json", import.meta.url), "utf8"));
const pluginConfig = (name) => config.plugins.find((plugin) => Array.isArray(plugin) && plugin[0] === name)[1];
const analyzerConfig = pluginConfig("@semantic-release/commit-analyzer");
const quiet = { log() {}, error() {}, success() {}, warn() {} };

const cases = [
  ["feat!: drop a flag", "minor"], // breaking changes raise the minor version while on 0.x
  ["fix(chart)!: rename a value", "minor"],
  ["fix: handle an empty list\n\nBREAKING CHANGE: the list is required", "minor"],
  ["feat: add a flag", "minor"],
  ["fix: handle an empty list", "patch"],
  ["perf: cache the parse", "patch"],
  ["build(deps): bump a runtime dependency", "patch"],
  ["build(deps-dev): bump a development dependency", null],
  ["ci(deps): bump an action", null],
  ["chore: tidy", null],
  ["docs: explain the install", null],
  // A merge commit, with the pull request's title in its body: only the branch's own commits count.
  ["Merge pull request #1 from mcurcio/branch\n\nfeat: add a flag", null],
];

// Nothing is committed back to the branch: the tag holds the version (no manifest carries one) and the release notes
// live only on the GitHub Release (no CHANGELOG.md).
test("a release commits nothing and publishes its notes only on the GitHub Release", () => {
  const names = config.plugins.map((plugin) => (Array.isArray(plugin) ? plugin[0] : plugin));
  for (const [name, why] of [
    ["@semantic-release/git", "commits files back to the branch"],
    ["@semantic-release/changelog", "writes CHANGELOG.md"],
    ["@semantic-release/npm", "writes a version into package.json"],
  ]) {
    assert.ok(!names.includes(name), `${name} ${why}`);
  }
  assert.ok(names.includes("@semantic-release/release-notes-generator"));
  assert.ok(names.includes("@semantic-release/github"));
});

for (const [message, expected] of cases) {
  test(`${JSON.stringify(message.split("\n")[0])} releases ${expected ?? "nothing"}`, async () => {
    const release = await analyzeCommits(analyzerConfig, {
      commits: [{ hash: "0000000", message }],
      logger: quiet,
      cwd: process.cwd(),
    });
    assert.equal(release, expected);
  });
}

// Only the release job on main writes notes, so a preset that its generator cannot render must fail here.
test("the notes show every breaking change and the configured sections", async () => {
  const messages = [
    "feat!: drop a flag\n\nBREAKING CHANGE: the flag is gone",
    "docs: explain the list\n\nBREAKING CHANGE: the list is required",
    "fix: handle an empty list",
    "build(deps): bump a runtime dependency",
    "chore: tidy",
  ];
  const notes = await generateNotes(pluginConfig("@semantic-release/release-notes-generator"), {
    commits: messages.map((message, i) => ({ hash: String(i).repeat(40), message })),
    logger: quiet,
    cwd: process.cwd(),
    options: { repositoryUrl: "https://github.com/example/example.git" },
    lastRelease: { gitTag: "v0.1.0", version: "0.1.0" },
    nextRelease: { gitTag: "v0.2.0", version: "0.2.0" },
  });
  for (const expected of [
    "BREAKING CHANGES",
    "the flag is gone",
    "the list is required",
    "### Features",
    "### Bug Fixes",
    "### Dependencies",
  ]) {
    assert.ok(notes.includes(expected), `${expected} is missing from:\n${notes}`);
  }
  assert.ok(!notes.includes("tidy"), notes);
});
