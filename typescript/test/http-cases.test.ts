/** The cases every library for actions passes (`contract/http/cases.json`). */

import { expect, test } from "bun:test";

import {
  type Download,
  Egress,
  EgressError,
  HttpClient,
  HttpConnectionError,
  httpCredential,
  HttpError,
  httpHeaders,
  HttpRetries,
  httpUrl,
  InputError,
  Inputs,
  type JsonValue,
  Response,
  SecretError,
  SET_ELSEWHERE,
} from "../src/index.ts";
import { type HttpClock, SYSTEM_CLOCK } from "../src/http-retry.ts";
import { answering, Case, rejects, Server } from "./helpers.ts";

const CASES = Case.of("http");
const RETRY = CASES.get("retry");
const NOW = new Date(RETRY.get("now").text());
const URL = "https://api.example.com/";

const inputs = (values: Record<string, JsonValue>): Inputs => new Inputs(new Map(Object.entries(values)));
const texts = (given: Case): Record<string, string> =>
  Object.fromEntries(given.entries().map(([name, value]) => [name, new Case(value).text()]));
const named = (cases: Case): [string, Case][] => cases.list().map((one) => one.named());

/** What `run` throws. */
function thrown(run: () => unknown): unknown {
  try {
    run();
  } catch (e) {
    return e;
  }
  throw new Error("nothing thrown");
}

test("the cases are those of the version this library reads", () => {
  expect(CASES.get("version").value).toBe(1);
});

test.each(named(CASES.get("url")))("the query is added to the url: %s", (_name, one) => {
  expect(httpUrl(inputs({ url: one.get("url").value, query: one.get("query").value }))).toBe(one.get("asked").text());
});

test.each(named(CASES.get("headers").get("sent")))("the headers of the step are sent: %s", (_name, one) => {
  expect(httpHeaders(inputs({ headers: one.get("headers").value }))).toEqual(texts(one.get("sent")));
});

test("the headers set elsewhere are those of the contract", () => {
  expect(Object.fromEntries(SET_ELSEWHERE)).toEqual(texts(CASES.get("headers").get("set_elsewhere")));
});

test.each(Object.entries(texts(CASES.get("headers").get("set_elsewhere"))))(
  "%s is refused with what sets it",
  (name, reason) => {
    for (const written of [name, name.toUpperCase()]) {
      const refused = thrown(() => httpHeaders(inputs({ headers: { [written]: "x" } })));
      expect(refused).toEqual(new InputError(`headers.${written}: ${reason}`));
    }
  },
);

test("the header of auth_header is refused in headers", () => {
  const refused = thrown(() => httpHeaders(inputs({ headers: { "x-key": "x" }, auth_header: "X-Key" })));
  expect(refused).toEqual(new InputError("headers.x-key: auth_header sends it, with the secret TOKEN"));
});

test("an action refuses the headers its own inputs set", () => {
  const own = { "X-Signature": "sign_header sends it", "content-type": "use content_type" };
  for (const [name, reason] of Object.entries(own)) {
    const written = name.toLowerCase();
    const refused = thrown(() => httpHeaders(inputs({ headers: { [written]: "x" } }), own));
    expect(refused).toEqual(new InputError(`headers.${written}: ${reason}`));
  }
});

test.each(named(CASES.get("credential")))("the credential is the one auth asks for: %s", (_name, one) => {
  const given = (): unknown => httpCredential(inputs(Object.fromEntries(one.get("inputs").entries())), texts(one.get("secrets")));
  const error = one.get("error").value;
  if (error === null) {
    expect(given()).toEqual({
      headers: texts(one.get("headers")),
      toMask: one.get("to_mask").list().map((value) => value.text()),
    });
  } else {
    const refused = thrown(given);
    expect(refused).toBeInstanceOf(one.get("of").text() === "input" ? InputError : SecretError);
    expect(refused).toHaveProperty("message", error);
  }
});

/** Keeps each wait, in seconds; draws `share` of the upper bound it is given. */
function recordingClock(share = 0): HttpClock & { readonly waits: number[] } {
  const waits: number[] = [];
  return {
    waits,
    now: () => NOW,
    wait: (ms) => {
      waits.push(ms / 1000);
      return Promise.resolve();
    },
    draw: (upper) => upper * share,
  };
}

const answer = (status: number, headers: Record<string, string> = {}): Response =>
  new Response(status, new Map(Object.entries(headers)), new Uint8Array(), URL);

test.each(named(RETRY.get("cases")))("a request is sent again after a failure that may pass: %s", async (_name, one) => {
  const answers = one.get("answers").list();
  const clock = recordingClock(one.get("share").number());
  let attempts = 0;
  const attempt = (): Promise<Response> => {
    const next = answers[attempts++] ?? new Case(null);
    const { status, retry_after: after, lost } = Object.fromEntries(next.entries());
    if (typeof lost === "string") {
      return Promise.reject(new HttpConnectionError(lost));
    }
    return Promise.resolve(answer(Number(status), typeof after === "string" ? { "retry-after": after } : {}));
  };
  const retries = new HttpRetries({
    times: one.get("times").number(),
    longestWait: RETRY.get("longest_wait").number() * 1000,
    unsafe: one.get("unsafe").value === true,
    clock,
  });
  const sent = retries.send(one.get("method").text(), attempt);
  const error = one.get("error").value;
  if (error === null) {
    const last = await sent;
    expect([last.answer.status, last.attempts]).toEqual([one.get("status").number(), one.get("attempts").number()]);
  } else {
    const failed: unknown = await sent.catch((e: unknown) => e);
    expect(failed).toBeInstanceOf(HttpError);
    expect(failed).toHaveProperty("message", error);
  }
  expect(attempts).toBe(one.get("attempts").number());
  const waits = one.get("waits").value;
  if (waits !== null) {
    expect(clock.waits).toEqual(one.get("waits").list().map((wait) => wait.number()));
  }
});

test.each([new EgressError("10.0.0.5, not a public address"), new HttpError("certificate verify failed")])(
  "another failure is never tried again: %p",
  async (refusal) => {
    let attempts = 0;
    const retries = new HttpRetries({ times: 2, longestWait: 30_000, clock: recordingClock() });
    const failed: unknown = await retries
      .send("GET", () => {
        attempts++;
        return Promise.reject(refusal);
      })
      .catch((e: unknown) => e);
    expect([failed, attempts]).toEqual([refusal, 1]);
  },
);

test("a download is tried again as a response is", async () => {
  const download = (status: number, headers: Record<string, string> = {}): Download => ({
    status,
    headers: new Map(Object.entries(headers)),
    url: URL,
    saved: undefined,
  });
  const left = [download(503, { "retry-after": "2" })];
  const clock = recordingClock();
  const retries = new HttpRetries({ times: 1, longestWait: 30_000, clock });
  const last = await retries.send("GET", () => Promise.resolve(left.shift() ?? download(200)));
  expect([last.answer.status, last.attempts, clock.waits]).toEqual([200, 2, [2]]);
});

test("a wait over the longest by less than a second is written over it", async () => {
  const clock = { ...recordingClock(), now: () => new Date("2026-12-09T10:00:00.500Z") };
  const retries = new HttpRetries({ times: 1, longestWait: 30_000, clock });
  const refused = retries.send("GET", () => Promise.resolve(answer(503, { "retry-after": "Wed, 09 Dec 2026 10:00:31 GMT" })));
  await rejects(refused, /^the server asks to wait 31 s, over the timeout of 30 s$/);
});

test("the clock of the system waits and draws within its bounds", async () => {
  const before = performance.now();
  await SYSTEM_CLOCK.wait(10);
  expect(performance.now() - before).toBeGreaterThanOrEqual(9);
  expect(Math.abs(SYSTEM_CLOCK.now().getTime() - Date.now())).toBeLessThan(1000);
  for (let i = 0; i < 100; i++) {
    const drawn = SYSTEM_CLOCK.draw(0.001);
    expect(drawn >= 0 && drawn <= 0.001).toBe(true);
  }
});

const CLIENT = CASES.get("client");
/** A client that fails the test when it resolves a name. */
const unresolved = new HttpClient(Egress.Any, { resolve: (host) => Promise.reject(new Error(`${host} is resolved`)) });
const rows = (name: string): [string][] => CLIENT.get(name).list().map((one) => [one.text()]);

test.each(rows("names_refused"))("a name that is not one of a header is refused before the send: %j", async (name) => {
  const refused: unknown = await unresolved.get("https://a.test/s3cr3t", { [name]: "x" }).catch((e: unknown) => e);
  expect(refused).toEqual(new HttpError(`https://a.test: ${JSON.stringify(name)} is not the name of a header`));
});

test.each(rows("values_refused"))("a value out of printable ASCII is refused without being shown: %j", async (value) => {
  const refused: unknown = await unresolved.get("https://a.test/s3cr3t", { "X-Key": value }).catch((e: unknown) => e);
  expect(refused).toEqual(new HttpError("https://a.test: the header X-Key: a value holds printable ASCII characters only"));
});

test("the other names and values are sent as they are", async () => {
  const server = await Server.start();
  try {
    for (const [name] of rows("names_sent")) {
      for (const [value] of rows("values_sent")) {
        await new HttpClient(Egress.Any).get(server.url("/"), { [name]: value });
        expect(server.seen.at(-1)?.headers[name.toLowerCase()]).toBe(value);
      }
    }
  } finally {
    await server.stop();
  }
});

test.each(named(CLIENT.get("targets")))(
  "a URL out of ASCII is encoded: %s",
  async (_name, one) => {
    const server = await Server.start();
    try {
      await new HttpClient(Egress.Any).get(server.url(one.get("path").text()));
      expect(server.seen.at(-1)?.path).toBe(one.get("asked").text());
    } finally {
      await server.stop();
    }
  },
);

test.each(rows("paths_refused"))("a URL with a control character is refused without it: %j", async (path) => {
  const server = await Server.start();
  try {
    const refused: unknown = await new HttpClient(Egress.Any).get(server.url(path)).catch((e: unknown) => e);
    expect(refused).toEqual(new HttpError(`GET ${new globalThis.URL(server.url("/")).origin}: the URL holds a control character`));
    expect(server.seen).toEqual([]);
  } finally {
    await server.stop();
  }
});

test.each(CLIENT.get("locations_refused").list().map((one) => one.text()))("a redirect that gives no single URL is refused: %j", async (locations) => {
  const head = Buffer.from(`HTTP/1.1 302 Found\r\n${locations}\r\nContent-Length: 0\r\n\r\n`, "latin1");
  await answering(head, async (url) => {
    await rejects(new HttpClient(Egress.Any).get(url), new HttpError(`${new globalThis.URL(url).origin}: the redirect gives no single URL`));
  });
});

test("a tab in a redirect is left out as the URL standard does", async () => {
  const server = await Server.start();
  try {
    server.routes.set("/ab", [200, {}, "there"]);
    const head = `HTTP/1.1 302 Found\r\nLocation: ${server.url("/a")}\tb\r\nContent-Length: 0\r\n\r\n`;
    await answering(head, async (url) => {
      expect(Buffer.from((await new HttpClient(Egress.Any).get(url)).body).toString()).toBe("there");
    });
  } finally {
    await server.stop();
  }
});

test.each(named(CLIENT.get("redirects")))("a redirect goes where the URL standard says: %s", async (_name, one) => {
  const server = await Server.start();
  try {
    const address = new globalThis.URL(server.url("/")).host;
    server.routes.set("/start", [302, { location: one.get("location").text().replace("{address}", address) }, ""]);
    await new HttpClient(Egress.Any).get(server.url("/start"));
    expect(server.seen.at(-1)?.path).toBe(one.get("asked").text());
  } finally {
    await server.stop();
  }
});

test("an empty Location beside another is left out", async () => {
  const server = await Server.start();
  try {
    server.routes.set("/ab", [200, {}, "there"]);
    const head = `HTTP/1.1 302 Found\r\nLocation: ${server.url("/ab")}\r\nLocation: \r\nContent-Length: 0\r\n\r\n`;
    await answering(head, async (url) => {
      expect(Buffer.from((await new HttpClient(Egress.Any).get(url)).body).toString()).toBe("there");
    });
  } finally {
    await server.stop();
  }
});

test("a redirect with an empty Location alone is the answer", async () => {
  await answering("HTTP/1.1 302 Found\r\nLocation: \r\nContent-Length: 0\r\n\r\n", async (url) => {
    expect((await new HttpClient(Egress.Any, { maxRedirects: 1 }).get(url)).status).toBe(302);
  });
});
