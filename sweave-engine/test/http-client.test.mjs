/**
 * providerFetch: the provider transports' HTTP client over node:http
 * (load bench 2026-11-22: fetch/undici machinery was ~20-25% of engine
 * CPU after the store and serialization fixes; a node:http client cut
 * engine time per turn ~25% at 200 sessions). It is a drop-in for the
 * subset of fetch the transports use, so the outcomes the retry layer
 * and the turn loop branch on must match fetch's.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import http from "node:http";
import zlib from "node:zlib";
import { providerFetch } from "../src/http-client.js";
import { isRetryable } from "../src/retry.js";

async function server(handler) {
  const s = http.createServer(handler);
  await new Promise((r) => s.listen(0, "127.0.0.1", r));
  return { url: `http://127.0.0.1:${s.address().port}`, close: () => new Promise((r) => s.close(r)) };
}
const drain = (req) => new Promise((r) => { let b = ""; req.on("data", (c) => (b += c)); req.on("end", () => r(b)); });
async function readAll(resp) {
  const reader = resp.body.getReader();
  const dec = new TextDecoder();
  let out = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return out;
    out += dec.decode(value, { stream: true });
  }
}

test("streams the body, with status, ok and headers", async () => {
  const s = await server(async (req, res) => {
    const body = await drain(req);
    res.writeHead(200, { "Content-Type": "text/event-stream", "X-Echo": body });
    res.write("data: a\n\n");
    setTimeout(() => res.end("data: b\n\n"), 20);
  });
  try {
    const resp = await providerFetch(`${s.url}/x`, { method: "POST", headers: { "Content-Type": "application/json" }, body: '{"q":1}' });
    assert.equal(resp.ok, true);
    assert.equal(resp.status, 200);
    assert.equal(resp.headers.get("x-echo"), '{"q":1}');
    assert.equal(await readAll(resp), "data: a\n\ndata: b\n\n");
  } finally {
    await s.close();
  }
});

test("a non-2xx answer: ok false, text() and retry-after readable", async () => {
  const s = await server(async (req, res) => {
    await drain(req);
    res.writeHead(429, { "Retry-After": "3" });
    res.end("slow down");
  });
  try {
    const resp = await providerFetch(s.url, { method: "POST", body: "{}" });
    assert.equal(resp.ok, false);
    assert.equal(resp.status, 429);
    assert.equal(resp.headers.get("Retry-After"), "3");
    assert.equal(await resp.text(), "slow down");
  } finally {
    await s.close();
  }
});

test("abort mid-stream rejects the pending read with the abort reason", async () => {
  const s = await server(async (req, res) => {
    await drain(req);
    res.writeHead(200);
    res.write("data: first\n\n"); // then silence
  });
  try {
    const ac = new AbortController();
    const resp = await providerFetch(s.url, { method: "POST", body: "{}", signal: ac.signal });
    const reader = resp.body.getReader();
    await reader.read();
    const reason = new Error("client-closed");
    setTimeout(() => ac.abort(reason), 20);
    await assert.rejects(reader.read(), (e) => e === reason);
  } finally {
    await s.close();
  }
});

test("abort before the answer rejects; with no reason it is an AbortError", async () => {
  const s = await server(() => {}); // never answers
  try {
    const ac = new AbortController();
    const p = providerFetch(s.url, { method: "POST", body: "{}", signal: ac.signal });
    setTimeout(() => ac.abort(), 20);
    await assert.rejects(p, (e) => e.name === "AbortError");
    const pre = new AbortController();
    pre.abort(new Error("already"));
    await assert.rejects(providerFetch(s.url, { method: "POST", body: "{}", signal: pre.signal }), /already/);
  } finally {
    await s.close();
  }
});

test("connection refused is a retryable 'fetch failed', like fetch", async () => {
  const s = await server(() => {});
  const url = s.url;
  await s.close();
  await assert.rejects(providerFetch(url, { method: "POST", body: "{}" }), (e) => {
    assert.equal(e.name, "TypeError");
    assert.equal(e.message, "fetch failed");
    assert.ok(e.cause, "cause carries the socket error");
    assert.equal(isRetryable(e), true);
    return true;
  });
});

test("a body cut mid-stream is a 'terminated' error on read", async () => {
  const s = await server(async (req, res) => {
    await drain(req);
    res.writeHead(200);
    res.write("data: partial\n\n");
    setTimeout(() => res.socket.destroy(), 20);
  });
  try {
    const resp = await providerFetch(s.url, { method: "POST", body: "{}" });
    const reader = resp.body.getReader();
    await reader.read();
    await assert.rejects(reader.read(), (e) => e.name === "TypeError" && e.message === "terminated");
  } finally {
    await s.close();
  }
});

test("a gzip-encoded answer is decoded", async () => {
  const s = await server(async (req, res) => {
    await drain(req);
    res.writeHead(400, { "Content-Encoding": "gzip" });
    res.end(zlib.gzipSync("bad request detail"));
  });
  try {
    const resp = await providerFetch(s.url, { method: "POST", body: "{}" });
    assert.equal(await resp.text(), "bad request detail");
  } finally {
    await s.close();
  }
});

test("a 307/308 redirect is followed with the same method and body", async () => {
  const s = await server(async (req, res) => {
    const body = await drain(req);
    if (req.url === "/old") {
      res.writeHead(308, { Location: "/new" });
      res.end();
      return;
    }
    res.writeHead(200);
    res.end(`${req.method} ${req.url} ${body}`);
  });
  try {
    const resp = await providerFetch(`${s.url}/old`, { method: "POST", body: "payload" });
    assert.equal(await resp.text(), "POST /new payload");
  } finally {
    await s.close();
  }
});

test("with a proxy configured, the call goes through fetch (which honours it)", async () => {
  const saved = { proxy: process.env.HTTPS_PROXY, fetch: globalThis.fetch };
  let seen = null;
  process.env.HTTPS_PROXY = "http://proxy.invalid:3128";
  globalThis.fetch = async (url) => {
    seen = url;
    return { ok: true, status: 200 };
  };
  try {
    await providerFetch("https://api.example.invalid/v1/x", { method: "POST", body: "{}" });
    assert.equal(seen, "https://api.example.invalid/v1/x");
  } finally {
    if (saved.proxy === undefined) delete process.env.HTTPS_PROXY;
    else process.env.HTTPS_PROXY = saved.proxy;
    globalThis.fetch = saved.fetch;
  }
});
