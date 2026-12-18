/** The SMTP client: what it sends, and what it refuses to send in clear. */

import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, test } from "bun:test";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { connect, createServer, type Server as NetServer, type Socket } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createServer as createTlsServer } from "node:tls";

import {
  type Address,
  AllowedHosts,
  Egress,
  EgressError,
  type Message,
  type SentMessage,
  SmtpClient,
  SmtpError,
  type SmtpOptions,
} from "../src/index.ts";
import { rejects, resolver, TELLS_FAILURES } from "./helpers.ts";

/** A message a mailbox kept. */
interface Kept {
  readonly from: string;
  readonly to: readonly string[];
  readonly raw: string;
}

function between(text: string, open: string, close: string): string {
  return text.split(open)[1]?.split(close)[0] ?? "";
}

/**
 * The bytes read where the slow server stops: far apart, as Bun 1.3 lets a
 * client write about 5 MB before it waits.
 */
const SLOW_MARKS = [1e6, 12e6];
/** A timeout no test waits for: a busy machine can stop a test for seconds. */
const PATIENT = 4500;

/** What ends a line for Python's `str.splitlines`. */
const LINE_BREAKS = ["\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"];
/** What a subject, a display name or a file name loses: line breaks, and the controls of C0, DEL and C1 at their edges. */
const NOISE = [...LINE_BREAKS, "\x00", "\t", "\x1f", "\x7f", "\x80", "\x9f"];
/** Halves of UTF-16 pairs: the first, the second, and two that a control splits. */
const HALF_PAIRS = ["\ud800", "\udc00", "\ud83d\x00\ude00"];

/** The text of the part of `type` of a message the client wrote. */
function partOf(raw: string, type: string): string {
  const body = raw.split(`Content-Type: ${type}; charset=utf-8\r\nContent-Transfer-Encoding: base64\r\n\r\n`)[1] ?? "";
  return Buffer.from((body.split("\r\n--")[0] ?? "").replaceAll("\r\n", ""), "base64").toString("utf8");
}

/** The subject of a message the client wrote, its encoded words decoded. */
function subjectOf(raw: string): string {
  const header = between(raw, "Subject: ", "\r\nDate: ");
  return header
    .split("\r\n ")
    .map((word) => (word.startsWith("=?utf-8?B?") ? Buffer.from(between(word, "=?utf-8?B?", "?="), "base64").toString("utf8") : word))
    .join("");
}

/** A leaf part of a MIME message: its headers, names in lower case, and its body decoded. */
interface Leaf {
  readonly headers: ReadonlyMap<string, string>;
  readonly body: Buffer;
}

/** The leaf parts of a message the client wrote, in order: multiparts opened, base64 decoded. */
function leaves(raw: string): Leaf[] {
  const [head = "", ...rest] = raw.split("\r\n\r\n");
  const body = rest.join("\r\n\r\n");
  const headers = new Map<string, string>();
  for (const line of head.replaceAll(/\r\n[ \t]/g, " ").split("\r\n")) {
    const colon = line.indexOf(":");
    headers.set(line.slice(0, colon).toLowerCase(), line.slice(colon + 1).trim());
  }
  const type = headers.get("content-type") ?? "";
  if (type.startsWith("multipart/")) {
    const boundary = between(type, 'boundary="', '"');
    // RFC 2046: 1 to 70 characters of a fixed set.
    if (!/^[0-9A-Za-z'()+_,\-./:=?]{1,70}$/.test(boundary)) {
      throw new Error(`not a MIME boundary: ${JSON.stringify(boundary)}`);
    }
    const parts = body.split(`--${boundary}`).slice(1, -1);
    return parts.flatMap((part) => leaves(part.replace(/^\r\n/, "").replace(/\r\n$/, "")));
  }
  const decoded = headers.get("content-transfer-encoding") === "base64"
    ? Buffer.from(body.replaceAll("\r\n", ""), "base64")
    : Buffer.from(body, "utf8");
  return [{ headers, body: decoded }];
}

/** The parts of a message joined as files: name, type and bytes. */
function attachmentsOf(raw: string): { name: string; type: string; content: string }[] {
  return leaves(raw)
    .filter((leaf) => leaf.headers.get("content-disposition")?.startsWith("attachment") === true)
    .map((leaf) => {
      const disposition = leaf.headers.get("content-disposition") ?? "";
      return { name: filenameOf(disposition), type: (leaf.headers.get("content-type") ?? "").split(";")[0] ?? "", content: leaf.body.toString("utf8") };
    });
}

/** The file name of a Content-Disposition: quoted, encoded (RFC 2231), or in encoded pieces. */
function filenameOf(disposition: string): string {
  const pieces = [...disposition.matchAll(/filename\*(\d+)\*=([^;\s]*)/g)]
    .sort((a, b) => Number(a[1]) - Number(b[1]))
    .map((piece) => piece[2] ?? "");
  if (pieces.length > 0) {
    // RFC 2231: each piece is decoded alone, its octets then joined.
    return Buffer.concat(pieces.map((piece, index) => octets(index === 0 ? piece.replace(/^utf-8''/, "") : piece))).toString("utf8");
  }
  const encoded = disposition.split("filename*=utf-8''")[1];
  return encoded === undefined ? between(disposition, 'filename="', '"') : decodeURIComponent(encoded);
}

/** The octets of a piece of an encoded parameter. */
function octets(piece: string): Buffer {
  if (/%(?![0-9A-F]{2})/.test(piece)) {
    throw new Error(`a piece splits a %XX: ${piece}`);
  }
  return Buffer.from(piece.replaceAll(/%([0-9A-F]{2})/g, (_code, hex: string) => String.fromCharCode(Number.parseInt(hex, 16))), "latin1");
}

/** A header value unfolded, its encoded words decoded. */
function decodedHeader(value: string): string {
  return value
    .replaceAll("?= =?", "?==?")
    .replaceAll(/=\?utf-8\?B\?([^?]*)\?=/g, (_word, text: string) => Buffer.from(text, "base64").toString("utf8"));
}

function listening(server: NetServer): Promise<number> {
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      resolve(typeof address === "object" && address !== null ? address.port : 0);
    });
  });
}

/**
 * A local SMTP server: in clear on `port`, in TLS from the first byte on
 * `tlsPort`. After `STARTTLS`, the connection is piped to a TLS server that
 * goes on with the same dialogue.
 */
class Mailbox {
  /** The extensions it announces after EHLO. */
  offers: string[] = [];
  /** The first line of its answer to EHLO: its name. */
  name = "local";
  /** The bytes of its greeting it sends alone, then the rest; 0 for one piece. */
  stutters = 0;
  /** The encoding of its greeting. */
  encoding: "utf8" | "latin1" = "utf8";
  /** Stops reading 700 ms at each of `SLOW_MARKS`. */
  slowly = false;
  /** Stops reading once the message starts. */
  stalls = false;
  /** Closes the connection once the message starts. */
  drops = false;
  /** Once it stops reading, writes 200 short lines of answer. */
  chatters = false;
  /** The name each client gave after EHLO. */
  readonly hellos: string[] = [];
  /** Each MAIL command, whole. */
  readonly mails: string[] = [];
  /** The server names TLS clients asked for. */
  readonly servernames: (string | false | null)[] = [];
  /** The recipients it refuses, with `550 no such user`. */
  readonly refused = new Set<string>();
  /** Its answer to a refused recipient. */
  refusal = "550 no such user";
  /** The answer to each of these commands, in the place of the usual one. */
  readonly answers = new Map<string, string>();
  readonly commands: string[] = [];
  readonly messages: Kept[] = [];
  port = 0;
  tlsPort = 0;
  private upgradedPort = 0;
  private readonly servers: NetServer[] = [];
  private readonly sockets = new Set<Socket>();
  private readonly live = new Set<Socket>();
  private quiet: (() => void) | undefined;

  static async start(key: string, cert: string): Promise<Mailbox> {
    const box = new Mailbox();
    const clear = createServer((socket) => { box.serve(socket, true); });
    const tls = createTlsServer({ key, cert }, (socket) => {
      box.servernames.push(socket.servername);
      box.serve(socket, true);
    });
    const upgraded = createTlsServer({ key, cert }, (socket) => {
      box.servernames.push(socket.servername);
      box.serve(socket, false);
    });
    box.servers.push(clear, tls, upgraded);
    [box.port, box.tlsPort, box.upgradedPort] = await Promise.all([listening(clear), listening(tls), listening(upgraded)]);
    return box;
  }

  url(host = "127.0.0.1", credentials = ""): string {
    return `smtp://${credentials}${host}:${String(this.port)}`;
  }

  /** Resolves when no client is connected any more. */
  closed(): Promise<void> {
    return this.live.size === 0 ? Promise.resolve() : new Promise((resolve) => { this.quiet = resolve; });
  }

  private serve(socket: Socket, greets: boolean): void {
    this.sockets.add(socket);
    if (greets) {
      this.live.add(socket);
      socket.on("close", () => {
        this.live.delete(socket);
        if (this.live.size === 0) {
          this.quiet?.();
        }
      });
    }
    socket.on("error", () => undefined);
    const say = (line: string): void => { socket.write(`${line}\r\n`); };
    let pending = "";
    let from = "";
    let to: string[] = [];
    let data: string[] | undefined;
    let login: string[] | undefined;
    const take = (line: string): void => {
      if (data !== undefined) {
        if (line === ".") {
          const raw = data.join("\r\n");
          data = undefined;
          const refusal = this.answers.get("END");
          if (refusal === undefined) {
            this.messages.push({ from, to, raw });
            say("250 kept");
          } else {
            say(refusal);
          }
        } else {
          data.push(line);
        }
        return;
      }
      if (login !== undefined) {
        login.push(Buffer.from(line, "base64").toString("utf8"));
        const refusal = this.answers.get(login.length === 1 ? "USER" : "PASSWORD");
        if (refusal !== undefined) {
          login = undefined;
          say(refusal);
        } else if (login.length === 2) {
          this.commands.push(`LOGIN ${login.join(" ")}`);
          login = undefined;
          say("235 ok");
        } else {
          say("334 UGFzc3dvcmQ6");
        }
        return;
      }
      const verb = (line.split(" ")[0] ?? "").toUpperCase();
      this.commands.push(verb);
      const forced = this.answers.get(verb);
      if (forced !== undefined) {
        if (forced === "close") {
          socket.destroy();
        } else if (forced === "reset") {
          socket.resetAndDestroy();
        } else if (forced === "endless") {
          socket.write("a".repeat(20_000));
        } else if (forced.startsWith("trickle:")) {
          // Ten lines at a time, 5 ms apart: the client reads each batch before the next.
          const lines = forced.slice("trickle:".length).split("\r\n");
          lines.forEach((_line, index) => {
            if (index % 10 === 0) {
              setTimeout(() => socket.write(`${lines.slice(index, index + 10).join("\r\n")}\r\n`), index / 2);
            }
          });
        } else if (forced.startsWith("split:")) {
          // In two writes, cut inside the first character of more than one byte.
          const bytes = Buffer.from(`${forced.slice("split:".length)}\r\n`, "utf8");
          const cut = bytes.findIndex((byte) => byte >= 0x80) + 1;
          socket.write(bytes.subarray(0, cut));
          setTimeout(() => socket.write(bytes.subarray(cut)), 50);
        } else if (forced !== "silence") {
          say(forced);
        }
      } else if (verb === "EHLO") {
        this.hellos.push(line.split(" ")[1] ?? "");
        say([`250-${this.name}`, ...this.offers.map((extension) => `250-${extension}`), "250 HELP"].join("\r\n"));
      } else if (verb === "HELO") {
        say(`250 ${this.name}`);
      } else if (verb === "STARTTLS") {
        say("220 go ahead");
        socket.removeAllListeners("data");
        const secure = connect(this.upgradedPort, "127.0.0.1");
        this.sockets.add(secure);
        secure.on("error", () => undefined);
        socket.pipe(secure).pipe(socket);
      } else if (verb === "AUTH" && line.split(" ")[1] === "PLAIN") {
        this.commands.push(`PLAIN ${Buffer.from(line.split(" ")[2] ?? "", "base64").toString("utf8").replaceAll("\0", " ").trim()}`);
        say("235 ok");
      } else if (verb === "AUTH") {
        login = [];
        say("334 VXNlcm5hbWU6");
      } else if (verb === "MAIL") {
        this.mails.push(line);
        from = between(line, "<", ">");
        to = [];
        say("250 ok");
      } else if (verb === "RCPT") {
        const recipient = between(line, "<", ">");
        if (this.refused.has(recipient)) {
          say(this.refusal);
        } else {
          to.push(recipient);
          say("250 ok");
        }
      } else if (verb === "DATA") {
        data = [];
        say("354 go");
      } else {
        say(verb === "QUIT" ? "221 bye" : "502 not implemented");
      }
    };
    let read = 0;
    socket.on("data", (chunk: Uint8Array) => {
      const lines = (pending + Buffer.from(chunk).toString("utf8")).split("\r\n");
      pending = lines.pop() ?? "";
      lines.forEach(take);
      if (data !== undefined && this.drops) {
        socket.destroy();
      } else if (data !== undefined && this.stalls) {
        socket.pause();
        if (this.chatters) {
          this.chatters = false;
          socket.write("250-x\r\n".repeat(200));
        }
      } else if (data !== undefined && this.slowly && SLOW_MARKS.some((mark) => read < mark && read + chunk.length >= mark)) {
        socket.pause();
        setTimeout(() => socket.resume(), 700);
      }
      read += chunk.length;
    });
    const greeting = this.answers.get("GREETING") ?? "220 local";
    if (greets && this.stutters > 0) {
      const line = `${greeting}\r\n`;
      socket.write(line.slice(0, this.stutters), this.encoding);
      setTimeout(() => { socket.write(line.slice(this.stutters), this.encoding); }, 50);
    } else if (greets) {
      socket.write(`${greeting}\r\n`, this.encoding);
    }
  }

  async stop(): Promise<void> {
    for (const socket of this.sockets) {
      socket.destroy();
    }
    await Promise.all(this.servers.map((server) => new Promise((resolve) => server.close(resolve))));
  }
}

const MESSAGE: Message = {
  sender: "flows@example.com",
  to: ["ops@example.com", "dev@example.com"],
  subject: "Taux mis à jour : les valeurs de l'été sont arrivées, à vérifier avant ce soir",
  text: "Le taux a changé.",
};

describe("the SMTP client", () => {
  let folder: string;
  let key: string;
  let cert: string;
  let box: Mailbox;

  beforeAll(() => {
    folder = mkdtempSync(join(tmpdir(), "smtp-"));
    const made = Bun.spawnSync([
      "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=relay.test",
      "-addext", "subjectAltName=DNS:relay.test", "-keyout", join(folder, "key.pem"), "-out", join(folder, "cert.pem"),
    ]);
    expect(made.exitCode).toBe(0);
    key = readFileSync(join(folder, "key.pem"), "utf8");
    cert = readFileSync(join(folder, "cert.pem"), "utf8");
  });
  afterAll(() => {
    rmSync(folder, { recursive: true });
  });
  beforeEach(async () => {
    box = await Mailbox.start(key, cert);
  });
  afterEach(() => box.stop());

  /** A client for which `relay.test` is another machine, connected to the mailbox. */
  const far = (options: SmtpOptions = {}, egress: Egress = Egress.Any): SmtpClient =>
    new SmtpClient(egress, {
      timeout: PATIENT,
      resolve: resolver({ "relay.test": ["203.0.113.5"], "inside.test": ["10.0.0.5"], "void.test": [] }),
      dial: (): Address => ({ address: "127.0.0.1", family: 4 }),
      ...options,
    });
  const near = (): SmtpClient => new SmtpClient(Egress.Any, { timeout: PATIENT });

  test("a message goes to this machine in clear", async () => {
    await near().send(box.url(), { ...MESSAGE, html: "<p>Le taux a <b>changé</b>.</p>" });
    expect(box.commands).toEqual(["EHLO", "MAIL", "RCPT", "RCPT", "DATA", "QUIT"]);
    const [kept] = box.messages;
    expect([kept?.from, kept?.to]).toEqual(["flows@example.com", ["ops@example.com", "dev@example.com"]]);
    const raw = kept?.raw ?? "";
    expect(subjectOf(raw)).toBe(MESSAGE.subject);
    expect(raw).toContain("To: ops@example.com,\r\n dev@example.com\r\n");
    expect(raw).toMatch(/\r\nDate: \w{3}, \d{2} \w{3} \d{4} [\d:]{8} \+0000\r\nMessage-ID: <[0-9a-f-]{36}@example\.com>\r\n/);
    expect(raw).toContain("Content-Type: multipart/alternative;\r\n boundary=");
    expect([partOf(raw, "text/plain"), partOf(raw, "text/html")]).toEqual(["Le taux a changé.", "<p>Le taux a <b>changé</b>.</p>"]);
    expect(raw.split("\r\n").every((line) => line.length <= 78 && !line.startsWith("."))).toBe(true);
  });

  test("a message of text alone has one part and a subject as written", async () => {
    await near().send(box.url(), { ...MESSAGE, subject: "Rates", text: "x".repeat(200) });
    const raw = box.messages[0]?.raw ?? "";
    expect(raw).toContain("Subject: Rates\r\n");
    expect(raw).not.toContain("multipart");
    expect(partOf(raw, "text/plain")).toBe("x".repeat(200));
  });

  test("a message never leaves this machine in clear", async () => {
    await rejects(far().send(box.url("relay.test"), MESSAGE), new SmtpError(
      `relay.test:${String(box.port)} does not offer STARTTLS: what leaves this machine is encrypted, unless the step names the host in network.plain`,
    ));
    expect(box.commands).toEqual(["EHLO"]);
  });

  test("a server that offers STARTTLS gets the message and the password encrypted", async () => {
    box.offers = ["STARTTLS", "AUTH PLAIN LOGIN"];
    const client = far({ caFile: join(folder, "cert.pem") });
    await client.send(box.url("relay.test", "bot%40example.com:p%3Ass@"), MESSAGE);
    expect(box.commands).toEqual(["EHLO", "STARTTLS", "EHLO", "AUTH", "PLAIN bot@example.com p:ss", "MAIL", "RCPT", "RCPT", "DATA", "QUIT"]);
    expect(partOf(box.messages[0]?.raw ?? "", "text/plain")).toBe("Le taux a changé.");
  });

  test("the certificate of the server is verified", async () => {
    box.offers = ["STARTTLS"];
    await rejects(far().send(box.url("relay.test"), MESSAGE), /^relay\.test:\d+: TLS: /);
    const other = far({ caFile: join(folder, "cert.pem"), resolve: resolver({ "other.test": ["203.0.113.6"] }) });
    await rejects(other.send(box.url("other.test"), MESSAGE), /^other\.test:\d+: TLS: /);
    expect(box.commands).toEqual(["EHLO", "STARTTLS", "EHLO", "STARTTLS"]);
    expect(box.messages).toEqual([]);
  });

  test("a step names the server it reaches in clear", async () => {
    const plain = AllowedHosts.parse(`relay.test:${String(box.port)}`);
    await far({ plain }).send(box.url("relay.test"), MESSAGE);
    expect(box.messages.length).toBe(1);
    await rejects(far({ plain }).send(box.url("inside.test"), MESSAGE), /does not offer STARTTLS/);
  });

  test("smtps is TLS from the first byte", async () => {
    const url = `smtps://relay.test:${String(box.tlsPort)}`;
    await far({ caFile: join(folder, "cert.pem") }).send(url, MESSAGE);
    expect(box.commands).toEqual(["EHLO", "MAIL", "RCPT", "RCPT", "DATA", "QUIT"]);
    await rejects(far().send(url, MESSAGE), /^relay\.test:\d+: no connection \(203\.0\.113\.5: TLS: /);
    await rejects(near().send(`smtps://127.0.0.1:${String(box.port)}`, MESSAGE), /no connection \(127\.0\.0\.1: TLS: /);
    expect(box.messages.length).toBe(1);
  });

  test.each(["AUTH LOGIN", "AUTH=LOGIN"])("the user of the URL logs in by LOGIN when the server offers it alone: %s", async (offer) => {
    box.offers = [offer];
    await near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE);
    expect(box.commands.slice(0, 3)).toEqual(["EHLO", "AUTH", "LOGIN bot secret"]);
    expect(box.messages.length).toBe(1);
  });

  test("the mechanisms of both forms of the offer count", async () => {
    box.offers = ["AUTH=LOGIN", "AUTH PLAIN"];
    await near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE);
    expect(box.commands.slice(0, 3)).toEqual(["EHLO", "AUTH", "PLAIN bot secret"]);
  });

  test("an extension whose name ends by AUTH offers no mechanism", async () => {
    box.offers = ["X-AUTH PLAIN"];
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), /offers no way to log in that this client knows/);
  });

  test("the URL of the server may end with a slash", async () => {
    await near().send(`${box.url()}/`, MESSAGE);
    expect(box.messages.length).toBe(1);
  });

  test("a login the server refuses or does not offer is an error that shows no password", async () => {
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), /^127\.0\.0\.1: the server offers no way to log in/);
    box.offers = ["AUTH PLAIN"];
    box.answers.set("AUTH", "535 bad credentials");
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), new SmtpError("AUTH PLAIN: the server answered 535"));
    expect(box.messages).toEqual([]);
  });

  // `secret` in base64, the password as LOGIN sends it.
  const sent = Buffer.from("secret").toString("base64");
  const steps = [
    ["AUTH PLAIN", "AUTH", "AUTH PLAIN"],
    ["AUTH LOGIN", "PASSWORD", "AUTH LOGIN (password)"],
  ] as const;
  const answers = [
    ["535 5.7.8 bad credentials", "535 5.7.8"],
    ["535-5.7.8 first\r\n535 5.7.9 last", "535 5.7.9"],
    ["535 5.7.8", "535 5.7.8"],
    ["535 5.7.8x", "535"],
    ["535 9.7.8 x", "535"],
    ["535 5.123.456 x", "535 5.123.456"],
    ["535 5.1234.5 x", "535"],
    ["535 5.1.2345 x", "535"],
    ["535 no 5.7.8", "535"],
    [`500 Command unrecognized: "${sent}"`, "500"],
    [`500 ${sent}`, "500"],
  ] as const;
  test.each(steps.flatMap(([offer, step, said]) => answers.map(([answer, codes]) => [offer, step, said, answer, codes] as const)))(
    "the error of a login tells the codes of the server, not its text: %s, %s, %s, %j",
    async (offer, step, said, answer, codes) => {
      box.offers = [offer];
      box.answers.set(step, answer);
      await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), new SmtpError(`${said}: the server answered ${codes}`));
    },
  );

  test.each(steps)("an answer to a login without a code is not shown: %s", async (offer, step) => {
    box.offers = [offer];
    box.answers.set(step, sent);
    const error: unknown = await near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(SmtpError);
    expect((error as SmtpError).message).toMatch(/^127\.0\.0\.1:\d+: not an SMTP answer$/);
    expect(String((error as SmtpError).cause)).not.toContain(sent);
  });

  test("a password without a user is refused before any connection", async () => {
    box.offers = ["AUTH PLAIN"];
    await rejects(near().send(box.url("127.0.0.1", ":secret@"), MESSAGE), new SmtpError("the URL of the server has a password but no user"));
    expect(box.commands).toEqual([]);
  });

  test.each(["@", ":@"])("an empty user and password log nothing in: %s", async (credentials) => {
    box.offers = ["AUTH PLAIN"];
    await near().send(box.url("127.0.0.1", credentials), MESSAGE);
    expect(box.commands).not.toContain("AUTH");
    expect(box.messages.length).toBe(1);
  });

  // An encoded word of `a`, CR, LF, `B`, and the text left of it.
  const word = "=?utf-8?B?YQ0KQg==?=";
  const plainWord = "=utf-8?B?YQ0KQg===";
  test.each([
    [word, plainWord],
    [`${word} ${word}`, `${plainWord} ${plainWord}`],
    ["=\x00?utf-8?B?YQ0KQg==?=", plainWord],
    ["=??utf-8?B?YQ0KQg==?=", plainWord],
    ["Rates = ? or ?= x", "Rates = ? or ?= x"],
  ])("an encoded word that a flow writes is plain text: %j", async (written, read) => {
    await near().send(box.url(), {
      ...MESSAGE,
      sender: `${written} <flows@example.com>`,
      subject: written,
      attachments: [{ name: written, contentType: "text/csv", content: Buffer.from("a") }],
    });
    const raw = box.messages[0]?.raw ?? "";
    expect(raw).toContain(`From: ${read} <flows@example.com>\r\n`);
    expect(raw).toContain(`Subject: ${read}\r\n`);
    expect(raw).toContain(`filename="${read}"\r\n`);
  });

  test.each([
    ['"\u00e9 =\\?utf-8?B?YQ0KQg==?="', `=?utf-8?B?${Buffer.from("\u00e9 =utf-8?B?YQ0KQg===").toString("base64")}?=`],
    ['"\\=\\?utf-8?Q?evil=40x.com?="', '"\\=utf-8?Q?evil=40x.com?="'],
    ['"=\\??\\?utf-8?Q?x?="', '"=utf-8?Q?x?="'],
    // A backslash escaped, then a question mark: no start of a word.
    ['"=\\\\?utf-8?Q?x?="', '"=\\\\?utf-8?Q?x?="'],
  ])("a quoted name holds no encoded word with its question mark escaped: %s", async (written, sent) => {
    await near().send(box.url(), { ...MESSAGE, sender: `${written} <flows@example.com>` });
    expect(box.messages[0]?.raw).toContain(`From: ${sent} <flows@example.com>\r\n`);
  });

  test.each([
    [`a${" ".repeat(200)}b`, `a${" ".repeat(200)}b`, "a b", "a b"],
    ["  a  b  ", "  a  b  ", "a b", "a b"],
    ["X a  b X", "X a  b X", "X a b X", "X a b X"],
    ["", "X: a  b X", "", '"X: a b X"'],
    ["", "\u00a0a:  b\u00a0", "", "=?utf-8?B?wqBhOiBiwqA=?="],
    ["\u00a0a  b\u00a0", "\u00a0a  b\u00a0", "=?utf-8?B?wqBhIGLCoA==?=", "=?utf-8?B?wqBhIGLCoA==?="],
    ["a  \\  b", `"a${"\\ ".repeat(200)}b"`, "a \\ b", '"a\\ b"'],
    ["", `"a${" ".repeat(200)}\\\\  b"`, "", '"a \\\\ b"'],
  ])("a run of spaces of a subject or a name is one space: %j, %j", async (subject, name, subjectSent, nameSent) => {
    await near().send(box.url(), {
      ...MESSAGE,
      sender: `${name} <flows@example.com>`,
      subject,
      attachments: [{ name: "a  b.csv", contentType: "text/csv", content: Buffer.from("a") }],
    });
    const raw = box.messages[0]?.raw ?? "";
    expect(raw).toContain(`From: ${nameSent} <flows@example.com>\r\n`);
    expect(raw).toContain(`Subject: ${subjectSent}\r\n`);
    expect(raw).toContain('filename="a  b.csv"\r\n');
  });

  const noType = { name: "a.txt", contentType: "text", content: Buffer.from("a") };
  const holder = { name: "b.eml", contentType: "message/rfc822", content: Buffer.from("b") };
  test.each([
    [{ to: [], sender: "no sender" }, "a message has one recipient at least"],
    [{ sender: "no sender", to: ["no to"] }, '"no sender" is not one address'],
    [{ to: ["no to"], cc: ["no cc"] }, '"no to" is not one address'],
    [{ cc: ["no cc"], bcc: ["no bcc"] }, '"no cc" is not one address'],
    [{ bcc: ["no bcc"], replyTo: "no reply" }, '"no bcc" is not one address'],
    [{ bcc: ["no bcc"], attachments: [noType] }, '"no bcc" is not one address'],
    [{ replyTo: "no reply", attachments: [noType] }, '"no reply" is not one address'],
    [{ attachments: [holder, noType] }, '"text" is not a media type'],
    [{ attachments: [holder], text: undefined }, '"message/rfc822" is no type of a file'],
  ])("of two faults of a message the error tells the first: %j", async (parts, first) => {
    const said = await near()
      .send(box.url(), { ...MESSAGE, ...parts } as Message)
      .then(() => "sent", (e: unknown) => (e instanceof SmtpError ? e.message : `not an SmtpError: ${String(e)}`));
    expect(said).toStartWith(first);
    expect(box.commands).toEqual([]);
  });

  test("the rules of the step and of the worker apply before any connection", async () => {
    const allowed = AllowedHosts.parse("smtp.example.com:587");
    await rejects(far({ allowed }).send(box.url("relay.test"), MESSAGE), /^relay\.test:\d+ is not one of the hosts/);
    await rejects(far({}, Egress.Public).send(box.url("inside.test"), MESSAGE), EgressError);
    await rejects(far().send(box.url("void.test"), MESSAGE), new SmtpError("void.test: the name resolves to no address"));
    expect(box.commands).toEqual([]);
  });

  test("a server that does not answer as expected is an error", async () => {
    const closed = createServer();
    const port = await listening(closed);
    await new Promise((resolve) => closed.close(resolve));
    await rejects(near().send(`smtp://127.0.0.1:${String(port)}`, MESSAGE), /^127\.0\.0\.1:\d+: no connection \(127\.0\.0\.1: /);

    box.answers.set("RCPT", "550 no such user");
    await rejects(
      near().send(box.url(), MESSAGE),
      new SmtpError("the server refused every recipient: ops@example.com (550 no such user), dev@example.com (550 no such user)"),
    );
    box.answers.set("RCPT", "hello there");
    await rejects(near().send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: not an SMTP answer: "hello there"/);
    box.answers.set("RCPT", "close");
    await rejects(near().send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: the server closed the connection/);
    box.answers.set("RCPT", "silence");
    const hasty = new SmtpClient(Egress.Any, { timeout: 100 });
    await rejects(hasty.send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: no answer within 100 ms/);
    expect(box.messages).toEqual([]);
  });

  const startsWith = /^the URL of the server starts with smtp:\/\/ or smtps:\/\/$/;
  const noPort = /^the URL of the server has no valid port: percent-encode the user and the password$/;
  const notEncoded = /^the user or the password of the URL of the server is not percent-encoded$/;
  test.each([
    ["http://127.0.0.1", startsWith],
    ["not a url", startsWith],
    ["http://127.0.0.1/smtp://", startsWith],
    ["smtp", startsWith],
    ["smtp://", /^the URL of the server has no host$/],
    ["smtp:///path", /^the URL of the server has no host$/],
    ["smtp://u:pw@", /^the URL of the server has no host$/],
    ["smtp://u:pw@:587", /^the URL of the server has no host$/],
    ["smtp://:587/", /^the URL of the server has no host$/],
    ["smtp://127.0.0.1:port", noPort],
    ["smtp://127.0.0.1:0", noPort],
    ["smtp://127.0.0.1/path", noPort],
    ["smtp://127.0.0.1/smtp://", noPort],
    ["smtp://127.0.0.1/x://\u00e9@127.0.0.1", noPort],
    ["smtp://127.0.0.1?", noPort],
    ["smtp://127.0.0.1#", noPort],
    ["smtp://bot:p@127.0.0.1:65536", noPort],
    ["smtp://bot:p%ss@127.0.0.1", notEncoded],
    ["smtp://bot:%ff@127.0.0.1", notEncoded],
    ["smtp://b%zz:p@127.0.0.1", notEncoded],
    ["smtp://bot:p[ss@127.0.0.1", notEncoded],
    ["smtp://bot:p]ss@127.0.0.1", notEncoded],
    ["smtp://bot:p\u00e9ss@127.0.0.1", notEncoded],
    ["smtp://b\u00e9:p@127.0.0.1", notEncoded],
    ["smtp://bot:p\u2100ss@127.0.0.1", notEncoded],
    ["smtp://bot:p[s@s@127.0.0.1", notEncoded],
    ["smtp://bot:p@[zz]", noPort],
    ["smtp://bot:p@[::1", noPort],
  ])("the URL %s is refused", async (url, why) => {
    await rejects(near().send(url, MESSAGE), why);
  });

  test.each([
    "smtp://bot:se/cret@relay.test",
    "smtp://bot:se#cret@relay.test:25",
    "smtp://bot:2024/cret@relay.test",
    "smtp://bot:2024?cret@relay.test",
    "smtp://bot:2024#cret@relay.test",
  ])(
    "a password not percent-encoded stays out of the error: %s",
    async (url) => {
      const said = await near()
        .send(url, MESSAGE)
        .then(
          () => "sent",
          (e: unknown) => (e instanceof SmtpError ? e.message : `not an SmtpError: ${String(e)}`),
        );
      expect(said).toMatch(noPort);
      expect(said).not.toContain("bot");
      expect(said).not.toContain("cret");
      expect(said).not.toContain("2024");
    },
  );

  test("a message has a recipient and addresses", async () => {
    await rejects(near().send(box.url(), { ...MESSAGE, to: [] }), /one recipient at least/);
    await rejects(near().send(box.url(), { ...MESSAGE, to: ["ops@example.com>\r\nRCPT TO:<all@example.com"] }), /is not one address/);
    await rejects(near().send(box.url(), { ...MESSAGE, sender: "flows" }), /"flows" is not one address/);
    expect(box.commands).toEqual([]);
  });

  test("a subject adds no header", async () => {
    await near().send(box.url(), { ...MESSAGE, to: ["ops@example.com"], subject: "Rates\r\nBcc: all@example.com" });
    const raw = box.messages[0]?.raw ?? "";
    expect(box.messages[0]?.to).toEqual(["ops@example.com"]);
    expect(subjectOf(raw)).toBe("RatesBcc: all@example.com");
    expect(leaves(raw)[0]?.headers.has("bcc")).toBe(false);
  });

  test("the default ports are those of submission", async () => {
    await rejects(near().send("smtp://127.0.0.1", MESSAGE), /^127\.0\.0\.1:587: /);
    await rejects(near().send("smtps://127.0.0.1", MESSAGE), /^127\.0\.0\.1:465: /);
  });

  test("the copies are in the Cc header and get the message", async () => {
    await near().send(box.url(), { ...MESSAGE, to: ["ops@example.com"], cc: ["boss@example.com", "audit@example.com"] });
    const [kept] = box.messages;
    expect(kept?.to).toEqual(["ops@example.com", "boss@example.com", "audit@example.com"]);
    expect(kept?.raw).toContain("\r\nCc: boss@example.com,\r\n audit@example.com\r\n");
  });

  test("a message without copies has no Cc header", async () => {
    await near().send(box.url(), { ...MESSAGE, cc: [] });
    expect(box.messages[0]?.raw).not.toContain("\r\nCc:");
  });

  test("the blind copies get the message and are in no header", async () => {
    await near().send(box.url(), { ...MESSAGE, to: ["ops@example.com"], bcc: ["archive@example.com"] });
    const [kept] = box.messages;
    expect(kept?.to).toEqual(["ops@example.com", "archive@example.com"]);
    expect(kept?.raw).not.toContain("archive@example.com");
  });

  test("a reply address gives the Reply-To header", async () => {
    await near().send(box.url(), { ...MESSAGE, replyTo: "support@example.com" });
    expect(box.messages[0]?.raw).toContain("\r\nReply-To: support@example.com\r\n");
  });

  test("a message without a reply address has no Reply-To header", async () => {
    await near().send(box.url(), MESSAGE);
    expect(box.messages[0]?.raw).not.toContain("\r\nReply-To:");
  });

  test.each([
    [{ cc: ["boss@example.com>\r\nRCPT TO:<all@example.com"] }],
    [{ bcc: ["boss@example.com>\r\nRCPT TO:<all@example.com"] }],
    [{ replyTo: "support@example.com\r\nBcc: all@example.com" }],
  ])("a copy or a reply address on two lines is refused before any connection: %j", async (parts) => {
    await rejects(near().send(box.url(), { ...MESSAGE, ...parts }), /is not one address/);
    expect(box.commands).toEqual([]);
  });

  test("an attachment goes with its name and type beside the text and html", async () => {
    await near().send(box.url(), {
      ...MESSAGE,
      html: "<p>Le taux a changé.</p>",
      attachments: [{ name: "rates.csv", contentType: "text/csv", content: Buffer.from("day,rate\n2026-12-10,0.92\n") }],
    });
    const raw = box.messages[0]?.raw ?? "";
    expect([partOf(raw, "text/plain"), partOf(raw, "text/html")]).toEqual(["Le taux a changé.", "<p>Le taux a changé.</p>"]);
    expect(attachmentsOf(raw)).toEqual([{ name: "rates.csv", type: "text/csv", content: "day,rate\n2026-12-10,0.92\n" }]);
  });

  test("two attachments go in the order given", async () => {
    await near().send(box.url(), {
      ...MESSAGE,
      attachments: [
        { name: "rates.csv", contentType: "text/csv", content: Buffer.from("a") },
        { name: "report.pdf", contentType: "application/pdf", content: Buffer.from("%PDF-1.7") },
      ],
    });
    expect(attachmentsOf(box.messages[0]?.raw ?? "").map(({ name, type }) => [name, type])).toEqual([
      ["rates.csv", "text/csv"],
      ["report.pdf", "application/pdf"],
    ]);
  });

  test("an attachment name with accents arrives readable", async () => {
    await near().send(box.url(), {
      ...MESSAGE,
      attachments: [{ name: "relevé de décembre.csv", contentType: "text/csv", content: Buffer.from("a") }],
    });
    const raw = box.messages[0]?.raw ?? "";
    expect(attachmentsOf(raw).map(({ name }) => name)).toEqual(["relevé de décembre.csv"]);
    expect(raw).toContain("filename*=utf-8''relev%C3%A9%20de%20d%C3%A9cembre.csv");
  });

  test("a message at the size limit goes and one byte more is refused before any connection", async () => {
    const rates: Message = {
      ...MESSAGE,
      attachments: [{ name: "rates.csv", contentType: "text/csv", content: Buffer.from("day,rate\n".repeat(1000)) }],
    };
    await near().send(box.url(), rates);
    // What the server got before the closing dot: its lines, the last one ended too.
    const size = Buffer.byteLength(box.messages[0]?.raw ?? "") + 2;
    await new SmtpClient(Egress.Any, { timeout: 2000, maxSize: size }).send(box.url(), rates);
    expect(box.messages.length).toBe(2);
    const commands = box.commands.length;
    await rejects(
      new SmtpClient(Egress.Any, { timeout: 2000, maxSize: size - 1 }).send(box.url(), rates),
      new SmtpError(`the message is ${String(size)} bytes, over the ${String(size - 1)} bytes a message may have`),
    );
    expect(box.commands.length).toBe(commands);
  });

  test("a message has 25 MB at most by default", async () => {
    // base64 writes 57 bytes in a line of 78 (76 + CRLF): 18.2 MB of file is 24.9 MB sent, 18.4 MB is 25.2 MB.
    const sending = (size: number): Promise<SentMessage> =>
      new SmtpClient(Egress.Any, { timeout: 10_000 }).send(box.url(), {
        ...MESSAGE,
        attachments: [{ name: "export.bin", contentType: "application/octet-stream", content: new Uint8Array(size) }],
      });
    await sending(18_200_000);
    expect(box.messages.length).toBe(1);
    await rejects(sending(18_400_000), /over the 25000000 bytes/);
  }, 20_000);

  test("recipients the server refuses beside accepted ones are given back", async () => {
    box.refused.add("gone@example.com");
    const sent = await near().send(box.url(), { ...MESSAGE, to: ["ops@example.com", "gone@example.com"] });
    expect(sent.refused).toEqual({ "gone@example.com": "550 no such user" });
    expect(box.messages[0]?.to).toEqual(["ops@example.com"]);
  });

  test("the sending gives back the message id", async () => {
    const sent = await near().send(box.url(), MESSAGE);
    expect(box.messages[0]?.raw).toContain(`\r\nMessage-ID: ${sent.messageId}\r\n`);
    expect(sent.messageId).toMatch(/^<[0-9a-f-]{36}@example\.com>$/);
  });

  test("an address with a display name keeps it in the header and not in the envelope", async () => {
    await near().send(box.url(), {
      ...MESSAGE,
      sender: "Robot <robot@example.com>",
      to: ["Ops <ops@example.com>"],
      cc: ["Boss <boss@example.com>"],
      replyTo: "Support <support@example.com>",
    });
    const [kept] = box.messages;
    expect([kept?.from, kept?.to]).toEqual(["robot@example.com", ["ops@example.com", "boss@example.com"]]);
    const headers = leaves(kept?.raw ?? "")[0]?.headers;
    expect(["from", "to", "cc", "reply-to"].map((name) => headers?.get(name))).toEqual([
      "Robot <robot@example.com>",
      "Ops <ops@example.com>",
      "Boss <boss@example.com>",
      "Support <support@example.com>",
    ]);
  });

  test("a refusal of several lines is given back whole", async () => {
    box.refused.add("gone@example.com");
    box.refusal = "550-5.1.1 no such user\r\n550 see https://example.com/help";
    const sent = await near().send(box.url(), { ...MESSAGE, to: ["ops@example.com", "gone@example.com"] });
    expect(sent.refused).toEqual({ "gone@example.com": "550 5.1.1 no such user\nsee https://example.com/help" });
    await rejects(
      near().send(box.url(), { ...MESSAGE, to: ["gone@example.com"] }),
      new SmtpError("the server refused every recipient: gone@example.com (550 5.1.1 no such user\nsee https://example.com/help)"),
    );
  });

  test("a refused recipient with a display name is given back by its address", async () => {
    box.refused.add("gone@example.com");
    const sent = await near().send(box.url(), { ...MESSAGE, to: ["ops@example.com", "Gone <gone@example.com>"] });
    expect(sent.refused).toEqual({ "gone@example.com": "550 no such user" });
  });

  test("a display name with accents arrives readable", async () => {
    await near().send(box.url(), { ...MESSAGE, sender: "Équipe Données <data@example.com>" });
    const [kept] = box.messages;
    expect(kept?.from).toBe("data@example.com");
    const from = leaves(kept?.raw ?? "")[0]?.headers.get("from") ?? "";
    expect(from).toMatch(/^=\?utf-8\?B\?[^ ]+\?= <data@example\.com>$/);
    const name = between(from, "=?utf-8?B?", "?=");
    expect(Buffer.from(name, "base64").toString("utf8")).toBe("Équipe Données");
  });

  test.each([
    "ops@example.com, dev@example.com",
    "Smith, Bob <bob@example.com>",
    "ops",
    "",
    "a,b@example.com",
    "x;y@example.com",
    "c@example.com\x00",
    "a(b)@example.com",
    'a"b@example.com',
    "a\x85b@example.com",
    "a\ufeffb@example.com",
    "a\udc00b@example.com",
    "\ud800a@example.com",
    "group:a@example.com",
    "Ops <group:a@example.com>",
    "a@example.com:",
    "a@[IPv6:2001:db8::1]",
    "a\\b@example.com",
    "a\x80@example.com",
    "a@\x9fexample.com",
    "Ops <a@example.com\\>",
    "=?utf-8?B?YQ0KQg==?=@example.com",
    "Ops <a@=?utf-8?Q?x?=>",
  ])(
    "an item that is not one address is refused before any connection: %j",
    async (item) => {
      await rejects(
        near().send(box.url(), { ...MESSAGE, to: [item] }),
        new SmtpError(`${JSON.stringify(item)} is not one address (a@example.com or Name <a@example.com>)`),
      );
      expect(box.commands).toEqual([]);
    },
  );

  test("a quoted name with a comma is one address", async () => {
    await near().send(box.url(), { ...MESSAGE, to: ['"Smith, Bob" <bob@example.com>'] });
    expect(box.messages[0]?.to).toEqual(["bob@example.com"]);
    expect(leaves(box.messages[0]?.raw ?? "")[0]?.headers.get("to")).toBe('"Smith, Bob" <bob@example.com>');
  });

  test("halves of a pair that a dropped control separates stay apart in a subject", async () => {
    await near().send(box.url(), { ...MESSAGE, subject: "Taux\ud83d\x00\ude00Q4" });
    expect(subjectOf(box.messages[0]?.raw ?? "")).toBe("Taux\ufffd\ufffdQ4");
  });

  test.each(NOISE)("a subject arrives without its controls and line breaks: %j", async (noise) => {
    await near().send(box.url(), { ...MESSAGE, subject: `Taux${noise}Q4` });
    expect(subjectOf(box.messages[0]?.raw ?? "")).toBe("TauxQ4");
  });

  test("a whole UTF-16 pair goes in a display name", async () => {
    await near().send(box.url(), { ...MESSAGE, to: ["Équipe 📈 <ops@example.com>"] });
    expect(box.messages[0]?.to).toEqual(["ops@example.com"]);
  });

  test("half of a UTF-16 pair in the subject or a body arrives as the replacement character", async () => {
    await near().send(box.url(), { ...MESSAGE, subject: "Taux\ud800Q4", text: "a\udc00b", html: "<p>c\ud83dd</p>" });
    const raw = box.messages[0]?.raw ?? "";
    expect(subjectOf(raw)).toBe("Taux\ufffdQ4");
    expect(partOf(raw, "text/plain")).toBe("a\ufffdb");
    expect(partOf(raw, "text/html")).toBe("<p>c\ufffdd</p>");
  });

  test.each(
    [...NOISE, ...HALF_PAIRS].flatMap((noise) => [
      [`Ann${noise}Lee`, "AnnLee <a@example.com>"],
      [`"Ann${noise}Lee"`, '"AnnLee" <a@example.com>'],
      [`"AnnLee" ${noise}`, '"AnnLee" <a@example.com>'],
    ]),
  )("a display name arrives without its controls, line breaks and half pairs: %j", async (name, header) => {
    await near().send(box.url(), { ...MESSAGE, to: [`${name} <a@example.com>`] });
    expect(box.messages[0]?.to).toEqual(["a@example.com"]);
    expect(leaves(box.messages[0]?.raw ?? "")[0]?.headers.get("to")?.replaceAll(/ +/g, " ")).toBe(header);
  });

  test("a quoted display name with an angle bracket arrives clean as a whole", async () => {
    await near().send(box.url(), { ...MESSAGE, to: ['"Ann<\x00Lee" <a@example.com>'] });
    expect(leaves(box.messages[0]?.raw ?? "")[0]?.headers.get("to")).toBe('"Ann<Lee" <a@example.com>');
  });

  test.each([
    ["sender", "from"],
    ["to", "to"],
    ["cc", "cc"],
    ["bcc", undefined],
    ["replyTo", "reply-to"],
  ])("a display name arrives cleaned in any part: %s", async (field, header) => {
    const item = "Ann\u2028\x00\ud800Lee <a@example.com>";
    const one = field === "sender" || field === "replyTo";
    await near().send(box.url(), { ...MESSAGE, to: ["ops@example.com"], [field]: one ? item : [item] });
    const kept = box.messages[0];
    expect([kept?.from, ...(kept?.to ?? [])].includes("a@example.com")).toBe(field !== "replyTo");
    if (header !== undefined) {
      expect(leaves(kept?.raw ?? "")[0]?.headers.get(header)).toBe("AnnLee <a@example.com>");
    }
  });

  test.each(["sender", "to", "cc", "bcc", "replyTo"])("every address of a message is one address: %s", async (field) => {
    const two = "ops@example.com, dev@example.com";
    const one = field === "sender" || field === "replyTo";
    await rejects(
      near().send(box.url(), { ...MESSAGE, [field]: one ? two : [two] }),
      new SmtpError(`${JSON.stringify(two)} is not one address (a@example.com or Name <a@example.com>)`),
    );
    expect(box.commands).toEqual([]);
  });

  test("a message with html and no text goes as html alone", async () => {
    await near().send(box.url(), { sender: MESSAGE.sender, to: MESSAGE.to, subject: "Taux", html: "<p>Le taux a changé.</p>" });
    const parts = leaves(box.messages[0]?.raw ?? "");
    expect(parts.map((leaf) => leaf.headers.get("content-type"))).toEqual(["text/html; charset=utf-8"]);
    expect(parts[0]?.body.toString("utf8")).toBe("<p>Le taux a changé.</p>");
  });

  test("a message without text nor html is refused before any connection", async () => {
    const noBody: Message = { sender: MESSAGE.sender, to: MESSAGE.to, subject: "Taux" };
    await rejects(near().send(box.url(), noBody), new SmtpError("a message has a text or an HTML body"));
    expect(box.commands).toEqual([]);
  });

  test("a message has the headers it needs and no other", async () => {
    await near().send(box.url(), MESSAGE);
    const headers = leaves(box.messages[0]?.raw ?? "")[0]?.headers;
    expect([...(headers?.keys() ?? [])]).toEqual([
      "from", "to", "subject", "date", "message-id", "mime-version", "content-type", "content-transfer-encoding",
    ]);
  });

  test("a message with attachments is mixed: its text and its files side by side", async () => {
    await near().send(box.url(), {
      ...MESSAGE,
      attachments: [{ name: "rates.csv", contentType: "text/csv", content: Buffer.from("a") }],
    });
    expect(leaves(box.messages[0]?.raw ?? "")[0]?.headers.get("content-type")).toBe("text/plain; charset=utf-8");
    expect(box.messages[0]?.raw).toMatch(/\r\nContent-Type: multipart\/mixed;\r\n boundary="/);
  });

  test("an ASCII attachment name is written plain, for mail readers without RFC 2231", async () => {
    await near().send(box.url(), {
      ...MESSAGE,
      attachments: [{ name: "rates.csv", contentType: "text/csv", content: Buffer.from("a") }],
    });
    expect(box.messages[0]?.raw).toContain('Content-Disposition: attachment; filename="rates.csv"\r\n');
  });

  test.each(["a", "\u00e9\r\nb", "a\rb\n", "a\n\n", "", "a\u2028b"])("a body arrives as the flow wrote it: %j", async (body) => {
    await near().send(box.url(), { ...MESSAGE, text: body, html: body });
    await near().send(box.url(), { sender: MESSAGE.sender, to: MESSAGE.to, subject: MESSAGE.subject, html: body });
    const sent = box.messages.flatMap(({ raw }) => leaves(raw));
    expect(sent.map((leaf) => leaf.headers.get("content-type")?.split(";")[0])).toEqual(["text/plain", "text/html", "text/html"]);
    expect(sent.map((leaf) => leaf.body.toString("utf8"))).toEqual([body, body, body]);
  });

  test("an empty text and an empty file arrive empty", async () => {
    await near().send(box.url(), {
      ...MESSAGE,
      text: "",
      attachments: [{ name: "empty.csv", contentType: "text/csv", content: new Uint8Array(0) }],
    });
    expect(leaves(box.messages[0]?.raw ?? "").map((leaf) => leaf.body.toString("utf8"))).toEqual(["", ""]);
  });

  test("a text of 18.2 MB goes in lines of 76 characters, under the 25 MB of a message", async () => {
    await new SmtpClient(Egress.Any, { timeout: 10_000 }).send(box.url(), { ...MESSAGE, text: "x".repeat(18_200_000) });
    expect(box.messages.length).toBe(1);
  }, 20_000);

  test("a server named by an IPv6 address is reached at that address", async () => {
    const client = new SmtpClient(Egress.Any, { timeout: 2000, resolve: resolver({ "::1": ["127.0.0.1"] }) });
    await client.send(`smtp://[::1]:${String(box.port)}`, MESSAGE);
    expect(box.messages.length).toBe(1);
  });

  test("an encoded word of a header carries 39 bytes at most", async () => {
    const words = async (subject: string): Promise<number> => {
      await near().send(box.url(), { ...MESSAGE, subject });
      const header = leaves(box.messages.at(-1)?.raw ?? "")[0]?.headers.get("subject") ?? "";
      return header.split("=?utf-8?B?").length - 1;
    };
    expect([await words(`${"é".repeat(19)}a`), await words(`${"é".repeat(19)}ab`)]).toEqual([1, 2]);
  });

  test("an answer that arrives in pieces is read whole", async () => {
    box.stutters = 2;
    await near().send(box.url(), MESSAGE);
    expect(box.messages.length).toBe(1);
  });

  test("a connection the server resets is an error that says so", async () => {
    box.answers.set("RCPT", "reset");
    const said = TELLS_FAILURES ? /: .*ECONNRESET/ : /: the server closed the connection$/;
    await rejects(near().send(box.url(), MESSAGE), said);
  });

  test("an answer is SMTP only when its line starts with the code, and an error shows 80 characters of it", async () => {
    box.answers.set("RCPT", "hello 250 ok");
    await rejects(near().send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: not an SMTP answer: "hello 250 ok"$/);
    box.answers.set("RCPT", `hello ${"x".repeat(100)}`);
    await rejects(near().send(box.url(), MESSAGE), /: not an SMTP answer: "hello x{74}"$/);
  });

  test("the first line of the answer to EHLO names the server and offers nothing", async () => {
    box.name = "AUTH PLAIN";
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), /^127\.0\.0\.1: the server offers no way to log in/);
  });

  test("a recipient the server will forward is not refused", async () => {
    box.answers.set("RCPT", "251 will forward");
    const sent = await near().send(box.url(), MESSAGE);
    expect(sent.refused).toEqual({});
  });

  test("a message the server refuses after its data is an error that names it", async () => {
    box.answers.set("END", "554 looks like spam");
    await rejects(near().send(box.url(), MESSAGE), new SmtpError("the message: the server answered 554 looks like spam"));
  });

  test("an error of the dialogue keeps its cause", async () => {
    box.answers.set("RCPT", "hello there");
    const error = await near().send(box.url(), MESSAGE).catch((e: unknown) => e);
    expect(error instanceof SmtpError && error.cause instanceof Error ? error.cause.message : error).toBe('not an SMTP answer: "hello there"');
  });

  test("the TLS session asks for the server by its name", async () => {
    box.offers = ["STARTTLS"];
    await far({ caFile: join(folder, "cert.pem") }).send(box.url("relay.test"), MESSAGE);
    expect(box.servernames).toEqual(["relay.test"]);
  });

  test("a server that opens no TLS session in time is an error, and the connection is closed", async () => {
    let left: Promise<void> = Promise.resolve();
    const silent = createServer((socket) => {
      // Read, or the end of the connection is never seen.
      socket.resume();
      left = new Promise((resolve) => socket.on("close", () => { resolve(); }));
    });
    const port = await listening(silent);
    try {
      await rejects(
        far({ timeout: 100 }).send(`smtps://relay.test:${String(port)}`, MESSAGE),
        new SmtpError(`relay.test:${String(port)}: no connection (203.0.113.5: TLS: no TLS session within 100 ms)`),
      );
      await left;
    } finally {
      silent.close();
    }
  });

  test("the connection is closed after an error, in clear or in TLS", async () => {
    box.answers.set("MAIL", "451 later");
    await rejects(near().send(box.url(), MESSAGE), /MAIL FROM/);
    await box.closed();
    box.offers = ["STARTTLS"];
    await rejects(far({ caFile: join(folder, "cert.pem") }).send(box.url("relay.test"), MESSAGE), /MAIL FROM/);
    await box.closed();
    await rejects(far().send(`smtps://relay.test:${String(box.tlsPort)}`, MESSAGE), /: TLS: /);
    await box.closed();
  });

  test("each address that fails is in the error", async () => {
    const closed = createServer();
    const port = await listening(closed);
    await new Promise((resolve) => closed.close(resolve));
    const client = far({ resolve: resolver({ "relay.test": ["203.0.113.5", "203.0.113.6"] }) });
    await rejects(client.send(`smtp://relay.test:${String(port)}`, MESSAGE), /\(203\.0\.113\.5: [^;]+; 203\.0\.113\.6: [^;]+\)$/);
  });

  test.each([
    ["AUTH", "AUTH LOGIN"],
    ["USER", "AUTH LOGIN (user)"],
    ["PASSWORD", "AUTH LOGIN (password)"],
  ])("a LOGIN step the server refuses is named: %s", async (step, said) => {
    box.offers = ["AUTH LOGIN"];
    box.answers.set(step, "535 no");
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), new SmtpError(`${said}: the server answered 535`));
  });

  test.each([
    'Bob <bob@example.com> dev@example.com',
    'Bob"Smith, Bob" <bob@example.com>',
  ])("an item with more than one name and address is refused: %j", async (item) => {
    await rejects(near().send(box.url(), { ...MESSAGE, to: [item] }), /is not one address/);
  });

  test.each([
    '"Bob \\"the boss\\"" <bob@example.com>',
    '"Smith, Bob"<bob@example.com>',
    '"Bob\\ Lee" <bob@example.com>',
  ])("a quoted name with escapes or without a space is one address: %j", async (item) => {
    await near().send(box.url(), { ...MESSAGE, to: [item] });
    expect(box.messages[0]?.to).toEqual(["bob@example.com"]);
  });

  test("a TLS error keeps its cause", async () => {
    box.offers = ["STARTTLS"];
    const error = await far().send(box.url("relay.test"), MESSAGE).catch((e: unknown) => e);
    const cause = error instanceof SmtpError && error.cause instanceof Error ? error.cause.cause : undefined;
    expect(cause instanceof Error ? cause.message : cause).toMatch(/certificate/);
  });

  test.each([
    ['a"b.csv', "a%22b.csv"],
    ["a\\b.csv", "a%5Cb.csv"],
  ])("an attachment name with a quote or a backslash is encoded: %j", async (name, encoded) => {
    await near().send(box.url(), { ...MESSAGE, attachments: [{ name, contentType: "text/csv", content: Buffer.from("a") }] });
    const raw = box.messages[0]?.raw ?? "";
    expect(raw).toContain(`filename*=utf-8''${encoded}\r\n`);
    expect(attachmentsOf(raw).map((attachment) => attachment.name)).toEqual([name]);
  });

  test("the characters RFC 5987 keeps out of a name are encoded too", async () => {
    const name = "l'été (1)*.csv";
    await near().send(box.url(), { ...MESSAGE, attachments: [{ name, contentType: "text/csv", content: Buffer.from("a") }] });
    const raw = box.messages[0]?.raw ?? "";
    expect(raw).toContain("filename*=utf-8''l%27%C3%A9t%C3%A9%20%281%29%2A.csv\r\n");
    expect(attachmentsOf(raw).map((attachment) => attachment.name)).toEqual([name]);
  });

  test.each(["text/csv\r\nBcc: all@example.com", "text/csv; charset=utf-8", "csv", "", `text/${"x".repeat(128)}`, `${"x".repeat(128)}/csv`])(
    "an attachment type that is not type/subtype is refused before any connection: %j",
    async (contentType) => {
      await rejects(
        near().send(box.url(), { ...MESSAGE, attachments: [{ name: "a.csv", contentType, content: Buffer.from("a") }] }),
        new SmtpError(`${JSON.stringify(contentType)} is not a media type (type/subtype)`),
      );
      expect(box.commands).toEqual([]);
    },
  );

  test.each([`application/vnd.${"x".repeat(123)}`, `${"x".repeat(127)}/csv`])(
    "a media type has 127 characters on each side at most: %s",
    async (contentType) => {
      await near().send(box.url(), { ...MESSAGE, attachments: [{ name: "a.bin", contentType, content: Buffer.from("a") }] });
      expect(attachmentsOf(box.messages[0]?.raw ?? "").map((attachment) => attachment.type)).toEqual([contentType]);
    },
  );

  /** Sends a message to the mailbox: these parts over a plain one. */
  const sending = (parts: Partial<Message> = {}): Promise<SentMessage> =>
    near().send(box.url(), { sender: "flows@example.com", to: ["ops@example.com"], subject: "T", text: "x", ...parts });

  test.each([
    ['x"\r\nBcc: e@example.com', 'x"Bcc: e@example.com'],
    ...NOISE.map((noise) => [`a${noise}.csv`, "a.csv"]),
    ...HALF_PAIRS.map((half) => [`a${half}.csv`, "a.csv"]),
  ])("an attachment name arrives without its controls, line breaks and half pairs: %j", async (name, sent) => {
    await sending({ attachments: [{ name, contentType: "text/csv", content: Buffer.from("a") }] });
    expect(attachmentsOf(box.messages[0]?.raw ?? "").map((attachment) => attachment.name)).toEqual([sent]);
    expect(box.messages[0]?.to).toEqual(["ops@example.com"]);
  });

  test.each(["a b.csv", "a b.csv", "\u{1f600}.csv"])("an attachment name of printable characters goes: %j", async (name) => {
    await sending({ attachments: [{ name, contentType: "text/csv", content: Buffer.from("a") }] });
    expect(attachmentsOf(box.messages[0]?.raw ?? "").map((attachment) => attachment.name)).toEqual([name]);
  });

  test.each(["multipart/mixed", "message/rfc822", "Multipart/Mixed"])("a multipart or a message is no type of attachment: %s", async (contentType) => {
    await rejects(
      sending({ attachments: [{ name: "a.eml", contentType, content: Buffer.from("a") }] }),
      new SmtpError(`${JSON.stringify(contentType)} is no type of a file: multipart/… and message/… are not`),
    );
    expect(box.commands).toEqual([]);
  });

  test.each(["multipartx/mixed", "messages/a", "application/message", "xmessage/a"])("a type near multipart or message goes: %s", async (contentType) => {
    await sending({ attachments: [{ name: "a.bin", contentType, content: Buffer.from("a") }] });
    expect(attachmentsOf(box.messages[0]?.raw ?? "").map((attachment) => attachment.type)).toEqual([contentType]);
  });

  test.each(["Acme: Billing", "Acme (x", "J. Smith", "a[b]"])("an ASCII display name with a special character is quoted: %s", async (name) => {
    await sending({ sender: `${name} <billing@example.com>` });
    expect(leaves(box.messages[0]?.raw ?? "")[0]?.headers.get("from")).toBe(`"${name}" <billing@example.com>`);
  });

  test("a display name with accents and a special character arrives readable", async () => {
    await sending({ sender: "Équipe: Données <data@example.com>" });
    const from = leaves(box.messages[0]?.raw ?? "")[0]?.headers.get("from") ?? "";
    const words = from.slice(0, from.lastIndexOf(" <")).split(" ").map((word) => Buffer.from(between(word, "=?utf-8?B?", "?="), "base64").toString("utf8"));
    expect([words.join(""), from.slice(from.lastIndexOf(" <") + 1)]).toEqual(["Équipe: Données", "<data@example.com>"]);
  });

  test.each([
    ['"René" <data@example.com>', "René"],
    ['"Café, Inc" <data@example.com>', "Café, Inc"],
    ['"Ren\\"é" <data@example.com>', 'Ren"é'],
  ])("a quoted display name with accents arrives without its quotes: %s", async (sender, name) => {
    await sending({ sender });
    const from = leaves(box.messages[0]?.raw ?? "")[0]?.headers.get("from") ?? "";
    const words = from.slice(0, from.lastIndexOf(" <")).split(" ").map((word) => Buffer.from(between(word, "=?utf-8?B?", "?="), "base64").toString("utf8"));
    expect([words.join(""), from.slice(from.lastIndexOf(" <") + 1)]).toEqual([name, "<data@example.com>"]);
  });

  test.each(["close", "silence", "500 no"])("a message the server took is sent, whatever QUIT gets: %s", async (answer) => {
    box.answers.set("QUIT", answer);
    const sent = await new SmtpClient(Egress.Any, { timeout: 200 }).send(box.url(), MESSAGE);
    expect(sent.messageId).toMatch(/^<.+@example\.com>$/);
    expect([box.messages.length, box.commands.at(-1)]).toEqual([1, "QUIT"]);
  });

  /** A message of about 16 MB once in base64: well over what the system holds for a socket. */
  const large = { ...MESSAGE, attachments: [{ name: "big.bin", contentType: "application/octet-stream", content: Buffer.alloc(12_000_000, "a") }] };

  test("a large message goes to a server that reads it slower than the timeout", async () => {
    box.slowly = true;
    // Each pause within the timeout of 1 s, the two over it.
    await new SmtpClient(Egress.Any, { timeout: 1000 }).send(box.url(), large);
    expect(box.messages.length).toBe(1);
  }, 20_000);

  test("a server that reads nothing of the message fails the sending within the timeout", async () => {
    box.stalls = true;
    await rejects(new SmtpClient(Egress.Any, { timeout: 500 }).send(box.url(), large), /^127\.0\.0\.1:\d+: the server read nothing within 500 ms$/);
  }, 20_000);

  test("a server that answers over 100 lines while the client sends fails the sending at once", async () => {
    box.stalls = true;
    box.chatters = true;
    await rejects(new SmtpClient(Egress.Any, { timeout: 5000 }).send(box.url(), large), /^127\.0\.0\.1:\d+: not an SMTP answer: over 100 lines$/);
  }, 20_000);

  test("a server that closes the connection during the message fails the sending", async () => {
    box.drops = true;
    // The system says it as the pipe broken, the connection reset or closed, by when it saw it.
    await rejects(near().send(box.url(), large), /^127\.0\.0\.1:\d+: (write EPIPE|.*ECONNRESET.*|the server closed the connection)$/);
  }, 20_000);

  test("an answer line of 8,192 bytes with its CRLF goes, one more is no SMTP answer", async () => {
    box.answers.set("EHLO", `250 ${"é".repeat(4093)}`);
    await sending();
    box.answers.set("EHLO", `250 ${"é".repeat(4093)}a`);
    await rejects(sending(), /^127\.0\.0\.1:\d+: not an SMTP answer: a line over 8192 bytes$/);
  });

  test("an answer line of 8,192 bytes cut between its CR and its LF goes", async () => {
    box.answers.set("GREETING", `220 ${"x".repeat(8186)}`);
    box.stutters = 8191;
    await sending();
    expect(box.messages.length).toBe(1);
  });

  test("an answer line of 8,192 bytes that are no UTF-8 goes, one more is no SMTP answer", async () => {
    box.encoding = "latin1";
    box.answers.set("GREETING", `220 ${"\u00e9".repeat(8186)}`);
    await sending();
    expect(box.messages.length).toBe(1);
    box.answers.set("GREETING", `220 ${"\u00e9".repeat(8187)}`);
    await rejects(sending(), /^127\.0\.0\.1:\d+: not an SMTP answer: a line over 8192 bytes$/);
  });

  test("a line that never ends is no SMTP answer", async () => {
    box.answers.set("EHLO", "endless");
    await rejects(sending(), /^127\.0\.0\.1:\d+: not an SMTP answer: a line over 8192 bytes$/);
  });

  test("an answer of 100 lines goes, one of 101 is no SMTP answer", async () => {
    const answer = (lines: number): string => [...Array.from({ length: lines - 1 }, () => "250-x"), "250 HELP"].join("\r\n");
    box.answers.set("EHLO", answer(100));
    await sending();
    box.answers.set("EHLO", answer(101));
    await rejects(sending(), /^127\.0\.0\.1:\d+: not an SMTP answer: over 100 lines$/);
    box.answers.set("EHLO", `trickle:${answer(101)}`);
    await rejects(sending(), /^127\.0\.0\.1:\d+: not an SMTP answer: over 100 lines$/);
  });

  test("an answer cut inside a character arrives whole", async () => {
    box.answers.set("RCPT", "split:550 café fermé");
    await rejects(sending(), /^the server refused every recipient: ops@example\.com \(550 café fermé\)$/);
  });

  test("a server that refuses EHLO gets HELO and the message", async () => {
    box.answers.set("EHLO", "502 not implemented");
    await sending();
    expect(box.commands.slice(0, 3)).toEqual(["EHLO", "HELO", "MAIL"]);
    expect(box.messages.length).toBe(1);
  });

  test("a server that refuses EHLO offers neither STARTTLS nor a login", async () => {
    box.answers.set("EHLO", "502 not implemented");
    await rejects(far().send(box.url("relay.test"), MESSAGE), /^relay\.test:\d+ does not offer STARTTLS: /);
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), /^127\.0\.0\.1: the server offers no way to log in/);
  });

  test("the message id is in the domain of the sender and names no machine", async () => {
    const sent = await sending({ sender: "Robot <robot@example.org>" });
    expect(sent.messageId).toMatch(/^<[0-9a-f-]{36}@example\.org>$/);
  });

  test("the client says localhost after EHLO and never the name of its machine", async () => {
    await sending();
    expect(box.hellos).toEqual(["localhost"]);
  });

  test("a recipient named twice gets the message once", async () => {
    await sending({ to: ["ops@example.com"], cc: ["Ops <ops@example.com>"], bcc: ["ops@example.com"] });
    expect(box.commands.filter((command) => command === "RCPT").length).toBe(1);
    expect(box.messages[0]?.to).toEqual(["ops@example.com"]);
  });

  test("a refused recipient named twice is every recipient", async () => {
    box.refused.add("gone@example.com");
    await rejects(
      sending({ to: ["gone@example.com"], cc: ["gone@example.com"] }),
      new SmtpError("the server refused every recipient: gone@example.com (550 no such user)"),
    );
    expect(box.commands).not.toContain("DATA");
  });

  test("a header line has 998 characters at most", async () => {
    // A name of one word goes alone on its line, after a space.
    await sending({ sender: `${"N".repeat(997)} <flows@example.com>` });
    await rejects(
      sending({ sender: `${"N".repeat(998)} <flows@example.com>` }),
      new SmtpError("the message has a header line over 998 characters"),
    );
    expect(box.messages.length).toBe(1);
    expect(box.commands.filter((command) => command === "EHLO").length).toBe(1);
  });

  const words = Array.from({ length: 300 }, () => "mot").join(" ");
  const names = Array.from({ length: 300 }, () => "Nom").join(" ");
  const longFile = `${"f".repeat(1200)}.csv`;
  const longAccentedFile = `${"é".repeat(600)}.csv`;
  test.each([
    ["subject of words", { subject: words }, "subject", words],
    ["subject of one word", { subject: "x".repeat(1200) }, "subject", "x".repeat(1200)],
    ["name of words", { sender: `${names} <flows@example.com>` }, "from", `${names} <flows@example.com>`],
    ["file name", { attachments: [{ name: longFile, contentType: "text/csv", content: Buffer.from("a") }] }, "file", longFile],
    [
      "accented file name",
      { attachments: [{ name: longAccentedFile, contentType: "text/csv", content: Buffer.from("a") }] },
      "file",
      longAccentedFile,
    ],
  ] as const)("a long header is folded and arrives whole: %s", async (_case, parts: Partial<Message>, where, value) => {
    await sending(parts);
    const raw = box.messages[0]?.raw ?? "";
    expect(raw.split("\r\n").filter((line) => line.length > 78)).toEqual([]);
    const got = where === "file" ? attachmentsOf(raw)[0]?.name : decodedHeader(leaves(raw)[0]?.headers.get(where) ?? "");
    expect(got).toBe(value);
  });

  test("a long address goes whole on a line of its own", async () => {
    const address = `${"a".repeat(90)}@example.com`;
    await sending({ to: [address] });
    expect(box.messages[0]?.to).toEqual([address]);
    expect(box.messages[0]?.raw).toContain(`\r\nTo:\r\n ${address}\r\n`);
  });

  test.each(["sender", "to", "cc", "bcc", "replyTo"])("an address with accents needs a server that offers SMTPUTF8: %s", async (field) => {
    const one = field === "sender" || field === "replyTo";
    await rejects(
      sending({ [field]: one ? "andré@example.com" : ["andré@example.com"] }),
      new SmtpError(`127.0.0.1:${String(box.port)}: an address has non-ASCII characters, and the server does not offer SMTPUTF8`),
    );
    expect(box.mails).toEqual([]);
  });

  test("an address with accents goes to a server that offers SMTPUTF8", async () => {
    box.offers = ["SMTPUTF8", "8BITMIME"];
    await sending({ to: ["andré@example.com"] });
    expect(box.mails[0]).toContain(" SMTPUTF8");
    expect(box.messages[0]?.to).toEqual(["andré@example.com"]);
  });

  test.each([
    ["sender", "From"],
    ["to", "To"],
    ["cc", "Cc"],
    ["bcc", undefined],
    ["replyTo", "Reply-To"],
  ] as const)("an address with accents in %s goes whole with SMTPUTF8", async (part, header) => {
    box.offers = ["SMTPUTF8", "8BITMIME"];
    const address = "andré@example.com";
    await sending(part === "sender" || part === "replyTo" ? { [part]: address } : { [part]: [address] });
    expect(box.mails[0]?.toUpperCase().split(" ").slice(2)).toContain("SMTPUTF8");
    if (header === undefined) {
      expect(box.messages[0]?.to).toContain(address);
    } else {
      expect(`\r\n${box.messages[0]?.raw ?? ""}`).toContain(`\r\n${header}: ${address}\r\n`);
    }
  });

  /** The lines of the Subject header of a message as sent. */
  const subjectLines = (raw: string): string[] => {
    const lines = (raw.split("\r\n\r\n")[0] ?? "").split("\r\n");
    const start = lines.findIndex((line) => line.startsWith("Subject:"));
    const after = lines.slice(start + 1);
    const end = after.findIndex((line) => !line.startsWith(" "));
    return [lines[start] ?? "", ...(end === -1 ? after : after.slice(0, end))];
  };

  test.each([
    "flow d\u00e9j\u00e0 du \u00e9chou\u00e9, d\u00e9j\u00e0 : n\u00b0 \u00e9t\u00e9 r\u00e9sum\u00e9",
    `Votre document https://example.com/${"a".repeat(45)} est pr\u00eat, d\u00e9j\u00e0 sign\u00e9`,
    "sign\u00e9 \u00e9quipe sign\u00e9 \u00e9t\u00e9 d\u00e9j\u00e0 document \u00e0",
    `${"\u{1f600} ".repeat(20)}fin`,
  ])("a long text with accents keeps each of its spaces: %s", async (text) => {
    await sending({ subject: text, sender: `"${text}" <flows@example.com>` });
    const head = (box.messages[0]?.raw ?? "").split("\r\n\r\n")[0]?.replaceAll("\r\n ", " ").split("\r\n") ?? [];
    const value = (name: string) => decodedHeader(head.find((line) => line.startsWith(name))?.slice(name.length) ?? "");
    expect([value("Subject: "), value("From: ")]).toEqual([text, `${text} <flows@example.com>`]);
  });

  test("a header line is counted in bytes", async () => {
    box.offers = ["SMTPUTF8", "8BITMIME"];
    await sending({ to: [`${"\u00e9".repeat(492)}@example.com`] });
    expect(box.messages.length).toBe(1);
    await rejects(sending({ to: [`${"\u00e9".repeat(493)}@example.com`] }), new SmtpError("the message has a header line over 998 characters"));
  });

  test("a header line of 78 characters stays whole and one more is folded", async () => {
    const words = `${Array.from({ length: 17 }, () => "mot").join(" ")}ab`;
    await sending({ subject: words });
    await sending({ subject: `${words}c` });
    expect(subjectLines(box.messages[0]?.raw ?? "").map((line) => line.length)).toEqual([78]);
    const folded = subjectLines(box.messages[1]?.raw ?? "");
    expect([folded.length, folded.every((line) => line.length <= 78)]).toEqual([2, true]);
  });

  test.each([
    [`${"a".repeat(30)} ${"b".repeat(30)} ${"c".repeat(30)}`, [`Subject: ${"a".repeat(30)} ${"b".repeat(30)}`, ` ${"c".repeat(30)}`]],
    [`${"a".repeat(69)} c`, [`Subject: ${"a".repeat(69)}`, " c"]],
    [`${"a".repeat(10)} ${"b".repeat(59)} c`, [`Subject: ${"a".repeat(10)}`, ` ${"b".repeat(59)} c`]],
    [`\u00e9${"a".repeat(37)}`, ["Subject: =?utf-8?B?w6lhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh?="]],
    [`\u00e9${"a".repeat(38)}`, ["Subject: =?utf-8?B?w6lhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh?=", " =?utf-8?B?YQ==?="]],
  ])("a subject is cut at the last place that fits: %s", async (subject, lines) => {
    await sending({ subject });
    expect(subjectLines(box.messages[0]?.raw ?? "")).toEqual(lines);
  });

  test("a line with no space that fits is folded before the next one", async () => {
    await sending({ sender: `${"N".repeat(90)} x y <flows@example.com>` });
    expect(box.messages[0]?.raw).toStartWith(`From:\r\n ${"N".repeat(90)}\r\n x y <flows@example.com>\r\nTo: `);
  });

  test("a word of 77 characters goes as written and one of 78 is encoded", async () => {
    await sending({ subject: `a ${"x".repeat(77)}` });
    await sending({ subject: `a ${"x".repeat(78)}` });
    expect(subjectLines(box.messages[0]?.raw ?? "")).toContain(` ${"x".repeat(77)}`);
    const raw = box.messages[1]?.raw ?? "";
    expect(raw).not.toContain("x".repeat(78));
    expect(decodedHeader(leaves(raw)[0]?.headers.get("subject") ?? "")).toBe(`a ${"x".repeat(78)}`);
  });

  test("an ASCII message asks for no SMTPUTF8", async () => {
    await sending();
    expect(box.mails.map((mail) => mail.toUpperCase())).toEqual(["MAIL FROM:<FLOWS@EXAMPLE.COM>"]);
  });

  test.each([
    ["a".repeat(56), ` filename="${"a".repeat(56)}"`],
    ["a".repeat(57), `\r\n filename*0*=utf-8''${"a".repeat(56)};\r\n filename*1*=a`],
    ["a".repeat(112), `\r\n filename*0*=utf-8''${"a".repeat(56)};\r\n filename*1*=${"a".repeat(56)}`],
    [`${"é".repeat(9)}ab`, ` filename*=utf-8''${"%C3%A9".repeat(9)}ab`],
    [`${"é".repeat(9)}abc`, `\r\n filename*0*=utf-8''${"%C3%A9".repeat(9)}ab;\r\n filename*1*=c`],
    [`${"a".repeat(53)}é`, `\r\n filename*0*=utf-8''${"a".repeat(53)}%C3;\r\n filename*1*=%A9`],
    [`${"a".repeat(54)}é`, `\r\n filename*0*=utf-8''${"a".repeat(54)};\r\n filename*1*=%C3%A9`],
  ])("a file name goes in pieces of 56 characters at most, never inside a %%XX: %s", async (name, written) => {
    await sending({ attachments: [{ name, contentType: "text/csv", content: Buffer.from("a") }] });
    const raw = box.messages[0]?.raw ?? "";
    expect(raw).toContain(`Content-Disposition: attachment;${written}\r\n`);
    expect(attachmentsOf(raw).map((attachment) => attachment.name)).toEqual([name]);
  });

  test("a long accented file name goes in pieces of whole characters", async () => {
    await sending({ attachments: [{ name: `${"é".repeat(600)}.csv`, contentType: "text/csv", content: Buffer.from("a") }] });
    const raw = box.messages[0]?.raw ?? "";
    // 3,600 encoded characters: 66 pieces of 9 é, then 6 é and ".csv".
    expect(raw).toContain(`;\r\n filename*66*=${"%C3%A9".repeat(6)}.csv\r\n`);
    expect(raw).not.toContain("filename*67*");
  });
});
