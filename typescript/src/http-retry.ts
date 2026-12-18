/** The attempts of a request: again after a status or a lost connection that may pass. */

import { HttpConnectionError, HttpError } from "./errors.ts";

/** The statuses tried again. */
const AGAIN: ReadonlySet<number> = new Set([429, 502, 503, 504]);

// In milliseconds: the delay before the first attempt again, doubled at each one, up to the most.
const FIRST_DELAY = 1000;
const MAX_DELAY = 30_000;

// POST and PATCH are not idempotent (RFC 9110, 9.2.2): sent twice, they may act twice.
const UNSAFE: ReadonlySet<string> = new Set(["POST", "PATCH"]);

/** The longest wait written in seconds, over 31 years. */
const MOST_SECONDS = 999_999_999;

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
// IMF-fixdate, also at +0000 and -0000 as mail writes GMT; then RFC 850, then asctime.
const HTTP_DATES = [
  /^[A-Z][a-z]{2}, (?<day>\d{2}) (?<month>[A-Z][a-z]{2}) (?<year>\d{4}) (?<time>\d{2}:\d{2}:\d{2}) (?:GMT|[+-]0000)$/,
  /^[A-Z][a-z]{5,8}, (?<day>\d{2})-(?<month>[A-Z][a-z]{2})-(?<year>\d{2}) (?<time>\d{2}:\d{2}:\d{2}) GMT$/,
  /^[A-Z][a-z]{2} (?<month>[A-Z][a-z]{2}) (?<day>[ \d]\d) (?<time>\d{2}:\d{2}:\d{2}) (?<year>\d{4})$/,
];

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
        `the server asks to wait ${seconds(asked)} s, over the timeout of ${String(Math.floor(this.options.longestWait / 1000))} s`,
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
  // OWS of RFC 9110, 5.6.3: a space or a tab.
  const value = answer.headers.get("retry-after")?.replace(/^[ \t]+|[ \t]+$/g, "") ?? "";
  if (/^\d+$/.test(value)) {
    return Number(value) * 1000;
  }
  const at = httpDate(value, now);
  return at === undefined ? undefined : Math.max(at - now.getTime(), 0);
}

/** An HTTP date in one of its three forms (RFC 9110, 5.6.7), always in GMT. */
function httpDate(text: string, now: Date): number | undefined {
  const found = HTTP_DATES.map((form) => form.exec(text)?.groups).find((groups) => groups !== undefined);
  if (found === undefined) {
    return undefined;
  }
  const { day = "", month = "", time = "", year: written = "" } = found;
  let year = Number(written);
  if (written === "0000") {
    // No year 0 in the calendar of RFC 9110.
    return undefined;
  }
  if (written.length === 2) {
    // Over 50 years ahead, the year is the last one that ends with these digits.
    const current = now.getUTCFullYear();
    year += Math.floor(current / 100) * 100;
    year -= year > current + 50 ? 100 : 0;
  }
  const digits = (value: number, length: number): string => String(value).padStart(length, "0");
  const date = `${digits(year, 4)}-${digits(MONTHS.indexOf(month) + 1, 2)}-${day.replace(" ", "0")}T${time}.000Z`;
  const at = Date.parse(date);
  // Date.parse moves a day the month does not have to the next month.
  return !Number.isNaN(at) && new Date(at).toISOString() === date ? at : undefined;
}

/** `ms` in whole seconds. */
function seconds(ms: number): string {
  const whole = Math.ceil(ms / 1000);
  return whole <= MOST_SECONDS ? String(whole) : `over ${String(MOST_SECONDS)}`;
}
