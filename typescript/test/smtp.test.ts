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
import { rejects, resolver } from "./helpers.ts";

/** A message a mailbox kept. */
interface Kept {
  readonly from: string;
  readonly to: readonly string[];
  readonly raw: string;
}

function between(text: string, open: string, close: string): string {
  return text.split(open)[1]?.split(close)[0] ?? "";
}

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
      const encoded = disposition.split("filename*=utf-8''")[1];
      const name = encoded === undefined ? between(disposition, 'filename="', '"') : decodeURIComponent(encoded);
      return { name, type: (leaf.headers.get("content-type") ?? "").split(";")[0] ?? "", content: leaf.body.toString("utf8") };
    });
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
  /** It sends its greeting in two pieces. */
  stutters = false;
  /** The server names TLS clients asked for. */
  readonly servernames: (string | false | null)[] = [];
  /** The recipients it refuses, with `550 no such user`. */
  readonly refused = new Set<string>();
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
        } else if (forced !== "silence") {
          say(forced);
        }
      } else if (verb === "EHLO") {
        say([`250-${this.name}`, ...this.offers.map((extension) => `250-${extension}`), "250 HELP"].join("\r\n"));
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
        from = between(line, "<", ">");
        to = [];
        say("250 ok");
      } else if (verb === "RCPT") {
        const recipient = between(line, "<", ">");
        if (this.refused.has(recipient)) {
          say("550 no such user");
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
    socket.on("data", (chunk: Uint8Array) => {
      const lines = (pending + Buffer.from(chunk).toString("utf8")).split("\r\n");
      pending = lines.pop() ?? "";
      lines.forEach(take);
    });
    if (greets && this.stutters) {
      socket.write("22");
      setTimeout(() => { socket.write("0 local\r\n"); }, 50);
    } else if (greets) {
      say(this.answers.get("GREETING") ?? "220 local");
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
      timeout: 2000,
      resolve: resolver({ "relay.test": ["203.0.113.5"], "inside.test": ["10.0.0.5"], "void.test": [] }),
      dial: (): Address => ({ address: "127.0.0.1", family: 4 }),
      ...options,
    });
  const near = (): SmtpClient => new SmtpClient(Egress.Any, { timeout: 2000 });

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
    await rejects(far().send(box.url("relay.test"), MESSAGE), /^relay\.test:\d+: Error: TLS: /);
    const other = far({ caFile: join(folder, "cert.pem"), resolve: resolver({ "other.test": ["203.0.113.6"] }) });
    await rejects(other.send(box.url("other.test"), MESSAGE), /^other\.test:\d+: Error: TLS: /);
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
    await rejects(far().send(url, MESSAGE), /^relay\.test:\d+: no connection \(203\.0\.113\.5: Error: TLS: /);
    await rejects(near().send(`smtps://127.0.0.1:${String(box.port)}`, MESSAGE), /no connection \(127\.0\.0\.1: Error: TLS: /);
    expect(box.messages.length).toBe(1);
  });

  test("the user of the URL logs in by LOGIN when the server offers it alone", async () => {
    box.offers = ["AUTH LOGIN"];
    await near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE);
    expect(box.commands.slice(0, 3)).toEqual(["EHLO", "AUTH", "LOGIN bot secret"]);
    expect(box.messages.length).toBe(1);
  });

  test("a login the server refuses or does not offer is an error that shows no password", async () => {
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), /^127\.0\.0\.1: the server offers no way to log in/);
    box.offers = ["AUTH PLAIN"];
    box.answers.set("AUTH", "535 bad credentials");
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), new SmtpError("AUTH PLAIN: the server answered 535 bad credentials"));
    expect(box.messages).toEqual([]);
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
    await rejects(near().send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: Error: not an SMTP answer: "hello there"/);
    box.answers.set("RCPT", "close");
    await rejects(near().send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: Error: the server closed the connection/);
    box.answers.set("RCPT", "silence");
    const hasty = new SmtpClient(Egress.Any, { timeout: 100 });
    await rejects(hasty.send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: Error: no answer within 100 ms/);
    expect(box.messages).toEqual([]);
  });

  test.each([
    ["http://127.0.0.1", /starts with smtp:\/\/ or smtps:\/\//],
    ["not a url", /starts with smtp:\/\/ or smtps:\/\//],
    ["smtp://", /starts with smtp:\/\/ or smtps:\/\/|has no host/],
    ["smtp://bot:%zz@127.0.0.1", /is not percent-encoded/],
  ])("the URL %s is refused", async (url, why) => {
    await rejects(near().send(url, MESSAGE), why);
  });

  test("a message has a recipient, addresses and a subject of one line", async () => {
    await rejects(near().send(box.url(), { ...MESSAGE, to: [] }), /one recipient at least/);
    await rejects(near().send(box.url(), { ...MESSAGE, to: ["ops@example.com>\r\nRCPT TO:<all@example.com"] }), /is not one address/);
    await rejects(near().send(box.url(), { ...MESSAGE, sender: "flows" }), /"flows" is not one address/);
    await rejects(near().send(box.url(), { ...MESSAGE, subject: "Rates\r\nBcc: all@example.com" }), /not one line: its subject/);
    expect(box.commands).toEqual([]);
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
  });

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

  test.each(["ops@example.com, dev@example.com", "Smith, Bob <bob@example.com>", "ops", ""])(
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
  });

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
    box.stutters = true;
    await near().send(box.url(), MESSAGE);
    expect(box.messages.length).toBe(1);
  });

  test("a connection the server resets is an error that says so", async () => {
    box.answers.set("RCPT", "reset");
    // Bun before 1.4 tells a reset as a close.
    const said = Bun.semver.satisfies(Bun.version, ">=1.4") ? /: Error: .*ECONNRESET/ : /: Error: the server closed the connection$/;
    await rejects(near().send(box.url(), MESSAGE), said);
  });

  test("an answer is SMTP only when its line starts with the code, and an error shows 80 characters of it", async () => {
    box.answers.set("RCPT", "hello 250 ok");
    await rejects(near().send(box.url(), MESSAGE), /^127\.0\.0\.1:\d+: Error: not an SMTP answer: "hello 250 ok"$/);
    box.answers.set("RCPT", `hello ${"x".repeat(100)}`);
    await rejects(near().send(box.url(), MESSAGE), /: Error: not an SMTP answer: "hello x{74}"$/);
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

  test("a server that opens no TLS session in time is an error", async () => {
    const silent = createServer(() => undefined);
    const port = await listening(silent);
    try {
      await rejects(
        far({ timeout: 100 }).send(`smtps://relay.test:${String(port)}`, MESSAGE),
        new SmtpError(`relay.test:${String(port)}: no connection (203.0.113.5: Error: TLS: Error: no TLS session within 100 ms)`),
      );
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
    await rejects(far().send(`smtps://relay.test:${String(box.tlsPort)}`, MESSAGE), /Error: TLS: /);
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
    ["USER", "AUTH LOGIN (user)"],
    ["PASSWORD", "AUTH LOGIN (password)"],
  ])("a LOGIN step the server refuses is named: %s", async (step, said) => {
    box.offers = ["AUTH LOGIN"];
    box.answers.set(step, "535 no");
    await rejects(near().send(box.url("127.0.0.1", "bot:secret@"), MESSAGE), new SmtpError(`${said}: the server answered 535 no`));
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
  ])("a quoted name with escapes or without a space is one address: %j", async (item) => {
    await near().send(box.url(), { ...MESSAGE, to: [item] });
    expect(box.messages[0]?.to).toEqual(["bob@example.com"]);
  });
});
