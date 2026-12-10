/**
 * The check of a mapping before any record is read: against the columns of
 * each stream the step consumes, the variables of the flow and its time zone.
 * It finds every problem at once, then builds the checked tree.
 */

import { isObject, type JsonValue } from "./json.ts";
import {
  type Constant,
  type MappingCode,
  MappingLeaf,
  MappingNode,
  MappingProblem,
  parts,
  type Rule,
} from "./mapping-tree.ts";

/** The deepest document accepted: its root is at depth 1. */
export const MAX_DEPTH = 32;
/** The most nodes and leaves a document has. */
export const MAX_NODES = 5000;
/** The most entries a `table` has: a longer one belongs to the database. */
export const MAX_TABLE = 1000;
/** The longest template, value or name, in UTF-8 bytes. */
export const MAX_TEXT_BYTES = 4096;

/** The keys of a mapping, beside its document. */
export const TOP: ReadonlySet<string> = new Set(["version", "files", "document"]);
/** Keys kept for a later version of the format, refused until then. */
export const LATER: ReadonlySet<string> = new Set(["namespaces"]);
/** The keys of `files.split_by`. */
const SPLIT_BY: ReadonlySet<string> = new Set(["from", "column"]);
/** The keys of a node that is not a leaf. */
const CONTROLS: ReadonlySet<string> = new Set(["from", "key", "parent", "only_referenced"]);
/** The keys that give a leaf its value. */
const SOURCES: ReadonlySet<string> = new Set(["column", "template", "value", "var"]);
/** The keys that change the value of a leaf. */
const MODIFIERS: ReadonlySet<string> = new Set(["table", "default", "unmatched", "references", "add_months"]);
/** The words of the format, refused as names of children: `=` escapes them. */
export const RESERVED_WORDS: ReadonlySet<string> = new Set([...CONTROLS, ...SOURCES, ...MODIFIERS]);
/** The words whose value is an object of their own: an object of objects is a child. */
const OBJECTS: ReadonlySet<string> = new Set(["parent"]);
/** The keys of a leaf whose text `MAX_TEXT_BYTES` bounds. */
const TEXTS: ReadonlySet<string> = new Set(["template", "value"]);
/** The variables of the time the run started, in the time zone the step gives. */
const RUN_TIMES: ReadonlySet<string> = new Set(["run_date", "run_started_at"]);
/** A file name or a template: text, `{name}`, and `{{` or `}}` for a brace. */
// eslint-disable-next-line security/detect-unsafe-regex -- each alternative starts on its own characters: one way to match, linear time
const TEMPLATE = /^(?:[^{}]|\{\{|\}\}|\{[^{}]+\})*$/u;
/** One `{name}` of a template, or an escaped brace (no name). */
const PLACEHOLDER = /\{\{|\}\}|\{([^{}]+)\}/gu;

type Json = Readonly<Record<string, JsonValue>>;

function isText(value: JsonValue | undefined): value is string {
  return typeof value === "string";
}

export function isConstant(value: JsonValue | undefined): value is Constant {
  return typeof value === "string" || typeof value === "number" || typeof value === "boolean";
}

/** An integer, as JSON reads one. */
function isWholeNumber(value: JsonValue | undefined): value is number {
  return typeof value === "number" && Number.isInteger(value);
}

function isTable(value: JsonValue | undefined): value is Readonly<Record<string, Constant>> {
  const table = value ?? null;
  return isObject(table) && Object.keys(table).length > 0 && Object.values(table).every(isConstant);
}

/** The form of the value of each key of a leaf; `table` has its own code. */
const LEAF_FORMS: ReadonlyMap<string, (value: JsonValue | undefined) => boolean> = new Map([
  ["column", isText],
  ["template", isText],
  ["var", isText],
  ["references", isText],
  ["value", isConstant],
  ["default", isConstant],
  ["unmatched", isConstant],
  ["add_months", isWholeNumber],
]);

function bytes(text: string): number {
  return new TextEncoder().encode(text).length;
}

function isTooLong(text: string): boolean {
  return bytes(text) > MAX_TEXT_BYTES;
}

/** The names a template writes as `{name}`. */
export function names(template: string): string[] {
  return [...template.matchAll(PLACEHOLDER)].flatMap(([, name]) => (name === undefined ? [] : [name]));
}

export function isTemplate(text: string): boolean {
  return TEMPLATE.test(text);
}

/** Whether `value`, written under a reserved word, has the form of a child: `=` escapes the word. */
function isChild(word: string, value: JsonValue | undefined): boolean {
  const object = value ?? null;
  if (!isObject(object)) {
    return false;
  }
  return !OBJECTS.has(word) || Object.values(object).some((item) => isObject(item));
}

function isLeaf(node: JsonValue | undefined): node is Json {
  const object = node ?? null;
  return (
    isObject(object) &&
    // eslint-disable-next-line security/detect-object-injection -- a word of SOURCES, an own property of the node
    [...SOURCES].some((word) => Object.hasOwn(object, word) && !isChild(word, object[word]))
  );
}

/** The columns of a checked `key` or `parent`: one name, or a list of names. */
function columns(value: JsonValue | undefined): string[] | null {
  if (typeof value === "string") {
    return [value];
  }
  return Array.isArray(value) ? value.map(String) : null;
}

/** The nearest repeated node above a node: the one its `parent` names. */
class Repeated {
  constructor(
    /** Its place in the mapping. */
    readonly at: string,
    /** The names of the nodes from the root down to it: its path is `a/b/c`. */
    readonly trail: readonly string[],
    /** Its `key`, as the mapping writes it; `undefined` when it has none. */
    readonly key: JsonValue | undefined,
    /** The columns of its stream; `null` when the step does not consume it. */
    readonly columns: ReadonlySet<string> | null,
  ) {}

  get path(): string {
    return this.trail.join("/");
  }

  get name(): string {
    return this.trail.at(-1) ?? "";
  }
}

/** What a mapping is checked against, and the problems found so far. */
export class Check {
  readonly found: MappingProblem[] = [];
  /** The same problems, to tell a new one in constant time: past `MAX_NODES`, every sibling left still reports. */
  private readonly seen = new Set<string>();
  private nodes = 0;
  /** The places of the nodes with `only_referenced` met so far. */
  private readonly onlyReferenced: string[] = [];
  /** The leaves with `references` met so far: their place and the node they name. */
  private readonly references: [string, string][] = [];
  /** The `parent` that name a node by its name: their place and that name. */
  private readonly parentNames: [string, string][] = [];
  /** The repeated nodes met so far. */
  private readonly repeated: Repeated[] = [];

  constructor(
    private readonly streams: ReadonlyMap<string, ReadonlySet<string>>,
    private readonly variables: ReadonlySet<string>,
    private readonly timezone: string | null,
    /** The stream `files.split_by` splits; `null` without one. */
    private readonly split: string | null,
  ) {}

  add(at: string, code: MappingCode): void {
    const seen = `${code} ${at}`;
    if (!this.seen.has(seen)) {
      this.seen.add(seen);
      this.found.push(new MappingProblem(at, code));
    }
  }

  document(document: JsonValue | undefined): void {
    if (document === undefined || document === null) {
      this.add("document", "missing_key");
    } else if (!isObject(document)) {
      this.add("document", "reserved");
    } else if (Object.keys(document).length === 0) {
      this.add("document", "empty_node");
    } else {
      for (const [name, node] of Object.entries(document)) {
        this.node(`document.${name}`, node, [plain(name)], null);
      }
      this.referenced();
    }
  }

  private node(at: string, node: JsonValue | undefined, trail: readonly string[], above: Repeated | null): void {
    this.nodes += 1;
    const object = node ?? null;
    if (this.nodes > MAX_NODES) {
      this.add("document", "too_large");
    } else if (trail.length > MAX_DEPTH) {
      this.add(at, "too_large");
    } else if (!isObject(object)) {
      this.add(at, "source");
    } else if (isLeaf(object)) {
      this.leaf(at, object, above);
    } else if (Object.keys(object).length === 0) {
      this.add(at, "empty_node");
    } else {
      this.branch(at, object, trail, above);
    }
  }

  /** A node with children: repeated when it has `from`. */
  private branch(at: string, node: Json, trail: readonly string[], above: Repeated | null): void {
    const repeated = Object.hasOwn(node, "from");
    if (above !== null && repeated && !Object.hasOwn(node, "parent")) {
      this.add(at, "parent");
    }
    if (above === null && repeated && this.split !== null && node["from"] !== this.split && node["only_referenced"] !== true) {
      this.add(at, "split_unlinked");
    }
    const stream = node["from"];
    const names = typeof stream === "string" ? (this.streams.get(stream) ?? null) : null;
    const here = repeated ? new Repeated(at, trail, node["key"], names) : above;
    if (here !== null && here !== above) {
      this.repeated.push(here);
    }
    for (const [name, child] of Object.entries(node)) {
      if (isTooLong(name)) {
        this.add(`${at}.${name}`, "too_large");
      } else if (RESERVED_WORDS.has(name) && (!CONTROLS.has(name) || isChild(name, child))) {
        this.add(`${at}.${name}`, "reserved");
      } else if (name === "from") {
        this.stream(`${at}.from`, child);
      } else if (name === "key") {
        this.key(`${at}.key`, child, names, repeated);
      } else if (name === "only_referenced") {
        this.wantsReferences(at, child, Object.hasOwn(node, "key"));
      } else if (name === "parent") {
        this.parent(`${at}.parent`, child, above, names);
      } else if (name.startsWith("@") && !isLeaf(child)) {
        this.add(`${at}.${name}`, "source");
      } else {
        this.node(`${at}.${name}`, child, [...trail, plain(name)], here);
      }
    }
  }

  private wantsReferences(at: string, onlyReferenced: JsonValue, hasKey: boolean): void {
    if (typeof onlyReferenced !== "boolean") {
      this.add(`${at}.only_referenced`, "reserved");
    } else if (onlyReferenced) {
      this.onlyReferenced.push(at);
      if (!hasKey) {
        this.add(at, "key");
      }
    }
  }

  /** A leaf; `row` is the repeated node whose record it reads. */
  private leaf(at: string, leaf: Json, row: Repeated | null): void {
    if (Object.keys(leaf).filter((key) => SOURCES.has(key)).length > 1) {
      this.add(at, "source");
    }
    for (const [key, item] of Object.entries(leaf)) {
      this.leafKey(`${at}.${key}`, key, item);
    }
    this.source(at, leaf, row);
    const table = leaf["table"];
    if (Object.hasOwn(leaf, "table") && !isTable(table)) {
      this.add(`${at}.table`, "table");
    } else if (isTable(table) && Object.keys(table).length > MAX_TABLE) {
      this.add(`${at}.table`, "too_large");
    }
    if (Object.hasOwn(leaf, "unmatched") && !Object.hasOwn(leaf, "table")) {
      this.add(`${at}.unmatched`, "table");
    }
    const target = leaf["references"];
    if (typeof target === "string") {
      this.references.push([at, target]);
    }
  }

  /** The form of one key of a leaf. */
  private leafKey(at: string, key: string, item: JsonValue): void {
    const form = LEAF_FORMS.get(key);
    if (!SOURCES.has(key) && !MODIFIERS.has(key)) {
      this.add(at, "unknown_key");
    } else if (form !== undefined && !form(item)) {
      this.add(at, "reserved");
    } else if (TEXTS.has(key) && typeof item === "string" && isTooLong(item)) {
      this.add(at, "too_large");
    }
  }

  /** What the source of a leaf names: a column of its record, or a variable. */
  private source(at: string, leaf: Json, row: Repeated | null): void {
    const known = row?.columns ?? null;
    const column = leaf["column"];
    const template = leaf["template"];
    const variable = leaf["var"];
    if (row === null && (Object.hasOwn(leaf, "column") || Object.hasOwn(leaf, "template"))) {
      this.add(at, "no_row");
    } else if (typeof column === "string" && known !== null && !known.has(column)) {
      this.add(at, "unknown_column");
    }
    if (
      typeof template === "string" &&
      (!isTemplate(template) || (known !== null && names(template).some((name) => !known.has(name))))
    ) {
      this.add(at, "template");
    }
    if (typeof variable === "string") {
      this.variable(at, variable);
    }
  }

  private referenced(): void {
    const named = new Set<string>();
    for (const [at, target] of this.references) {
      const found = this.resolve(target);
      if (found.length === 0) {
        this.add(at, "references");
      } else if (found.length > 1) {
        this.add(at, "ambiguous_name");
      } else {
        this.checkTarget(at, found);
        for (const node of found) {
          named.add(node.at);
        }
      }
    }
    for (const [at, target] of this.parentNames) {
      if (this.resolve(target).length > 1) {
        this.add(at, "ambiguous_name");
      }
    }
    for (const at of this.onlyReferenced) {
      if (!named.has(at)) {
        this.add(`${at}.only_referenced`, "only_referenced");
      }
    }
  }

  private checkTarget(at: string, found: readonly Repeated[]): void {
    for (const node of found) {
      if (node.key === undefined) {
        this.add(node.at, "key");
      } else if (Array.isArray(node.key) && node.key.length !== 1) {
        this.add(at, "references");
      }
    }
  }

  /** The repeated nodes `target` names: by its path when it has a `/`, else by its name. */
  private resolve(target: string): Repeated[] {
    return this.repeated.filter((node) => (target.includes("/") ? node.path === target : node.name === target));
  }

  private parent(at: string, parent: JsonValue, above: Repeated | null, names: ReadonlySet<string> | null): void {
    const entries = isObject(parent) ? Object.entries(parent) : [];
    const [entry] = entries;
    if (entries.length !== 1 || entry === undefined || above === null) {
      this.add(at, "parent");
      return;
    }
    const [target, joined] = entry;
    if (target !== above.name && target !== above.path) {
      this.add(at, "parent");
      return;
    }
    if (target === above.name) {
      this.parentNames.push([at, target]);
    }
    if (above.key === undefined) {
      this.add(above.at, "key");
      return;
    }
    const joins = Array.isArray(joined) ? joined : [joined];
    if (Array.isArray(above.key) && joins.length !== above.key.length) {
      this.add(at, "parent");
    } else if (names !== null && joins.some((column) => typeof column !== "string" || !names.has(column))) {
      this.add(at, "unknown_column");
    }
  }

  private key(at: string, key: JsonValue, names: ReadonlySet<string> | null, repeated: boolean): void {
    if (
      !repeated ||
      !Array.isArray(key) ||
      key.length === 0 ||
      new Set(key.map(String)).size !== key.length ||
      (names !== null && key.some((column) => typeof column !== "string" || !names.has(column)))
    ) {
      this.add(at, "key");
    }
  }

  private stream(at: string, stream: JsonValue): void {
    if (typeof stream !== "string") {
      this.add(at, "reserved");
    } else if (!this.streams.has(stream)) {
      this.add(at, "unknown_stream");
    }
  }

  files(files: JsonValue): void {
    if (!isObject(files)) {
      this.add("files", "reserved");
      return;
    }
    for (const [key, item] of Object.entries(files)) {
      if (key === "split_by") {
        this.splitBy(item);
      } else if (key === "name") {
        this.fileName(item);
      } else {
        this.add(`files.${key}`, "unknown_key");
      }
    }
  }

  private splitBy(splitBy: JsonValue): void {
    if (!isObject(splitBy)) {
      this.add("files.split_by", "reserved");
      return;
    }
    for (const key of Object.keys(splitBy)) {
      if (!SPLIT_BY.has(key)) {
        this.add(`files.split_by.${key}`, "unknown_key");
      }
    }
    const stream = splitBy["from"];
    const names = typeof stream === "string" ? (this.streams.get(stream) ?? null) : null;
    if (stream === undefined || stream === null) {
      this.add("files.split_by.from", "missing_key");
    } else if (names === null) {
      this.add("files.split_by.from", "unknown_stream");
    }
    const column = splitBy["column"];
    if (column === undefined || column === null) {
      this.add("files.split_by.column", "missing_key");
    } else if (names !== null && (typeof column !== "string" || !names.has(column))) {
      this.add("files.split_by.column", "unknown_column");
    }
  }

  private fileName(name: JsonValue): void {
    if (typeof name !== "string") {
      this.add("files.name", "reserved");
      return;
    }
    if (!isTemplate(name)) {
      this.add("files.name", "template");
    }
    for (const variable of names(name)) {
      this.variable("files.name", variable);
    }
  }

  private variable(at: string, name: string): void {
    if (RUN_TIMES.has(name)) {
      if (this.timezone === null) {
        this.add(at, "timezone");
      }
    } else if (!this.variables.has(name)) {
      this.add(at, "unknown_var");
    }
  }

  /** The node of a mapping this check found no problem in. */
  build(key: string, trail: readonly string[], node: Json): MappingNode {
    const children: (MappingNode | MappingLeaf)[] = [];
    for (const [name, child] of Object.entries(node)) {
      if (CONTROLS.has(name) || !isObject(child)) {
        continue;
      }
      const bare = plain(name.replace(/^@/u, ""));
      if (isLeaf(child)) {
        children.push(
          new MappingLeaf(bare, name.startsWith("@"), [...trail, plain(name)].join("/"), this.target(child), rule(child)),
        );
      } else {
        children.push(this.build(name, [...trail, bare], child));
      }
    }
    const parent = node["parent"] ?? null;
    const joined = isObject(parent) ? Object.values(parent).at(0) : undefined;
    return new MappingNode(
      plain(key),
      trail.join("/"),
      children,
      typeof node["from"] === "string" ? node["from"] : null,
      columns(node["key"]),
      columns(joined),
      node["only_referenced"] === true,
    );
  }

  /** The path of the repeated node a checked leaf references. */
  private target(leaf: Json): string | null {
    const name = leaf["references"];
    const [found] = typeof name === "string" ? this.resolve(name) : [];
    return found?.path ?? null;
  }
}

/** A name without the `=` that escapes a reserved word. */
function plain(name: string): string {
  return name.startsWith("=") ? name.slice(1) : name;
}

/** The rule of a checked leaf. */
function rule(leaf: Json): Rule {
  const template = leaf["template"];
  const table = leaf["table"];
  const constant = leaf["value"];
  const fallback = leaf["default"];
  const unmatched = leaf["unmatched"];
  const months = leaf["add_months"];
  return {
    template: typeof template === "string" ? parts(template) : null,
    column: typeof leaf["column"] === "string" ? leaf["column"] : null,
    variable: typeof leaf["var"] === "string" ? leaf["var"] : null,
    fallback: isConstant(fallback) ? fallback : null,
    table: isTable(table) ? new Map(Object.entries(table)) : null,
    unmatched: isConstant(unmatched) ? unmatched : null,
    addMonths: isWholeNumber(months) ? months : null,
    constant: isConstant(constant) ? constant : null,
  };
}
