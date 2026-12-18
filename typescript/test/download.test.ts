/** A response written to a file as it arrives. */

import { afterEach, beforeEach, expect, test } from "bun:test";
import { chmodSync, mkdirSync, readdirSync, readFileSync, readlinkSync, statSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { gzipSync } from "node:zlib";

import { ActionError, AllowedHosts, Egress, EgressError, HttpClient, HttpConnectionError, HttpError } from "../src/index.ts";
import { answering, directory, ok, rejects, Server, TELLS_FAILURES } from "./helpers.ts";

// FIPS 180-2, appendices B.1 and C.1.
const ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
const ABC_SHA512 =
  "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a" +
  "2192992a274fc1a836ba3c23a3feebbd454d4423643ce80e2a9ac94fa54ca49f";

let server: Server;
let folder: string;
beforeEach(async () => {
  server = await Server.start();
  folder = directory();
});
afterEach(() => server.stop());

const client = new HttpClient(Egress.Any);
const file = (name = "f"): string => join(folder, name);
/** Every file of the folder, temporary ones included. */
const files = (): string[] => readdirSync(folder).sort();

test("a response is written to the file byte for byte", async () => {
  server.routes.set("/data.csv", [200, {}, "a,b\n1,2\n"]);
  await client.download(server.url("/data.csv"), file(), { maxSize: 100 });
  expect(readFileSync(file(), "utf8")).toBe("a,b\n1,2\n");
});

test("a download tells its status, headers, URL, size and SHA-256", async () => {
  server.routes.set("/start", [302, { location: "/data.csv" }, ""]);
  server.routes.set("/data.csv", [200, { "x-id": "7" }, "abc"]);
  const done = await client.download(server.url("/start"), file(), { maxSize: 100 });
  expect([done.status, done.headers.get("x-id"), done.url]).toEqual([200, "7", server.url("/data.csv")]);
  expect(done.saved).toEqual({ size: 3, sha256: ABC_SHA256, sha512: undefined });
});

test("a download gives its SHA-512 when asked", async () => {
  server.routes.set("/abc", [200, {}, "abc"]);
  const done = await client.download(server.url("/abc"), file(), { maxSize: 100, sha512: true });
  expect(done.saved).toEqual({ size: 3, sha256: ABC_SHA256, sha512: ABC_SHA512 });
});

test("a download is on the disk as it arrives, not held until its end", async () => {
  const sent = 1 << 20;
  const start = Buffer.concat([Buffer.from(ok(2 * sent)), Buffer.alloc(sent)]);
  const quick = new HttpClient(Egress.Any, { timeout: 500 });
  await answering(
    start,
    async (url) => {
      const downloaded = quick.download(url, file(), { maxSize: 2 * sent });
      const seen = (async () => {
        for (;;) {
          const part = files()[0];
          // Bun 1.2 may keep bytes it received until others come: not all of `sent` is there.
          if (part !== undefined && statSync(file(part)).size > 0) return part;
          await Bun.sleep(1);
        }
      })();
      expect(await Promise.race([seen, downloaded])).toStartWith(".");
      await rejects(downloaded, HttpConnectionError);
    },
    { silent: true },
  );
  expect(files()).toEqual([]);
});

test("a download takes its maximum size and not a byte more", async () => {
  // No length announced: only the bytes tell the size.
  const head = "HTTP/1.1 200 OK\r\n\r\n";
  await answering(`${head}0123456789`, (url) => client.download(url, file("most"), { maxSize: 10 }));
  await answering(`${head}0123456789A`, async (url) => {
    const over = client.download(url, file("over"), { maxSize: 10 });
    await rejects(over, new HttpError(`${new URL(url).origin}: the download is over 10 bytes`));
  });
  expect(files()).toEqual(["most"]);
  expect(readFileSync(file("most"), "utf8")).toBe("0123456789");
});

test("a download over its maximum size leaves the server in the middle of a long answer", async () => {
  // The server is still writing when the client goes: its socket gets an error.
  const long = Buffer.concat([Buffer.from("HTTP/1.1 200 OK\r\n\r\n"), Buffer.alloc(8 << 20)]);
  await answering(long, async (url, closed) => {
    await rejects(client.download(url, file(), { maxSize: 10 }), /the download is over 10 bytes/);
    // Bun 1.2 and 1.3 leave the connection of a failed download open: the server never sees it close.
    if (Bun.semver.order(Bun.version, "1.4.0") >= 0) {
      await closed;
    }
  });
  expect(files()).toEqual([]);
});

test("a download announced over its maximum size fails before its body", async () => {
  // The server sends no body and keeps the connection open: reading it would time out.
  const quick = new HttpClient(Egress.Any, { timeout: 500 });
  await answering(
    ok(11),
    (url) => rejects(quick.download(url, file(), { maxSize: 10 }), /the download is over 10 bytes/),
    { silent: true },
  );
  expect(files()).toEqual([]);
});

test.each([202, 206, 404])("an answer %p gives its status and headers without a file", async (status) => {
  server.routes.set("/f", [status, { "retry-after": "3" }, "not the file"]);
  const done = await client.download(server.url("/f"), file(), { maxSize: 100 });
  expect([done.status, done.headers.get("retry-after"), done.saved]).toEqual([status, "3", undefined]);
  expect(files()).toEqual([]);
});

test("the body of another answer is left unread", async () => {
  // The server never ends its body: reading it would time out.
  const quick = new HttpClient(Egress.Any, { timeout: 500 });
  const head = "HTTP/1.1 404 Not Found\r\nContent-Length: 10\r\n\r\nabc";
  const done = await answering(head, (url) => quick.download(url, file(), { maxSize: 5 }), { silent: true });
  expect(done.status).toBe(404);
});

test("a file already there is replaced by a whole download only", async () => {
  writeFileSync(file(), "before");
  await answering(`${ok(10)}abc`, (url) => rejects(client.download(url, file(), { maxSize: 10 }), HttpConnectionError));
  expect([readFileSync(file(), "utf8"), files()]).toEqual(["before", ["f"]]);
  server.routes.set("/abc", [200, {}, "abc"]);
  await client.download(server.url("/abc"), file(), { maxSize: 10 });
  expect([readFileSync(file(), "utf8"), files()]).toEqual(["abc", ["f"]]);
});

test("a download the disk refuses is no failure of the connection", async () => {
  server.routes.set("/f", [200, {}, "abc"]);
  mkdirSync(file("folder"));
  for (const to of [file("none/f"), file("folder")]) {
    const failure = await client.download(server.url("/f"), to, { maxSize: 10 }).catch((e: unknown) => e);
    expect(failure).toBeInstanceOf(ActionError);
    expect(failure).not.toBeInstanceOf(HttpError);
    expect(String(failure)).toStartWith(`ActionError: ${to}: cannot be written: `);
    expect(failure).toHaveProperty("cause.code");
  }
  expect(files()).toEqual(["folder"]);
});

test("an empty body is an empty file", async () => {
  server.routes.set("/empty", [200, {}, ""]);
  const done = await client.download(server.url("/empty"), file(), { maxSize: 100 });
  expect([done.saved?.size, readFileSync(file()).length]).toEqual([0, 0]);
});

test("a compressed body is written as received", async () => {
  // Servers announce gzip for a .tar.gz: decompressed, it would not match its checksum.
  const packed = gzipSync("abc");
  const head = `HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: ${String(packed.length)}\r\n\r\n`;
  await answering(Buffer.concat([Buffer.from(head), packed]), (url) => client.download(url, file(), { maxSize: 100 }));
  expect(readFileSync(file())).toEqual(packed);
});

test("a download redirected out of the allowed hosts is refused", async () => {
  server.routes.set("/start", [302, { location: `http://localhost:${String(server.port)}/f` }, ""]);
  const bound = new HttpClient(Egress.Any, { allowed: AllowedHosts.parse("127.0.0.1") });
  await rejects(bound.download(server.url("/start"), file(), { maxSize: 100 }), EgressError);
  expect(server.seen.map((seen) => seen.path)).toEqual(["/start"]);
});

test("no failure of a download shows the path or the query", async () => {
  for (const answer of ["HTTP/1.1 200 OK\r\n\r\n0123456789A", ok(11), `${ok(10)}abc`]) {
    await answering(answer, async (url) => {
      const failure = await client.download(`${url}s3cr3t?sig=s3cr3t`, file(), { maxSize: 10 }).catch((e: unknown) => e);
      expect(failure).toBeInstanceOf(HttpError);
      expect(String(failure)).not.toContain("s3cr3t");
    });
  }
});

test("a download closes its file, whole or not", async () => {
  const open = (): number => readdirSync("/proc/self/fd").filter((fd) => linkOf(fd).startsWith(folder)).length;
  server.routes.set("/abc", [200, {}, "abc"]);
  await client.download(server.url("/abc"), file(), { maxSize: 3 });
  // No length announced: the file is open when its size goes over.
  await answering("HTTP/1.1 200 OK\r\n\r\nabc", (url) => rejects(client.download(url, file(), { maxSize: 2 }), HttpError));
  expect(open()).toBe(0);
});

/** Answers after which the server keeps the connection open, for a download of 5 bytes at most. */
const KEPT_OPEN: [string, string][] = [
  ["left unread", "HTTP/1.1 404 Not Found\r\nContent-Length: 10\r\n\r\nabc"],
  ["announced over the maximum", ok(10)],
  ["over the maximum", "HTTP/1.1 200 OK\r\n\r\n0123456789"],
  ["silent", `${ok(5)}abc`],
];

test.each(KEPT_OPEN)("a download ends its connection: %s", async (_name, answer) => {
  const quick = new HttpClient(Egress.Any, { timeout: 200 });
  await answering(
    answer,
    async (url, closed) => {
      await quick.download(url, file(), { maxSize: 5 }).catch(() => undefined);
      await closed;
    },
    { silent: true },
  );
});

test.each([["whole", `${ok(3)}abc`], ...KEPT_OPEN.slice(0, 3)])("a step ends with its download: %s", async (_name, answer) => {
  const script = `
    import { Egress, HttpClient } from ${JSON.stringify(join(import.meta.dir, "../src/index.ts"))};
    const [url, to] = process.argv.slice(-2);
    await new HttpClient(Egress.Any, { timeout: 60_000 }).download(url, to, { maxSize: 5 }).catch(() => undefined);
  `;
  await answering(
    answer,
    async (url) => {
      // Killed after 3 s: a timer left behind would keep it alive.
      const step = Bun.spawn([process.execPath, "-e", script, url, file()], { timeout: 3000, stderr: "inherit" });
      expect(await step.exited).toBe(0);
    },
    { silent: true },
  );
});

/** The file an open descriptor of this process leads to. */
function linkOf(fd: string): string {
  try {
    return readlinkSync(`/proc/self/fd/${fd}`);
  } catch {
    return "";
  }
}

test.each(["HTTP/1.1 200 OK\r\n", "HTTP/1.1 200 OK\r\nDate: x\r\nConte", "HTTP/1.1 200 OK\r\nA: b\r\n"])(
  "an answer cut in its headers is no empty file: %j",
  async (head) => {
    writeFileSync(file(), "before");
    await answering(head, (url) => rejects(client.download(url, file(), { maxSize: 10 }), HttpConnectionError));
    expect([files(), readFileSync(file(), "utf8")]).toEqual([["f"], "before"]);
  },
);

test("a download is read by the next steps, whatever their user", async () => {
  server.routes.set("/abc", [200, {}, "abc"]);
  const before = process.umask(0o077);
  try {
    await client.download(server.url("/abc"), file(), { maxSize: 10 });
  } finally {
    process.umask(before);
  }
  expect(statSync(file()).mode & 0o777).toBe(0o644);
});

test("a name of the longest length is written", async () => {
  server.routes.set("/abc", [200, {}, "abc"]);
  await client.download(server.url("/abc"), file("a".repeat(255)), { maxSize: 10 });
  expect(files()).toEqual(["a".repeat(255)]);
});

test("a temporary file that stays does not hide the lost connection", async () => {
  const impatient = new HttpClient(Egress.Any, { timeout: 300 });
  await answering(
    `${ok(10)}abc`,
    async (url) => {
      const lost = rejects(impatient.download(url, file(), { maxSize: 10 }), HttpConnectionError);
      while (files().length === 0) await Bun.sleep(1);
      chmodSync(folder, 0o500);
      try {
        await lost;
      } finally {
        chmodSync(folder, 0o700);
      }
    },
    { silent: true },
  );
});

test("a HEAD ends after its headers, whatever length it gives", async () => {
  await answering("HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n", async (url) => {
    const response = await new HttpClient(Egress.Any, { timeout: 2000 }).request("HEAD", url);
    expect([response.status, response.body.length]).toEqual([200, 0]);
  });
});

test("a head of bare line feeds is whole, or refused by the parser of Bun 1.4", async () => {
  // RFC 9112, 2.2: a recipient may read a lone LF as the end of a line.
  await answering("HTTP/1.1 200 OK\nContent-Length: 2\n\nok", async (url) => {
    const read = client.get(url).then((response) => Buffer.from(response.body).toString());
    if (TELLS_FAILURES) {
      await rejects(read, HttpError);
    } else {
      expect(await read).toBe("ok");
    }
  });
});
