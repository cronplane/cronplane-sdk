/**
 * The checked tree of a mapping, and the value a leaf writes for a record.
 * The same format in every library for actions; it knows nothing of the target
 * format.
 */

import { ActionError } from "./errors.ts";
import type { JsonValue } from "./json.ts";

/** A value a mapping writes as it is: text, a number or a boolean. */
export type Constant = string | number | boolean;

/** What a mapping breaks, the same in every library. */
export type MappingCode =
  | "version"
  | "missing_key"
  | "empty_node"
  | "unknown_key"
  | "reserved"
  | "unknown_var"
  | "timezone"
  | "unknown_stream"
  | "unknown_column"
  | "key"
  | "parent"
  | "only_referenced"
  | "source"
  | "references"
  | "ambiguous_name"
  | "no_row"
  | "template"
  | "table"
  | "split_unlinked"
  | "too_large";

/** A flaw of a mapping: its place (`document.a.@b`, `""` for the mapping itself) and what it breaks. */
export class MappingProblem {
  constructor(
    readonly at: string,
    readonly code: MappingCode,
  ) {}
}

/** The mapping cannot be used: it lists every problem found. */
export class DocumentMappingError extends ActionError {
  override name = "DocumentMappingError";

  constructor(readonly problems: readonly MappingProblem[]) {
    super(problems.map((problem) => `${problem.at || "/"}: ${problem.code}`).join("; "));
  }
}

/**
 * The value a leaf writes for a record; `null` for a null value, which the
 * action leaves out or rejects when its target needs one.
 */
export class Kept {
  constructor(readonly value: JsonValue) {}
}

/** A record a leaf cannot write, and why: a line of the rejected file. */
export class Rejected {
  constructor(readonly reason: string) {}
}

/** What a leaf gives for a record. */
export type LeafValue = Kept | Rejected;

/** The time a run started, as `run_date` and `run_started_at` write it. */
export interface RunTime {
  /** `YYYY-MM-DD`. */
  readonly date: string;
  /** To the second, with its offset: `2026-12-08T03:00:00+01:00`. */
  readonly startedAt: string;
}

/** What the values of one file of a run depend on, beside its records. */
export class MappingRun {
  constructor(
    /** When the run started, in the time zone of the mapping; `null` when it has none. */
    readonly time: RunTime | null,
    /** The value of `files.split_by` this file holds; `null` without one. */
    readonly split: string | null,
    /** The variables the flow gives, by name. */
    readonly variables: Readonly<Record<string, Constant>>,
  ) {}

  /** The value of the variable `name`: `split`, `run_date`, `run_started_at`, or a variable of the flow. */
  variable(name: string): JsonValue {
    switch (name) {
      case "split":
        return this.split;
      case "run_date":
        return this.time?.date ?? null;
      case "run_started_at":
        return this.time?.startedAt ?? null;
      default:
        // eslint-disable-next-line security/detect-object-injection -- an own property, checked: never the prototype
        return Object.hasOwn(this.variables, name) ? (this.variables[name] ?? null) : null;
    }
  }
}

/** A part of a template: text as it is, or the column whose value it writes. */
interface Part {
  readonly text: string;
  readonly column: string | null;
}

/** How a checked leaf computes its value. */
export interface Rule {
  readonly column: string | null;
  readonly constant: Constant | null;
  readonly variable: string | null;
  readonly addMonths: number | null;
  readonly fallback: Constant | null;
  readonly table: ReadonlyMap<string, Constant> | null;
  readonly unmatched: Constant | null;
  /** A template, cut into text and `{column}` parts. */
  readonly template: readonly Part[] | null;
}

function given(value: Constant | null): Constant[] {
  return value === null ? [] : [value];
}

/** A leaf of a checked mapping: one value of the document. */
export class MappingLeaf {
  constructor(
    /** Its name in the document, without the `@` of an attribute or the `=` that escapes a reserved word. */
    readonly name: string,
    /** Whether the mapping writes it `@name`: an attribute in XML. */
    readonly isAttribute: boolean,
    /** The names from the root down to it, `/` between them, `@` before an attribute: `orders/order/@id`. */
    readonly path: string,
    /** The path of the repeated node its value is a key of (`references`). */
    readonly references: string | null,
    private readonly rule: Rule,
  ) {}

  /**
   * The values it writes that the mapping holds, whatever the record: those of
   * its `table` and `unmatched`, or else its constant; then its `default`.
   */
  get constants(): readonly Constant[] {
    const rule = this.rule;
    const found =
      rule.table !== null
        ? [...rule.table.values(), ...given(rule.unmatched)]
        : given(rule.addMonths === null ? rule.constant : null);
    return [...found, ...given(rule.fallback)];
  }

  /**
   * Whether it may write a value outside `constants`: one of a column, a
   * template or a variable, or a constant moved by `add_months`.
   */
  get readsRecord(): boolean {
    const rule = this.rule;
    return rule.table === null && (rule.constant === null || rule.addMonths !== null);
  }

  /**
   * The value of this leaf for `record`, a record of the nearest repeated node
   * above; `references` is checked against the other records later.
   */
  value(record: Readonly<Record<string, JsonValue>>, run: MappingRun): LeafValue {
    let value = this.source(record, run);
    if (this.rule.addMonths !== null && value !== null) {
      const moved = addMonths(value, this.rule.addMonths);
      if (moved === null) {
        return new Rejected(`${quoted(asText(value))} is not a date YYYY-MM-DD`);
      }
      value = moved;
    }
    if (value === null) {
      return new Kept(this.rule.fallback);
    }
    return this.lookedUp(value);
  }

  /** `value` through the `table` of this leaf, if it has one. */
  private lookedUp(value: JsonValue): LeafValue {
    const table = this.rule.table;
    if (table === null) {
      return new Kept(value);
    }
    const text = asText(value);
    const found = table.get(text);
    if (found !== undefined) {
      return new Kept(found);
    }
    if (this.rule.unmatched !== null) {
      return new Kept(this.rule.unmatched);
    }
    return new Rejected(`${quoted(text)} is not in the table`);
  }

  /** The value of the source of this leaf, before its modifiers. */
  private source(record: Readonly<Record<string, JsonValue>>, run: MappingRun): JsonValue {
    const rule = this.rule;
    if (rule.column !== null) {
      return field(record, rule.column);
    }
    if (rule.template !== null) {
      return fill(rule.template, record);
    }
    if (rule.variable !== null) {
      return run.variable(rule.variable);
    }
    return rule.constant;
  }
}

/** A node of a checked mapping. */
export class MappingNode {
  constructor(
    /** Its name in the document, without the `=` that escapes a reserved word. */
    readonly name: string,
    /** The names from the root down to it, `/` between them; `""` for the document. */
    readonly path: string,
    /** Its nodes and leaves, in the order of the mapping. */
    readonly children: readonly (MappingNode | MappingLeaf)[],
    /** The stream of a repeated node: one node per record; `null` otherwise. */
    readonly stream: string | null = null,
    /** The columns that identify a record of its stream. */
    readonly key: readonly string[] | null = null,
    /** The columns that hold the key of the repeated node above. */
    readonly parent: readonly string[] | null = null,
    /** Whether it keeps only the records a kept leaf references. */
    readonly onlyReferenced = false,
  ) {}
}

/** The value of `column` in `record`; `null` when it lacks it. */
export function field(record: Readonly<Record<string, JsonValue>>, column: string): JsonValue {
  // eslint-disable-next-line security/detect-object-injection -- an own property, checked: never the prototype
  return Object.hasOwn(record, column) ? (record[column] ?? null) : null;
}

/** The escaped braces of a template, and the brace each writes. */
const BRACES: ReadonlyMap<string, string> = new Map([
  ["{{", "{"],
  ["}}", "}"],
]);
/** A part of a checked template: `{{`, `}}`, `{name}`, or text without braces. */
const TOKEN = /\{\{|\}\}|\{([^{}]+)\}|[^{}]+/gu;
/** A date as `add_months` reads it: `YYYY-MM-DD`, ASCII digits. */
const DATE = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/u;
/** The last year a date has. */
const LAST_YEAR = 9999;

/** The parts of a checked template. */
export function parts(template: string): Part[] {
  return [...template.matchAll(TOKEN)].map(([token, column]) =>
    column === undefined ? { text: BRACES.get(token) ?? token, column: null } : { text: "", column },
  );
}

/** A template filled from `record`; `null` when a column it names is null. */
function fill(template: readonly Part[], record: Readonly<Record<string, JsonValue>>): string | null {
  const texts: string[] = [];
  for (const part of template) {
    if (part.column === null) {
      texts.push(part.text);
      continue;
    }
    const value = field(record, part.column);
    if (value === null) {
      return null;
    }
    texts.push(asText(value));
  }
  return texts.join("");
}

/** A checked template of variables (a file name) filled from `run`. */
export function fillVariables(template: string, run: MappingRun): string {
  return parts(template)
    .map((part) => (part.column === null ? part.text : asText(run.variable(part.column))))
    .join("");
}

/**
 * A value as a template or a table reads it: JSON's text, a whole number
 * without a fraction (as every language reads JSON), text as it is.
 */
export function asText(value: JsonValue): string {
  if (typeof value === "string") {
    return value;
  }
  if (typeof value === "number" && Number.isInteger(value)) {
    // As Python writes int(x): every digit, never an exponent.
    return BigInt(value).toString();
  }
  return JSON.stringify(value);
}

/**
 * `text` between quotes, as Python's `repr` writes it in the reasons of the
 * other library: single quotes, double ones when only they spare an escape.
 */
export function quoted(text: string): string {
  const escaped = text.replaceAll("\\", "\\\\");
  if (text.includes("'") && !text.includes('"')) {
    return `"${escaped}"`;
  }
  return `'${escaped.replaceAll("'", "\\'")}'`;
}

/**
 * The date `value` (`YYYY-MM-DD`) moved by `months`, kept within its month:
 * the 31st becomes the last day of a shorter month; `null` when it is no date.
 */
function addMonths(value: JsonValue, months: number): string | null {
  const match = typeof value === "string" ? DATE.exec(value) : null;
  if (match === null) {
    return null;
  }
  // The three groups always match; the defaults only satisfy the type, and fail the range below.
  const [year = 0, month = 0, day = 0] = match.slice(1).map(Number);
  if (year < 1 || month < 1 || month > 12 || day < 1 || day > daysIn(year, month)) {
    return null;
  }
  const index = year * 12 + month - 1 + months;
  const movedYear = Math.floor(index / 12);
  const movedMonth = index - movedYear * 12 + 1;
  if (movedYear < 1 || movedYear > LAST_YEAR) {
    return null;
  }
  const movedDay = Math.min(day, daysIn(movedYear, movedMonth));
  return `${pad(movedYear, 4)}-${pad(movedMonth, 2)}-${pad(movedDay, 2)}`;
}

function daysIn(year: number, month: number): number {
  if (month === 2) {
    const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
    return leap ? 29 : 28;
  }
  return [4, 6, 9, 11].includes(month) ? 30 : 31;
}

function pad(value: number, width: number): string {
  return String(value).padStart(width, "0");
}

/**
 * A rule of the action that refuses the element of a record: given its repeated
 * node and the values of its leaves and of the leaves of its nodes that are not
 * repeated, why, or `null`.
 */
export type Refuses = (node: MappingNode, values: readonly (readonly [MappingLeaf, JsonValue])[]) => string | null;
