/**
 * In-process probe for the load bench (bench/load.mjs). Preloaded into
 * the engine with `node --import`, so the engine source is untouched.
 *
 * Every second it writes one `BENCH_PROBE {json}` line to stderr:
 * event-loop delay for that window (how long a ready callback waited
 * to run, i.e. how long every session was frozen), memory, and the
 * synchronous session-save cost (writeFileSync calls on `*.tmp`: the
 * store's sync writes — session creation and full checkpoints; its
 * per-turn writes are async and do not show here).
 */
import fs from "node:fs";
import fsp from "node:fs/promises";
import { syncBuiltinESMExports } from "node:module";
import { monitorEventLoopDelay } from "node:perf_hooks";

const loop = monitorEventLoopDelay({ resolution: 10 });
loop.enable();

let saves = { count: 0, totalMs: 0, maxMs: 0, maxBytes: 0 };
const realWrite = fs.writeFileSync;
fs.writeFileSync = function benchWriteFileSync(file, data, ...rest) {
  if (typeof file !== "string" || !file.endsWith(".tmp")) return realWrite.call(this, file, data, ...rest);
  const t0 = performance.now();
  try {
    return realWrite.call(this, file, data, ...rest);
  } finally {
    const ms = performance.now() - t0;
    const bytes = typeof data === "string" ? Buffer.byteLength(data) : data?.length || 0;
    saves.count += 1;
    saves.totalMs += ms;
    saves.maxMs = Math.max(saves.maxMs, ms);
    saves.maxBytes = Math.max(saves.maxBytes, bytes);
  }
};
// The store's per-turn writes are async (node:fs/promises writeFile):
// counted, not timed (they do not block).
let asyncSaves = { count: 0, bytes: 0 };
const realWriteAsync = fsp.writeFile;
fsp.writeFile = function benchWriteFile(file, data, ...rest) {
  if (typeof file === "string" && file.endsWith(".tmp")) {
    asyncSaves.count += 1;
    asyncSaves.bytes += typeof data === "string" ? Buffer.byteLength(data) : data?.length || 0;
  }
  return realWriteAsync.call(this, file, data, ...rest);
};
// serve.js/sessions.js use named ESM imports of node:fs and
// node:fs/promises; this pushes the patched functions into those
// live bindings.
syncBuiltinESMExports();

// CPU profile (BENCH_CPU_PROF=<file>): profile from start; the bench
// asks for the dump over the IPC channel before it stops the engine
// (a killed process on Windows never writes --cpu-prof output).
if (process.env.BENCH_CPU_PROF && process.send) {
  const { Session } = await import("node:inspector/promises");
  const session = new Session();
  session.connect();
  await session.post("Profiler.enable");
  await session.post("Profiler.setSamplingInterval", { interval: 1000 });
  await session.post("Profiler.start");
  process.on("message", async (msg) => {
    if (msg !== "bench:dump-profile") return;
    const { profile } = await session.post("Profiler.stop");
    fs.writeFileSync(process.env.BENCH_CPU_PROF, JSON.stringify(profile));
    process.send("bench:profile-written");
  });
}

let lastCpu = process.cpuUsage();
setInterval(() => {
  const m = process.memoryUsage();
  const cpu = process.cpuUsage(lastCpu);
  lastCpu = process.cpuUsage();
  const line = {
    t: Date.now(),
    rss: m.rss,
    heap: m.heapUsed,
    loopP50: loop.percentile(50) / 1e6,
    loopP99: loop.percentile(99) / 1e6,
    loopMax: loop.max / 1e6,
    // Engine CPU in this window (user + system, ms): unlike latency, not
    // inflated by other processes competing for the machine.
    cpuMs: (cpu.user + cpu.system) / 1000,
    saves,
    asyncSaves,
  };
  process.stderr.write(`BENCH_PROBE ${JSON.stringify(line)}\n`);
  loop.reset();
  saves = { count: 0, totalMs: 0, maxMs: 0, maxBytes: 0 };
  asyncSaves = { count: 0, bytes: 0 };
}, 1000).unref();
