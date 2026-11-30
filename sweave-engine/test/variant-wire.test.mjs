/**
 * Variants on the wire (model variants plan, Task 2).
 *
 * Question: does each transport send exactly the resolver's fields, and
 * does the strip-and-retry fallback record what it removed?
 * Owner: src/variants.js (meaning); the transports only spread it.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";
import { runLoop } from "../src/loop.js";

process.env.SWEAVE_API_URL = "http://127.0.0.1:9";

const GLM = [{ type: "effort", values: ["low", "high", "max"] }];
const DONE = [JSON.stringify({ choices: [{ delta: { content: "ok" } }] })];

// Each reply: { status, body } (a non-200 sends `body` as JSON) or a list of SSE frames.
async function turn(model, replies) {
  const dir = await fs.mkdtemp(join(tmpdir(), "sweave-variant-"));
  const store = new SessionStore(await fs.mkdtemp(join(tmpdir(), "sweave-variant-store-")));
  const session = { id: "eng_variant", messages: [], revert: null, created: Date.now() };
  store.sessions.set(session.id, session);
  store.known.add(session.id);
  store.append(session, { id: "msg_live", role: "user", content: "go", at: Date.now() });
  const bodies = [];
  let n = 0;
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (c) => (raw += c));
    req.on("end", () => {
      bodies.push(JSON.parse(raw));
      const reply = replies[Math.min(n++, replies.length - 1)];
      if (!Array.isArray(reply)) {
        res.writeHead(reply.status, { "Content-Type": "application/json" });
        return res.end(JSON.stringify(reply.body));
      }
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      for (const f of reply) res.write(`data: ${f}\n\n`);
      res.end("data: [DONE]\n\n");
    });
  });
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  let result;
  try {
    result = await runLoop({
      session, saveSession: async () => {}, store, emit: () => {},
      body: { role: "specialist", mode: "direct", tools: [], model, permission_map: {}, max_retries: 0, delegation_id: "d_variant" },
      resolved: { baseURL: `http://127.0.0.1:${server.address().port}`, key: "k", flavor: "chat", anthropicAuth: null },
      cwd: dir, signal: new AbortController().signal, isAborted: () => false, liveMessageId: "msg_live",
    });
  } finally {
    server.close();
  }
  return { bodies, result };
}

test("a glm chat request carries the resolver's fields", async () => {
  const { bodies } = await turn(
    { provider: "opencode-go", model_id: "glm-5.3-flash", variant: "thinking", reasoning_options: GLM },
    [DONE],
  );
  assert.deepEqual(bodies[0].thinking, { type: "enabled", clear_thinking: false });
  assert.equal("enable_thinking" in bodies[0], false);
  assert.equal("reasoning_effort" in bodies[0], false);
});

test("the strip-and-retry fallback fires once and records structured variant_stripped", async () => {
  const { bodies, result } = await turn(
    { provider: "openrouter", model_id: "some/model", variant: "high", reasoning_options: GLM },
    [{ status: 400, body: { error: { message: "reasoning_effort unsupported" } } }, DONE],
  );
  assert.equal(bodies.length, 2);
  assert.equal(bodies[0].reasoning_effort, "high");
  assert.equal("reasoning_effort" in bodies[1], false);
  assert.deepEqual(result.variantStripped, { variant: "high", fields: ["reasoning_effort"] });
});

test("no variant leaves the request without reasoning fields", async () => {
  const { bodies } = await turn({ provider: "opencode-go", model_id: "glm-5.3-flash", reasoning_options: GLM }, [DONE]);
  for (const k of ["reasoning_effort", "enable_thinking", "clear_thinking", "thinking"]) assert.equal(k in bodies[0], false, k);
});
