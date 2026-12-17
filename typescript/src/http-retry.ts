/** The attempts of a request: again after a status or a lost connection that may pass. */

import { HttpConnectionError, HttpError } from "./errors.ts";

/** The statuses tried again. */
const AGAIN: ReadonlySet<number> = new Set([429, 502, 503, 504]);

// In milliseconds: the delay before the first attempt again, doubled at each one, up to the most.
const FIRST_DELAY = 1000;
const MAX_DELAY = 30_000;

// POST and PATCH are not idempotent (RFC 9110, 9.2.2): sent twice, they may act twice.
const UNSAFE: ReadonlySet<string> = new Set(["POST", "PATCH"]);

/** An HTTP date in GMT (RFC 9110, 5.6.7). */
const HTTP_DATE = /^[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} (?:GMT|-0000)$/;

/** The time between two attempts, in milliseconds: tests give one that does not wait. */
export interface HttpClock {
  wait(ms: number): Promise<void>;
  now(): Date;
  /** A number between 0 and `upper`, at random. */
  draw(upper: number): number;
}

export const SYSTEM_CLOCK: HttpClock = {
  wait: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  now: () => new Date(),
  // Jitter, not a secret.
  draw: (upper) => Math.random() * upper,
};

/** What an attempt gives: a `Response` or a `Download`. */
export interface Answered {
  readonly status: number;
  readonly headers: ReadonlyMap<string, string>;
}

/** The answer of the last attempt, and how many were made. */
export interface HttpAttempts<A extends Answered> {
  readonly answer: A;
  readonly attempts: number;
}

export interface HttpRetriesOptions {
  /** The attempts after the first. */
  readonly times: number;
  /** In milliseconds: the step fails when `Retry-After` asks for more. */
  readonly longestWait: number;
  /** Also sends POST and PATCH again. */
  readonly unsafe?: boolean;
  readonly clock?: HttpClock;
}

/** Sends a request again after 429, 502, 503, 504 or a lost connection. */
export class HttpRetries {
  private readonly clock: HttpClock;

  constructor(private readonly options: HttpRetriesOptions) {
    this.clock = options.clock ?? SYSTEM_CLOCK;
  }

  /** The last answer of `attempt`, which sends a request of `method` once. */
  async send<A extends Answered>(method: string, attempt: () => Promise<A>): Promise<HttpAttempts<A>> {
    const times = UNSAFE.has(method.toUpperCase()) && this.options.unsafe !== true ? 0 : this.options.times;
    for (let again = 0; ; again++) {
      const outcome = await outcomeOf(attempt);
      const lost = outcome instanceof HttpConnectionError;
      if (again >= times || (!lost && !AGAIN.has(outcome.status))) {
        if (lost) {
          throw outcome;
        }
        return { answer: outcome, attempts: again + 1 };
      }
      await this.clock.wait(this.delay(again, lost ? undefined : retryAfter(outcome, this.clock.now())));
    }
  }

  /** The wait the server `asked` for, else half of the doubled delay plus a draw up to the other half. */
  private delay(again: number, asked: number | undefined): number {
    if (asked === undefined) {
      const half = Math.min(FIRST_DELAY * 2 ** again, MAX_DELAY) / 2;
      return half + this.clock.draw(half);
    }
    if (asked > this.options.longestWait) {
      throw new HttpError(
        `the server asks to wait ${seconds(asked)} s, over the timeout of ${seconds(this.options.longestWait)} s`,
      );
    }
    return asked;
  }
}

/** The answer of one attempt, or the broken connection that may pass. */
async function outcomeOf<A>(attempt: () => Promise<A>): Promise<A | HttpConnectionError> {
  try {
    return await attempt();
  } catch (e) {
    if (e instanceof HttpConnectionError) {
      return e;
    }
    throw e;
  }
}

/** The milliseconds Retry-After asks for (RFC 9110, 10.2.3); undefined without a valid one. */
function retryAfter(answer: Answered, now: Date): number | undefined {
  const value = answer.headers.get("retry-after")?.trim() ?? "";
  if (/^\d+$/.test(value)) {
    return Number(value) * 1000;
  }
  const at = HTTP_DATE.test(value) ? Date.parse(value) : NaN;
  return Number.isNaN(at) ? undefined : Math.max(at - now.getTime(), 0);
}

/** `ms` in seconds, as the other libraries write them. */
function seconds(ms: number): string {
  return ms === Infinity ? "inf" : String(Number((ms / 1000).toPrecision(6)));
}
