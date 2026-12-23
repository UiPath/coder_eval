// One Delegate turn for coder-eval (ADR 0023#delegate-one-shot-node): `node host.mjs <sdk-entry>`.
// argv[2] is @uipath/delegate-sdk's dist/index.mjs; stdin is two lines, then EOF: the credentials
// {"type":"credentials","values":{"DELEGATE_<NAME>":...}}, which the runner never stores
// (ADR 0009#cli-credentials-first-stdin-line), then the request {prompt, sessionId, options} and,
// for two or more skill roots or one that is a skill, skillRoots: before initialize() the host
// empties options.bundledSkillsPath and copies into it each root that holds a SKILL.md, else each
// sub-folder of the root that holds one; a later copy replaces an earlier one of its name, and a
// link inside a skill stays a link.
// stdout is one JSON object per line:
//   - every SDK event, spread; an `error` event gains the `statusCode` and `errorCode` of the
//     session's last actionable error, or null;
//   - {"type":"coder_eval/init","model","skillPaths"} after initialize();
//   - {"type":"coder_eval/usage",...} once per model call, before the next event;
//   - {"type":"coder_eval/result","result","sessionId"}, then exit 0;
//   - {"type":"coder_eval/error","kind":"config"|"auth"|"crash","message","status","killedGroups"},
//     then exit 1;
//   - {"type":"coder_eval/interrupted","killedGroups"} on SIGINT, after the pending usage lines,
//     then exit 130; a turn that fails after the SIGINT writes no error line.
// The credential comes from the credentials line only, never from the environment; a missing
// token, tenant id or org id is a config error, before initialize(), as is a first line that is
// not the credentials or a request with no backend (options.backendUrl or options.environment).
// An expired JWT is an auth error. Before the SDK loads, the host deletes the credential names,
// with and without the DELEGATE_ prefix, from its environment, so no tool process that the SDK
// starts inherits them. It also deletes the SDK's own backend and skills variables and hides the
// desktop app's skill directories, so only the staged skills load.
// On every exit (result, SIGINT, crash) the host kills every descendant and every process group
// it remembered.
// It also kills its uid's processes that started during the turn and run in the workspace
// (arch#delegate). It exits only once stdout has drained; a failure after the result line goes to
// stderr, and the exit code stays 0.
import { execFileSync } from "node:child_process";
import fs, { readdirSync, readlinkSync, realpathSync, statSync } from "node:fs";
import { syncBuiltinESMExports } from "node:module";
import path from "node:path";
import { pathToFileURL } from "node:url";

let exiting = false, resulted = false, interrupted = false, workspace = null;
const out = (o) => { if (!exiting) process.stdout.write(JSON.stringify(o) + "\n"); };
const REQUIRED = ["AUTH_TOKEN", "TENANT_ID", "ORG_ID"];
const CREDENTIAL_NAMES = [...REQUIRED, "ORG_SLUG", "TENANT_SLUG"];
for (const name of CREDENTIAL_NAMES) {
  delete process.env[name];
  delete process.env[`DELEGATE_${name}`];
}
const exit = (code) => {
  if (exiting) return;
  exiting = true;
  process.stdout.write("", () => process.exit(code));
};

const ETIME = /^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)$/;
const seconds = (etime) => {
  const [, days = 0, hours = 0, minutes, secs] = ETIME.exec(etime ?? "") ?? [];
  return minutes === undefined ? NaN : ((Number(days) * 24 + Number(hours)) * 60 + Number(minutes)) * 60 + Number(secs);
};
const table = () => {
  try {
    return execFileSync("ps", ["-A", "-o", "pid=,ppid=,pgid=,etime="], { encoding: "utf8" })
      .trim().split("\n").map((r) => {
        const [pid, ppid, pgid, etime] = r.trim().split(/\s+/);
        return [Number(pid), Number(ppid), Number(pgid), seconds(etime)];
      });
  } catch { return []; }
};
const descendants = (rows) => {
  const kids = new Map();
  for (const [pid, ppid] of rows) (kids.get(ppid) ?? kids.set(ppid, []).get(ppid)).push(pid);
  const found = [], stack = [process.pid];
  while (stack.length) for (const child of kids.get(stack.pop()) ?? []) { stack.push(child); found.push(child); }
  return found;
};
// The runner SIGINTs the whole group, so the interop can exit, and orphan a tool in its own
// group, before this handler runs. So every foreign group is remembered with its members while
// the turn runs, and a group is killed only while one of those members is still in it.
const members = new Map();
const remember = () => {
  const rows = table(), own = rows.find((r) => r[0] === process.pid)?.[2];
  const byPid = new Map(rows.map((r) => [r[0], r[2]]));
  for (const pid of descendants(rows)) {
    const group = byPid.get(pid);
    if (group && group !== own) (members.get(group) ?? members.set(group, new Set()).get(group)).add(pid);
  }
  return rows;
};
setInterval(remember, 500).unref();
const killDescendants = () => {
  const rows = remember();
  const killed = [];
  for (const [group, pids] of members) {
    if (!rows.some(([pid, , pgid]) => pgid === group && pids.has(pid))) continue;
    try { process.kill(-group, "SIGKILL"); killed.push(group); } catch {}
  }
  for (const pid of descendants(rows)) { try { process.kill(pid, "SIGKILL"); } catch {} }
  sweepWorkspace(rows);
  return killed;
};

const realpathOrNull = (p) => {
  if (typeof p !== "string" || !path.isAbsolute(p)) return null;
  try { return realpathSync(p); } catch { return null; }
};
const procCwds = () => {
  const found = [];
  for (const name of readdirSync("/proc")) {
    try {
      if (/^\d+$/.test(name) && statSync(`/proc/${name}`).uid === process.getuid()) {
        found.push([Number(name), readlinkSync(`/proc/${name}/cwd`)]);
      }
    } catch {}
  }
  return found;
};
const lsofCwds = () => {
  const found = [];
  let pid = 0;
  const listing = execFileSync("lsof", ["-a", "-d", "cwd", "-u", String(process.getuid()), "-Fpn"],
    { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] });
  for (const row of listing.split("\n")) {
    if (row.startsWith("p")) pid = Number(row.slice(1));
    else if (row.startsWith("n")) found.push([pid, row.slice(1)]);
  }
  return found;
};
// A tool's backgrounded child moves to pid 1 before the timer sees it, so no remembered group
// holds it (S26). It is found by its cwd; one that was running before the host is left alone.
const sweepWorkspace = (rows) => {
  if (workspace === null) return;
  const byPid = new Map(rows.map((r) => [r[0], r]));
  const spared = new Set();
  for (let pid = process.pid; pid > 0 && !spared.has(pid); pid = byPid.get(pid)?.[1] ?? 0) spared.add(pid);
  const uptime = process.uptime();
  let cwds = [];
  try { cwds = process.platform === "linux" ? procCwds() : lsofCwds(); } catch {}
  for (const [pid, cwd] of cwds) {
    const inside = cwd === workspace || cwd.startsWith(`${workspace}/`);
    if (inside && !spared.has(pid) && byPid.get(pid)?.[3] + 1 < uptime) {
      try { process.kill(pid, "SIGKILL"); } catch {}
    }
  }
};

const fail = (kind, message, status = null) => {
  if (exiting || interrupted) return new Promise(() => {});
  if (resulted) {
    process.stderr.write(`coder_eval/host: ${message}\n`);
    killDescendants();
    exit(0);
  } else {
    out({ type: "coder_eval/error", kind, message, status, killedGroups: killDescendants() });
    exit(1);
  }
  return new Promise(() => {});
};
const statusOf = (err) => err?.status ?? err?.response?.status ?? null;
// The SDK can await a promise after it has rejected (S32), so a rejection is a crash only when it
// stays unhandled for the grace window.
const UNHANDLED_GRACE_MS = 2000;
const unhandled = new Map();
process.on("unhandledRejection", (err, promise) => {
  const crash = () => fail("crash", `unhandled rejection: ${err?.message || err}`, statusOf(err));
  if (resulted) crash();
  else unhandled.set(promise, setTimeout(crash, UNHANDLED_GRACE_MS));
});
process.on("rejectionHandled", (promise) => {
  clearTimeout(unhandled.get(promise));
  unhandled.delete(promise);
});
process.on("uncaughtException", (err) => fail("crash", `uncaught exception: ${err?.message || err}`));

process.env.DELEGATE_TELEMETRY_DISABLED ??= "1";
const CLEARED = ["BACKEND_URL", "DELEGATE_BUNDLED_SKILLS_PATH", "DELEGATE_UIPATH_SKILLS_PATH"];
for (const name of CLEARED) delete process.env[name];
const DESKTOP_SKILL_DIRS = [
  "/Applications/UiPath Delegate.app/Contents/Resources/skills",
  "/Applications/UiPath Assistant.app/Contents/Resources/skills",
];
const existsSync = fs.existsSync;
const isFile = (p) => statSync(p, { throwIfNoEntry: false })?.isFile() ?? false;
const isDir = (p) => statSync(p, { throwIfNoEntry: false })?.isDirectory() ?? false;
const mergeSkills = (roots, folder) => {
  fs.rmSync(folder, { recursive: true, force: true });
  fs.mkdirSync(folder, { recursive: true });
  const put = (skill) => {
    const copy = path.join(folder, path.basename(skill));
    fs.rmSync(copy, { recursive: true, force: true });
    fs.cpSync(realpathSync(skill), copy, { recursive: true, verbatimSymlinks: true });
  };
  for (const root of roots) {
    if (isFile(path.join(root, "SKILL.md"))) put(root);
    else for (const name of readdirSync(root).sort()) {
      const skill = path.join(root, name);
      if (isDir(skill) && isFile(path.join(skill, "SKILL.md"))) put(skill);
    }
  }
};
function existsSyncWithoutDesktopSkills(target) {
  return DESKTOP_SKILL_DIRS.includes(String(target)) ? false : existsSync(target);
}
fs.existsSync = existsSyncWithoutDesktopSkills;
syncBuiltinESMExports();
let DelegateAgent, resolveBackendUrl;
const notImportable = (why) =>
  fail("config", `@uipath/delegate-sdk is not importable (${why}). Run \`npm install @uipath/delegate-sdk\`, then set `
    + "DELEGATE_SDK_PATH to its dist/index.mjs or DELEGATE_SDK_NODE_MODULES to the install root. See docs/agents/DELEGATE.md.");
if (!process.argv[2]) await notImportable("no SDK entry was found");
try {
  ({ DelegateAgent, resolveBackendUrl } = await import(pathToFileURL(process.argv[2]).href));
} catch (err) {
  await notImportable(`${process.argv[2]}: ${err?.message || err}`);
}

let raw = "";
for await (const chunk of process.stdin) raw += chunk;
const newline = raw.indexOf("\n");
const credentialsLine = newline < 0 ? raw : raw.slice(0, newline);
let values = null;
try {
  const first = JSON.parse(credentialsLine);
  if (first?.type === "credentials" && first.values && typeof first.values === "object") values = first.values;
} catch {}
if (values === null) {
  await fail("config", 'the first stdin line is not the credentials message {"type":"credentials","values":{...}}');
}
const credential = Object.fromEntries(
  CREDENTIAL_NAMES.map((name) => [name, values[`DELEGATE_${name}`] || undefined]));
const secret = (name) => credential[name];
const request = JSON.parse(newline < 0 ? "" : raw.slice(newline + 1));
workspace = realpathOrNull(request.options?.workingDirectory);

const agent = new DelegateAgent();
let seen = 0;
const flushUsage = () => {
  const history = agent.getTurnUsageHistory?.() ?? [];
  for (; seen < history.length; seen++) {
    const { contextBreakdown, ...usage } = history[seen];
    out({ type: "coder_eval/usage", ...usage });
  }
};
const actionable = () => {
  try {
    const messages = agent.getSessionMessages?.() ?? [];
    return messages.findLast((m) => m?.widget === "actionable_error")?.meta?.localization ?? {};
  } catch { return {}; }
};
agent.onEvent((event) => {
  flushUsage();
  if (event.type === "error") {
    const { statusCode = null, errorCode = null } = actionable();
    out({ ...event, statusCode, errorCode });
  } else out({ ...event });
  if (event.type === "tool_call") remember();
});
process.on("SIGINT", async () => {
  if (exiting || interrupted) return;
  interrupted = true;
  flushUsage();
  out({ type: "coder_eval/interrupted", killedGroups: killDescendants() });
  await agent.destroy().catch(() => {});
  exit(130);
});

const missing = REQUIRED.filter((name) => !secret(name));
if (missing.length) {
  await fail("config", `no Delegate credential: set ${missing.map((name) => `DELEGATE_${name}`).join(", ")}`);
}
const auth = {
  accessToken: secret("AUTH_TOKEN"),
  tenantId: secret("TENANT_ID"),
  organizationId: secret("ORG_ID"),
  ...(secret("ORG_SLUG") ? { organizationName: secret("ORG_SLUG") } : {}),
  ...(secret("TENANT_SLUG") ? { tenantName: secret("TENANT_SLUG") } : {}),
};
const { backendUrl, environment } = request.options ?? {};
if (!backendUrl) {
  if (!environment) await fail("config", "no Delegate backend: set DELEGATE_BACKEND_URL or DELEGATE_ENV");
  try {
    resolveBackendUrl(environment, auth);
  } catch (err) {
    await fail("config", `${err?.message || err} (the host reads the slugs as DELEGATE_ORG_SLUG and DELEGATE_TENANT_SLUG)`);
  }
}
const jwtExp = (token) => {
  const parts = String(token).split(".");
  if (parts.length !== 3) return null;
  try {
    const { exp } = JSON.parse(Buffer.from(parts[1], "base64url").toString("utf8"));
    return typeof exp === "number" ? exp : null;
  } catch { return null; }
};
const exp = jwtExp(auth.accessToken);
if (exp !== null && exp * 1000 <= Date.now()) {
  const at = new Date(exp * 1000);
  const when = Number.isNaN(at.getTime()) ? `exp ${exp}` : at.toISOString();
  await fail("auth", `the Delegate token expired at ${when}; log in again (uip login)`);
}
const options = { ...request.options, auth };
try {
  if (request.skillRoots?.length) mergeSkills(request.skillRoots, options.bundledSkillsPath);
  await agent.initialize(options);
  out({ type: "coder_eval/init", model: agent.options?.model ?? null, skillPaths: agent.bundledSkillsPaths ?? null });
  const result = await agent.sendMessage(request.prompt, request.sessionId || undefined);
  flushUsage();
  out({ type: "coder_eval/result", result: result ?? null, sessionId: agent.getSessionId?.() ?? null });
  resulted = true;
} catch (err) {
  if (interrupted) await new Promise(() => {});
  flushUsage();
  await fail("crash", String(err?.message || err), statusOf(err));
}
killDescendants();
await agent.destroy().catch(() => {});
exit(0);
