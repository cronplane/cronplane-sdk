/**
 * The mapping of records to a document: the cases every library for actions
 * passes (`contract/mapping/cases.json`), and what this library adds to them.
 */

import { describe, expect, test } from "bun:test";
import { readdirSync } from "node:fs";
import { join } from "node:path";

import {
  type Constant,
  type DocumentElement,
  DocumentMapping,
  DocumentMappingError,
  type JsonValue,
  Kept,
  MappingLeaf,
  MappingNode,
  type Refuses,
  Rejected,
  ResolutionError,
  asText,
} from "../src/index.ts";
import { MAX_DEPTH, MAX_NODES, MAX_TABLE, MAX_TEXT_BYTES, RESERVED_WORDS } from "../src/mapping-check.ts";
import { Case, directory } from "./helpers.ts";

const CASES = Case.of("mapping");
const LIMITS = new Map(CASES.get("limits").entries());

/** The checked mapping of a case, read with its streams, variables and time zone. */
function parse(item: Case): DocumentMapping {
  const timezone = item.get("timezone").value;
  return DocumentMapping.parse(item.get("mapping").value, {
    columns: Object.fromEntries(item.get("columns").entries().map(([stream, names]) => [stream, names as string[]])),
    variables: Object.fromEntries(item.get("variables").entries()) as Record<string, Constant>,
    timezone: typeof timezone === "string" ? timezone : null,
  });
}

/** The problems of a refused case, sorted: a library reports them in any order. */
function problems(run: () => unknown): string[] {
  try {
    run();
  } catch (error) {
    if (error instanceof DocumentMappingError) {
      return error.problems.map((problem) => `${problem.at} ${problem.code}`).sort();
    }
    throw error;
  }
  return [];
}

/** The problems of a mapping whose document is `document`, reading a stream `rows`. */
function documentProblems(document: JsonValue): string[] {
  return problems(() =>
    DocumentMapping.parse({ version: 1, document }, { columns: { rows: [] }, variables: {}, timezone: null }),
  );
}

describe("a mapping the contract accepts", () => {
  test.each(CASES.get("accepted").list().map((item) => item.named()))("%s", (_, item) => {
    expect(parse(item).document.children.map((child) => child.name)).toEqual([item.get("root").text()]);
  });
});

describe("a mapping the contract refuses", () => {
  test.each(CASES.get("refused").list().map((item) => item.named()))("%s", (_, item) => {
    const expected = item
      .get("problems")
      .list()
      .map((problem) => `${problem.get("at").text()} ${problem.get("code").text()}`)
      .sort();
    expect(problems(() => parse(item))).toEqual(expected);
  });
});

describe("the reserved words", () => {
  const words = CASES.get("reserved")
    .list()
    .map((word) => word.text());

  test("are those of the contract", () => {
    expect([...RESERVED_WORDS].sort()).toEqual([...words].sort());
  });

  test.each(words)("%s written as a child is refused", (word) => {
    expect(documentProblems({ box: { item: { label: { value: "x" }, [word]: { text: { value: "x" } } } } })).toEqual([
      `document.box.item.${word} reserved`,
    ]);
  });
});

/** A node `depth` levels deep, itself included, the last one a leaf. */
function nested(depth: number): JsonValue {
  let node: JsonValue = { value: "x" };
  for (let level = 1; level < depth; level += 1) {
    node = { n: node };
  }
  return node;
}

describe("the bounds of a mapping", () => {
  test("are those of the contract", () => {
    expect([LIMITS.get("depth"), LIMITS.get("nodes"), LIMITS.get("table"), LIMITS.get("text_bytes")]).toEqual([
      MAX_DEPTH,
      MAX_NODES,
      MAX_TABLE,
      MAX_TEXT_BYTES,
    ]);
  });

  test("a mapping as deep as the limit is accepted, one level deeper is refused", () => {
    expect(documentProblems({ root: nested(MAX_DEPTH) })).toEqual([]);
    expect(documentProblems({ root: nested(MAX_DEPTH + 1) })).toEqual([
      `document.root${".n".repeat(MAX_DEPTH)} too_large`,
    ]);
  });

  test("a mapping far deeper than the limit is refused without going down it", () => {
    expect(documentProblems({ root: nested(100_000) })).toEqual([`document.root${".n".repeat(MAX_DEPTH)} too_large`]);
  });

  test("as many nodes as the limit are accepted, one more is refused", () => {
    const wide = (nodes: number): JsonValue => ({
      root: Object.fromEntries(Array.from({ length: nodes - 1 }, (_, i) => [`a${String(i)}`, { value: "x" }])),
    });
    expect(documentProblems(wide(MAX_NODES))).toEqual([]);
    expect(documentProblems(wide(MAX_NODES + 1))).toEqual(["document too_large"]);
  });

  test("a table as long as the limit is accepted, one entry more is refused", () => {
    const coded = (entries: number): JsonValue => ({
      root: { code: { value: 1, table: Object.fromEntries(Array.from({ length: entries }, (_, i) => [String(i), "x"])) } },
    });
    expect(documentProblems(coded(MAX_TABLE))).toEqual([]);
    expect(documentProblems(coded(MAX_TABLE + 1))).toEqual(["document.root.code.table too_large"]);
  });

  /** A text of exactly the limit in UTF-8 bytes: `é` takes two. */
  const longest = "é".repeat(MAX_TEXT_BYTES / 2);
  const texts = (text: string): [string, JsonValue, string][] => [
    ["template", { root: { row: { from: "rows", a: { template: text } } } }, "document.root.row.a.template"],
    ["value", { root: { a: { value: text } } }, "document.root.a.value"],
    ["name", { root: { [text]: { value: "x" } } }, `document.root.${text}`],
  ];

  test.each(["template", "value", "name"])("a %s as long as the limit is accepted, one byte more is refused", (kind) => {
    const [, accepted] = texts(longest).find(([name]) => name === kind) ?? [];
    const [, refused, at = ""] = texts(`${longest}a`).find(([name]) => name === kind) ?? [];
    expect(documentProblems(accepted ?? null)).toEqual([]);
    expect(documentProblems(refused ?? null)).toEqual([`${at} too_large`]);
  });
});

describe("a refused mapping", () => {
  test("says every problem in its message", () => {
    expect(() =>
      DocumentMapping.parse({ title: "x" }, { columns: {}, variables: {}, timezone: null }),
    ).toThrow("title: unknown_key; version: version; document: missing_key");
    expect(() => DocumentMapping.parse([1], { columns: {}, variables: {}, timezone: null })).toThrow("/: version");
  });

  test("is a DocumentMappingError by its name too", () => {
    expect(new DocumentMappingError([]).name).toBe("DocumentMappingError");
  });
});

/** The leaf at `path`: the names from the root down, `/` between them, `@` before an attribute. */
function leafAt(mapping: DocumentMapping, path: string): MappingLeaf {
  let node: MappingNode | MappingLeaf = mapping.document;
  for (const name of path.split("/")) {
    if (!(node instanceof MappingNode)) {
      throw new TypeError(`${path}: no node holds ${name}`);
    }
    const found: MappingNode | MappingLeaf | undefined = node.children.find(
      (child) => (child instanceof MappingLeaf && child.isAttribute ? `@${child.name}` : child.name) === name,
    );
    if (found === undefined) {
      throw new TypeError(`${path}: no child ${name}`);
    }
    node = found;
  }
  if (!(node instanceof MappingLeaf)) {
    throw new TypeError(`${path} is not a leaf`);
  }
  return node;
}

describe("the values a leaf writes without a record", () => {
  test.each(CASES.get("constants").list().map((item) => item.named()))("%s", (_, item) => {
    const leaf = leafAt(parse(item), item.get("leaf").text());
    expect<readonly JsonValue[]>(leaf.constants).toEqual(item.get("constants").list().map((value) => value.value));
    expect<JsonValue>(leaf.readsRecord).toBe(item.get("reads_record").value);
  });
});

describe("the text of a value", () => {
  test.each(CASES.get("texts").list().map((item) => item.named()))("%s", (_, item) => {
    expect(asText(item.get("value").value)).toBe(item.get("text").text());
  });
});

describe("the value of a leaf for a record", () => {
  test.each(CASES.get("values").list().map((item) => item.named()))("%s", (_, item) => {
    const mapping = parse(item);
    const split = item.get("split").value;
    const run = mapping.run(new Date(item.get("started_at").text()), typeof split === "string" ? split : null);
    const record = Object.fromEntries(item.get("record").entries());
    const value = leafAt(mapping, item.get("leaf").text()).value(record, run);
    if (new Map(item.entries()).has("kept")) {
      expect(value).toEqual(new Kept(item.get("kept").value));
    } else {
      expect(value).toBeInstanceOf(Rejected);
    }
  });

  test("a rejected value says why, as every library does", () => {
    const mapping = DocumentMapping.parse(
      {
        version: 1,
        document: {
          rows: { row: { from: "rows", "@a": { column: "d", add_months: 1 }, "@b": { column: "t", table: { M: "x" } } } },
        },
      },
      { columns: { rows: ["d", "t"] }, variables: {}, timezone: null },
    );
    const run = mapping.run(new Date("2026-12-08T02:00:00Z"), null);
    expect(leafAt(mapping, "rows/row/@a").value({ d: "day" }, run)).toEqual(
      new Rejected("'day' is not a date YYYY-MM-DD"),
    );
    expect(leafAt(mapping, "rows/row/@b").value({ t: "it's" }, run)).toEqual(new Rejected(`"it's" is not in the table`));
    expect(leafAt(mapping, "rows/row/@b").value({ t: `it's "a\\b"` }, run)).toEqual(
      new Rejected(`'it\\'s "a\\\\b"' is not in the table`),
    );
  });
});

describe("the checked tree", () => {
  const checked = (document: JsonValue, columns: Record<string, string[]>): DocumentMapping =>
    DocumentMapping.parse({ version: 1, document }, { columns, variables: {}, timezone: null });

  test("a node keeps its children in the order of the mapping", () => {
    const [root] = checked(
      { note: { "@lang": { value: "fr" }, "=key": { value: "k" }, body: { p: { value: "x" } } } },
      {},
    ).document.children;
    expect(root).toBeInstanceOf(MappingNode);
    const kinds = (root as MappingNode).children.map((child) => [
      child.name,
      child.constructor.name,
      child instanceof MappingLeaf && child.isAttribute,
    ]);
    expect(kinds).toEqual([
      ["lang", "MappingLeaf", true],
      ["key", "MappingLeaf", false],
      ["body", "MappingNode", false],
    ]);
  });

  test("a repeated node keeps its stream, key, parent and the path a leaf references", () => {
    const mapping = checked(
      {
        book: {
          client: {
            from: "clients",
            key: ["id"],
            only_referenced: true,
            "@id": { column: "id" },
            address: { from: "addresses", parent: { client: "client_id" }, "@city": { column: "city" } },
          },
          order: { from: "orders", "@client": { column: "client_id", references: "client" } },
        },
      },
      { clients: ["id"], addresses: ["client_id", "city"], orders: ["client_id"] },
    );
    const [book] = mapping.document.children as MappingNode[];
    const [client, order] = (book?.children ?? []) as MappingNode[];
    const address = client?.children.find((child) => child.name === "address") as MappingNode;
    expect([client?.path, client?.stream, client?.key, client?.onlyReferenced]).toEqual([
      "book/client",
      "clients",
      ["id"],
      true,
    ]);
    expect([address.stream, address.key, address.parent]).toEqual(["addresses", null, ["client_id"]]);
    expect([book?.stream, book?.onlyReferenced]).toEqual([null, false]);
    expect(leafAt(mapping, "book/order/@client").references).toBe("book/client");
    expect(order?.name).toBe("order");
  });

  test("escaped names, and the document node", () => {
    const mapping = checked(
      { "=key": { "=from": { from: "rows", key: ["id"], "=value": { column: "id" } } } },
      { rows: ["id"] },
    );
    expect([mapping.document.name, mapping.document.path]).toEqual(["", ""]);
    const [top] = mapping.document.children as MappingNode[];
    const [row] = (top?.children ?? []) as MappingNode[];
    expect([top?.name, top?.path, row?.name, row?.path]).toEqual(["key", "key", "from", "key/from"]);
    const leaf = leafAt(mapping, "key/from/value");
    expect([leaf.name, leaf.path]).toEqual(["value", "key/from/value"]);
  });

  test("an @ inside a name is part of it", () => {
    const mapping = checked({ rows: { row: { from: "rows", "a@b": { column: "id" } } } }, { rows: ["id"] });
    expect(leafAt(mapping, "rows/row/a@b").name).toBe("a@b");
  });
});

test("a mapping with an unknown time zone is refused before any record is read", () => {
  expect(() =>
    DocumentMapping.parse({ version: 1, document: { a: { b: { value: 1 } } } }, { columns: {}, variables: {}, timezone: "Mars/Olympus" }),
  ).toThrow(RangeError);
});

/** An element as the contract writes it: its node, its values that are not null, its children in order. */
function element(item: DocumentElement): JsonValue {
  const values: Record<string, JsonValue> = {};
  for (const [leaf, value] of item.values) {
    if (value !== null) {
      values[leaf.isAttribute ? `@${leaf.name}` : leaf.name] = value;
    }
  }
  return { node: item.node.name, values, children: item.children.flatMap((group) => [...group].map(element)) };
}

/** The rule of a case: an element is refused when more than one of `leaves`
 * has a value, as when a record fills two branches of a choice. */
function refusing(rule: Case): Refuses | null {
  if (rule.value === null) {
    return null;
  }
  const leaves = new Set(rule.get("leaves").list().map((path) => path.text()));
  const reason = rule.get("reason").text();
  return (_, values) => (values.filter(([leaf, value]) => leaves.has(leaf.path) && value !== null).length > 1 ? reason : null);
}

/** The files and rejections of the records of a case, as the contract writes them. */
function resolved(item: Case): { files: JsonValue[]; rejections: string[] } {
  const mapping = parse(item);
  const required = new Set(item.get("required").list().map((path) => path.text()));
  const resolution = mapping.resolve({
    workdir: directory(),
    startedAt: new Date(item.get("started_at").text()),
    required: (leaf) => required.has(leaf.path),
    refuses: refusing(item.get("refuses")),
  });
  try {
    for (const [stream, records] of item.get("streams").entries()) {
      resolution.load(stream, records as Record<string, JsonValue>[]);
    }
    const files = [...resolution.files()].map((file) => ({
      name: file.name,
      split: file.split,
      document: [...file.document].map(element),
    }));
    const rejections = [...resolution.rejections()]
      .map((rejection) => JSON.stringify({ stream: rejection.stream, record: rejection.record }))
      .sort();
    return { files, rejections };
  } finally {
    resolution.close();
  }
}

describe("the records of a mapping resolved into files", () => {
  test.each(CASES.get("documents").list().map((item) => item.named()))("%s", (_, item) => {
    const { files, rejections } = resolved(item);
    expect(files).toEqual(item.get("files").value as JsonValue[]);
    expect(rejections).toEqual(
      item
        .get("rejections")
        .list()
        .map((rejection) => JSON.stringify(rejection.value))
        .sort(),
    );
  });
});

test("a record the action refuses says where and why", () => {
  const left = leftOut(
    { people: { person: { from: "people", key: ["id"], "@id": { column: "id" } } } },
    { people: [{ id: 1 }] },
    { refuses: (node, values) => `${node.name} ${JSON.stringify(values.map(([, value]) => value))}` },
  );
  expect(left.map(([, , , reason]) => reason)).toEqual(["people/person: person [1]"]);
});

/** Each record left out of `document` for `streams`: its stream, record, key and reason, sorted. */
function leftOut(
  document: JsonValue,
  streams: Record<string, Record<string, JsonValue>[]>,
  options: { files?: JsonValue; required?: readonly string[]; refuses?: Refuses } = {},
): [string, JsonValue, JsonValue, string][] {
  const value: Record<string, JsonValue> = { version: 1, document };
  if (options.files !== undefined) {
    value["files"] = options.files;
  }
  const mapping = DocumentMapping.parse(value, {
    columns: Object.fromEntries(Object.entries(streams).map(([stream, records]) => [stream, Object.keys(records[0] ?? {})])),
    variables: { kind: "B" },
    timezone: null,
  });
  const required = new Set(options.required ?? []);
  using found = mapping.resolve({
    workdir: directory(),
    startedAt: new Date("2026-12-08T02:00:00Z"),
    required: (leaf) => required.has(leaf.path),
    refuses: options.refuses ?? null,
  });
  for (const [stream, records] of Object.entries(streams)) {
    found.load(stream, records);
  }
  return [...found.rejections()]
    .map((r): [string, JsonValue, JsonValue, string] => [r.stream, r.record, r.key, r.reason])
    .sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)));
}

describe("a record left out", () => {
  test("in a chain of references leaves out every record under it", () => {
    const found = leftOut(
      {
        rows: {
          r: {
            from: "rows",
            key: ["id"],
            "@next": { column: "next", references: "r" },
            line: { from: "lines", parent: { r: "row" }, "@n": { column: "n" } },
          },
        },
      },
      { rows: [{ id: 1, next: 2 }, { id: 2, next: 3 }], lines: [{ row: 1, n: "a" }] },
    );
    expect(found).toEqual([
      ["lines", { row: 1, n: "a" }, null, "rows/r/line: its parent is rejected"],
      ["rows", { id: 1, next: 2 }, { id: 1 }, "rows/r/@next: 2 is not a key of rows/r"],
      ["rows", { id: 2, next: 3 }, { id: 2 }, "rows/r/@next: 3 is not a key of rows/r"],
    ]);
  });

  test("has its key and its reason", () => {
    const order = { client: "C1", day: "2026-01-01", kind: "A" };
    const found = leftOut(
      {
        book: {
          client: { from: "clients", key: ["id"], "@id": { column: "id" } },
          order: {
            from: "orders",
            key: ["id"],
            "@client": { column: "client", references: "client" },
            "@day": { column: "day", add_months: 1 },
            "@kind": { column: "kind", table: { A: "a" } },
            line: { from: "lines", parent: { order: "order" }, "@n": { value: 1 } },
          },
        },
      },
      {
        clients: [{ id: "C1" }],
        orders: [
          { id: "o1", ...order, client: "C9" },
          { id: "o2", ...order, day: "day" },
          { id: "o3", ...order, kind: "Z" },
          { id: "o4", ...order },
          { id: "o4", ...order, day: "2026-02-01" },
        ],
        lines: [{ order: "o3" }, { order: "o5" }],
      },
    );
    expect(found.map(([stream, record, key, reason]) => [stream, (record as Record<string, JsonValue>)["id"] ?? null, key, reason])).toEqual([
      ["lines", null, null, "book/order/line: its parent is rejected"],
      ["lines", null, null, "book/order/line: its parent is not found"],
      ["orders", "o1", { id: "o1" }, "book/order/@client: 'C9' is not a key of book/client"],
      ["orders", "o2", { id: "o2" }, "book/order/@day: 'day' is not a date YYYY-MM-DD"],
      ["orders", "o3", { id: "o3" }, "book/order/@kind: 'Z' is not in the table"],
      ["orders", "o4", { id: "o4" }, "book/order: its key is the key of another record, other values"],
    ]);
  });

  test("for its split value, or for a value its target needs", () => {
    const found = leftOut(
      { file: { booking: { from: "bookings", key: ["id"], box: { "@to": { column: "to" } } } } },
      { bookings: [{ id: 1, agency: null, to: "x" }, { id: 2, agency: "C7", to: null }] },
      { files: { split_by: { from: "bookings", column: "agency" } }, required: ["file/booking/box/@to"] },
    );
    expect(found.map(([, , , reason]) => reason)).toEqual([
      "file/booking: its split value agency is null",
      "file/booking/box/@to: it is null, and the target needs it",
    ]);
  });

  test("for a value before its split value", () => {
    const found = leftOut(
      { file: { booking: { from: "bookings", key: ["id"], box: { "@to": { column: "to" } } } } },
      { bookings: [{ id: 1, agency: null, to: null }] },
      { files: { split_by: { from: "bookings", column: "agency" } }, required: ["file/booking/box/@to"] },
    );
    expect(found.map(([, , , reason]) => reason)).toEqual(["file/booking/box/@to: it is null, and the target needs it"]);
  });

  test("for a null key, or a number no record has as key", () => {
    const found = leftOut(
      {
        book: {
          client: { from: "clients", key: ["id"], "@id": { column: "id" } },
          order: { from: "orders", key: ["id"], "@client": { column: "client", references: "client" } },
        },
      },
      { clients: [{ id: 1 }], orders: [{ id: null, client: 1 }, { id: "o2", client: 0 }] },
    );
    expect(found.map(([, , , reason]) => reason)).toEqual([
      "book/order/@client: 0 is not a key of book/client",
      "book/order: its key is null",
    ]);
  });

  test("for a leaf after a node that is not repeated", () => {
    const found = leftOut(
      { book: { order: { from: "orders", key: ["id"], box: { "@x": { value: "1" } }, "@kind": { column: "kind", table: { A: "a" } } } } },
      { orders: [{ id: 1, kind: "Z" }] },
    );
    expect(found.map(([, , , reason]) => reason)).toEqual(["book/order/@kind: 'Z' is not in the table"]);
  });

  test("never for the leaves of a repeated node under it", () => {
    const found = leftOut(
      {
        book: {
          client: { from: "clients", key: ["id"], "@id": { column: "id" } },
          order: {
            from: "orders",
            key: ["id"],
            line: {
              from: "lines",
              parent: { order: "order" },
              "@day": { column: "day", add_months: 1 },
              "@client": { column: "client", references: "client" },
            },
          },
        },
      },
      {
        clients: [{ id: "C1" }],
        orders: [{ id: "o1", day: "day", client: "C9" }],
        lines: [{ order: "o9", day: "2026-01-01", client: "C1" }],
      },
    );
    expect(found.map(([, , , reason]) => reason)).toEqual(["book/order/line: its parent is not found"]);
  });

  test("by a variable of the flow read while records are sorted", () => {
    const found = leftOut(
      { book: { order: { from: "orders", key: ["id"], "@kind": { var: "kind", table: { A: "a" } } } } },
      { orders: [{ id: 1 }] },
    );
    expect(found.map(([, , , reason]) => reason)).toEqual(["book/order/@kind: 'B' is not in the table"]);
  });
});

describe("a resolution", () => {
  const mapping = (name: string): DocumentMapping =>
    DocumentMapping.parse(
      {
        version: 1,
        files: { split_by: { from: "bookings", column: "agency" }, name },
        document: { file: { booking: { from: "bookings", "@id": { column: "agency" } } } },
      },
      { columns: { bookings: ["agency"] }, variables: {}, timezone: null },
    );
  const names = (name: string, agencies: string[]): (string | null)[] => {
    using found = mapping(name).resolve({
      workdir: directory(),
      startedAt: new Date("2026-12-08T02:00:00Z"),
      required: () => false,
    });
    found.load(
      "bookings",
      agencies.map((agency) => ({ agency })),
    );
    return [...found.files()].map((file) => file.name);
  };

  test("keeps its database in the workdir until it is closed", () => {
    const workdir = directory();
    {
      using found = mapping("out.xml").resolve({ workdir, startedAt: new Date(), required: () => false });
      found.load("bookings", []);
      const [folder] = readdirSync(workdir);
      expect(folder?.startsWith("mapping-")).toBe(true);
      expect(readdirSync(join(workdir, folder ?? ""))).toEqual(["records.sqlite"]);
    }
    expect(readdirSync(workdir)).toEqual([]);
  });

  test("fails on two files of the same name", () => {
    expect(() => names("out_{split}.xml", ["a/b", "a b"])).toThrow(new ResolutionError("two files are named 'out_a_b.xml'"));
    expect(new ResolutionError("x").name).toBe("ResolutionError");
  });

  test("keeps a file name of 255 bytes, and fails on one more", () => {
    expect(names("{split}", ["a".repeat(255)])).toEqual(["a".repeat(255)]);
    expect(() => names("{split}", ["a".repeat(256)])).toThrow(
      new ResolutionError(`file name '${"a".repeat(256)}' is longer than 255 bytes`),
    );
  });

  test("reads no record once it is closed", () => {
    const found = mapping("out.xml").resolve({ workdir: directory(), startedAt: new Date(), required: () => false });
    found.close();
    expect(() => {
      found.load("bookings", []);
    }).toThrow(new RangeError("Cannot use a closed database"));
  });

  test("gives an element one group per node under it, and a leaf at the top no element", () => {
    const resolution = DocumentMapping.parse(
      { version: 1, document: { "@top": { value: "0" }, file: { "@v": { value: "1" }, box: { "@w": { value: "2" } } } } },
      { columns: {}, variables: {}, timezone: null },
    ).resolve({ workdir: directory(), startedAt: new Date(), required: () => false });
    try {
      const [file] = [...resolution.files()];
      const elements = [...(file?.document ?? [])];
      expect(elements.map((element) => [element.node.name, element.children.length])).toEqual([["file", 1]]);
    } finally {
      resolution.close();
    }
  });

  test.each(["..", ".", ""])("fails on a file name that names a folder or nothing: '%s'", (split) => {
    expect(() => names("{split}", [split])).toThrow(new ResolutionError(`file name '${split}' names no file`));
  });

  test("keeps a file name with dots that names a file", () => {
    expect(names("{split}", ["...", "a.", ".a"])).toEqual(["...", "a.", ".a"]);
  });
});
