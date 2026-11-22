// HTTP client for the provider transports (load bench 2026-11-22).
//
// After the store and serialization fixes, fetch's own machinery
// (undici, web streams, string re-encoding) was ~20-25% of engine CPU at
// 200 sessions; a node:http client cut engine time per turn ~25% there.
// providerFetch is a drop-in for the subset of fetch the transports use
// (resp.ok/status/headers.get/text()/body.getReader()), and keeps the
// outcomes the retry layer and the turn loop branch on:
//   - abort rejects with signal.reason (an AbortError when none given),
//     before the answer and on a pending body read alike;
//   - a failure before the answer is TypeError "fetch failed" (cause =
//     the socket error), one mid-body is TypeError "terminated";
//   - redirects are followed (307/308 keep method and body; 301/302/303
//     become GET), up to 5; gzip/deflate/br answers are decoded;
//   - 300 s of socket silence fails like undici's default timeouts.
// With a proxy configured in the environment the call goes to fetch,
// which honours it; this client does not speak proxies.

import http from "node:http";
import https from "node:https";
import zlib from "node:zlib";

const AGENTS = {
  "http:": new http.Agent({ keepAlive: true }),
  "https:": new https.Agent({ keepAlive: true }),
};
const PROXY_VARS = ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"];
const MAX_REDIRECTS = 5;
const SOCKET_IDLE_MS = 300000;

const fetchFailed = (cause) => Object.assign(new TypeError("fetch failed"), { cause });
const terminated = (cause) => Object.assign(new TypeError("terminated"), { cause });

export function providerFetch(url, opts = {}) {
  if (PROXY_VARS.some((k) => process.env[k])) return globalThis.fetch(url, opts);
  const body = opts.body === undefined || opts.body === null ? null : Buffer.from(opts.body);
  return send(new URL(url), opts.method || "GET", { ...(opts.headers || {}) }, body, opts.signal || null, 0);
}

function send(u, method, headers, body, signal, hops) {
  return new Promise((resolve, reject) => {
    if (signal && signal.aborted) {
      reject(signal.reason);
      return;
    }
    const lib = u.protocol === "https:" ? https : http;
    const h = { ...headers, "Accept-Encoding": "gzip, deflate, br" };
    for (const k of Object.keys(h)) if (k.toLowerCase() === "content-length") delete h[k];
    if (body) h["Content-Length"] = body.length;
    let settled = false;
    const onAbort = () => {
      req.destroy();
      if (!settled) {
        settled = true;
        reject(signal.reason);
      }
    };
    const detach = () => signal && signal.removeEventListener("abort", onAbort);
    const req = lib.request(
      {
        protocol: u.protocol,
        hostname: u.hostname,
        port: u.port,
        path: `${u.pathname}${u.search}`,
        method,
        headers: h,
        agent: AGENTS[u.protocol],
      },
      (res) => {
        if (settled) {
          res.destroy();
          return;
        }
        settled = true;
        detach();
        const status = res.statusCode || 0;
        if ([301, 302, 303, 307, 308].includes(status) && res.headers.location && hops < MAX_REDIRECTS) {
          res.resume();
          const keep = status === 307 || status === 308;
          const next = new URL(res.headers.location, u);
          const nextHeaders = { ...headers };
          if (!keep) {
            for (const k of Object.keys(nextHeaders)) if (k.toLowerCase() === "content-type") delete nextHeaders[k];
          }
          send(next, keep ? method : "GET", nextHeaders, keep ? body : null, signal, hops + 1).then(resolve, reject);
          return;
        }
        resolve(response(res, signal));
      },
    );
    req.setTimeout(SOCKET_IDLE_MS, () => req.destroy(Object.assign(new Error("socket idle timeout"), { code: "ETIMEDOUT" })));
    req.on("error", (err) => {
      if (settled) return;
      settled = true;
      detach();
      reject(signal && signal.aborted ? signal.reason : fetchFailed(err));
    });
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
    req.end(body || undefined);
  });
}

function response(res, signal) {
  const enc = String(res.headers["content-encoding"] || "").toLowerCase();
  const decoder =
    enc === "gzip" || enc === "x-gzip"
      ? zlib.createGunzip()
      : enc === "deflate"
        ? zlib.createInflate()
        : enc === "br"
          ? zlib.createBrotliDecompress()
          : null;
  const stream = decoder ? res.pipe(decoder) : res;

  const queue = [];
  let ended = false;
  let failure = null;
  let waiter = null;
  const wake = () => {
    if (waiter) {
      const w = waiter;
      waiter = null;
      w();
    }
  };
  const fail = (e) => {
    if (failure || ended) return;
    failure = e;
    wake();
  };
  const onAbort = () => {
    queue.length = 0; // fetch drops undelivered data on abort
    fail(signal.reason);
    res.destroy();
  };
  const detach = () => signal && signal.removeEventListener("abort", onAbort);

  stream.on("data", (chunk) => {
    queue.push(chunk);
    stream.pause(); // resumed when the reader drains the queue
    wake();
  });
  stream.on("end", () => {
    ended = true;
    detach();
    wake();
  });
  const cut = (err) => fail(signal && signal.aborted ? signal.reason : terminated(err));
  stream.on("error", cut);
  if (decoder) res.on("error", cut);
  res.on("close", () => {
    if (!res.complete) cut(new Error("other side closed"));
  });
  if (signal) {
    if (signal.aborted) onAbort();
    else signal.addEventListener("abort", onAbort, { once: true });
  }

  const read = async () => {
    for (;;) {
      if (queue.length > 0) {
        const value = queue.shift();
        if (queue.length === 0 && !ended) stream.resume();
        return { done: false, value };
      }
      if (failure) throw failure;
      if (ended) return { done: true, value: undefined };
      await new Promise((r) => (waiter = r));
    }
  };
  const reader = {
    read,
    cancel: async () => {
      detach();
      queue.length = 0;
      ended = true;
      res.destroy();
    },
    releaseLock() {},
  };

  return {
    ok: res.statusCode >= 200 && res.statusCode < 300,
    status: res.statusCode,
    headers: {
      get(name) {
        const v = res.headers[String(name).toLowerCase()];
        if (v === undefined) return null;
        return Array.isArray(v) ? v.join(", ") : String(v);
      },
    },
    body: { getReader: () => reader },
    async text() {
      const parts = [];
      for (;;) {
        const { done, value } = await read();
        if (done) break;
        parts.push(value);
      }
      return Buffer.concat(parts).toString("utf8");
    },
  };
}
