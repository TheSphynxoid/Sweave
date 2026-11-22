/**
 * Scoped, non-blocking session saves (load bench, 2026-11-22).
 *
 * `save()` used to write EVERY loaded session, synchronously, at every
 * turn end. With N live sessions each turn end serialized and wrote N
 * shards on the main thread: at 50 sessions the engine froze for 4.5 s
 * (bench/load.mjs). The store is the one writer of shards; callers name
 * the session they changed, and only that shard is written, off the
 * event loop's critical path.
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { mkdtempSync, readFileSync, writeFileSync, existsSync, unlinkSync, readdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { SessionStore } from "../src/sessions.js";

const fresh = () => new SessionStore(mkdtempSync(join(tmpdir(), "sweave-store-")));
const onDisk = (store, id) => JSON.parse(readFileSync(store.shardPath(id), "utf8"));
const msg = (id) => ({ id, role: "user", content: id, at: Date.now() });

test("flush(id) writes that session only, not every loaded one", async () => {
  const store = fresh();
  const a = store.ensure("a");
  store.ensure("b");
  unlinkSync(store.shardPath("b"));
  store.append(a, msg("m1"));
  store.flush("a");
  await store.idle();
  assert.deepEqual(onDisk(store, "a").messages.map((m) => m.id), ["m1"]);
  assert.equal(existsSync(store.shardPath("b")), false, "flush(a) rewrote b");
});

test("flush(id) does not block: the write lands after idle()", async () => {
  const store = fresh();
  const a = store.ensure("a");
  store.append(a, msg("m1"));
  store.flush("a");
  assert.deepEqual(onDisk(store, "a").messages, [], "flush wrote synchronously");
  await store.idle();
  assert.deepEqual(onDisk(store, "a").messages.map((m) => m.id), ["m1"]);
});

test("overlapping saves of one session end on its latest state", async () => {
  const store = fresh();
  const a = store.ensure("a");
  for (let i = 0; i < 20; i++) {
    store.append(a, msg(`m${i}`));
    store.flush("a");
  }
  await store.idle();
  assert.equal(onDisk(store, "a").messages.length, 20);
  assert.deepEqual(readdirSync(store.shardDir).filter((f) => f.endsWith(".tmp")), []);
});

test("save(id) persists a direct mutation (todos, revert pointer)", async () => {
  const store = fresh();
  const a = store.ensure("a");
  a.todos = [{ content: "plan", status: "pending", priority: "high" }];
  store.save("a");
  await store.idle();
  const reloaded = new SessionStore(store.dir).get("a");
  assert.equal(reloaded.todos[0].content, "plan");
});

test("save() with no id is still a full synchronous checkpoint", () => {
  const store = fresh();
  store.ensure("a");
  const b = store.ensure("b");
  b.todos = [{ content: "x", status: "pending", priority: "low" }];
  store.save();
  assert.equal(onDisk(store, "b").todos[0].content, "x");
});

test("ensure on a loaded session does not rewrite its shard", () => {
  const store = fresh();
  store.ensure("a");
  const disk = onDisk(store, "a");
  disk.marker = "untouched";
  writeFileSync(store.shardPath("a"), JSON.stringify(disk));
  store.ensure("a");
  assert.equal(onDisk(store, "a").marker, "untouched");
});

test("a sync checkpoint during an async write leaves the newest state", async () => {
  const store = fresh();
  const a = store.ensure("a");
  store.append(a, msg("m1"));
  store.flush("a"); // async write of [m1] in flight
  store.append(a, msg("m2"));
  store.save(); // sync full checkpoint of [m1, m2]
  await store.idle();
  assert.deepEqual(onDisk(store, "a").messages.map((m) => m.id), ["m1", "m2"]);
});
