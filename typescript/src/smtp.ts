/**
 * An SMTP client for actions, on Bun's `node:net` and `node:tls` only.
 *
 * It follows the same rules as the HTTP client: the hosts the step may
 * reach, public addresses only on a shared worker, and a connection to an
 * address checked. A message leaves this machine encrypted: `smtps://` (TLS
 * from the first byte) or `smtp://` with STARTTLS, which the server must
 * offer. In clear, it goes to this machine only, or to a host the step names
 * in `network.plain`.
 */

import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { connect as netConnect, isIP, type Socket } from "node:net";
import { checkServerIdentity, connect as tlsConnect } from "node:tls";

import { ActionError, SmtpError } from "./errors.ts";
import { type Address, checkPublic, Egress, type Resolve, systemResolve } from "./http.ts";
import { type AllowedHosts, clearAllowed } from "./network.ts";

export interface SmtpOptions {
  /** The only hosts the step reaches; undefined: any host. */
  readonly allowed?: AllowedHosts | undefined;
  /** The hosts the step reaches in clear, beside this machine. */
  readonly plain?: AllowedHosts | undefined;
  /** Per connection and answer of the server, in milliseconds. */
  readonly timeout?: number;
  /** A file of CA certificates to trust instead of the system's. */
  readonly caFile?: string;
  /** The most bytes of a message as sent: 25 MB by default, what Gmail takes. */
  readonly maxSize?: number;
  readonly resolve?: Resolve;
  /** Where a connection to a checked address goes (tests only). */
  readonly dial?: (address: Address) => Address;
}

/** A file joined to a message: its name, its media type (`text/csv`) and its bytes. */
export interface Attachment {
  readonly name: string;
  readonly contentType: string;
  readonly content: Uint8Array;
}

/** One message: its text, and an HTML alternative to it. */
export interface Message {
  readonly sender: string;
  readonly to: readonly string[];
  /** Copies: in the Cc header, and recipients. */
  readonly cc?: readonly string[];
  /** Blind copies: recipients, in no header. */
  readonly bcc?: readonly string[];
  /** The address an answer goes to. */
  readonly replyTo?: string;
  /** Files joined to it, in this order. */
  readonly attachments?: readonly Attachment[];
  readonly subject: string;
  readonly text?: string;
  readonly html?: string;
}

/** A message the server took: the recipients it refused, each with its answer (`550 no such user`). The others got it. */
export interface SentMessage {
  /** Its `Message-ID` header, `<…@…>`. */
  readonly messageId: string;
  readonly refused: Readonly<Record<string, string>>;
}

interface Server {
  /** `smtps://`: TLS from the first byte. */
  readonly tls: boolean;
  readonly host: string;
  readonly port: number;
  readonly user: string | undefined;
  readonly password: string;
}

const PORTS: ReadonlyMap<string, number> = new Map([
  ["smtp:", 587],
  ["smtps:", 465],
]);
/**
 * What a subject, a display name or a file name loses: a control character of
 * C0, DEL or C1, or a line break (Python's `str.splitlines` cuts at U+2028, U+2029).
 */
const NOISE = /[\x00-\x1f\x7f-\x9f\u2028\u2029]/g;
/** What starts an encoded word (RFC 2047): its `?` goes too, a mail reader would decode what `NOISE` did not see. */
const WORD_START = /=\?+/g;
/** The same in a display name, whose quoted form may escape the `?`. */
// eslint-disable-next-line security/detect-unsafe-regex -- each turn ends by a question mark: one way to match, linear time
const NAME_WORD_START = /=(?:\\?\?)+/g;
/**
 * A run of spaces of a subject, and of a display name, whose quoted form may
 * escape them: a header folded inside a long one has a line of spaces alone,
 * which RFC 5322 §3.2.2 forbids.
 */
const SPACES = / {2,}/g;
// eslint-disable-next-line security/detect-unsafe-regex -- each turn ends by a space: one way to match, linear time
const NAME_SPACES = / (?:\\? )+/g;
// One address, alone or after a display name, plain or quoted: the grammar of
// the Python library too. A comma, a semicolon or a parenthesis in it would
// make a mail reader see two addresses, or a comment; a colon, a group: smtplib
// sends `group:a@b` to `a@b`. `\s` is not the same set in Python and JavaScript:
// U+FEFF is named, and every control character.
// An encoded word in it would be read as another address; a backslash escapes
// the character after it, the `>` of the header too.
const ADDRESS_SOURCE = String.raw`(?!\S*=\?)[^\s<>@,;:()"\\\x00-\x1f\x7f-\x9f\ufeff]+@[^\s<>@,;:()"\\\x00-\x1f\x7f-\x9f\ufeff]+`;
// eslint-disable-next-line security/detect-non-literal-regexp -- built from the constant above only
const ADDRESS = new RegExp(`^${ADDRESS_SOURCE}$`);
/** `Name <a@b>`: a name, plain or quoted, then an address in angle brackets. */
// eslint-disable-next-line security/detect-non-literal-regexp -- built from the constant above only
const NAMED = new RegExp(String.raw`^([^"<>@,;\\]*|[ \t]*"(?:[^"\\]|\\[\s\S])*"[ \t]*)<(${ADDRESS_SOURCE})>$`);
/** Half of a UTF-16 pair alone: `u` reads a whole pair as one character. */
const HALF_PAIR = /[\ud800-\udfff]/gu;
const ASCII = /^[\x20-\x7e]*$/;
/** What RFC 5322 keeps out of a plain display name: `Acme: Billing` would read as a group, `Acme (x` as a comment. */
const SPECIALS = /[()<>[\]:;@\\,."]/;
/** `type/subtype`, each a restricted name of RFC 6838: 127 characters at most. */
const MEDIA_TYPE = /^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}\/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}$/;
/** What a quoted string holds as it is: printable ASCII but `"` and `\`. */
const QUOTABLE = /^[\x20\x21\x23-\x5b\x5d-\x7e]*$/;
/** The most characters of a line, without its CRLF (RFC 5322 §2.1.1). */
const MAX_LINE = 998;
/** The characters of a line a header keeps to when it can be folded. */
const FOLD_AT = 78;
/** The characters of the encoded file name in one piece of a parameter: its line stays under 78. */
const PIECE = 56;
/** The bytes of UTF-8 one encoded word of a header carries: its line stays under 78 characters. */
const WORD_BYTES = 39;
/** The bytes written at a time: the timeout runs for each, so a slow link only fails when it stops. */
const SENT_PIECE = 65_536;
/** The most bytes of a line of an answer, its CRLF included: smtplib reads no more either. */
const ANSWER_LINE = 8192;
/** The enhanced status code that may start the text of an answer (RFC 3463). */
const STATUS = /^[245]\.[0-9]{1,3}\.[0-9]{1,3}(?= |$)/;
/** The most lines of one answer: an EHLO answer has some 20. */
const ANSWER_LINES = 100;

/** The user and the password of a URL with a character that has to be percent-encoded and that Python refuses or reads unlike `URL`. */
const RAW_LOGIN = /^[^:/?#]*:\/\/[^/?#]*[[\]\u0080-\uffff][^/?#]*@/;
const LOGIN_NOT_ENCODED = "the user or the password of the URL of the server is not percent-encoded";

function decoded(text: string): string {
  try {
    return decodeURIComponent(text);
  } catch {
    throw new SmtpError(LOGIN_NOT_ENCODED);
  }
}

/** `url` split, when it is `smtp://` or `smtps://` with a host. The URL holds a password: no error shows it. */
function serverOf(url: string): Server {
  const scheme = /^(smtps?):\/\//i.exec(url)?.[1]?.toLowerCase();
  const fallback = scheme === undefined ? undefined : PORTS.get(`${scheme}:`);
  if (fallback === undefined) {
    throw new SmtpError("the URL of the server starts with smtp:// or smtps://");
  }
  if (RAW_LOGIN.test(url)) {
    throw new SmtpError(LOGIN_NOT_ENCODED);
  }
  // A `/`, `?` or `#` of a password not encoded cuts the host there: the URL
  // then does not parse, or its port, path, query or fragment holds the rest of
  // the password. No part of it goes into the error.
  // `URL.parse` gives null for a user or a port without a host.
  const authority = url.slice(url.indexOf("//") + 2).replace(/[/?#].*$/s, "");
  if (/^(?::|$)/.test(authority.slice(authority.lastIndexOf("@") + 1))) {
    throw new SmtpError("the URL of the server has no host");
  }
  const parts = URL.parse(url);
  const port = parts === null ? 0 : parts.port === "" ? fallback : Number(parts.port);
  if (parts === null || port === 0 || !["", "/"].includes(parts.pathname) || /[?#]/.test(url)) {
    throw new SmtpError("the URL of the server has no valid port: percent-encode the user and the password");
  }
  if (parts.username === "" && parts.password !== "") {
    throw new SmtpError("the URL of the server has a password but no user");
  }
  return {
    tls: parts.protocol === "smtps:",
    host: parts.hostname.replace(/^\[(.*)\]$/, "$1"),
    port,
    user: parts.username === "" ? undefined : decoded(parts.username),
    password: decoded(parts.password),
  };
}

function base64(text: string): string {
  return Buffer.from(text, "utf8").toString("base64");
}

/** A line of a header, folded before the last space that keeps it within 78 characters, else the first one. */
function folded(line: string): string {
  const lines: string[] = [];
  let rest = line;
  while (rest.length > FOLD_AT) {
    const before = rest.lastIndexOf(" ", FOLD_AT);
    const cut = before > 0 ? before : rest.indexOf(" ", 1);
    if (cut <= 0) {
      break;
    }
    lines.push(rest.slice(0, cut));
    rest = rest.slice(cut);
  }
  lines.push(rest);
  return lines.join("\r\n");
}

/** A header value: as it is when printable ASCII of words that fit a line, else in encoded words of UTF-8. */
function headerValue(value: string): string {
  if (ASCII.test(value) && value.split(" ").every((word) => word.length < FOLD_AT)) {
    return value;
  }
  const words: string[] = [];
  let word = "";
  for (const character of value) {
    if (Buffer.byteLength(word + character) > WORD_BYTES) {
      words.push(word);
      word = "";
    }
    word += character;
  }
  words.push(word);
  return words.map((part) => `=?utf-8?B?${base64(part)}?=`).join("\r\n ");
}

function part(type: string, text: string): string {
  const lines = base64(text).match(/.{1,76}/g) ?? [];
  return `Content-Type: ${type}; charset=utf-8\r\nContent-Transfer-Encoding: base64\r\n\r\n${lines.join("\r\n")}\r\n`;
}

/** `name` without what a name never holds: noise and halves of pairs. */
function clean(name: string): string {
  // Halves first: a dropped control between two of them would join them.
  return name.replaceAll(HALF_PAIR, "").replaceAll(NOISE, "").replaceAll(WORD_START, "=");
}

/**
 * `item` with its display name clean. The address after the last `<` stays as
 * written: a character left out of it would name another mailbox.
 */
function named(item: string): string {
  const bracket = item.lastIndexOf("<");
  if (bracket < 0) {
    return item;
  }
  const name = clean(item.slice(0, bracket)).replaceAll(NAME_WORD_START, "=").replaceAll(NAME_SPACES, " ").replace(/^ /, "");
  return `${name}${item.slice(bracket)}`;
}

/** `message` without what its subject, names and file names never hold; a flow does not fail for it. */
function cleaned(message: Message): Message {
  return {
    ...message,
    sender: named(message.sender),
    to: message.to.map(named),
    ...(message.cc === undefined ? {} : { cc: message.cc.map(named) }),
    ...(message.bcc === undefined ? {} : { bcc: message.bcc.map(named) }),
    ...(message.replyTo === undefined ? {} : { replyTo: named(message.replyTo) }),
    // Halves first: a dropped control between two of them would join them.
    subject: message.subject
      .replaceAll(HALF_PAIR, "\ufffd")
      .replaceAll(NOISE, "")
      .replaceAll(WORD_START, "=")
      .replaceAll(SPACES, " ")
      .replaceAll(/^ | $/g, ""),
    ...(message.attachments === undefined ? {} : { attachments: message.attachments.map((attachment) => ({ ...attachment, name: clean(attachment.name) })) }),
  };
}

/** A display name without its quotes and escapes: they are the syntax, not the name. */
function unquoted(name: string): string {
  return name.startsWith('"') ? name.slice(1, -1).replaceAll(/\\(.)/g, "$1") : name;
}

/**
 * An address for a header: as written, its name quoted when it has a special
 * character, in encoded words when it is not ASCII. A plain name has no quote
 * nor backslash to escape.
 */
function headerAddress(item: string): string {
  // Spaces only: `trim` would hide a no-break space, which is no ASCII.
  const name = NAMED.exec(item)?.[1]?.replace(/ $/, "") ?? "";
  if (!ASCII.test(name)) {
    return `${headerValue(unquoted(name))} <${bare(item)}>`;
  }
  if (name.startsWith('"') || !SPECIALS.test(name)) {
    return item;
  }
  return `"${name}" <${bare(item)}>`;
}

/** The address of `Name <a@b>` alone, for the envelope. */
function bare(item: string): string {
  return NAMED.exec(item)?.[2] ?? item;
}

/** The message as sent after `DATA`, checked: no line of it starts with a dot. */
function encoded(message: Message, messageId: string): string {
  if (message.to.length === 0) {
    throw new SmtpError("a message has one recipient at least");
  }
  const addresses = [
    message.sender,
    ...message.to,
    ...(message.cc ?? []),
    ...(message.bcc ?? []),
    ...(message.replyTo === undefined ? [] : [message.replyTo]),
  ];
  // Half of a UTF-16 pair would change the address it stands in.
  const wrong = addresses.find((address) => address.search(HALF_PAIR) >= 0 || (!ADDRESS.test(address) && !NAMED.test(address)));
  if (wrong !== undefined) {
    throw new SmtpError(`${JSON.stringify(wrong)} is not one address (a@example.com or Name <a@example.com>)`);
  }
  const type = message.attachments?.find(({ contentType }) => !MEDIA_TYPE.test(contentType))?.contentType;
  if (type !== undefined) {
    throw new SmtpError(`${JSON.stringify(type)} is not a media type (type/subtype)`);
  }
  // RFC 2046: these hold parts of their own, never a file in base64.
  const holder = message.attachments?.find(({ contentType }) => /^(?:multipart|message)\//i.test(contentType))?.contentType;
  if (holder !== undefined) {
    throw new SmtpError(`${JSON.stringify(holder)} is no type of a file: multipart/… and message/… are not`);
  }
  if (message.text === undefined && message.html === undefined) {
    throw new SmtpError("a message has a text or an HTML body");
  }
  const headers = [
    `From: ${headerAddress(message.sender)}`,
    `To: ${message.to.map(headerAddress).join(",\r\n ")}`,
    ...(message.cc?.length ? [`Cc: ${message.cc.map(headerAddress).join(",\r\n ")}`] : []),
    ...(message.replyTo === undefined ? [] : [`Reply-To: ${headerAddress(message.replyTo)}`]),
    `Subject: ${headerValue(message.subject)}`,
    `Date: ${new Date().toUTCString().replace("GMT", "+0000")}`,
    `Message-ID: ${messageId}`,
    "MIME-Version: 1.0",
  ]
    .join("\r\n")
    .split("\r\n")
    .map(folded)
    .join("\r\n");
  // A name of one long word cannot be folded.
  if (headers.split("\r\n").some((line) => Buffer.byteLength(line) > MAX_LINE)) {
    throw new SmtpError(`the message has a header line over ${String(MAX_LINE)} characters`);
  }
  const content = readable(message);
  const attachments = message.attachments ?? [];
  if (attachments.length === 0) {
    return `${headers}\r\n${content}`;
  }
  return `${headers}\r\n${multipart("mixed", [content, ...attachments.map(attached)])}`;
}

/** The text of a message, with its HTML alternative when it has one. */
function readable(message: Message): string {
  if (message.html === undefined) {
    return part("text/plain", message.text ?? "");
  }
  if (message.text === undefined) {
    return part("text/html", message.html);
  }
  return multipart("alternative", [part("text/plain", message.text), part("text/html", message.html)]);
}

/** Parts in one multipart entity of `subtype`. */
function multipart(subtype: string, parts: readonly string[]): string {
  const boundary = `=_${randomUUID()}`;
  return [
    `Content-Type: multipart/${subtype};\r\n boundary="${boundary}"\r\n`,
    ...parts.map((entity) => `--${boundary}\r\n${entity}`),
    `--${boundary}--\r\n`,
  ].join("\r\n");
}

/**
 * The `filename` parameter: quoted when printable ASCII without quote nor
 * backslash, else in UTF-8, percent-encoded (RFC 2231); in pieces on lines
 * of their own when it does not fit one line.
 */
function filename(name: string): string {
  if (QUOTABLE.test(name) && name.length <= PIECE) {
    return ` filename="${name}"`;
  }
  // RFC 5987 attr-char: encodeURIComponent leaves ' ( ) * as they are.
  const encoded = encodeURIComponent(name).replace(/['()*]/g, (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`);
  if (encoded.length <= PIECE) {
    return ` filename*=utf-8''${encoded}`;
  }
  const pieces: string[] = [];
  for (let start = 0; start < encoded.length; ) {
    // A piece never splits a %XX.
    const percent = encoded.lastIndexOf("%", start + PIECE - 1);
    const end = percent > start + PIECE - 3 ? percent : start + PIECE;
    pieces.push(encoded.slice(start, end));
    start = end;
  }
  return pieces.map((piece, index) => `\r\n filename*${String(index)}*=${index === 0 ? "utf-8''" : ""}${piece}`).join(";");
}

/** A file joined to a message, in base64. */
function attached(attachment: Attachment): string {
  const lines = Buffer.from(attachment.content).toString("base64").match(/.{1,76}/g) ?? [];
  return [
    `Content-Type: ${attachment.contentType}`,
    `Content-Disposition: attachment;${filename(attachment.name)}`,
    "Content-Transfer-Encoding: base64",
    "",
    `${lines.join("\r\n")}\r\n`,
  ].join("\r\n");
}

/** The text of an error, without the `Error: ` that `String` puts before it. */
function said(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** `work`, or an error when it is not done after `ms` milliseconds: `what`, then the time. */
async function within<T>(work: Promise<T>, ms: number, what: string): Promise<T> {
  let silence: ReturnType<typeof setTimeout> | undefined;
  const late = new Promise<never>((_resolve, reject) => {
    silence = setTimeout(() => {
      reject(new Error(`${what} within ${String(ms)} ms`));
    }, ms);
  });
  try {
    return await Promise.race([work, late]);
  } finally {
    clearTimeout(silence);
  }
}

/** An answer of the server: its code and its lines, without the code. */
interface Reply {
  readonly code: number;
  readonly lines: readonly string[];
}

/** The dialogue with a server over one socket: a command, then its answer, each within the timeout. */
class Session {
  /** The start of a line whose end has not come, one character a byte: the end may cut a character of UTF-8. */
  private pending = "";
  private readonly lines: string[] = [];
  private ended: Error | undefined;
  private wake: (() => void) | undefined;

  constructor(
    readonly socket: Socket,
    private readonly timeout: number,
  ) {
    socket.on("data", this.onData);
    socket.on("error", this.onEnd);
    // A server gone, during a write too: Bun 1.2 and 1.3 tell it by end only.
    socket.on("end", this.onClose);
  }

  private readonly onData = (chunk: Uint8Array): void => {
    const parts = (this.pending + Buffer.from(chunk).toString("latin1")).split("\r\n");
    this.pending = parts.pop() ?? "";
    // A server that never ends a line must not fill the memory of the worker.
    // The CR that waits for its LF is no byte of the line.
    if ([...parts, this.pending.replace(/\r$/, "")].some((part) => part.length > ANSWER_LINE - 2)) {
      this.lines.length = 0;
      this.onEnd(new Error(`not an SMTP answer: a line over ${String(ANSWER_LINE)} bytes`));
      return;
    }
    // One command at a time: more lines waiting than one answer has are no answer.
    if (this.lines.length + parts.length > ANSWER_LINES) {
      this.lines.length = 0;
      this.onEnd(new Error(`not an SMTP answer: over ${String(ANSWER_LINES)} lines`));
      return;
    }
    this.lines.push(...parts.map((part) => Buffer.from(part, "latin1").toString("utf8")));
    this.wake?.();
  };

  private readonly onEnd = (e: Error): void => {
    this.ended = e;
    this.wake?.();
  };

  private readonly onClose = (): void => {
    this.onEnd(new Error("the server closed the connection"));
  };

  /** Stops reading the socket: what comes next is for the TLS session over it. */
  release(): Socket {
    this.socket.off("data", this.onData).off("error", this.onEnd).off("end", this.onClose);
    return this.socket;
  }

  private async line(): Promise<string> {
    for (;;) {
      const line = this.lines.shift();
      if (line !== undefined) {
        return line;
      }
      if (this.ended !== undefined) {
        throw this.ended;
      }
      await within(
        new Promise<void>((resolve) => {
          this.wake = resolve;
        }),
        this.timeout,
        "no answer",
      );
    }
  }

  async reply(shown = true): Promise<Reply> {
    const lines: string[] = [];
    for (;;) {
      const line = await this.line();
      const code = Number(line.slice(0, 3));
      if (!/^[0-9]{3}[ -]/.test(`${line} `)) {
        throw new Error(shown ? `not an SMTP answer: ${JSON.stringify(line.slice(0, 80))}` : "not an SMTP answer");
      }
      lines.push(line.slice(4));
      if (line.charAt(3) !== "-") {
        return { code, lines };
      }
      if (lines.length === ANSWER_LINES) {
        throw new Error(`not an SMTP answer: over ${String(ANSWER_LINES)} lines`);
      }
    }
  }

  /** Writes `text` a piece at a time, each taken by the server within the timeout. */
  private async write(text: string): Promise<void> {
    const bytes = Buffer.from(text, "utf8");
    for (let start = 0; start < bytes.length; start += SENT_PIECE) {
      if (!this.socket.write(bytes.subarray(start, start + SENT_PIECE))) {
        await within(
          new Promise<void>((resolve) => {
            this.socket.once("drain", resolve);
            this.wake = resolve;
          }),
          this.timeout,
          "the server read nothing",
        );
      }
      if (this.ended !== undefined) {
        throw this.ended;
      }
    }
  }

  /** Sends `command` and gives its answer, whatever its code; the time to answer counts once it is sent. */
  async ask(command: string): Promise<Reply> {
    await this.write(`${command}\r\n`);
    return this.reply();
  }

  /** Sends `command` and gives its answer when its code is one of `expected`; `said` names it in an error. */
  async command(command: string, expected: readonly number[], said: string = command): Promise<Reply> {
    const reply = await this.ask(command);
    if (!expected.includes(reply.code)) {
      throw new SmtpError(`${said}: the server answered ${String(reply.code)} ${reply.lines.at(-1) ?? ""}`);
    }
    return reply;
  }

  /**
   * Sends `command`, a step of a login that `said` names; an answer of another
   * code than `expected` fails. The error has the codes of the server only: its
   * text may repeat `command`.
   */
  async login(command: string, expected: number, said: string): Promise<void> {
    await this.write(`${command}\r\n`);
    const reply = await this.reply(false);
    if (reply.code !== expected) {
      const status = STATUS.exec(reply.lines.at(-1) ?? "");
      throw new SmtpError(`${said}: the server answered ${String(reply.code)}${status === null ? "" : ` ${status[0]}`}`);
    }
  }

  /** `EHLO`, else `HELO`: the extensions the server offers, in upper case, none after `HELO`. */
  async hello(): Promise<readonly string[]> {
    const reply = await this.ask("EHLO localhost");
    if (reply.code === 250) {
      return reply.lines.slice(1).map((line) => line.toUpperCase());
    }
    // A server without EHLO offers no extension: STARTTLS and a login then fail, said as such.
    await this.command("HELO localhost", [250]);
    return [];
  }
}

/**
 * Sends messages within the worker's egress rule and the hosts the step may
 * reach. Each exchange with the server has a timeout.
 */
export class SmtpClient {
  /** The only hosts the step reaches; undefined: any host. */
  readonly allowed: AllowedHosts | undefined;
  /** The hosts the step reaches in clear, beside this machine. */
  readonly plain: AllowedHosts | undefined;
  readonly timeout: number;
  readonly maxSize: number;
  private readonly ca: Buffer | undefined;
  private readonly resolve: Resolve;
  private readonly dial: (address: Address) => Address;

  constructor(
    readonly egress: Egress,
    options: SmtpOptions = {},
  ) {
    this.allowed = options.allowed;
    this.plain = options.plain;
    this.timeout = options.timeout ?? 30_000;
    this.maxSize = options.maxSize ?? 25_000_000;
    // eslint-disable-next-line security/detect-non-literal-fs-filename -- a file the action's code names
    this.ca = options.caFile === undefined ? undefined : readFileSync(options.caFile);
    this.resolve = options.resolve ?? systemResolve;
    this.dial = options.dial ?? ((address) => address);
  }

  /**
   * Sends one message through the server at `url`
   * (`smtp://user:password@host:587`, `smtps://…:465`; a secret of the step).
   */
  async send(url: string, written: Message): Promise<SentMessage> {
    const message = cleaned(written);
    const server = serverOf(url);
    const sender = bare(message.sender);
    const domain = sender.slice(sender.indexOf("@") + 1);
    const messageId = `<${randomUUID()}@${domain}>`;
    const data = encoded(message, messageId);
    // What goes before the closing dot: the message and the end of its last line.
    const size = Buffer.byteLength(data) + 2;
    if (size > this.maxSize) {
      throw new SmtpError(`the message is ${String(size)} bytes, over the ${String(this.maxSize)} bytes a message may have`);
    }
    this.allowed?.check(server.host, server.port);
    const addresses = await this.resolve(server.host);
    if (addresses.length === 0) {
      throw new SmtpError(`${server.host}: the name resolves to no address`);
    }
    if (this.egress === Egress.Public) {
      checkPublic(server.host, addresses);
    }
    const clear = clearAllowed(server.host, server.port, addresses.map(({ address }) => address), this.plain);
    const opened: Socket[] = [];
    try {
      const socket = await this.open(server, addresses);
      opened.push(socket);
      let session = new Session(socket, this.timeout);
      await session.reply();
      let offered = await session.hello();
      if (!server.tls && !clear) {
        if (!offered.includes("STARTTLS")) {
          throw new SmtpError(
            `${server.host}:${String(server.port)} does not offer STARTTLS: what leaves this machine is encrypted, unless the step names the host in network.plain`,
          );
        }
        await session.command("STARTTLS", [220]);
        const secure = await this.secured({ socket: session.release() }, server.host);
        opened.push(secure);
        session = new Session(secure, this.timeout);
        offered = await session.hello();
      }
      await login(session, server, offered);
      const envelope = [message.sender, ...message.to, ...(message.cc ?? []), ...(message.bcc ?? [])];
      const international = [...envelope, ...(message.replyTo === undefined ? [] : [message.replyTo])].some((item) => !ASCII.test(bare(item)));
      if (international && !offered.includes("SMTPUTF8")) {
        throw new SmtpError(`${server.host}:${String(server.port)}: an address has non-ASCII characters, and the server does not offer SMTPUTF8`);
      }
      await session.command(`MAIL FROM:<${sender}>${international ? " SMTPUTF8" : ""}`, [250]);
      // Once each: a refusal counted twice would hide that every one was refused.
      const recipients = [...new Set([...message.to, ...(message.cc ?? []), ...(message.bcc ?? [])].map(bare))];
      const refused = new Map<string, string>();
      for (const recipient of recipients) {
        const reply = await session.ask(`RCPT TO:<${recipient}>`);
        if (reply.code !== 250 && reply.code !== 251) {
          refused.set(recipient, `${String(reply.code)} ${reply.lines.join("\n")}`);
        }
      }
      if (refused.size === recipients.length) {
        const each = [...refused].map(([recipient, answer]) => `${recipient} (${answer})`);
        throw new SmtpError(`the server refused every recipient: ${each.join(", ")}`);
      }
      await session.command("DATA", [354]);
      await session.command(`${data}\r\n.`, [250], "the message");
      // The server has the message: a failed QUIT must not make a retry send it twice.
      await session.ask("QUIT").catch(() => undefined);
      return { messageId, refused: Object.fromEntries(refused) };
    } catch (e) {
      if (e instanceof ActionError) {
        throw e;
      }
      throw new SmtpError(`${server.host}:${String(server.port)}: ${said(e)}`, { cause: e });
    } finally {
      for (const socket of opened) {
        socket.destroy();
      }
    }
  }

  /** A TLS session, verified against `host` (the host of the URL), within the timeout. */
  private async secured(to: { socket: Socket } | { host: string; port: number }, host: string): Promise<Socket> {
    const secure = tlsConnect({
      ...to,
      // An address is not a server name: the certificate is still compared with it.
      ...(isIP(host) === 0 ? { servername: host } : {}),
      checkServerIdentity: (_name, certificate) => checkServerIdentity(host, certificate),
      ...(this.ca === undefined ? {} : { ca: this.ca }),
    });
    try {
      await within(
        new Promise<void>((resolve, reject) => {
          secure.once("secureConnect", resolve);
          secure.once("error", reject);
        }),
        this.timeout,
        "no TLS session",
      );
      // Bun 1.2 says "connected" to a server that does not speak TLS: a session has a certificate.
      if (Object.keys(secure.getPeerCertificate()).length === 0) {
        throw new Error("the server showed no certificate");
      }
      return secure;
    } catch (e) {
      secure.destroy();
      throw new Error(`TLS: ${said(e)}`, { cause: e });
    }
  }

  private async connected(address: Address, port: number): Promise<Socket> {
    const socket = netConnect({ host: address.address, port, family: address.family });
    try {
      await within(
        new Promise<void>((resolve, reject) => {
          socket.once("connect", resolve);
          socket.once("error", reject);
        }),
        this.timeout,
        "no connection",
      );
      return socket;
    } catch (e) {
      socket.destroy();
      throw e;
    }
  }

  /** A connection to the first address that answers, each one checked. */
  private async open(server: Server, addresses: readonly Address[]): Promise<Socket> {
    const failures: string[] = [];
    for (const checked of addresses) {
      const address = this.dial(checked);
      try {
        if (server.tls) {
          return await this.secured({ host: address.address, port: server.port }, server.host);
        }
        return await this.connected(address, server.port);
      } catch (e) {
        failures.push(`${checked.address}: ${said(e)}`);
      }
    }
    throw new SmtpError(`${server.host}:${String(server.port)}: no connection (${failures.join("; ")})`);
  }
}

/** Logs in with the user of the URL, by `PLAIN` or `LOGIN`; an error never shows what was sent. */
async function login(session: Session, server: Server, offered: readonly string[]): Promise<void> {
  if (server.user === undefined) {
    return;
  }
  // Old servers write `AUTH=LOGIN`, the form before RFC 2554.
  const mechanisms = offered.filter((line) => /^AUTH[ =]/.test(line)).flatMap((line) => line.slice("AUTH ".length).split(" "));
  if (mechanisms.includes("PLAIN")) {
    await session.login(`AUTH PLAIN ${base64(`\0${server.user}\0${server.password}`)}`, 235, "AUTH PLAIN");
  } else if (mechanisms.includes("LOGIN")) {
    await session.login("AUTH LOGIN", 334, "AUTH LOGIN");
    await session.login(base64(server.user), 334, "AUTH LOGIN (user)");
    await session.login(base64(server.password), 235, "AUTH LOGIN (password)");
  } else {
    throw new SmtpError(`${server.host}: the server offers no way to log in that this client knows (PLAIN, LOGIN)`);
  }
}
