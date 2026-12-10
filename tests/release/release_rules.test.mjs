// What each pull request title releases: .releaserc.json's rules run through the pinned commit-analyzer.
// CI's check job runs this with `node --test 'tests/release/*.test.mjs'`; pytest does not collect it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

import { analyzeCommits } from "@semantic-release/commit-analyzer";

const config = JSON.parse(readFileSync(new URL("../../.releaserc.json", import.meta.url), "utf8"));
const [, analyzerConfig] = config.plugins.find(
  (plugin) => Array.isArray(plugin) && plugin[0] === "@semantic-release/commit-analyzer",
);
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
