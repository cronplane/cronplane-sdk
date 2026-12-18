/**
 * The credential of an HTTP request, from the inputs and the secrets of a step.
 *
 * An action that uses it declares the inputs `auth` and `auth_header`, and the
 * secrets `TOKEN`, `USERNAME` and `PASSWORD`, all optional.
 */

import type { Inputs } from "./action.ts";
import { InputError, SecretError } from "./errors.ts";
import { SET_ELSEWHERE } from "./http-inputs.ts";

/** The headers of the table that carry a credential, which auth: header may send. */
const CREDENTIAL_HEADERS: ReadonlySet<string> = new Set(["authorization", "cookie"]);

const AUTHS: ReadonlySet<string> = new Set(["none", "bearer", "basic", "header"]);

/** The headers that carry the credential, and the values to mask in the log. */
export interface HttpCredential {
  readonly headers: Readonly<Record<string, string>>;
  readonly toMask: readonly string[];
}

/** The secrets given to the step, by name. */
export type HttpSecrets = Readonly<Record<string, string | undefined>>;

/**
 * The credential `auth` asks for. Pass the names of its headers as the
 * `credentials` of the request, and mask its values.
 */
export function httpCredential(inputs: Inputs, secrets: HttpSecrets): HttpCredential {
  const auth = inputs.string("auth");
  if (!AUTHS.has(auth)) {
    throw new InputError(`auth: ${auth}: one of ${[...AUTHS].join(", ")}`);
  }
  if (auth !== "header" && inputs.has("auth_header")) {
    throw new InputError(`auth_header: used with auth: header only, not auth: ${auth}`);
  }
  const given = new Map(Object.entries(secrets));
  const secret = (name: string): string => {
    const value = given.get(name);
    if (value === undefined) {
      throw new SecretError(`auth: ${auth} needs the secret ${name}`);
    }
    return cleanSecret(name, value);
  };
  switch (auth) {
    case "none":
      return { headers: {}, toMask: [] };
    case "bearer":
      return { headers: { Authorization: `Bearer ${secret("TOKEN")}` }, toMask: [] };
    case "basic": {
      const user = secret("USERNAME");
      if (user.includes(":")) {
        // RFC 7617: the first colon ends the user.
        throw new SecretError("secret USERNAME: a user of auth basic has no colon");
      }
      // RFC 7617: base64 of user:password in UTF-8.
      const pair = Buffer.from(`${user}:${secret("PASSWORD")}`).toString("base64");
      // Cronplane masks the secrets, not their base64 form.
      return { headers: { Authorization: `Basic ${pair}` }, toMask: [pair] };
    }
    default: {
      if (!inputs.has("auth_header")) {
        throw new InputError("auth: header needs the input auth_header, the header that carries TOKEN");
      }
      const name = inputs.string("auth_header");
      if (SET_ELSEWHERE.has(name.toLowerCase()) && !CREDENTIAL_HEADERS.has(name.toLowerCase())) {
        throw new InputError(`auth_header: ${name} is not a header for a credential`);
      }
      return { headers: { [name]: secret("TOKEN") }, toMask: [] };
    }
  }
}

/** The secret `name` without the line break that ends a file written by echo. */
export function cleanSecret(name: string, value: string): string {
  const clean = value.replace(/\r?\n$/, "");
  // A line break or NUL inside is a damaged file; a header with it shows the value in an error.
  if (["\r", "\n", "\0"].some((c) => clean.includes(c))) {
    throw new SecretError(`secret ${name}: a line break or NUL is not allowed in it`);
  }
  if (clean === "") {
    throw new SecretError(`secret ${name}: empty`);
  }
  return clean;
}
