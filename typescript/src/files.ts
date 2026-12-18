/** The files of a step: written whole, at once. */

import { randomUUID } from "node:crypto";
import { closeSync, fchmodSync, openSync, renameSync, rmSync, writeFileSync, writeSync } from "node:fs";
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
    // Not the name of the file: with more characters, it may be too long.
    this.part = join(dirname(to), `.download-${randomUUID()}.tmp`);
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
      // The next steps read it, whatever their user.
      fchmodSync(this.fd, 0o644);
      this.close();
      // eslint-disable-next-line security/detect-non-literal-fs-filename -- the path the action gives
      renameSync(this.part, this.to);
    });
  }

  /** Leaves no file; nothing after `place`. A file that stays does not hide the error before it. */
  discard(): void {
    try {
      this.close();
      rmSync(this.part, { force: true });
    } catch {
      // The caller has the error to give.
    }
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
