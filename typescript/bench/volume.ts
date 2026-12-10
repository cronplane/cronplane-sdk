/**
 * Times the resolution of a mapping on invented records: bookings, two roles
 * and two payments each, the people the roles name, products and makers, one
 * file per agency. Run by hand, never in CI: a time depends on the machine.
 *
 *     bun bench/volume.ts 300000 600
 */

import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

import { type DocumentElement, DocumentMapping, type JsonValue } from "../src/index.ts";

const MAPPING: JsonValue = {
  version: 1,
  files: { split_by: { from: "bookings", column: "agency" }, name: "f_{split}.xml" },
  document: {
    file: {
      "@to": { var: "split" },
      people: {
        person: { from: "people", key: ["id"], only_referenced: true, "@id": { column: "id" }, "@name": { column: "name" } },
      },
      bookings: {
        booking: {
          from: "bookings",
          key: ["id"],
          "@id": { column: "id" },
          "@product": { column: "product_id", references: "product" },
          "@state": { column: "state", table: { A: "OPEN", C: "CLOSED" } },
          "@agency": { column: "agency", references: "agency" },
          role: { from: "roles", parent: { booking: "booking_id" }, "@person": { column: "person_id", references: "person" } },
          payment: { from: "payments", parent: { booking: "booking_id" }, "@amount": { column: "amount" } },
        },
      },
      product: {
        from: "products",
        key: ["id"],
        only_referenced: true,
        "@id": { column: "id" },
        "@maker": { column: "maker_id", references: "maker" },
      },
      maker: { from: "makers", key: ["id"], only_referenced: true, "@id": { column: "id" } },
      agency: { from: "bookings", key: ["agency"], only_referenced: true, "@id": { column: "agency" } },
    },
  },
};
const COLUMNS = {
  people: ["id", "name"],
  bookings: ["id", "product_id", "state", "agency"],
  roles: ["booking_id", "person_id"],
  payments: ["booking_id", "amount"],
  products: ["id", "maker_id"],
  makers: ["id"],
};

function* range(count: number): Generator<number> {
  for (let i = 0; i < count; i += 1) {
    yield i;
  }
}

function* map<T>(values: Iterable<number>, make: (i: number) => T): Generator<T> {
  for (const i of values) {
    yield make(i);
  }
}

function streams(bookings: number, agencies: number): [string, Iterable<Record<string, JsonValue>>][] {
  return [
    [
      "bookings",
      map(range(bookings), (i) => ({
        id: i,
        product_id: `P${String(i % 50)}`,
        state: i % 7 ? "A" : "C",
        agency: `C${String(i % agencies)}`,
      })),
    ],
    ["roles", map(range(bookings * 2), (i) => ({ booking_id: Math.floor(i / 2), person_id: i }))],
    ["payments", map(range(bookings * 2), (i) => ({ booking_id: Math.floor(i / 2), amount: i }))],
    ["people", map(range(bookings * 2), (i) => ({ id: i, name: `n${String(i)}` }))],
    ["products", map(range(50), (i) => ({ id: `P${String(i)}`, maker_id: `M${String(i % 5)}` }))],
    ["makers", map(range(5), (i) => ({ id: `M${String(i)}` }))],
  ];
}

function count(element: DocumentElement): number {
  let total = 1;
  for (const group of element.children) {
    for (const child of group) {
      total += count(child);
    }
  }
  return total;
}

const [bookings = 800, agencies = 8] = process.argv.slice(2).map(Number);
const mapping = DocumentMapping.parse(MAPPING, { columns: COLUMNS, variables: {}, timezone: null });
const workdir = mkdtempSync(join(tmpdir(), "volume-"));
const clock = performance.now();
let files = 0;
let elements = 0;
let rejected = 0;
let loaded = clock;
{
  using found = mapping.resolve({ workdir, startedAt: new Date(), required: () => false });
  for (const [stream, records] of streams(bookings, agencies)) {
    found.load(stream, records);
  }
  loaded = performance.now();
  for (const file of found.files()) {
    files += 1;
    for (const element of file.document) {
      elements += count(element);
    }
  }
  rejected = [...found.rejections()].length;
}
const done = performance.now();
rmSync(workdir, { recursive: true, force: true });
const peak = Math.round(process.resourceUsage().maxRSS / 1024);
console.log(
  `records=${String(bookings * 7 + 55)} files=${String(files)} elements=${String(elements)} rejected=${String(rejected)}` +
    ` load=${((loaded - clock) / 1000).toFixed(1)}s resolve=${((done - loaded) / 1000).toFixed(1)}s peak=${String(peak)}MiB`,
);
