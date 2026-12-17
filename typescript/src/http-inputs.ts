/** The headers and the query of an HTTP request, from the inputs of a step. */

import type { Inputs } from "./action.ts";
import { InputError } from "./errors.ts";

const FRAMED = [
  "content-length",
  "transfer-encoding",
  "connection",
  "upgrade",
  "te",
  "trailer",
  "expect",
  "keep-alive",
];

/** The headers a step does not set in `headers`, in lower case, with what sets them. */
export const SET_ELSEWHERE: ReadonlyMap<string, string> = new Map([
  ["host", "the url sets it"],
  ["authorization", "use auth and the secret TOKEN"],
  ["content-type", "the body sets it"],
  ["cookie", "a cookie is a credential: use auth: header with the secret TOKEN"],
  ["proxy-authorization", "the step goes through no proxy"],
  ...FRAMED.map((name) => [name, "the client frames the request"] as const),
]);

/**
 * The headers of the input `headers`; `InputError` for one the request sets elsewhere.
 * `setElsewhere` adds those the action's own inputs set, each with the input to use.
 */
export function httpHeaders(inputs: Inputs, setElsewhere: Readonly<Record<string, string>> = {}): Record<string, string> {
  const refused = new Map(SET_ELSEWHERE);
  for (const [name, reason] of Object.entries(setElsewhere)) {
    refused.set(name.toLowerCase(), reason);
  }
  if (inputs.has("auth_header")) {
    refused.set(inputs.string("auth_header").toLowerCase(), "auth_header sends it, with the secret TOKEN");
  }
  const headers = [...inputs.entries("headers")].map(([name, value]) => [name, String(value)] as const);
  for (const [name] of headers) {
    const reason = refused.get(name.toLowerCase());
    if (reason !== undefined) {
      throw new InputError(`headers.${name}: ${reason}`);
    }
  }
  return Object.fromEntries(headers);
}

/** The input `url`, with the parameters of the input `query` added to its own. */
export function httpUrl(inputs: Inputs): string {
  const url = inputs.string("url");
  const query = [...inputs.entries("query")].map(([name, value]) => `${encoded(name)}=${encoded(String(value))}`);
  if (query.length === 0) {
    return url;
  }
  const hash = url.indexOf("#");
  const [target, fragment] = hash === -1 ? [url, ""] : [url.slice(0, hash), url.slice(hash)];
  const mark = target.indexOf("?");
  const separator = mark === -1 ? "?" : mark === target.length - 1 ? "" : "&";
  return `${target}${separator}${query.join("&")}${fragment}`;
}

/** `text` for a query: every character but the unreserved ones of RFC 3986, 2.3. */
function encoded(text: string): string {
  return encodeURIComponent(text).replace(/[!'()*]/g, (c) => `%${c.charCodeAt(0).toString(16).toUpperCase()}`);
}
