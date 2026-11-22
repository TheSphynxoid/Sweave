/**
 * Engine load bench: how many parallel sessions the engine carries,
 * and what one session handing work to another costs.
 *
 *   node bench/load.mjs                      # both scenarios, default sizes
 *   node bench/load.mjs --scenario a --sizes 50,200,800 --turns 4
 *   node bench/load.mjs --scenario b --sizes 10,100 --out results.json
 *
 * Nothing real is called. A fake OpenAI-style provider streams the
 * replies (the engine's keyless `ollama` entry, redirected with
 * SWEAVE_ENGINE_BASE_OLLAMA); every *_API_KEY variable is stripped
 * from the engine's environment. A fresh engine runs per size, with
 * bench/probe.mjs preloaded to report event-loop delay, memory and
 * session-save cost from inside the process.
 *
 * Scenario A - parallel sessions. N sessions at once, each running
 * --turns turns in a row (history grows). Each turn is two provider
 * calls: one that calls `read` on a ~60 KB file, then a text reply.
 *
 * Scenario B - session-to-session hand-off. M orchestrator-role
 * sessions at once; each calls `defer`. A stub orchestrator stands in
 * for Python: on POST /api/v2/tasks it answers at once and starts the
 * target session's turn on the engine. Measured: defer emitted ->
 * orchestrator receives it (engine side), orchestrator -> target's
 * first provider request (engine side). Python's own share (its
 * stores, its routing) is NOT in these numbers.
 *
 * --profile <file> writes the engine's CPU profile (.cpuprofile); use one size.
 *
 * Baseline 2026-11-22 (before scoped async saves; Windows, node 24):
 * 50 sessions froze the engine for 4.5 s, 3.6 s of engine time per turn.
 */
import http from "node:http";
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const SERVE = join(HERE, "..", "src", "serve.js");
const PROBE = pathToFileURL(join(HERE, "probe.mjs")).href;

// ---------- options ----------
const argv = process.argv.slice(2);
const opt = (name, dflt) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && argv[i + 1] !== undefined ? argv[i + 1] : dflt;
};
const SCENARIO = opt("scenario", "all");
const SIZES = opt("sizes", null);
const TURNS = Number(opt("turns", 3));
const CHUNKS = Number(opt("chunks", 20)); // deltas per text reply
const DELAY = Number(opt("delay", 25)); // ms between deltas
const OUT = opt("out", null);
// --profile <file>: write the engine's CPU profile (.cpuprofile, opens in
// Chrome DevTools / VS Code). Use with a single size: each engine overwrites it.
const PROFILE = opt("profile", null);
const sizesA = SIZES ? SIZES.split(",").map(Number) : [10, 50, 100, 200, 400];
const sizesB = SIZES ? SIZES.split(",").map(Number) : [10, 50, 100, 200];

// Provider time a perfect engine would add nothing to.
const TOOL_STEP_MS = Math.ceil(CHUNKS / 2) * DELAY;
const TEXT_STEP_MS = CHUNKS * DELAY;

// ---------- helpers ----------
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const pct = (xs, p) => {
  if (xs.length === 0) return null;
  const s = [...xs].sort((a, b) => a - b);
  return s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))];
};
const r1 = (x) => (x === null || x === undefined ? null : Math.round(x * 10) / 10);
const mb = (b) => Math.round((b / 1048576) * 10) / 10;
const listen = (server) =>
  new Promise((res) => server.listen(0, "127.0.0.1", () => res(server.address().port)));
const agent = new http.Agent({ keepAlive: true, maxSockets: Infinity });

function readJson(req) {
  return new Promise((resolve, reject) => {
    let raw = "";
    req.setEncoding("utf8");
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      try {
        resolve(raw ? JSON.parse(raw) : {});
      } catch (e) {
        reject(e);
      }
    });
    req.on("error", reject);
  });
}

// ---------- fake provider ----------
// Session identity rides in the prompt: "[bench sid=<id> mode=<tool|defer|chat>]".
const TAG = /\[bench sid=([\w-]+) mode=(\w+)\]/;
const providerLog = new Map(); // sid -> { firstReq, deferEmitted, streamMs }
const reqStats = { count: 0, bytes: 0 }; // provider requests in the current size

function textFrame(t) {
  return JSON.stringify({ choices: [{ delta: { content: t } }] });
}
function toolFrame(name, args, id) {
  return JSON.stringify({
    choices: [{ delta: { tool_calls: [{ index: 0, id, type: "function", function: { name, arguments: JSON.stringify(args) } }] } }],
  });
}
const usageFrame = JSON.stringify({ choices: [], usage: { prompt_tokens: 100, completion_tokens: 20, total_tokens: 120 } });

async function streamReply(res, chunks, tail, rec) {
  const t0 = performance.now();
  res.writeHead(200, { "Content-Type": "text/event-stream" });
  for (let i = 0; i < chunks; i++) {
    res.write(`data: ${textFrame(`word${i} `)}\n\n`);
    await sleep(DELAY);
  }
  if (tail) res.write(`data: ${tail}\n\n`);
  res.write(`data: ${usageFrame}\n\n`);
  res.write("data: [DONE]\n\n");
  res.end();
  rec.streamMs = (rec.streamMs || 0) + (performance.now() - t0);
}

const fakeProvider = http.createServer(async (req, res) => {
  let body;
  try {
    body = await readJson(req); // always drain: an undrained body poisons keep-alive
  } catch {
    res.writeHead(400).end();
    return;
  }
  reqStats.count += 1;
  reqStats.bytes += Number(req.headers["content-length"]) || 0;
  const msgs = Array.isArray(body.messages) ? body.messages : [];
  const userText = msgs
    .filter((m) => m.role === "user")
    .map((m) => (typeof m.content === "string" ? m.content : JSON.stringify(m.content)))
    .join("\n");
  const m = TAG.exec(userText);
  const sid = m ? m[1] : "unknown";
  const mode = m ? m[2] : "chat";
  const rec = providerLog.get(sid) || {};
  if (!rec.firstReq) rec.firstReq = performance.now();
  providerLog.set(sid, rec);
  const last = msgs[msgs.length - 1];
  const afterTool = last && last.role === "tool";
  const reply = (chunks, tail) => streamReply(res, chunks, tail, rec);
  if (afterTool || mode === "chat") return reply(CHUNKS, null);
  if (mode === "tool") {
    return reply(Math.ceil(CHUNKS / 2), toolFrame("read", { filePath: "fixture.txt" }, `c_${sid}_${msgs.length}`));
  }
  if (mode === "defer") {
    await reply(
      Math.ceil(CHUNKS / 2),
      toolFrame("defer", { target: "bench-spec", task: `[bench sid=${sid}-spec mode=chat] do the thing` }, `c_${sid}_d`),
    );
    rec.deferEmitted = performance.now();
    return;
  }
  return reply(CHUNKS, null);
});

// ---------- engine ----------
function engineEnv(fakePort, orchPort) {
  const env = {};
  for (const [k, v] of Object.entries(process.env)) {
    if (/API_KEY|SWEAVE_ENGINE_KEY_|SWEAVE_ENGINE_BASE_|SWEAVE_MCP_TOKEN|SWEAVE_API_URL/i.test(k)) continue;
    env[k] = v;
  }
  env.SWEAVE_ENGINE_BASE_OLLAMA = `http://127.0.0.1:${fakePort}/v1`;
  env.SWEAVE_API_URL = `http://127.0.0.1:${orchPort}`;
  env.SWEAVE_MCP_TOKEN = "bench";
  return env;
}

async function startEngine(fakePort, orchPort) {
  const dataDir = mkdtempSync(join(tmpdir(), "sweave-bench-data-"));
  const child = spawn(process.execPath, ["--import", PROBE, SERVE, "--port", "0", "--data-dir", dataDir], {
    env: { ...engineEnv(fakePort, orchPort), ...(PROFILE ? { BENCH_CPU_PROF: PROFILE } : {}) },
    stdio: ["ignore", "pipe", "pipe", "ipc"],
  });
  const probes = [];
  const otherErr = [];
  let errBuf = "";
  child.stderr.setEncoding("utf8");
  child.stderr.on("data", (c) => {
    errBuf += c;
    let i;
    while ((i = errBuf.indexOf("\n")) >= 0) {
      const line = errBuf.slice(0, i);
      errBuf = errBuf.slice(i + 1);
      if (line.startsWith("BENCH_PROBE ")) probes.push(JSON.parse(line.slice(12)));
      else if (line.trim() && otherErr.length < 50) otherErr.push(line);
    }
  });
  const port = await new Promise((resolve, reject) => {
    let out = "";
    const timer = setTimeout(() => reject(new Error("engine did not report a port in 15s")), 15000);
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", (c) => {
      out += c;
      const mm = /SWEAVE_ENGINE_PORT=(\d+)/.exec(out);
      if (mm) {
        clearTimeout(timer);
        resolve(Number(mm[1]));
      }
    });
    child.on("exit", (code) => reject(new Error(`engine exited early (${code}): ${otherErr.join(" | ")}`)));
  });
  const stop = async () => {
    if (PROFILE) {
      await new Promise((r) => {
        const t = setTimeout(r, 30000);
        child.on("message", (m) => m === "bench:profile-written" && (clearTimeout(t), r()));
        child.send("bench:dump-profile");
      });
    }
    child.kill();
    await new Promise((r) => (child.exitCode !== null ? r() : child.once("exit", r)));
    try {
      rmSync(dataDir, { recursive: true, force: true });
    } catch {}
  };
  return { port, probes, otherErr, stop };
}

// One /run; resolves when the SSE stream ends.
function runTurn(enginePort, body) {
  return new Promise((resolve) => {
    const t0 = performance.now();
    const payload = JSON.stringify(body);
    const req = http.request(
      {
        host: "127.0.0.1",
        port: enginePort,
        path: "/run",
        method: "POST",
        agent,
        headers: { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) },
      },
      (res) => {
        let buf = "";
        let error = res.statusCode === 200 ? null : `http ${res.statusCode}`;
        res.setEncoding("utf8");
        res.on("data", (c) => {
          buf += c;
          let i;
          while ((i = buf.indexOf("\n\n")) >= 0) {
            const frame = buf.slice(0, i);
            buf = buf.slice(i + 2);
            const line = frame.split("\n").find((l) => l.startsWith("data: "));
            if (!line) continue;
            try {
              const ev = JSON.parse(line.slice(6));
              if (ev.event === "error" && !error) error = `${ev.code}: ${ev.message}`;
            } catch {}
          }
        });
        res.on("end", () => resolve({ ms: performance.now() - t0, error }));
      },
    );
    req.on("error", (e) => resolve({ ms: performance.now() - t0, error: String(e) }));
    req.end(payload);
  });
}

function runBody(sessionId, prompt, cwd, extra = {}) {
  return {
    session_id: sessionId,
    composed_prompt: prompt,
    tools: ["read"],
    permission_map: {},
    model: { provider: "ollama", model_id: "bench" },
    turn_timeout: 300,
    cwd,
    project_dir: cwd,
    ...extra,
  };
}

// Engine responsiveness from outside: GET /health every 100 ms.
function healthProbe(enginePort) {
  const lat = [];
  let on = true;
  (async () => {
    while (on) {
      const t0 = performance.now();
      await new Promise((r) => {
        const req = http.get({ host: "127.0.0.1", port: enginePort, path: "/health", agent }, (res) => {
          res.resume();
          res.on("end", r);
        });
        req.on("error", r);
      });
      lat.push(performance.now() - t0);
      await sleep(100);
    }
  })();
  return () => {
    on = false;
    return lat;
  };
}

function summarizeProbes(probes, t0, t1, baselineRss) {
  const win = probes.filter((p) => p.t >= t0 && p.t <= t1 + 1000);
  const peakRss = Math.max(baselineRss, ...win.map((p) => p.rss));
  const saves = win.reduce(
    (a, p) => ({
      count: a.count + p.saves.count,
      totalMs: a.totalMs + p.saves.totalMs,
      maxMs: Math.max(a.maxMs, p.saves.maxMs),
      maxBytes: Math.max(a.maxBytes, p.saves.maxBytes),
    }),
    { count: 0, totalMs: 0, maxMs: 0, maxBytes: 0 },
  );
  return {
    loopP99Ms: r1(Math.max(0, ...win.map((p) => p.loopP99))),
    loopMaxMs: r1(Math.max(0, ...win.map((p) => p.loopMax))),
    peakRssMb: mb(peakRss),
    rssPerSessionKb: null,
    saves: { count: saves.count, totalMs: r1(saves.totalMs), maxMs: r1(saves.maxMs), maxKb: Math.round(saves.maxBytes / 1024) },
    cpuMs: win.reduce((a, p) => a + (p.cpuMs || 0), 0),
    asyncSaves: win.reduce(
      (a, p) => ({ count: a.count + (p.asyncSaves?.count || 0), bytes: a.bytes + (p.asyncSaves?.bytes || 0) }),
      { count: 0, bytes: 0 },
    ),
    _peakRss: peakRss,
  };
}

// ---------- scenarios ----------
async function withRig(fn) {
  const orchHandlers = { onTask: null };
  const orch = http.createServer(async (req, res) => {
    let body = {};
    try {
      body = await readJson(req);
    } catch {}
    if (req.method === "POST" && req.url === "/api/v2/tasks" && orchHandlers.onTask) {
      return orchHandlers.onTask(body, res);
    }
    res.writeHead(404, { "Content-Type": "application/json" }).end(JSON.stringify({ detail: "bench stub" }));
  });
  const fakePort = await listen(fakeProvider);
  const orchPort = await listen(orch);
  const cwd = mkdtempSync(join(tmpdir(), "sweave-bench-cwd-"));
  const line = "const value = computeSomething(input, options); // filler line for the bench\n";
  writeFileSync(join(cwd, "fixture.txt"), line.repeat(Math.ceil(60000 / line.length)));
  try {
    return await fn({ fakePort, orchPort, orchHandlers, cwd });
  } finally {
    orch.close();
    rmSync(cwd, { recursive: true, force: true });
  }
}

async function scenarioA(rig, n) {
  providerLog.clear();
  reqStats.count = 0;
  reqStats.bytes = 0;
  const eng = await startEngine(rig.fakePort, rig.orchPort);
  try {
    await sleep(1200); // one idle probe window for the baseline
    const baselineRss = eng.probes.at(-1)?.rss ?? 0;
    const idleLoopP99 = eng.probes.at(-1)?.loopP99 ?? null;
    const stopHealth = healthProbe(eng.port);
    const wall0 = Date.now();
    const t0 = performance.now();
    const turnMs = [];
    const overheadMs = [];
    const errors = [];
    await Promise.all(
      Array.from({ length: n }, async (_, i) => {
        const sid = `a${n}-${i}`;
        for (let t = 0; t < TURNS; t++) {
          const before = providerLog.get(sid)?.streamMs || 0;
          const r = await runTurn(eng.port, runBody(sid, `[bench sid=${sid} mode=tool] turn ${t}`, rig.cwd));
          if (r.error) errors.push(r.error);
          else {
            turnMs.push(r.ms);
            // Engine's share: the turn minus the time the provider spent streaming.
            overheadMs.push(r.ms - ((providerLog.get(sid)?.streamMs || 0) - before));
          }
        }
      }),
    );
    const wallMs = performance.now() - t0;
    const health = stopHealth();
    await sleep(1100); // let the last probe window land
    const p = summarizeProbes(eng.probes, wall0, Date.now(), baselineRss);
    const ideal = TOOL_STEP_MS + TEXT_STEP_MS;
    return {
      scenario: "A",
      sessions: n,
      turns: n * TURNS,
      failed: errors.length,
      firstError: errors[0] || null,
      idealTurnMs: ideal,
      turnP50Ms: r1(pct(turnMs, 50)),
      turnP95Ms: r1(pct(turnMs, 95)),
      turnMaxMs: r1(pct(turnMs, 100)),
      engineShareP50Ms: r1(pct(overheadMs, 50)),
      engineShareP95Ms: r1(pct(overheadMs, 95)),
      engineShareMaxMs: r1(pct(overheadMs, 100)),
      idleLoopP99Ms: r1(idleLoopP99),
      wallS: r1(wallMs / 1000),
      healthP99Ms: r1(pct(health, 99)),
      healthMaxMs: r1(pct(health, 100)),
      loopP99Ms: p.loopP99Ms,
      loopMaxMs: p.loopMaxMs,
      peakRssMb: p.peakRssMb,
      rssPerSessionKb: Math.round((p._peakRss - baselineRss) / 1024 / n),
      saves: p.saves,
      asyncSavesPerTurn: r1(p.asyncSaves.count / (n * TURNS)),
      asyncSaveAvgKb: p.asyncSaves.count ? Math.round(p.asyncSaves.bytes / p.asyncSaves.count / 1024) : 0,
      engineCpuS: r1(p.cpuMs / 1000),
      cpuPerStepMs: reqStats.count ? r1(p.cpuMs / reqStats.count) : null,
      providerRequests: reqStats.count,
      requestAvgKb: reqStats.count ? Math.round(reqStats.bytes / reqStats.count / 1024) : 0,
      engineStderr: eng.otherErr.slice(0, 5),
    };
  } finally {
    await eng.stop();
  }
}

async function scenarioB(rig, m) {
  providerLog.clear();
  reqStats.count = 0;
  reqStats.bytes = 0;
  const eng = await startEngine(rig.fakePort, rig.orchPort);
  const orchRecv = new Map(); // parent sid -> t
  const targetRuns = [];
  rig.orchHandlers.onTask = (body, res) => {
    const parent = String(body.parent_task_id || "").replace(/^parent-/, "");
    orchRecv.set(parent, performance.now());
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ delegation_id: `d-${parent}` }));
    const sid = `${parent}-spec`;
    targetRuns.push(runTurn(eng.port, runBody(sid, String(body.task), rig.cwd, { role: "specialist" })));
  };
  try {
    await sleep(1200);
    const baselineRss = eng.probes.at(-1)?.rss ?? 0;
    const stopHealth = healthProbe(eng.port);
    const wall0 = Date.now();
    const errors = [];
    const parentMs = [];
    await Promise.all(
      Array.from({ length: m }, async (_, i) => {
        const sid = `b${m}-${i}`;
        const r = await runTurn(
          eng.port,
          runBody(sid, `[bench sid=${sid} mode=defer] hand this off`, rig.cwd, {
            tools: ["read", "defer"],
            role: "orchestrator",
            delegation_id: `parent-${sid}`,
          }),
        );
        if (r.error) errors.push(r.error);
        else parentMs.push(r.ms);
      }),
    );
    const targets = await Promise.all(targetRuns);
    for (const t of targets) if (t.error) errors.push(`target: ${t.error}`);
    const health = stopHealth();
    await sleep(1100);
    const p = summarizeProbes(eng.probes, wall0, Date.now(), baselineRss);
    const dispatch = [];
    const startup = [];
    const handoff = [];
    for (let i = 0; i < m; i++) {
      const sid = `b${m}-${i}`;
      const emitted = providerLog.get(sid)?.deferEmitted;
      const recv = orchRecv.get(sid);
      const first = providerLog.get(`${sid}-spec`)?.firstReq;
      if (emitted && recv) dispatch.push(recv - emitted);
      if (recv && first) startup.push(first - recv);
      if (emitted && first) handoff.push(first - emitted);
    }
    return {
      scenario: "B",
      pairs: m,
      failed: errors.length,
      firstError: errors[0] || null,
      deferDispatchP50Ms: r1(pct(dispatch, 50)),
      deferDispatchP95Ms: r1(pct(dispatch, 95)),
      targetStartP50Ms: r1(pct(startup, 50)),
      targetStartP95Ms: r1(pct(startup, 95)),
      handoffP50Ms: r1(pct(handoff, 50)),
      handoffP95Ms: r1(pct(handoff, 95)),
      handoffMaxMs: r1(pct(handoff, 100)),
      measuredPairs: handoff.length,
      healthP99Ms: r1(pct(health, 99)),
      loopP99Ms: p.loopP99Ms,
      loopMaxMs: p.loopMaxMs,
      peakRssMb: p.peakRssMb,
      engineStderr: eng.otherErr.slice(0, 5),
    };
  } finally {
    rig.orchHandlers.onTask = null;
    await eng.stop();
  }
}

// ---------- main ----------
function printA(r) {
  console.log(
    `A n=${String(r.sessions).padStart(4)}  failed=${r.failed}  turn p50/p95=${r.turnP50Ms}/${r.turnP95Ms}ms  engine share p50/p95/max=${r.engineShareP50Ms}/${r.engineShareP95Ms}/${r.engineShareMaxMs}ms` +
      `  loop p99/max=${r.loopP99Ms}/${r.loopMaxMs}ms (idle ${r.idleLoopP99Ms})  health p99=${r.healthP99Ms}ms` +
      `  rss=${r.peakRssMb}MB (~${r.rssPerSessionKb}KB/session)  sync saves=${r.saves.count} max ${r.saves.maxMs}ms/${r.saves.maxKb}KB` +
      `  engine cpu=${r.engineCpuS}s (${r.cpuPerStepMs}ms/step)  async saves/turn=${r.asyncSavesPerTurn} avg ${r.asyncSaveAvgKb}KB  requests=${r.providerRequests} avg ${r.requestAvgKb}KB`,
  );
  if (r.firstError) console.log(`    first error: ${r.firstError}`);
}
function printB(r) {
  console.log(
    `B m=${String(r.pairs).padStart(4)}  failed=${r.failed}  dispatch p50/p95=${r.deferDispatchP50Ms}/${r.deferDispatchP95Ms}ms` +
      `  target start p50/p95=${r.targetStartP50Ms}/${r.targetStartP95Ms}ms  hand-off p50/p95/max=${r.handoffP50Ms}/${r.handoffP95Ms}/${r.handoffMaxMs}ms` +
      `  (${r.measuredPairs}/${r.pairs} measured)  loop p99/max=${r.loopP99Ms}/${r.loopMaxMs}ms  rss=${r.peakRssMb}MB`,
  );
  if (r.firstError) console.log(`    first error: ${r.firstError}`);
}

const results = {
  node: process.version,
  platform: `${process.platform} ${process.arch}`,
  params: { turns: TURNS, chunks: CHUNKS, delayMs: DELAY },
  a: [],
  b: [],
};
console.log(`engine load bench - node ${process.version}, ${CHUNKS} deltas x ${DELAY}ms per reply, ${TURNS} turns/session`);
await withRig(async (rig) => {
  if (SCENARIO === "all" || SCENARIO === "a") {
    for (const n of sizesA) {
      const r = await scenarioA(rig, n);
      results.a.push(r);
      printA(r);
    }
  }
  if (SCENARIO === "all" || SCENARIO === "b") {
    for (const m of sizesB) {
      const r = await scenarioB(rig, m);
      results.b.push(r);
      printB(r);
    }
  }
});
fakeProvider.close();
agent.destroy();
if (OUT) writeFileSync(OUT, JSON.stringify(results, null, 2));
