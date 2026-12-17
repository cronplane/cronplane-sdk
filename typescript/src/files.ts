/** The files of a step: written whole, at once. */

import { randomUUID } from "node:crypto";
import { closeSync, openSync, renameSync, rmSync, writeFileSync, writeSync } from "node:fs";
import { basename, dirname, join } from "node:path";

import { ActionError } from "./errors.ts";

/**
 * Writes `data` to `file` through a temporary file of its directory, renamed
 * over it: a reader never sees half of it.
 */
export function replace(file: string, data: Uint8Array): void {
  const tmp = join(dirname(file), `.${basename(file)}.${String(process.pid)}.tmp`);
  // eslint-disable-next-line security/detect-non-literal-fs-filename -- beside the path Cronplane gives
  writeFileSync(tmp, data, { flag: "wx" });
  // eslint-disable-next-line security/detect-non-literal-fs-filename -- the path Cronplane gives
  renameSync(tmp, file);
}

/** Whether `e` is the error of a file that does not exist. */
export function isMissing(e: unknown): boolean {
  return e instanceof Error && "code" in e && e.code === "ENOENT";
}

/**
 * A file written as it arrives, that takes the place of another once whole, or
 * leaves nothing. A refusal of the disk is an `ActionError`.
 */
export class WholeFile {
  private readonly part: string;
  private readonly fd: number;
  private open = true;

  constructor(private readonly to: string) {
    this.part = join(dirname(to), `.${basename(to)}.${randomUUID()}.tmp`);
    // eslint-disable-next-line security/detect-non-literal-fs-filename -- beside the path the action gives
    this.fd = this.onDisk(() => openSync(this.part, "wx"));
  }

  write(block: Uint8Array): void {
    this.onDisk(() => {
      for (let written = 0; written < block.length; ) {
        written += writeSync(this.fd, block, written);
      }
    });
  }

  /** Puts the file in its place. */
  place(): void {
    this.onDisk(() => {
      this.close();
      // eslint-disable-next-line security/detect-non-literal-fs-filename -- the path the action gives
      renameSync(this.part, this.to);
    });
  }

  /** Leaves no file; nothing after `place`. */
  discard(): void {
    this.close();
    rmSync(this.part, { force: true });
  }

  private close(): void {
    if (this.open) {
      this.open = false;
      closeSync(this.fd);
    }
  }

  private onDisk<T>(run: () => T): T {
    try {
      return run();
    } catch (e) {
      throw new ActionError(`${this.to}: cannot be written: ${e instanceof Error ? e.message : String(e)}`, { cause: e });
    }
  }
}
