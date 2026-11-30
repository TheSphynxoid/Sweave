/**
 * `POST /variants` (model variants plan, Task 3; protocol v6).
 *
 * Question: which variant names does each model offer through this
 * engine? Owner: src/variants.js (offeredVariants); the route only maps
 * each model to its transport (providers.flavorFor) and never reads a
 * credential. Local-only, read-only (docs/SECURITY_PLAN.md).
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { spawn } from "node:child_process";
import { promises as fs } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const SERVE = join(dirname(fileURLToPath(import.meta.url)), "..", "src", "serve.js");
const GLM = [{ type: "effort", values: ["low", "high", "max"] }];

async function withSidecar(fn) {
  const data = await fs.mkdtemp(join(tmpdir(), "sweave-variants-ep-"));
  const child = spawn(process.execPath, [SERVE, "--port", "0"], {
    env: { ...process.env, SWEAVE_ENGINE_DATA_DIR: data, SWEAVE_API_URL: "http://127.0.0.1:9" },
    stdio: ["ignore", "pipe", "ignore"],
  });
  try {
    const port = await new Promise((resolve, reject) => {
      let buf = "";
      child.stdout.on("data", (c) => {
        buf += c;
        const m = /SWEAVE_ENGINE_PORT=(\d+)/.exec(buf);
        if (m) resolve(Number(m[1]));
      });
      child.on("exit", (code) => reject(new Error(`sidecar exited ${code}`)));
    });
    return await fn(`http://127.0.0.1:${port}`);
  } finally {
    child.kill();
  }
}

const post = (base, body) =>
  fetch(`${base}/variants`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

test("POST /variants names each model's offered variants", async () => {
  await withSidecar(async (base) => {
    const resp = await post(base, {
      models: [
        { provider: "opencode-go", model_id: "glm-5.3-flash", reasoning_options: GLM },
        { provider: "nope", model_id: "x", reasoning_options: GLM },
      ],
    });
    assert.equal(resp.status, 200);
    assert.ok(resp.headers.get("x-sweave-engine-protocol"));
    const out = await resp.json();
    assert.deepEqual(out.variants["opencode-go/glm-5.3-flash"], ["high", "low", "max", "none", "thinking"]);
    assert.deepEqual(out.variants["nope/x"], []);
  });
});

test("POST /variants refuses a body without a models list", async () => {
  await withSidecar(async (base) => {
    const resp = await post(base, { models: "glm" });
    assert.equal(resp.status, 400);
    assert.equal((await resp.json()).reason, "bad:models (must be a list of {provider, model_id})");
  });
});
