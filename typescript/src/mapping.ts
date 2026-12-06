/**
 * The mapping of records to a document: one tree, the tree of the document,
 * whose nodes name the streams and columns its values come from. The same
 * format in every library for actions; it knows nothing of the target format.
 */

import { isObject, type JsonValue } from "./json.ts";
import { Check, LATER, TOP } from "./mapping-check.ts";
import {
  type Constant,
  DocumentMappingError,
  MappingNode,
  MappingProblem,
  MappingRun,
  type RunTime,
} from "./mapping-tree.ts";
import { Resolution, type ResolveOptions } from "./resolution.ts";

/** What a mapping is checked against. */
export interface MappingContext {
  /** The columns of each stream the step consumes, from its `schema.json`. */
  readonly columns: Readonly<Record<string, readonly string[]>>;
  /** The variables the flow gives, by name. */
  readonly variables: Readonly<Record<string, Constant>>;
  /** The IANA time zone of `run_date` and `run_started_at` (`Europe/Paris`); `null` without one. */
  readonly timezone: string | null;
}

/** A mapping, read once and checked against the streams it reads. */
export class DocumentMapping {
  private constructor(
    /** The variables the flow gives, by name. */
    readonly variables: Readonly<Record<string, Constant>>,
    /** The time zone of `run_date` and `run_started_at`. */
    readonly timezone: string | null,
    /** The document: a node without a name, whose children are the keys of `document` (XML wants one, its root). */
    readonly document: MappingNode,
    /** `files.split_by`: the stream split and its column; `null` without one. */
    readonly splitBy: readonly [string, string] | null,
    /** `files.name`, a template of the variables; `null` without one. */
    readonly fileName: string | null,
  ) {}

  /**
   * Reads `value`, a mapping already decoded, against the columns of each
   * stream the step consumes and the variables the flow gives.
   */
  static parse(value: JsonValue, context: MappingContext): DocumentMapping {
    if (context.timezone !== null) {
      // An unknown zone fails here, before any record is read.
      new Intl.DateTimeFormat("en", { timeZone: context.timezone });
    }
    if (!isObject(value)) {
      throw new DocumentMappingError([new MappingProblem("", "version")]);
    }
    const files = value["files"];
    const splitBy = isObject(files ?? null) ? (files as Record<string, JsonValue>)["split_by"] : undefined;
    const split = isObject(splitBy ?? null) ? (splitBy as Record<string, JsonValue>)["from"] : undefined;
    const splitColumn = isObject(splitBy ?? null) ? (splitBy as Record<string, JsonValue>)["column"] : undefined;
    const names = new Set(Object.keys(context.variables));
    if (splitBy !== undefined) {
      names.add("split");
    }
    const check = new Check(
      new Map(Object.entries(context.columns).map(([stream, columns]) => [stream, new Set(columns)])),
      names,
      context.timezone,
      typeof split === "string" ? split : null,
    );
    for (const [key, item] of Object.entries(value)) {
      if (LATER.has(key)) {
        check.add(key, "reserved");
      } else if (!TOP.has(key)) {
        check.add(key, "unknown_key");
      } else if (key === "version" && item !== 1) {
        check.add(key, "version");
      } else if (key === "files") {
        check.files(item);
      }
    }
    if (!Object.hasOwn(value, "version")) {
      check.add("version", "version");
    }
    const document = value["document"];
    check.document(document);
    if (check.found.length > 0) {
      throw new DocumentMappingError(check.found);
    }
    const name = isObject(files ?? null) ? (files as Record<string, JsonValue>)["name"] : undefined;
    return new DocumentMapping(
      { ...context.variables },
      context.timezone,
      check.build("", [], document as Record<string, JsonValue>),
      typeof split === "string" && typeof splitColumn === "string" ? [split, splitColumn] : null,
      typeof name === "string" ? name : null,
    );
  }

  /**
   * Level 3: the records of the run, kept in a database in `options.workdir`
   * until `close()`, resolved into files and rejections.
   */
  resolve(options: ResolveOptions): Resolution {
    return new Resolution(this, options);
  }

  /** The run of one file: when the run started, and its split value. */
  run(startedAt: Date, split: string | null): MappingRun {
    return new MappingRun(this.timezone === null ? null : runTime(startedAt, this.timezone), split, this.variables);
  }
}

/** The time `at` in `timezone`, as `run_date` and `run_started_at` write it. */
function runTime(at: Date, timezone: string): RunTime {
  const parts = new Map(
    new Intl.DateTimeFormat("en-US", {
      timeZone: timezone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
      timeZoneName: "longOffset",
    })
      .formatToParts(at)
      .map((part) => [part.type, part.value]),
  );
  const part = (type: Intl.DateTimeFormatPartTypes): string => parts.get(type) ?? "";
  const date = `${part("year").padStart(4, "0")}-${part("month")}-${part("day")}`;
  // `GMT+01:00`, or `GMT` alone when the offset is zero.
  const offset = part("timeZoneName").replace("GMT", "") || "+00:00";
  return { date, startedAt: `${date}T${part("hour")}:${part("minute")}:${part("second")}${offset}` };
}
