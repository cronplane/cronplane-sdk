/** The HTTP client and its guard against SSRF on a shared worker. */

import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { createServer as createTcpServer, type Server as NetServer, type Socket } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createServer as createTlsServer, type TLSSocket } from "node:tls";

import {
  ActionError,
  AllowedHosts,
  Egress,
  EgressError,
  HttpClient,
  HttpConnectionError,
  HttpError,
  isPublic,
  Response,
} from "../src/index.ts";
import { followRedirect, isConnectionFailure, lookupOf, systemResolve } from "../src/http.ts";
import { directory, rejects, resolver, Server, toLocal } from "./helpers.ts";

/** Bun 1.2 and 1.3 give a few failures the code of another: the README says which. */
const OLDER_BUN = Bun.semver.order(Bun.version, "1.4.0") < 0;
/** Bun 1.2 checks the certificate of a server reached by name against its address. */
const BUN_1_2 = Bun.semver.satisfies(Bun.version, "1.2.x");

/** A path and a query that carry a secret, as the URL of a webhook does. */
const SECRET_PATH = "/hooks/s3cr3t?sig=s3cr3t";

/** The message of the `HttpError` that `request` fails with. */
async function failure(request: Promise<unknown> | (() => unknown)): Promise<string> {
  try {
    await (typeof request === "function" ? request() : request);
  } catch (e) {
    if (e instanceof HttpError) {
      return e.message;
    }
    throw e;
  }
  throw new Error("no HttpError");
}

describe("public addresses", () => {
  test.each([
    "10.1.2.3",
    "172.16.0.1",
    "192.168.1.1",
    "127.0.0.1",
    "169.254.169.254",
    "100.100.100.200",
    "0.0.0.0",
    "224.0.0.1",
    "255.255.255.255",
    "::1",
    "::",
    "fd00:ec2::254",
    "fe80::1",
    "fe80::1%eth0",
    "::ffff:127.0.0.1",
    "::ffff:7f00:1",
    "2002:a9fe:a9fe::1",
    "64:ff9b::a9fe:a9fe",
    "64:ff9b::169.254.169.254",
    "2001:db8::1",
    "ff02::1",
    "not an address",
  ])("%s is not public", (address) => {
    expect(isPublic(address)).toBe(false);
  });

  test.each(["1.1.1.1", "8.8.8.8", "2606:4700:4700::1111", "64:ff9b::101:101", "::ffff:1.1.1.1", "2002:101:101::1"])(
    "%s is public",
    (address) => {
      expect(isPublic(address)).toBe(true);
    },
  );
});

describe("requests", () => {
  let server: Server;
  beforeEach(async () => {
    server = await Server.start();
  });
  afterEach(() => server.stop());

  test("any address on a worker of the customer", async () => {
    server.routes.set("/item", [200, { "content-type": "application/json", "x-id": "7" }, '{"n": 1}']);
    const response = await new HttpClient(Egress.Any).get(server.url("/item"), { accept: "application/json" });
    expect([response.status, response.json(), response.headers.get("x-id")]).toEqual([200, { n: 1 }, "7"]);
    expect(response.text()).toBe('{"n": 1}');
    expect(server.seen[0]?.headers["accept"]).toBe("application/json");
  });

  test("a private address is refused before connecting", async () => {
    await rejects(new HttpClient(Egress.Public).get(server.url("/item")), 
      new EgressError("127.0.0.1 resolves to 127.0.0.1, not a public address: this worker lets its steps reach public addresses only"),
    );
    await Bun.sleep(50);
    expect(server.seen).toEqual([]);
  });

  test("a name resolving to one private address among public ones is refused", async () => {
    const attempts: string[] = [];
    const client = new HttpClient(Egress.Public, {
      resolve: resolver({ "rebind.test": ["1.1.1.1", "10.0.0.5"] }),
      dial: toLocal(attempts),
    });
    await rejects(client.get(`http://rebind.test:${String(server.port)}/`), /10\.0\.0\.5/);
    expect(attempts).toEqual([]);
  });

  test("a redirect to the metadata address is checked again", async () => {
    server.routes.set("/start", [302, { location: "http://metadata.test/latest/" }, ""]);
    const attempts: string[] = [];
    const client = new HttpClient(Egress.Public, {
      plain: AllowedHosts.parse("api.test"),
      resolve: resolver({ "api.test": ["1.1.1.1"], "metadata.test": ["169.254.169.254"] }),
      dial: toLocal(attempts),
    });
    await rejects(client.get(`http://api.test:${String(server.port)}/start`), EgressError);
    expect(attempts).toEqual(["1.1.1.1"]);
  });

  test("credentials follow a redirect to the same origin only", async () => {
    server.routes.set("/here", [302, { location: "/end" }, ""]);
    server.routes.set("/away", [307, { location: `http://b.test:${String(server.port)}/end` }, ""]);
    server.routes.set("/end", [200, {}, "done"]);
    const client = new HttpClient(Egress.Any, { resolve: resolver({ "a.test": ["127.0.0.1"], "b.test": ["127.0.0.1"] }) });
    const secret = { authorization: "Bearer s3cr3t", cookie: "id=1", accept: "*/*" };
    expect((await client.get(`http://a.test:${String(server.port)}/here`, secret)).text()).toBe("done");
    expect(server.seen[1]?.headers["authorization"]).toBe("Bearer s3cr3t");
    await client.get(`http://a.test:${String(server.port)}/away`, secret);
    const kept = server.seen[3]?.headers;
    expect([kept?.["authorization"], kept?.["cookie"], kept?.["accept"]]).toEqual([undefined, undefined, "*/*"]);
  });

  test("a post redirected by 303 becomes a get without body", async () => {
    server.routes.set("/form", [303, { location: "/result" }, ""]);
    server.routes.set("/result", [200, {}, "ok"]);
    const response = await new HttpClient(Egress.Any).postJson(server.url("/form"), { a: 1 });
    expect(response.url).toBe(server.url("/result"));
    expect(server.seen.map(({ method, body }) => [method, body])).toEqual([["POST", '{"a":1}'], ["GET", ""]]);
  });

  test("a post of JSON says so, unless the action says otherwise", async () => {
    server.routes.set("/form", [200, {}, ""]);
    const client = new HttpClient(Egress.Any);
    await client.postJson(server.url("/form"), { a: 1 });
    await client.postJson(server.url("/form"), { a: 1 }, { "content-type": "application/ld+json" });
    expect(server.seen.map(({ headers }) => headers["content-type"])).toEqual(["application/json", "application/ld+json"]);
  });

  test("a redirect without a location is the answer", async () => {
    server.routes.set("/moved", [302, {}, "where?"]);
    const response = await new HttpClient(Egress.Any).get(server.url("/moved"));
    expect([response.status, response.text(), server.seen.length]).toEqual([302, "where?", 1]);
  });

  test("the credential of a proxy goes to the same origin only", () => {
    const request = { method: "GET", url: "http://a.test/", headers: { "Proxy-Authorization": "Basic c2VjcmV0" }, body: undefined };
    expect(followRedirect(request, "http://b.test/", 302).headers).toEqual({});
  });

  test("the timeout counts from the last bytes, not from the start", async () => {
    const [tcp, port] = await tcpServer((socket) =>
      socket.once("data", () => {
        socket.write("HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\n");
        let left = 5;
        const pace = setInterval(() => {
          socket.write("x");
          if (--left === 0) {
            clearInterval(pace);
          }
        }, 300);
      }),
    );
    // The body takes 1.5 s, each byte 300 ms: room for a busy machine.
    const response = await new HttpClient(Egress.Any, { timeout: 1000 }).get(`http://127.0.0.1:${String(port)}/`);
    tcp.close();
    expect(response.text()).toBe("xxxxx");
  });

  test("an address of the system has its family", async () => {
    expect(await systemResolve("127.0.0.1")).toEqual([{ address: "127.0.0.1", family: 4 }]);
    expect(await systemResolve("::1")).toEqual([{ address: "::1", family: 6 }]);
  });

  test("a post sends its body", async () => {
    server.routes.set("/raw", [201, {}, ""]);
    const response = await new HttpClient(Egress.Any).post(server.url("/raw"), new TextEncoder().encode("payload"), { "x-a": "1" });
    expect([response.status, server.seen[0]?.body, server.seen[0]?.headers["x-a"]]).toEqual([201, "payload", "1"]);
  });

  test("redirects are limited", async () => {
    server.routes.set("/loop", [302, { location: "/loop" }, ""]);
    await rejects(new HttpClient(Egress.Any, { maxRedirects: 2 }).get(server.url("/loop")), /more than 2 redirects/);
    expect(server.seen.length).toBe(3);
  });

  test("too many redirects fail with the origin only", async () => {
    server.routes.set(SECRET_PATH, [302, { location: SECRET_PATH }, ""]);
    const error = await failure(new HttpClient(Egress.Any, { maxRedirects: 2 }).get(server.url(SECRET_PATH)));
    expect(error).toBe(`http://127.0.0.1:${String(server.port)}: more than 2 redirects`);
  });

  test("a response over the limit is refused", async () => {
    server.routes.set("/big", [200, {}, "x".repeat(20)]);
    await rejects(new HttpClient(Egress.Any, { maxBody: 10 }).get(server.url("/big")), /over 10 bytes/);
    expect((await new HttpClient(Egress.Any, { maxBody: 20 }).get(server.url("/big"))).text()).toBe("x".repeat(20));
  });

  test("a response over the limit fails with the origin only", async () => {
    server.routes.set(SECRET_PATH, [200, {}, "x".repeat(20)]);
    const error = await failure(new HttpClient(Egress.Any, { maxBody: 10 }).get(server.url(SECRET_PATH)));
    expect(error).toBe(`http://127.0.0.1:${String(server.port)}: the response is over 10 bytes`);
  });

  test("a response that is not JSON says so", async () => {
    server.routes.set("/text", [200, {}, "hello"]);
    const response = await new HttpClient(Egress.Any).get(server.url("/text"));
    expect(() => response.json()).toThrow(/the response is not JSON/);
  });

  test("a JSON too deep to read is not JSON", () => {
    const nested = "[".repeat(200_000) + "]".repeat(200_000);
    const response = new Response(200, new Map(), new TextEncoder().encode(nested), "http://api.test/");
    expect(() => response.json()).toThrow(/^http:\/\/api\.test: the response is not JSON: /);
  });

  test("a response that is not JSON fails with the origin only", async () => {
    server.routes.set(SECRET_PATH, [200, {}, "hello"]);
    const response = await new HttpClient(Egress.Any).get(server.url(SECRET_PATH));
    const error = await failure(() => response.json());
    expect(error.startsWith(`http://127.0.0.1:${String(server.port)}: the response is not JSON: `)).toBe(true);
    expect(error).not.toContain("s3cr3t");
  });

  test.each([
    [`http://api.test:8080${SECRET_PATH}`, "http://api.test:8080"],
    [`https://api.test:443${SECRET_PATH}`, "https://api.test"],
    [`http://api.test:80${SECRET_PATH}`, "http://api.test"],
    [`https://api.test:80${SECRET_PATH}`, "https://api.test:80"],
    [`http://[2001:db8::1]:8080${SECRET_PATH}`, "http://[2001:db8::1]:8080"],
  ])("the origin of %s shows a port only when it is not the default, IPv6 in brackets", async (url, shown) => {
    const error = await failure(() => new Response(200, new Map(), new TextEncoder().encode("hello"), url).json());
    expect(error.startsWith(`${shown}: the response is not JSON: `)).toBe(true);
  });

  test("TLS is verified against the name", async () => {
    const client = new HttpClient(Egress.Any, { resolve: resolver({ "api.test": ["127.0.0.1"] }) });
    await rejects(client.get(`https://api.test:${String(server.port)}/`), HttpError);
  });
});

describe("failures", () => {
  test.each([
    ["ftp://example.com/", /an http or https URL is expected/],
    ["https://user:pass@example.com/", /credentials in the URL/],
    ["https://:pass@example.com/", /credentials in the URL/],
    ["https://user@example.com/", /credentials in the URL/],
    ["http://example.com:99999/", /not a URL/],
  ])("%s is refused before resolving", async (url, message) => {
    const resolved: string[] = [];
    const client = new HttpClient(Egress.Any, {
      resolve: (host) => {
        resolved.push(host);
        return Promise.resolve([]);
      },
    });
    await rejects(client.get(url), message);
    expect(resolved).toEqual([]);
  });

  test.each(["Host", "host", "HOST"])("a %s header is refused before resolving, as the URL sets it", async (name) => {
    const resolved: string[] = [];
    const client = new HttpClient(Egress.Any, {
      resolve: (host) => {
        resolved.push(host);
        return Promise.resolve([]);
      },
    });
    const error = await failure(client.get(`https://api.test${SECRET_PATH}`, { [name]: "other.test" }));
    expect(error).toBe("https://api.test: the Host header comes from the URL");
    expect(resolved).toEqual([]);
  });

  test("a scheme other than http fails with the scheme only", async () => {
    const error = await failure(new HttpClient(Egress.Any).get(`ftp://api.test${SECRET_PATH}`));
    expect(error).toBe("ftp: an http or https URL is expected");
  });

  test.each([`http://api.test:99999${SECRET_PATH}`, `http://[s3cr3t${SECRET_PATH}`])(
    "%s, not a URL, fails without any of it",
    async (url) => {
      expect(await failure(new HttpClient(Egress.Any).get(url))).toBe("not a URL");
    },
  );

  test("a name without address fails with its name", async () => {
    await rejects(new HttpClient(Egress.Any, { resolve: resolver({}) }).get("http://nowhere.test/"), 
      /resolves to no address/,
    );
    await rejects(new HttpClient(Egress.Any).get("http://nowhere.invalid/"), /the name does not resolve/);
  });

  test("a server closing without answer fails with the method and the origin only", async () => {
    const tcp = createTcpServer((socket) => socket.destroy());
    await new Promise<void>((resolve) => tcp.listen(0, "127.0.0.1", resolve));
    const address = tcp.address();
    const port = typeof address === "object" && address !== null ? address.port : 0;
    const error = await failure(new HttpClient(Egress.Any).get(`http://127.0.0.1:${String(port)}${SECRET_PATH}`));
    tcp.close();
    expect(error.startsWith(`GET http://127.0.0.1:${String(port)}: `)).toBe(true);
    expect(error).not.toContain("s3cr3t");
  });

  test("a server that does not answer in time is an HTTP error", async () => {
    const tcp = createTcpServer(() => undefined);
    await new Promise<void>((resolve) => tcp.listen(0, "127.0.0.1", resolve));
    const address = tcp.address();
    const port = typeof address === "object" && address !== null ? address.port : 0;
    await rejects(new HttpClient(Egress.Any, { timeout: 100 }).get(`http://127.0.0.1:${String(port)}/`), 
      /no answer within 100 ms/,
    );
    tcp.close();
  });

  test("a server that does not answer in time fails with the method and the origin only", async () => {
    const tcp = createTcpServer(() => undefined);
    await new Promise<void>((resolve) => tcp.listen(0, "127.0.0.1", resolve));
    const address = tcp.address();
    const port = typeof address === "object" && address !== null ? address.port : 0;
    const client = new HttpClient(Egress.Any, { timeout: 100 });
    const error = await failure(client.get(`http://127.0.0.1:${String(port)}${SECRET_PATH}`));
    tcp.close();
    expect(error).toBe(`GET http://127.0.0.1:${String(port)}: no answer within 100 ms`);
  });

  test("a server that stops in the middle of its answer is an HTTP error", async () => {
    const tcp = createTcpServer((socket) => {
      socket.write("HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nhalf");
    });
    await new Promise<void>((resolve) => tcp.listen(0, "127.0.0.1", resolve));
    const address = tcp.address();
    const port = typeof address === "object" && address !== null ? address.port : 0;
    await rejects(new HttpClient(Egress.Any, { timeout: 100 }).get(`http://127.0.0.1:${String(port)}/`), 
      /no answer within 100 ms/,
    );
    tcp.close();
  });
});

describe("redirects", () => {
  test("never from https to http", () => {
    const request = { method: "GET", url: "https://api.test/a", headers: {}, body: undefined };
    expect(() => followRedirect(request, "http://api.test/b", 302)).toThrow(/from https to http/);
    expect(followRedirect(request, "/b", 301).url).toBe("https://api.test/b");
  });

  test("from https to http fails with both origins only", async () => {
    const request = { method: "GET", url: `https://api.test${SECRET_PATH}`, headers: {}, body: undefined };
    const error = await failure(() => followRedirect(request, `http://other.test${SECRET_PATH}`, 302));
    expect(error).toBe("https://api.test: redirected to http://other.test, from https to http");
  });

  test.each([
    ["same origin", "http://a.test/end", true],
    ["same port, written", "http://a.test:80/end", true],
    ["host", "http://b.test/end", false],
    ["port", "http://a.test:81/end", false],
    ["scheme", "https://a.test/end", false],
  ])("a header named as a credential goes to the same origin only: %s", (_name, to, kept) => {
    const headers = { "PRIVATE-TOKEN": "s3cr3t", accept: "*/*" };
    const request = { method: "GET", url: "http://a.test/start", headers, body: undefined, credentials: new Set(["private-token"]) };
    expect(followRedirect(request, to, 302).headers).toEqual(kept ? headers : { accept: "*/*" });
  });

  test.each(["request", "download"])("a credential dropped by a redirect does not come back: %s", async (kind) => {
    const server = await Server.start();
    const port = String(server.port);
    server.routes.set("/1", [302, { location: "/2" }, ""]);
    server.routes.set("/2", [302, { location: `http://b.test:${port}/3` }, ""]);
    server.routes.set("/3", [302, { location: `http://a.test:${port}/4` }, ""]);
    server.routes.set("/4", [200, {}, "done"]);
    const client = new HttpClient(Egress.Any, { resolve: resolver({ "a.test": ["127.0.0.1"], "b.test": ["127.0.0.1"] }) });
    const url = `http://a.test:${port}/1`;
    const named = { headers: { "X-Key": "s3cr3t" }, credentials: ["X-Key"] };
    await (kind === "request"
      ? client.request("GET", url, named)
      : client.download(url, join(directory(), "f"), { maxSize: 10, ...named }));
    expect(server.seen.map(({ headers }) => headers["x-key"])).toEqual(["s3cr3t", "s3cr3t", undefined, undefined]);
    await server.stop();
  });

  test.each([
    ["POST", 301, "GET"],
    ["POST", 302, "GET"],
    ["POST", 303, "GET"],
    ["POST", 307, "POST"],
    ["POST", 308, "POST"],
    ["PUT", 302, "PUT"],
    ["PUT", 303, "GET"],
  ])("a %s redirected by %p becomes a %s", (method, status, then) => {
    const headers = { "Content-Type": "application/json", "Content-Length": "2", accept: "*/*" };
    const request = { method, url: "http://a.test/", headers, body: new TextEncoder().encode("{}") };
    const followed = followRedirect(request, "/end", status);
    const kept = then !== "GET";
    expect([followed.method, followed.body]).toEqual([then, kept ? request.body : undefined]);
    expect(followed.headers).toEqual(kept ? headers : { accept: "*/*" });
  });

  test("a head redirected by 303 stays a head", () => {
    const request = { method: "HEAD", url: "http://api.test/a", headers: { "content-type": "text/plain" }, body: undefined };
    const followed = followRedirect(request, "/b", 303);
    expect([followed.method, followed.headers]).toEqual(["HEAD", {}]);
  });
});

describe("lookup", () => {
  test("gives the checked addresses in every form node:http asks for", () => {
    const answers: unknown[][] = [];
    const record = (...args: unknown[]): void => {
      answers.push(args);
    };
    const checked = [
      { address: "1.1.1.1", family: 4 as const },
      { address: "2606:4700:4700::1111", family: 6 as const },
    ];
    lookupOf("api.test", checked)("api.test", { all: true }, record);
    lookupOf("api.test", checked)("api.test", {}, record);
    lookupOf("api.test", [])("api.test", {}, record);
    expect(answers.slice(0, 2)).toEqual([[null, checked], [null, "1.1.1.1", 4]]);
    expect(answers[2]?.[0]).toEqual(new Error("api.test: no address"));
  });
});

/** A TCP server on this machine that `serve` handles, and its port. */
async function tcpServer(serve: (socket: Socket) => void): Promise<[NetServer, number]> {
  const tcp = createTcpServer(serve);
  await new Promise<void>((resolve) => tcp.listen(0, "127.0.0.1", resolve));
  const address = tcp.address();
  return [tcp, typeof address === "object" && address !== null ? address.port : 0];
}

/** A TLS server on 127.0.0.1 whose certificate is for `san`; a client trusts it through `caFile`. */
async function tlsServer(san: string, serve: (socket: TLSSocket) => void): Promise<{ port: number; caFile: string; close: () => void }> {
  const folder = mkdtempSync(join(tmpdir(), "tls-"));
  const made = Bun.spawnSync(
    [
      "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=server",
      "-addext", `subjectAltName=${san}`, "-keyout", join(folder, "key.pem"), "-out", join(folder, "cert.pem"),
    ],
    { timeout: 30_000 },
  );
  if (made.exitCode !== 0) {
    rmSync(folder, { recursive: true });
    throw new Error(`openssl: ${made.stderr.toString()}`);
  }
  const server = createTlsServer({ key: readFileSync(join(folder, "key.pem")), cert: readFileSync(join(folder, "cert.pem")) }, serve);
  await new Promise<void>((listening) => {
    server.listen(0, "127.0.0.1", () => {
      listening();
    });
  });
  const address = server.address();
  return {
    port: typeof address === "object" && address !== null ? address.port : 0,
    caFile: join(folder, "cert.pem"),
    close: () => {
      server.close();
      rmSync(folder, { recursive: true });
    },
  };
}

describe("errors", () => {
  let server: Server;
  const closing: NetServer[] = [];
  const ending: (() => void)[] = [];
  beforeEach(async () => {
    server = await Server.start();
  });
  afterEach(async () => {
    closing.splice(0).forEach((tcp) => tcp.close());
    ending.splice(0).forEach((end) => {
      end();
    });
    await server.stop();
  });

  const secretUrl = (host: string): string => `http://${host}${SECRET_PATH}`;
  const local = async (serve: (socket: Socket) => void): Promise<string> => {
    const [tcp, port] = await tcpServer(serve);
    closing.push(tcp);
    return secretUrl(`127.0.0.1:${String(port)}`);
  };

  /** Every way the client fails, each with a secret in the path and the query. */
  const failures: Record<string, () => Promise<unknown>> = {
    "no address": async () => new HttpClient(Egress.Any, { resolve: resolver({}) }).get(secretUrl("api.test")),
    "no connection": async () => {
      const url = await local((socket) => socket.destroy());
      closing.splice(0).forEach((tcp) => tcp.close());
      return new HttpClient(Egress.Any).get(url);
    },
    TLS: async () => {
      server.routes.set(SECRET_PATH, [200, {}, "plain"]);
      const client = new HttpClient(Egress.Any, { resolve: resolver({ "api.test": ["127.0.0.1"] }) });
      return client.get(`https://api.test:${String(server.port)}${SECRET_PATH}`);
    },
    "closed without answer": async () => new HttpClient(Egress.Any).get(await local((socket) => socket.destroy())),
    "no answer in time": async () => new HttpClient(Egress.Any, { timeout: 50 }).get(await local(() => undefined)),
    "TLS cut": async () => {
      const [tcp, port] = await tcpServer((socket) => socket.once("data", () => socket.resetAndDestroy()));
      closing.push(tcp);
      const client = new HttpClient(Egress.Any, { resolve: resolver({ "api.test": ["127.0.0.1"] }) });
      return client.get(`https://api.test:${String(port)}${SECRET_PATH}`);
    },
    "TLS closed": async () => {
      const [tcp, port] = await tcpServer((socket) => socket.once("data", () => socket.end()));
      closing.push(tcp);
      const client = new HttpClient(Egress.Any, { resolve: resolver({ "api.test": ["127.0.0.1"] }) });
      return client.get(`https://api.test:${String(port)}${SECRET_PATH}`);
    },
    "TLS close_notify": async () => {
      // The TLS alert close_notify, at the warning level, in a TLS 1.2 record.
      const closeNotify = Buffer.from([0x15, 0x03, 0x03, 0x00, 0x02, 0x01, 0x00]);
      const [tcp, port] = await tcpServer((socket) => socket.once("data", () => socket.end(closeNotify)));
      closing.push(tcp);
      const client = new HttpClient(Egress.Any, { resolve: resolver({ "api.test": ["127.0.0.1"] }) });
      return client.get(`https://api.test:${String(port)}${SECRET_PATH}`);
    },
    "TLS name mismatch": async () => {
      const tls = await tlsServer("DNS:other.test", () => undefined);
      ending.push(tls.close);
      const client = new HttpClient(Egress.Any, { caFile: tls.caFile, resolve: resolver({ "api.test": ["127.0.0.1"] }) });
      return client.get(`https://api.test:${String(tls.port)}${SECRET_PATH}`);
    },
    "TLS without answer": async () => {
      const [tcp, port] = await tcpServer(() => undefined);
      closing.push(tcp);
      const client = new HttpClient(Egress.Any, { timeout: 200, resolve: resolver({ "api.test": ["127.0.0.1"] }) });
      return client.get(`https://api.test:${String(port)}${SECRET_PATH}`);
    },
    "over the limit": async () => {
      server.routes.set(SECRET_PATH, [200, {}, "x".repeat(20)]);
      return new HttpClient(Egress.Any, { maxBody: 10 }).get(server.url(SECRET_PATH));
    },
    "not JSON": async () => {
      server.routes.set(SECRET_PATH, [200, {}, "hello"]);
      return (await new HttpClient(Egress.Any).get(server.url(SECRET_PATH))).json();
    },
    "too many redirects": async () => {
      server.routes.set(SECRET_PATH, [302, { location: SECRET_PATH }, ""]);
      return new HttpClient(Egress.Any, { maxRedirects: 1 }).get(server.url(SECRET_PATH));
    },
    "https to http": async () => {
      const request = { method: "GET", url: `https://api.test${SECRET_PATH}`, headers: {}, body: undefined };
      return Promise.resolve(followRedirect(request, server.url(SECRET_PATH), 302));
    },
    "redirect to a port out of range": async () => {
      const request = { method: "GET", url: `https://api.test${SECRET_PATH}`, headers: {}, body: undefined };
      return Promise.resolve(followRedirect(request, `http://other.test:99999${SECRET_PATH}`, 302));
    },
    "redirect to a port not a number": async () => {
      const request = { method: "GET", url: `https://api.test${SECRET_PATH}`, headers: {}, body: undefined };
      return Promise.resolve(followRedirect(request, `http://other.test:abc${SECRET_PATH}`, 302));
    },
    "redirect to a port that is a secret": async () => {
      const request = { method: "GET", url: `https://api.test${SECRET_PATH}`, headers: {}, body: undefined };
      return Promise.resolve(followRedirect(request, "http://other.test:s3cr3t/", 302));
    },
    "port that is a secret": async () => new HttpClient(Egress.Any).get("http://api.test:s3cr3t/"),
    "not HTTP": async () =>
      new HttpClient(Egress.Any).get(
        await local((socket) => socket.once("data", () => socket.end("GET /s3cr3t is not for me\r\n\r\n"))),
      ),
    "not http": async () => new HttpClient(Egress.Any).get(`ftp://api.test${SECRET_PATH}`),
    "not a URL": async () => new HttpClient(Egress.Any).get(`http://[s3cr3t${SECRET_PATH}`),
    credentials: async () => new HttpClient(Egress.Any).get(secretUrl("user:pass@api.test")),
    "not an allowed host": async () =>
      new HttpClient(Egress.Any, { allowed: AllowedHosts.parse("other.test") }).get(secretUrl("api.test")),
    "not a public address": async () =>
      new HttpClient(Egress.Public, { resolve: resolver({ "api.test": ["10.0.0.5"] }) }).get(secretUrl("api.test")),
  };

  test.each(Object.keys(failures))("no failure of the client shows the path or the query: %s", async (name) => {
    let message: string | undefined = undefined;
    let shown = "";
    try {
      await failures[name]?.();
    } catch (e) {
      expect(e).toBeInstanceOf(ActionError);
      message = e instanceof Error ? e.message : undefined;
      // A log writes the error with its causes.
      shown = Bun.inspect(e);
    }
    expect(message).toBeDefined();
    expect(message).not.toContain("s3cr3t");
    expect(shown).not.toContain("s3cr3t");
  });

  test.each(["no connection", "not JSON"])("a failure keeps the error it comes from: %s", async (name) => {
    const error = await caught(failures[name]?.() ?? Promise.resolve());
    expect(error instanceof Error && error.cause instanceof Error).toBe(true);
  });

  test("a connection failure keeps the code of the error it comes from", async () => {
    const error = await caught(failures["no connection"]?.() ?? Promise.resolve());
    expect(error instanceof Error && error.cause).toEqual(expect.objectContaining({ code: "ECONNREFUSED" }));
  });

  test("a name that does not resolve keeps the error of the resolver", async () => {
    const error = await caught(new HttpClient(Egress.Any).get("http://nowhere.invalid/"));
    expect(error instanceof Error && error.cause instanceof Error).toBe(true);
  });

  /** The failures an action can try again: the connection, never the request or the answer. */
  const connectionFailures = new Set([
    "no address",
    "no connection",
    "closed without answer",
    "no answer in time",
    "TLS without answer",
    "TLS close_notify",
    ...(OLDER_BUN ? ["TLS"] : ["TLS cut", "TLS closed"]),
  ]);

  test.each(Object.keys(failures))("only a failure of the connection is a connection error: %s", async (name) => {
    const error = await caught(failures[name]?.() ?? Promise.resolve());
    expect(error instanceof HttpConnectionError).toBe(connectionFailures.has(name));
  });
});

/** What `request` fails with. */
async function caught(request: Promise<unknown>): Promise<unknown> {
  try {
    await request;
  } catch (e) {
    return e;
  }
  throw new Error("no failure");
}

/** A port of 127.0.0.1 where nothing listens. */
async function closedPort(): Promise<number> {
  const tcp = createTcpServer();
  await new Promise<void>((resolve) => tcp.listen(0, "127.0.0.1", resolve));
  const address = tcp.address();
  await new Promise<void>((resolve) => {
    tcp.close(() => {
      resolve();
    });
  });
  return typeof address === "object" && address !== null ? address.port : 0;
}

describe("connection errors, the only HTTP failures an action can try again", () => {
  test("a refused connection is a connection error", async () => {
    const port = await closedPort();
    await rejects(new HttpClient(Egress.Any).get(`http://127.0.0.1:${String(port)}/`), HttpConnectionError);
  });

  test("a name that does not resolve is a connection error", async () => {
    await rejects(new HttpClient(Egress.Any).get("http://nowhere.invalid/"), HttpConnectionError);
  });

  test("a connection closed without an answer is a connection error", async () => {
    const [tcp, port] = await tcpServer((socket) => socket.destroy());
    await rejects(new HttpClient(Egress.Any).get(`http://127.0.0.1:${String(port)}/`), HttpConnectionError);
    tcp.close();
  });

  test("a body cut before its length is a connection error", async () => {
    const [tcp, port] = await tcpServer((socket) => {
      socket.end("HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nhalf");
    });
    await rejects(new HttpClient(Egress.Any).get(`http://127.0.0.1:${String(port)}/`), HttpConnectionError);
    tcp.close();
  });

  test("an unreadable status line is no connection error, except under Bun 1.2 and 1.3", async () => {
    const [tcp, port] = await tcpServer((socket) => {
      socket.end("HELLO\r\n\r\n");
    });
    const error = await caught(new HttpClient(Egress.Any).get(`http://127.0.0.1:${String(port)}/`));
    tcp.close();
    expect(error).toBeInstanceOf(HttpError);
    expect(error instanceof HttpConnectionError).toBe(OLDER_BUN);
  });

  test("a TLS failure is no connection error, except under Bun 1.2 and 1.3", async () => {
    const [tcp, port] = await tcpServer((socket) => {
      socket.end("HTTP/1.1 200 OK\r\ncontent-length: 5\r\n\r\nplain");
    });
    const client = new HttpClient(Egress.Any, { resolve: resolver({ "api.test": ["127.0.0.1"] }) });
    const error = await caught(client.get(`https://api.test:${String(port)}/`));
    tcp.close();
    expect(error).toBeInstanceOf(HttpError);
    expect(error instanceof HttpConnectionError).toBe(OLDER_BUN);
  });

  test("no answer in time is a connection error", async () => {
    const [tcp, port] = await tcpServer(() => undefined);
    const client = new HttpClient(Egress.Any, { timeout: 100 });
    await rejects(client.get(`http://127.0.0.1:${String(port)}/`), HttpConnectionError);
    tcp.close();
  });

  test("silence in the middle of the body is a connection error", async () => {
    const [tcp, port] = await tcpServer((socket) => {
      socket.write("HTTP/1.1 200 OK\r\ncontent-length: 10\r\n\r\nhalf");
    });
    const client = new HttpClient(Egress.Any, { timeout: 100 });
    await rejects(client.get(`http://127.0.0.1:${String(port)}/`), HttpConnectionError);
    tcp.close();
  });

  test.each(["ECONNREFUSED", "ECONNRESET", "ECONNABORTED", "EPIPE", "ETIMEDOUT", "EHOSTUNREACH", "ENETUNREACH"])(
    "a socket failing with %s is a connection error, as in the Python library",
    (code) => {
      expect(isConnectionFailure(Object.assign(new Error(code), { code }))).toBe(true);
    },
  );

  test("a socket failing with another code, or a failure without a code, is no connection error", () => {
    expect(isConnectionFailure(Object.assign(new Error("EPROTO"), { code: "EPROTO" }))).toBe(false);
    expect(isConnectionFailure(new Error("ECONNRESET"))).toBe(false);
    expect(isConnectionFailure({ code: "ECONNRESET" })).toBe(false);
  });

  test("a name without address is a connection error", async () => {
    const client = new HttpClient(Egress.Any, { resolve: resolver({}) });
    await rejects(client.get("http://nowhere.test/"), HttpConnectionError);
  });
});

describe("https", () => {
  /** The names of the server the requests said in their TLS hello, to a server whose certificate is for `san`. */
  async function serverNames(san: string, url: (port: number) => string): Promise<unknown[]> {
    const names: unknown[] = [];
    const tls = await tlsServer(san, (socket) => {
      names.push(socket.servername);
      socket.once("data", () => {
        socket.end("HTTP/1.1 200 OK\r\ncontent-length: 2\r\nconnection: close\r\n\r\nok");
      });
    });
    try {
      expect((await client(tls.caFile).get(url(tls.port))).status).toBe(200);
      return names;
    } finally {
      tls.close();
    }
  }

  /** The failure of a request to a server whose certificate is for `san`. */
  async function refusal(san: string, url: (port: number) => string): Promise<unknown> {
    const tls = await tlsServer(san, () => undefined);
    try {
      return await caught(client(tls.caFile).get(url(tls.port)));
    } finally {
      tls.close();
    }
  }

  const client = (caFile: string): HttpClient =>
    new HttpClient(Egress.Any, { caFile, resolve: resolver({ "api.test": ["127.0.0.1"], "127.0.0.1": ["127.0.0.1"] }) });

  test.if(BUN_1_2)("fails to reach a server by name under Bun 1.2", async () => {
    const error = await refusal("DNS:api.test", (port) => `https://api.test:${String(port)}/`);
    expect(error).toBeInstanceOf(HttpError);
    expect(error).not.toBeInstanceOf(HttpConnectionError);
  });

  test.skipIf(BUN_1_2)("says the name of the server it reaches", async () => {
    expect(await serverNames("DNS:api.test", (port) => `https://api.test:${String(port)}/`)).toEqual(["api.test"]);
  });

  test.skipIf(BUN_1_2)("reaches a public address, which the clear text of http does not", async () => {
    const tls = await tlsServer("DNS:api.test", (socket) => socket.once("data", () => socket.end("HTTP/1.1 204 No Content\r\n\r\n")));
    const at = `api.test:${String(tls.port)}`;
    const away = new HttpClient(Egress.Any, {
      caFile: tls.caFile,
      resolve: resolver({ "api.test": ["203.0.113.7"] }),
      dial: toLocal([]),
    });
    try {
      expect((await away.get(`https://${at}/`)).status).toBe(204);
      await rejects(away.get(`http://${at}/`), EgressError);
    } finally {
      tls.close();
    }
  });

  test("reaches an address that its certificate names, and says no name", async () => {
    const [name] = await serverNames("IP:127.0.0.1", (port) => `https://127.0.0.1:${String(port)}/`);
    expect(name === undefined || name === false || name === null).toBe(true);
  });

  test("refuses a certificate for another name", async () => {
    const error = await refusal("DNS:other.test", (port) => `https://api.test:${String(port)}/`);
    expect(error).toBeInstanceOf(HttpError);
    expect(error).not.toBeInstanceOf(HttpConnectionError);
  });

  test("keeps the slashes of the error it comes from when the URL has no path", async () => {
    const error = await refusal("DNS:other.test", (port) => `https://api.test:${String(port)}/`);
    const cause = error instanceof Error ? error.cause : undefined;
    expect(cause instanceof Error ? cause.message : "").toContain("/");
  });

  test("refuses a certificate for another address", async () => {
    const error = await refusal("IP:127.0.0.2", (port) => `https://127.0.0.1:${String(port)}/`);
    expect(error).toBeInstanceOf(HttpError);
    expect(error).not.toBeInstanceOf(HttpConnectionError);
  });
});

test("a redirect out of ASCII goes to the bytes the server gave", async () => {
  const asked: string[] = [];
  const raw = createTcpServer((socket) => {
    socket.on("error", () => undefined);
    socket.once("data", (head) => {
      asked.push(head.toString("latin1").split(" ")[1] ?? "");
      socket.end(asked.length === 1
        ? Buffer.from("HTTP/1.1 302 Found\r\nContent-Length: 0\r\nLocation: /é\r\n\r\n")
        : "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n");
    });
  });
  await new Promise<void>((resolve) => raw.listen(0, "127.0.0.1", resolve));
  const address = raw.address();
  const port = typeof address === "object" && address !== null ? address.port : 0;
  try {
    await new HttpClient(Egress.Any).get(`http://127.0.0.1:${String(port)}/`);
  } finally {
    raw.close();
  }
  expect(asked).toEqual(["/", "/%C3%A9"]);
});
