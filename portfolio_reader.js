// Interpret one independently queried CLI response. No access to test answers.
"use strict";
const fs = require("node:fs");
const row = JSON.parse(fs.readFileSync(0, "utf8"));
if (row.schema !== "devstatus-portfolio/1" || "error" in row) {
  throw new Error("Invalid portfolio status");
}
const { workspace, verification: test, decision, runtime, access } = row;
const repos = workspace.repositories;
const answer = {
  identity: {
    project: row.project, change: row.change,
    repositories: repos.map(repo => repo.id).sort(),
    committed: repos.every(repo => repo.head_sha !== null),
  },
  verification: {
    verdict: test.verdict, applicability: test.applicability,
    evidence: test.evidence_status ?? null, scope: test.scope ?? null,
    usable_pass: test.verdict === "PASS" && test.applicability === "MATCH" &&
      test.evidence_status === "MATCH",
  },
  decision: {
    state: decision.state, id: decision.id ?? null,
    role: access.role, actions: access.actions,
  },
  runtime: {
    target: runtime.target, live: runtime.live, observed: runtime.last_observation !== null,
  },
};
process.stdout.write(JSON.stringify(answer) + "\n");
