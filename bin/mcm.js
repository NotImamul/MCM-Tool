#!/usr/bin/env node
"use strict";

const { spawn, spawnSync } = require("node:child_process");
const os = require("node:os");
const path = require("node:path");

const mcmScript = path.join(__dirname, "..", "mcm.py");
const args = process.argv.slice(2);

const candidates =
  process.platform === "win32"
    ? [
        { cmd: "py", prefix: ["-3"] },
        { cmd: "python", prefix: [] },
        { cmd: "python3", prefix: [] },
      ]
    : [
        { cmd: "python3", prefix: [] },
        { cmd: "python", prefix: [] },
      ];

function findPython() {
  const versionCheck =
    "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)";
  for (const candidate of candidates) {
    const res = spawnSync(
      candidate.cmd,
      [...candidate.prefix, "-c", versionCheck],
      { stdio: "ignore", windowsHide: true }
    );
    if (!res.error && res.status === 0) {
      return candidate;
    }
  }
  return null;
}

const py = findPython();
if (!py) {
  console.error(
    "MCM requires Python 3.10 or newer.\n" +
      "Install it from https://www.python.org/downloads/ and try again."
  );
  process.exit(1);
}

const child = spawn(py.cmd, [...py.prefix, mcmScript, ...args], {
  stdio: "inherit",
});

// Keep Node alive during Ctrl+C so mcm.py finishes rollback cleanly before exiting.
process.on("SIGINT", () => {});
process.on("SIGTERM", () => child.kill("SIGTERM"));

child.on("error", (err) => {
  console.error(`Failed to start MCM: ${err.message}`);
  process.exit(1);
});

child.on("close", (code, signal) => {
  if (signal) {
    const sigNum = os.constants.signals[signal] || 0;
    process.exit(128 + sigNum);
  }
  process.exit(code ?? 0);
});
