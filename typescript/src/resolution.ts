/**
 * Level 3 of a mapping: the records of each stream, kept on disk, resolved
 * into the files of the document and the records rejected.
 */

import { Database } from "bun:sqlite";
import { createHash } from "node:crypto";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";

import { ActionError } from "./errors.ts";
import type { JsonValue } from "./json.ts";
import type { DocumentMapping } from "./mapping.ts";
import {
  asText,
  field,
  fillVariables,
  Kept,
  type LeafValue,
  MappingLeaf,
  MappingNode,
  type MappingRun,
  quoted,
  type Refuses,
  Rejected,
} from "./mapping-tree.ts";

/** The longest file name, in UTF-8 bytes: what most file systems take. */
export const MAX_FILE_NAME_BYTES = 255;
/** What a file name may not hold: anything but `[A-Za-z0-9._-]`. */
const UNSAFE = /[^A-Za-z0-9._-]/gu;
/** The names that are no file of the workdir: the workdir itself, its parent, nothing. */
const NO_FILE = new Set([".", "..", ""]);

/** The records cannot be written as the mapping says: two files of one name, or a name too long. */
export class ResolutionError extends ActionError {
  override name = "ResolutionError";
}

/** One element of a file: a node of the mapping for one record. */
export interface DocumentElement {
  readonly node: MappingNode;
  /** The value of each leaf of the node, in the order of the mapping. */
  readonly values: readonly (readonly [MappingLeaf, JsonValue])[];
  /** One group per node child, in the order of the mapping: its elements, read when iterated. */
  readonly children: readonly Iterable<DocumentElement>[];
}

/** One file of the document: one per value of `files.split_by`, or one. */
export interface DocumentFile {
  /** Its name from `files.name`, with only `[A-Za-z0-9._-]`; `null` without one. */
  readonly name: string | null;
  /** The value of `files.split_by` it holds; `null` without one. */
  readonly split: string | null;
  /** The elements at the top of the document, produced as they are read. */
  readonly document: Iterable<DocumentElement>;
}

/** A record the document leaves out, and why (`rejected/` of §18.1). */
export interface Rejection {
  readonly stream: string;
  readonly record: Readonly<Record<string, JsonValue>>;
  /** The key of the record, when its node has one. */
  readonly key: Readonly<Record<string, JsonValue>> | null;
  readonly reason: string;
}

/** What a resolution needs beside the records. */
export interface ResolveOptions {
  /** The folder of the database, kept while the resolution is open. */
  readonly workdir: string;
  /** When the run started. */
  readonly startedAt: Date;
  /** Whether the target needs a value for a leaf: a null one rejects its record. */
  readonly required: (leaf: MappingLeaf) => boolean;
  /** Why the target refuses the element of a record; it rejects the record. */
  readonly refuses?: Refuses | null;
}

/** What becomes of a record of a repeated node. */
const enum State {
  /** Not written: it is rejected. */
  LeftOut = 0,
  /** Written, as its element. */
  Kept = 1,
  /** Not written, and not rejected: an earlier record of its key writes the same element. */
  Merged = 2,
}

const SCHEMA = [
  "PRAGMA journal_mode = OFF",
  "PRAGMA synchronous = OFF",
  "CREATE TABLE records (stream TEXT, n INTEGER, record TEXT, PRIMARY KEY (stream, n))",
  "CREATE TABLE entries (node TEXT, n INTEGER, key TEXT, parent TEXT, split TEXT, digest TEXT, state INTEGER, PRIMARY KEY (node, n))",
  // `state` finds the kept record of a key that many merged records share.
  "CREATE INDEX entries_key ON entries (node, key, state, n)",
  "CREATE INDEX entries_parent ON entries (node, parent, n)",
  "CREATE INDEX entries_split ON entries (node, split, state, n)",
  "CREATE TABLE refs (node TEXT, n INTEGER, leaf TEXT, target TEXT, key TEXT)",
  "CREATE INDEX refs_record ON refs (node, n)",
  "CREATE INDEX refs_target ON refs (target, key)",
  "CREATE TABLE rejections (stream TEXT, n INTEGER, node TEXT, reason TEXT, PRIMARY KEY (stream, n))",
  "CREATE TABLE written (file INTEGER, node TEXT, n INTEGER, wave INTEGER, PRIMARY KEY (file, node, n))",
  "CREATE INDEX written_wave ON written (file, node, wave, n)",
  // The keys of the records left out, in order: a check reads only those left out since it last ran.
  "CREATE TABLE dropped (seq INTEGER PRIMARY KEY, node TEXT, key TEXT)",
  "CREATE INDEX dropped_node ON dropped (node, seq)",
];

// A check reads every record once, then only those under, or referencing, a record
// left out since it last ran: `CROSS JOIN` starts from `dropped`, so a chain of
// references left out one by one costs its length, not its square.
const ORPHANS =
  "SELECT c.n AS n, EXISTS (SELECT 1 FROM entries p WHERE p.node = ? AND p.key = c.parent) AS lost" +
  " FROM entries c WHERE c.node = ? AND c.state = ?" +
  " AND NOT EXISTS (SELECT 1 FROM entries p WHERE p.node = ? AND p.key = c.parent AND p.state = ?) ORDER BY c.n";
const ORPHANS_SINCE =
  "SELECT DISTINCT c.n AS n, EXISTS (SELECT 1 FROM entries p WHERE p.node = ? AND p.key = c.parent) AS lost" +
  " FROM dropped d CROSS JOIN entries c ON d.node = ? AND d.seq > ? AND c.parent = d.key WHERE c.node = ? AND c.state = ?" +
  " AND NOT EXISTS (SELECT 1 FROM entries p WHERE p.node = ? AND p.key = c.parent AND p.state = ?) ORDER BY c.n";
const BROKEN =
  "SELECT r.n AS n, r.leaf AS leaf, r.target AS target, r.key AS key FROM refs r" +
  " JOIN entries e ON e.node = r.node AND e.n = r.n WHERE r.node = ? AND e.state = ?" +
  " AND NOT EXISTS (SELECT 1 FROM entries t WHERE t.node = r.target AND t.key = r.key AND t.state = ?) ORDER BY r.rowid";
const BROKEN_SINCE =
  "SELECT DISTINCT r.rowid AS id, r.n AS n, r.leaf AS leaf, r.target AS target, r.key AS key FROM dropped d" +
  " CROSS JOIN refs r ON r.target = d.node AND r.key = d.key CROSS JOIN entries e ON e.node = r.node AND e.n = r.n" +
  " WHERE d.seq > ? AND r.node = ? AND e.state = ?" +
  " AND NOT EXISTS (SELECT 1 FROM entries t WHERE t.node = r.target AND t.key = r.key AND t.state = ?) ORDER BY r.rowid";

/** A record that `records` keeps: the JSON text of an object, written by `load`. */
function readRecord(text: string): Json {
  return JSON.parse(text) as Json;
}

/** A kept record whose parent is not kept; `lost` when a record of that key was rejected. */
interface Orphan {
  n: number;
  lost: number;
}

/** A reference of a kept record to a key no record keeps. */
interface Broken {
  n: number;
  leaf: string;
  target: string;
  key: string;
}

// The queries below start from the records a file writes (`written`), then follow
// an index: their cost follows the size of the file, not of the streams. Each
// pass reads only the records the pass before added (`wave`).
// `CROSS JOIN` keeps that order: SQLite never reorders it.

/** Adds to a file the records of a node that a record it writes references. */
const WRITE_REFERENCED =
  "INSERT OR IGNORE INTO written SELECT ?, t.node, t.n, ? FROM written w" +
  " CROSS JOIN refs r ON r.node = w.node AND r.n = w.n" +
  " CROSS JOIN entries t ON t.node = r.target AND t.key = r.key" +
  " WHERE w.file = ? AND w.node = ? AND w.wave = ? AND r.target = ? AND t.state = ?";
const UNDER_PARENT =
  "INSERT OR IGNORE INTO written SELECT ?, c.node, c.n, ? FROM written w" +
  " CROSS JOIN entries p ON p.node = w.node AND p.n = w.n" +
  " CROSS JOIN entries c ON c.node = ? AND c.parent = p.key" +
  " WHERE w.file = ? AND w.node = ?";
/** Adds to a file the records of a node under a record it writes. */
const WRITE_UNDER = UNDER_PARENT + " AND w.wave = ? AND p.state = ? AND c.state = ?";
/**
 * `WRITE_UNDER`, for an `only_referenced` node: referenced too. It reads every
 * wave: the record that references a child can come after its parent.
 */
const WRITE_UNDER_REFERENCED =
  UNDER_PARENT +
  " AND w.wave <= ? AND p.state = ? AND c.state = ?" +
  " AND EXISTS (SELECT 1 FROM refs r CROSS JOIN written v" +
  " ON v.file = w.file AND v.node = r.node AND v.n = r.n WHERE r.target = c.node AND r.key = c.key)";
/** The records of a node a file writes under one record: by the index of parents. */
const UNDER =
  "SELECT r.record AS record FROM entries e" +
  " CROSS JOIN written w ON w.file = ? AND w.node = e.node AND w.n = e.n" +
  " CROSS JOIN records r ON r.stream = ? AND r.n = e.n" +
  " WHERE e.node = ? AND e.parent = ? ORDER BY e.n";
/** The records of a node at the top a file writes. */
const TOP =
  "SELECT r.record AS record FROM written w CROSS JOIN records r ON r.stream = ? AND r.n = w.n" +
  " WHERE w.file = ? AND w.node = ? ORDER BY w.n";

type Json = Readonly<Record<string, JsonValue>>;
/** The values of the leaves of a node and of its nodes that are not repeated, for one record. */
type LeafValues = readonly (readonly [MappingLeaf, LeafValue])[];

/** A repeated node, with the repeated node above it. */
interface Repeated {
  readonly node: MappingNode;
  readonly owner: MappingNode | null;
}

/** The records of a run, kept in a database on disk while it is open. */
export class Resolution implements Disposable {
  private readonly folder: string;
  private readonly db: Database;
  private readonly nodes: readonly Repeated[];
  private readonly referrers: ReadonlyMap<string, readonly string[]>;
  private planned = false;
  /** For each check of a node, the last record left out it has read. */
  private readonly checked = new Map<string, number>();

  constructor(
    private readonly mapping: DocumentMapping,
    private readonly options: ResolveOptions,
  ) {
    this.nodes = [...repeated(mapping.document, null)];
    this.referrers = referrers(this.nodes);
    this.folder = mkdtempSync(join(options.workdir, "mapping-"));
    this.db = new Database(join(this.folder, "records.sqlite"));
    for (const statement of SCHEMA) {
      this.db.run(statement);
    }
  }

  /** Closes the database and removes its folder. */
  close(): void {
    this.db.close();
    rmSync(this.folder, { recursive: true, force: true });
  }

  [Symbol.dispose](): void {
    this.close();
  }

  /** Keeps the records of `stream`, in their order. */
  load(stream: string, records: Iterable<Json>): void {
    const { count } = this.db.query<{ count: number }, [string]>("SELECT COUNT(*) AS count FROM records WHERE stream = ?").get(stream) ?? { count: 0 };
    const insert = this.db.prepare("INSERT INTO records VALUES (?, ?, ?)");
    this.db.transaction(() => {
      let n = count;
      for (const record of records) {
        insert.run(stream, n, JSON.stringify(record));
        n += 1;
      }
    })();
  }

  /** The files of the document: one per value of `files.split_by`, in the order it first appears, or one. */
  *files(): Generator<DocumentFile> {
    this.plan();
    const splits: (string | null)[] = this.mapping.splitBy === null ? [null] : this.splits();
    const names = new Set<string>();
    for (const [index, split] of splits.entries()) {
      const file = this.file(index, split);
      if (file.name !== null) {
        if (NO_FILE.has(file.name)) {
          throw new ResolutionError(`file name '${file.name}' names no file`);
        }
        if (new TextEncoder().encode(file.name).length > MAX_FILE_NAME_BYTES) {
          throw new ResolutionError(`file name '${file.name}' is longer than ${String(MAX_FILE_NAME_BYTES)} bytes`);
        }
        if (names.has(file.name)) {
          throw new ResolutionError(`two files are named '${file.name}'`);
        }
        names.add(file.name);
      }
      yield file;
    }
  }

  /** The records left out, each once. */
  *rejections(): Generator<Rejection> {
    this.plan();
    const keys = new Map(this.nodes.map(({ node }) => [node.path, node.key]));
    const rows = this.db
      .query<{ stream: string; node: string; reason: string; record: string }, []>(
        "SELECT j.stream AS stream, j.node AS node, j.reason AS reason, r.record AS record FROM rejections j" +
          " JOIN records r ON r.stream = j.stream AND r.n = j.n ORDER BY j.stream, j.n",
      )
      .iterate();
    for (const row of rows) {
      const record = readRecord(row.record);
      const columns = keys.get(row.node) ?? null;
      const key = columns === null ? null : Object.fromEntries(columns.map((column) => [column, field(record, column)]));
      yield { stream: row.stream, record, key, reason: row.reason };
    }
  }

  /** The split values of the kept records, in the order each first appears. */
  private splits(): string[] {
    return this.db
      .query<{ split: string }, [number]>(
        "SELECT split FROM entries WHERE state = ? AND split IS NOT NULL GROUP BY split ORDER BY MIN(n)",
      )
      .all(State.Kept)
      .map((row) => row.split);
  }

  /** Works out once which records each repeated node keeps, merges and leaves out. */
  private plan(): void {
    if (this.planned) {
      return;
    }
    this.planned = true;
    const run = this.mapping.run(this.options.startedAt, null);
    this.db.transaction(() => {
      for (const { node, owner } of this.nodes) {
        this.enter(node, owner, run);
        if (node.key !== null) {
          this.merge(node);
        }
      }
      while (this.unlink()) {
        // Each pass leaves out what the one before made orphan.
      }
    })();
  }

  /** Writes the entries of the records of `node`, each with what its own values make of it. */
  private enter(node: MappingNode, owner: MappingNode | null, run: MappingRun): void {
    const splitBy = this.mapping.splitBy;
    const splits = splitBy !== null && owner === null && node.stream === splitBy[0];
    const stream = node.stream ?? "";
    const entry = this.db.prepare("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?)");
    const reference = this.db.prepare("INSERT INTO refs VALUES (?, ?, ?, ?, ?)");
    const nodeLeaves = [...leaves(node)];
    for (const [n, record] of this.records(stream)) {
      const found: LeafValues = nodeLeaves.map((leaf) => [leaf, leaf.value(record, run)] as const);
      let reason = fault(node, record, found, this.options.required);
      const refuses = this.options.refuses;
      if (reason === null && refuses) {
        const refused = refuses(node, found.map(([leaf, value]) => [leaf, kept(value)] as const));
        reason = refused === null ? null : `${node.path}: ${refused}`;
      }
      const split = splits ? field(record, splitBy[1]) : null;
      if (reason === null && splits && split === null) {
        reason = `${node.path}: its split value ${splitBy[1]} is null`;
      }
      entry.run(
        node.path,
        n,
        node.key === null ? null : JSON.stringify(values(record, node.key)),
        owner === null ? null : JSON.stringify(values(record, node.parent ?? [])),
        split === null ? null : asText(split),
        node.key !== null && reason === null ? digest(found) : null,
        reason === null ? State.Kept : State.LeftOut,
      );
      if (reason !== null) {
        this.reject(stream, n, node, reason);
      }
      for (const [leaf, leafValue] of found) {
        const value = kept(leafValue);
        if (leaf.references !== null && value !== null) {
          reference.run(node.path, n, leaf.path, leaf.references, JSON.stringify([value]));
        }
      }
    }
  }

  /** Merges the records of one key that write the first one's values, and leaves out those that write other values. */
  private merge(node: MappingNode): void {
    const merged: number[] = [];
    const other: number[] = [];
    // The key and digest of the first record of the key being read.
    let key: string | null = null;
    let first = "";
    const rows = this.db
      .query<{ key: string; n: number; digest: string }, [string, number]>(
        "SELECT key, n, digest FROM entries WHERE node = ? AND state = ? ORDER BY key, n",
      )
      .iterate(node.path, State.Kept);
    for (const row of rows) {
      if (key !== row.key) {
        key = row.key;
        first = row.digest;
      } else if (first === row.digest) {
        merged.push(row.n);
      } else {
        other.push(row.n);
      }
    }
    const update = this.db.prepare("UPDATE entries SET state = ? WHERE node = ? AND n = ?");
    for (const n of merged) {
      update.run(State.Merged, node.path, n);
    }
    for (const n of other) {
      this.leaveOut(node, n, `${node.path}: its key is the key of another record, other values`);
    }
  }

  /** Leaves out the kept records whose parent or reference is not kept; whether it left one out. */
  private unlink(): boolean {
    let dropped = false;
    for (const { node, owner } of this.nodes) {
      if (owner !== null) {
        for (const { n, lost } of this.orphans(node, owner, this.since(node, "parent"))) {
          this.leaveOut(node, n, `${node.path}: its parent is ${lost ? "rejected" : "not found"}`);
          dropped = true;
        }
      }
      for (const { n, leaf, target, key } of this.broken(node, this.since(node, "references"))) {
        // A key of `refs` is the JSON text of an array: `[value]`.
        const [value] = JSON.parse(key) as JsonValue[];
        this.leaveOut(node, n, `${leaf}: ${typeof value === "string" ? quoted(value) : asText(value ?? null)} is not a key of ${target}`);
        dropped = true;
      }
    }
    return dropped;
  }

  /** The last record left out that `check` of `node` has read, `null` the first time; marks every record left out so far as read. */
  private since(node: MappingNode, check: string): number | null {
    const last = this.db.query<{ last: number }, []>("SELECT COALESCE(MAX(seq), 0) AS last FROM dropped").get()?.last ?? 0;
    const since = this.checked.get(`${check} ${node.path}`) ?? null;
    this.checked.set(`${check} ${node.path}`, last);
    return since;
  }

  /** The kept records of `node` whose parent is not kept: all of them the first time, then those under a record left out since. */
  private orphans(node: MappingNode, owner: MappingNode, since: number | null): Orphan[] {
    const kept = [node.path, State.Kept, owner.path, State.Kept] as const;
    return since === null
      ? this.db.query<Orphan, [string, string, number, string, number]>(ORPHANS).all(owner.path, ...kept)
      : this.db
          .query<Orphan, [string, string, number, string, number, string, number]>(ORPHANS_SINCE)
          .all(owner.path, owner.path, since, ...kept);
  }

  /** The references of the kept records of `node` to a key no record keeps: all of them the first time, then those to a record left out since. */
  private broken(node: MappingNode, since: number | null): Broken[] {
    return since === null
      ? this.db.query<Broken, [string, number, number]>(BROKEN).all(node.path, State.Kept, State.Kept)
      : this.db.query<Broken, [number, string, number, number]>(BROKEN_SINCE).all(since, node.path, State.Kept, State.Kept);
  }

  private leaveOut(node: MappingNode, n: number, reason: string): void {
    this.db.run("UPDATE entries SET state = ? WHERE node = ? AND n = ?", [State.LeftOut, node.path, n]);
    this.db.run("INSERT INTO dropped (node, key) SELECT node, key FROM entries WHERE node = ? AND n = ? AND key IS NOT NULL", [node.path, n]);
    this.reject(node.stream ?? "", n, node, reason);
  }

  private reject(stream: string, n: number, node: MappingNode, reason: string): void {
    this.db.run("INSERT OR IGNORE INTO rejections VALUES (?, ?, ?, ?)", [stream, n, node.path, reason]);
  }

  private file(index: number, split: string | null): DocumentFile {
    const run = this.mapping.run(this.options.startedAt, split);
    this.write(index, split);
    const fileRun = { index, run };
    const top = this.mapping.document.children.filter((node) => node instanceof MappingNode);
    const document = { [Symbol.iterator]: () => this.top(top, fileRun) };
    const template = this.mapping.fileName;
    return { name: template === null ? null : fillVariables(template, run).replaceAll(UNSAFE, "_"), split, document };
  }

  /** The elements of the nodes at the top of a file, read when iterated. */
  private *top(nodes: readonly MappingNode[], file: { index: number; run: MappingRun }): Generator<DocumentElement> {
    for (const node of nodes) {
      yield* this.group(node, {}, null, file);
    }
  }

  /** Lists the records file `index` writes: those of its split value (all without one), those under them, and those they reference. */
  private write(index: number, split: string | null): void {
    const splitBy = this.mapping.splitBy;
    this.db.transaction(() => {
      for (const { node, owner } of this.nodes) {
        if (owner !== null || node.onlyReferenced) {
          continue;
        }
        if (split !== null && splitBy !== null && node.stream === splitBy[0]) {
          this.db.run("INSERT INTO written SELECT ?, node, n, 0 FROM entries WHERE node = ? AND state = ? AND split = ?", [
            index,
            node.path,
            State.Kept,
            split,
          ]);
        } else {
          this.db.run("INSERT INTO written SELECT ?, node, n, 0 FROM entries WHERE node = ? AND state = ?", [
            index,
            node.path,
            State.Kept,
          ]);
        }
      }
      let wave = 0;
      let before = -1;
      while (before !== this.changes()) {
        before = this.changes();
        for (const { node, owner } of this.nodes) {
          this.writeMore(index, node, owner, wave);
        }
        wave += 1;
      }
    })();
  }

  private changes(): number {
    return this.db.query<{ total: number }, []>("SELECT total_changes() AS total").get()?.total ?? 0;
  }

  /**
   * Adds, as wave `wave + 1`, the records of `node` under a record of wave
   * `wave`, or, with `only_referenced`, that one references.
   */
  private writeMore(index: number, node: MappingNode, owner: MappingNode | null, wave: number): void {
    if (owner === null && node.onlyReferenced) {
      for (const referrer of this.referrers.get(node.path) ?? []) {
        this.db.run(WRITE_REFERENCED, [index, wave + 1, index, referrer, wave, node.path, State.Kept]);
      }
    } else if (owner !== null) {
      this.db.run(node.onlyReferenced ? WRITE_UNDER_REFERENCED : WRITE_UNDER, [
        index,
        wave + 1,
        node.path,
        index,
        owner.path,
        wave,
        State.Kept,
        State.Kept,
      ]);
    }
  }

  /**
   * The elements of `node` under the element of `record`, a record of the
   * repeated node `owner`: one for each written record of its stream under
   * `record` when it is repeated, else one for `record`.
   */
  private *group(
    node: MappingNode,
    record: Json,
    owner: MappingNode | null,
    file: { index: number; run: MappingRun },
  ): Generator<DocumentElement> {
    if (node.stream === null) {
      yield this.element(node, record, owner, file);
      return;
    }
    const rows =
      owner !== null && owner.key !== null
        ? this.db
            .query<{ record: string }, [number, string, string, string]>(UNDER)
            .iterate(file.index, node.stream, node.path, JSON.stringify(values(record, owner.key)))
        : this.db.query<{ record: string }, [string, number, string]>(TOP).iterate(node.stream, file.index, node.path);
    for (const row of rows) {
      yield this.element(node, readRecord(row.record), node, file);
    }
  }

  private element(
    node: MappingNode,
    record: Json,
    owner: MappingNode | null,
    file: { index: number; run: MappingRun },
  ): DocumentElement {
    const valued = node.children
      .filter((child) => child instanceof MappingLeaf)
      .map((leaf) => [leaf, kept(leaf.value(record, file.run))] as const);
    const groups = node.children
      .filter((child) => child instanceof MappingNode)
      .map((child) => ({ [Symbol.iterator]: () => this.group(child, record, owner, file) }));
    return { node, values: valued, children: groups };
  }

  private *records(stream: string): Generator<[number, Json]> {
    const rows = this.db
      .query<{ n: number; record: string }, [string]>("SELECT n, record FROM records WHERE stream = ? ORDER BY n")
      .iterate(stream);
    for (const row of rows) {
      yield [row.n, readRecord(row.record)];
    }
  }
}

/** The repeated nodes under `node`, each with the repeated node above it, a node before the nodes under it. */
function* repeated(node: MappingNode, owner: MappingNode | null): Generator<Repeated> {
  for (const child of node.children) {
    if (child instanceof MappingNode) {
      if (child.stream !== null) {
        yield { node: child, owner };
      }
      yield* repeated(child, child.stream === null ? owner : child);
    }
  }
}

/**
 * Why the element of `record` cannot be written; `null` when it can. It reads
 * the leaves of `node` and of its nodes that are not repeated.
 */
function fault(node: MappingNode, record: Json, found: LeafValues, required: (leaf: MappingLeaf) => boolean): string | null {
  if (node.stream !== null && values(record, node.key ?? []).includes(null)) {
    return `${node.path}: its key is null`;
  }
  for (const [leaf, value] of found) {
    if (value instanceof Rejected) {
      return `${leaf.path}: ${value.reason}`;
    }
    if (value.value === null && required(leaf)) {
      return `${leaf.path}: it is null, and the target needs it`;
    }
  }
  return null;
}

/** The leaves of the element of `node`: its own, and those of its nodes that are not repeated. */
/**
 * The repeated nodes whose leaves reference each node, by its path: the
 * written records that can bring a referenced one into a file.
 */
function referrers(nodes: readonly Repeated[]): Map<string, string[]> {
  const found = new Map<string, string[]>();
  for (const { node } of nodes) {
    const targets = new Set([...leaves(node)].flatMap((leaf) => (leaf.references === null ? [] : [leaf.references])));
    for (const target of targets) {
      found.set(target, [...(found.get(target) ?? []), node.path]);
    }
  }
  return found;
}

function* leaves(node: MappingNode): Generator<MappingLeaf> {
  for (const child of node.children) {
    if (child instanceof MappingLeaf) {
      yield child;
    } else if (child.stream === null) {
      yield* leaves(child);
    }
  }
}

/** A digest of the values the element of `record` writes: two records of one key are one element when they match. */
function digest(found: LeafValues): string {
  const written = found.map(([, value]) => kept(value));
  return createHash("sha256").update(JSON.stringify(written)).digest("hex");
}

function values(record: Json, columns: readonly string[]): JsonValue[] {
  return columns.map((column) => field(record, column));
}

function kept(value: Kept | Rejected): JsonValue {
  return value instanceof Kept ? value.value : null;
}

