/**
 * Write Cronplane actions in TypeScript, for Bun.
 *
 * ```ts
 * import { Action } from "@cronplane/actions";
 *
 * const action = Action.fromEnvironment();
 * const answer = await action.http.postJson(action.inputs.string("url"), { name: "x" });
 * action.outputs.set("status", answer.status);
 * ```
 */

export { Action, type Environment, Inputs, MAX_OUTPUT_BYTES, Network, Outputs, type Scalar } from "./action.ts";
export { isLoopback, isPublic } from "./address.ts";
export {
  ActionError,
  EgressError,
  HttpConnectionError,
  HttpError,
  InputError,
  OutputError,
  RejectedError,
  SchemaError,
  SecretError,
  SmtpError,
  StateError,
  StreamError,
  VersionError,
} from "./errors.ts";
export {
  type Address,
  type Download,
  type DownloadOptions,
  Egress,
  HttpClient,
  type HttpOptions,
  type RequestOptions,
  type Resolve,
  Response,
  type SavedFile,
} from "./http.ts";
export { cleanSecret, httpCredential, type HttpCredential, type HttpSecrets } from "./http-auth.ts";
export { httpHeaders, httpUrl, SET_ELSEWHERE } from "./http-inputs.ts";
export { type Answered, type HttpAttempts, type HttpClock, HttpRetries, type HttpRetriesOptions } from "./http-retry.ts";
export type { JsonValue } from "./json.ts";
export { DocumentMapping, type MappingContext } from "./mapping.ts";
export {
  type Constant,
  DocumentMappingError,
  Kept,
  type LeafValue,
  type MappingCode,
  MappingLeaf,
  MappingNode,
  MappingProblem,
  MappingRun,
  type Refuses,
  Rejected,
  type RunTime,
  asText,
} from "./mapping-tree.ts";
export { AllowedHosts } from "./network.ts";
export {
  type DocumentElement,
  type DocumentFile,
  type Rejection,
  Resolution,
  ResolutionError,
  type ResolveOptions,
} from "./resolution.ts";
export { Problem, RecordSchema } from "./schema.ts";
export { type Attachment, type Message, type SentMessage, SmtpClient, type SmtpOptions } from "./smtp.ts";
export { MAX_STATE_BYTES, State } from "./state.ts";
export {
  type Closing,
  type ReaderOptions,
  StreamReader,
  type StreamRecord,
  Streams,
  StreamWriter,
  type WriterOptions,
} from "./streams.ts";
export { REQUIRES_CRONPLANE } from "./version.ts";
