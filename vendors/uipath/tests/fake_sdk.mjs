// A fake @uipath/delegate-sdk for test_delegate_host.py.
// FAKE_SDK_SCRIPT names a JSON script:
//   - `steps`: {"usage": {...}} adds a history entry, {"event": {...}} emits one;
//   - `result`, `sessionId`, `hang`, and `reject` ("initialize" | "send" | "unhandled" |
//     "late_handled": a rejection the SDK handles later, as S32's settings fetch is);
//   - `reject_status`: the `status` of the error a "send" rejection throws;
//   - `backend`: "refuse" makes the exported resolveBackendUrl() throw;
//   - `messages`: what getSessionMessages() returns;
//   - `delay_ms`: the pause before and after the steps;
//   - `burst`: that many 16 KiB `message` events, before the result or the rejection;
//   - `throw_async`: after the burst, throw from a timer, then emit one more event and resolve;
//   - `destroy`: "hang" never resolves; "reject" rejects the pending sendMessage; "unhandled"
//     starts an unhandled rejection, then works on;
//   - `interop`: true spawns a child in the host's group that starts a tool in its own group and
//     writes its pid to TOOL_PID_FILE; "background", after the first pause, has a shell in the
//     workingDirectory (or `background_cwd`) background a `sleep`, write its pid and exit;
//   - `sdk_env`: the environment names whose values the module records at load, as `loadEnv`, and
//     initialize() records, as `sdkEnv`.
//   - `await_file`: sendMessage first waits until this file exists, so a test can act mid-turn.
//   - `proc_dump`: sendMessage then has a shell (a tool of the agent's uid) write every
//     /proc/<pid>/environ and cmdline it can read to this path, and waits for it.
// initialize() writes what it received to FAKE_SDK_RECORD, so a test can prove it was, or was not,
// called, with the name of the `existsSync` its namespace import of `fs` sees.
import { spawn } from "node:child_process";
import * as fsns from "node:fs";
import { readFileSync, writeFileSync } from "node:fs";

const script = JSON.parse(readFileSync(process.env.FAKE_SDK_SCRIPT, "utf8"));
const envOf = (names) => Object.fromEntries((names ?? []).map((name) => [name, process.env[name] ?? null]));
const LOAD_ENV = envOf(script.sdk_env);
const pause = (ms) => new Promise((done) => setTimeout(done, ms));
const forever = () => { setInterval(() => {}, 1000); return new Promise(() => {}); };
const BURST_CHARS = 16 * 1024;
const DESTROY_WORK_MS = 100;
const LATE_HANDLED_MS = 200;
const STRAY_GAP_MS = 100;
const AWAIT_POLL_MS = 50;
const INTEROP = `const {spawn}=require("child_process");
  const tool=spawn("sleep",["60"],{detached:true,stdio:"ignore"});
  require("fs").writeFileSync(process.env.TOOL_PID_FILE,String(tool.pid));
  process.on("SIGINT",()=>process.exit(0)); setInterval(()=>{},1000);`;

export function resolveBackendUrl(environment) {
  if (script.backend === "refuse") throw new Error(`no backend for ${environment}`);
  return `https://backend.example/${environment}`;
}

export class DelegateAgent {
  constructor() { this.handlers = []; this.history = []; this.options = {}; }
  onEvent(handler) { this.handlers.push(handler); }
  async initialize(options) {
    this.options = options;
    this.bundledSkillsPaths = options.bundledSkillsPath ? [options.bundledSkillsPath] : [];
    writeFileSync(process.env.FAKE_SDK_RECORD, JSON.stringify({
      options, telemetry: process.env.DELEGATE_TELEMETRY_DISABLED ?? null,
      existsSyncName: fsns.existsSync.name,
      sdkEnv: envOf(script.sdk_env), loadEnv: LOAD_ENV,
    }));
    if (script.reject === "initialize") throw new Error("initialize refused");
    if (script.interop && script.interop !== "background") this.interop = spawn(process.execPath, ["-e", INTEROP], { stdio: "ignore" });
  }
  async sendMessage(prompt, sessionId) {
    while (script.await_file && !fsns.existsSync(script.await_file)) await pause(AWAIT_POLL_MS);
    if (script.proc_dump) await this.procDump(script.proc_dump);
    await pause(script.delay_ms ?? 0);
    if (script.reject === "late_handled") {
      const settings = Promise.reject(new Error("Failed to fetch user settings: 401"));
      await pause(LATE_HANDLED_MS);
      settings.catch(() => {});
    }
    if (script.interop === "background") await this.background();
    for (const step of script.steps ?? []) {
      if (step.usage) this.history.push(step.usage);
      else this.handlers.forEach((handler) => handler(step.event));
    }
    await pause(script.delay_ms ?? 0);
    for (let i = 0; i < (script.burst ?? 0); i++) {
      this.handlers.forEach((handler) => handler({ type: "message", content: "x".repeat(BURST_CHARS) }));
    }
    if (script.throw_async) {
      setTimeout(() => { throw new Error("a stray throw"); }, 0);
      await pause(STRAY_GAP_MS);
      this.handlers.forEach((handler) => handler({ type: "message", content: "after the throw" }));
      return script.result ?? "done";
    }
    if (script.reject === "send") {
      throw Object.assign(new Error("the backend said 401"), script.reject_status ? { status: script.reject_status } : {});
    }
    if (script.reject === "unhandled") Promise.reject(new Error("a stray 401"));
    if (script.hang || script.reject === "unhandled") {
      this.alive = setInterval(() => {}, 1000);
      return new Promise((_, reject) => { this.rejectPending = reject; });
    }
    return script.result ?? `${prompt}|${sessionId ?? "new"}`;
  }
  procDump(target) {
    const dump = 'cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline > "$1" 2>/dev/null; true';
    const shell = spawn("sh", ["-c", dump, "sh", target], { stdio: "ignore" });
    return new Promise((done) => shell.on("exit", done));
  }
  background() {
    const shell = spawn("sh", ["-c", 'sleep 60 & echo $! > "$TOOL_PID_FILE"'],
      { cwd: script.background_cwd ?? this.options.workingDirectory, detached: true, stdio: "ignore" });
    return new Promise((done) => shell.on("exit", done));
  }
  getTurnUsageHistory() { return this.history; }
  getSessionMessages() { return script.messages ?? []; }
  getSessionId() { return script.sessionId ?? null; }
  async destroy() {
    this.interop?.kill("SIGKILL");
    clearInterval(this.alive);
    if (script.destroy === "reject") this.rejectPending?.(new Error("the agent was destroyed"));
    if (script.destroy === "unhandled") {
      Promise.reject(new Error("destroy failed"));
      await pause(DESTROY_WORK_MS);
    }
    if (script.destroy === "hang") await forever();
  }
}
