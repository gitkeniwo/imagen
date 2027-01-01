// Run: npm test   (node --test, no extra dependencies; Node strips the types)
import assert from "node:assert/strict";
import { test } from "node:test";
import { reverseImportOrder } from "../src/importOrder.ts";

const files = (names) => names.map((name) => ({ name, size: 10 }));

/** Simulate the backend: increasing ids in upload order; duplicates skip. */
function uploadDrop(drop, nextId, existing = new Set()) {
  const ids = new Map();
  let id = nextId;
  for (const f of reverseImportOrder(drop)) {
    if (existing.has(f.name)) continue;
    ids.set(f.name, id++);
  }
  return { ids, nextId: id };
}

/** Library order (`id DESC`) for the files that got a new id. */
function libraryOrder(drop, ids) {
  return drop
    .filter((f) => ids.has(f.name))
    .sort((a, b) => ids.get(b.name) - ids.get(a.name))
    .map((f) => f.name);
}

test("reverseImportOrder does not mutate its input", () => {
  const input = files(["a", "b", "c"]);
  const reversed = reverseImportOrder(input);
  assert.deepEqual(reversed.map((f) => f.name), ["c", "b", "a"]);
  assert.deepEqual(input.map((f) => f.name), ["a", "b", "c"]);
});

test("a drop keeps Finder's order in the newest-first Library", () => {
  const names = Array.from({ length: 40 }, (_, i) => `img-${String(i + 1).padStart(2, "0")}.jpg`);
  const drop = files(names);
  const { ids } = uploadDrop(drop, 1);
  assert.equal(ids.size, names.length);
  assert.deepEqual(libraryOrder(drop, ids), names);
});

test("a later drop sorts above an earlier drop, each in its own order", () => {
  const first = files(["a", "b", "c"]);
  const second = files(["d", "e"]);
  let r = uploadDrop(first, 1);
  const firstIds = r.ids;
  r = uploadDrop(second, r.nextId);
  const all = [...first, ...second];
  assert.deepEqual(libraryOrder(all, new Map([...firstIds, ...r.ids])), ["d", "e", "a", "b", "c"]);
});

test("skipped duplicates do not disturb the remaining order", () => {
  const drop = files(["a", "dup", "b", "c"]);
  const { ids } = uploadDrop(drop, 1, new Set(["dup"]));
  assert.deepEqual(libraryOrder(drop, ids), ["a", "b", "c"]);
});
