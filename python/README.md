# cronplane-actions

Write [Cronplane](https://github.com/cronplane/cronplane-ce) actions in Python. The package has no dependency at run time.

```python
from cronplane_actions import Action

action = Action.from_environment()

url = action.inputs.string("url")
hosts = action.inputs.items("hosts")

token = action.http.post_json(url, {"scope": "read"}).json()
action.mask(token["value"])  # before the step can print it

action.outputs.set("count", len(hosts))
```

## What it gives

| API | Use |
|---|---|
| `Action.from_environment()` | Reads what Cronplane gives the step, once. Raises `ActionError` when the step is not run as an action. |
| `action.inputs.string(name)`, `.integer`, `.boolean`, `.items`, `.entries`, `.has` | The values of the inputs, typed as `action.yaml` declares them (`$CRONPLANE_WITH`). `enum` reads as a string, `list` as items, `map` as entries. |
| `action.outputs.set(name, value)` | Writes the output (`$CRONPLANE_OUTPUT`) again, whole, at once. 1 MiB at most. Cronplane checks it against the `outputs:` of the action. |
| `action.secret(name)` | A secret: its variable, or its file (`delivery: file`). Cronplane masks it. |
| `action.mask(value)` | Hides a value the step gets while it runs (a token, a password it makes) in its log, error and output (`$CRONPLANE_MASK`). Call it before the value can be printed. Values shorter than 3 characters and encoded forms (base64, URL) are not masked. |
| `action.needed()`, `action.trigger()` | The outputs of the steps it needs; what started the run (`needs_trigger: true`). |
| `action.http` | An HTTP/1.1 client: `get`, `post`, `post_json`, `request`, and `download` to write a response to a file. |
| `S3Bucket`, `S3Client` | A client of any S3-compatible service: see [S3](#s3). |
| `action.smtp` | An SMTP client: `send` one message, text and optional HTML. |
| `action.streams.writer(stream, schema, …)`, `.reader(name)` | The streams of records the action produces and consumes (`streams:` of `action.yaml`). |
| `action.state` | Where the step starts again at its next run (`state: true`): `get`, `set`, `stream`, `set_stream`. |
| `action.network.resolve(host, port)` | The checked addresses of a host, for a connection the HTTP client does not make (a database). |

## S3

```python
# None is AWS; else an endpoint, such as "https://s3.fr-par.scw.cloud".
bucket = S3Bucket.parse("backups", "eu-west-3", None)
s3 = S3Client(
    action.http,
    bucket,
    S3Credentials(action.secret("ACCESS_KEY_ID"), action.secret("SECRET_ACCESS_KEY")),
    HttpRetries(3, longest_wait=60),
)

s3.upload("dumps/base.sql.gz", Path("base.sql.gz"))
for found in s3.objects("dumps/"):
    s3.download(found.key, Path("latest"), max_size=1 << 30)
```

- Requests are signed with AWS Signature Version 4 and go through `action.http`: list `bucket.host` in `network.allow` of the step.
- Without an endpoint, the bucket is one of AWS. With one, the bucket is the first part of the path.
- `upload` sends a file larger than 16 MiB in parts, one part in memory at a time. It cancels the upload after a failure. A step that is killed leaves its parts in the bucket: add a lifecycle rule that removes incomplete uploads.
- In an action, `s3_client(action)` builds the client from the inputs `bucket`, `region`, `endpoint`, `retries` and `timeout`, and from the secrets `ACCESS_KEY_ID`, `SECRET_ACCESS_KEY` and `SESSION_TOKEN`.
- Each request is sent again after 429, 500, 502, 503, 504 or a lost connection, within the attempts given. A lost answer of the last request of an upload in parts can fail a step whose object is written.
- No redirect is followed, and a write or a read answered without `ETag` fails: check the region and the endpoint.
- A refusal raises `S3Error`, with the `status` and the S3 error `code`.

## Streams

A stream passes records from a step to the steps that need it. The action declares them (`streams: {produces: [contacts], consumes: [companies]}`); Cronplane checks how the steps of a flow plug into each other when the flow is pushed.

```python
SCHEMA = {
    "type": "object",
    "properties": {"id": {"type": "integer"}, "email": {"type": "string"}},
    "required": ["id", "email"],
}

with action.streams.writer("contacts", SCHEMA, key_properties=["id"]) as contacts:
    for row in rows:
        contacts.write(row)

with action.streams.reader("contacts") as contacts:  # or "crm.contacts", as consumes writes it
    for record in contacts:
        load(record)
```

- **The schema** is a subset of JSON Schema, the same in every library for actions: `type`, `properties`, `required`, `additionalProperties`, `items`, `minItems`, `maxItems`, `enum`, `minLength`, `maxLength`, `minimum`, `maximum`, `format: date-time`, and the annotations `$schema`, `title`, `description`, `default`, `examples`. Any other keyword is refused with `SchemaError`: a keyword is never ignored. `RecordSchema.parse(schema).problems(record)` checks a record on its own.
- **A record that does not fit** is not passed on. It goes to the rejected records of the step (`rejected/<stream>/<step>/` in its files) with what it breaks (`/email: type`), and the step goes on. Leaving the `with` block raises `RejectedError` when more records were rejected than `max_rejected` (0 by default): the step fails, after it wrote every rejected record. Let the user of the action raise the limit with an input (`max_rejected=action.inputs.integer("max_rejected")`). `writer.reject(record, reason)` and `reader.reject(record, reason)` add the records the action refuses for its own reasons (an error of the API it loads them to).
- **The rejected records of a step that failed** stay readable: a step that declares streams sends its files whatever its end. `action.yaml` needs no `files: {on_failure: true}` for that.
- The checks are on when a stream is written and when it is read; `validate=False` turns them off.
- The files are those of the contract (`SPEC.md` §18.1 of Cronplane): `schema.json`, then `part-00001.jsonl.gz`… of one JSON object per line, a part closed at 100,000 records or 64 MiB. The action sends the files of `$CRONPLANE_FILES` (no `files.include`). Numbers beyond 2^53 and numbers with a fraction are read as each language reads JSON: keep identifiers that large as text.

## State

With `state: true`, Cronplane keeps one JSON value for the step between runs, 32 KiB at most, when the whole run succeeds: where to start again, never data.

```python
since = action.state.stream("contacts").get("cursor")
…
action.state.set_stream("contacts", {"cursor": last_updated_at})
```

`stream` and `set_stream` keep one entry per stream (`{"version": 1, "streams": {…}}`); `get` and `set` read and write the whole value, of any form. A run that fails keeps nothing: the next run starts from the last state kept, so write records in a way that can be written twice (an upsert).

## Allowed hosts

With `network: {allow: [...]}`, the step gets the only hosts it may reach in `CRONPLANE_NETWORK_ALLOW`. `action.http` refuses any other with `EgressError`, before it resolves the name, and for each redirect. For a connection it does not make itself, ask for the addresses checked and connect to one of them:

```python
address = action.network.resolve("db.acme.internal", 5432)[0]
```

Code that opens its own connections is not limited by the list: the isolations of Cronplane do not enforce it yet.

## HTTP and SSRF

On a worker started with `--egress public` (a machine that runs the steps of several customers), steps get `CRONPLANE_EGRESS=public`. Then `action.http` refuses, with `EgressError`, every address that is not public: private, loopback, link-local (cloud metadata), shared (CGNAT), multicast, reserved, and IPv6 addresses carrying one of them (mapped, 6to4, NAT64).

- The name is resolved once. Every address is checked, and the connection goes to an address checked, so a second resolution cannot change it (DNS rebinding).
- Each redirect is checked the same way. A redirect never goes from https to http, and a redirect to another origin drops `Authorization`, `Cookie` and the headers named in `credentials`.
- TLS is verified against the name in the URL. `ca_file` trusts the CA of a server instead of the system's. There is no option to skip verification.
- Each request has a timeout (30 s), a response limit (10 MiB) and at most 5 redirects. No proxy is used. Credentials in the URL are refused: pass them in a header. A `Host` header is refused: the host of the URL names the server and its certificate.
- A failure is an `HttpError` that shows the origin of the URL only (`https://api.example.com`), never its path nor its query: they can carry a secret, such as the token of a webhook.
- A connection that fails or breaks is an `HttpConnectionError`, a kind of `HttpError`: refused, lost, cut in the middle of the response, no answer in time (TLS handshake included), a TLS handshake that the server closes (with a close_notify alert or without one), or a name that does not resolve. It is the only failure an action can try again. A refused certificate or TLS protocol, a refused address, a redirect or a response over the limit is never one.

The guard is a defence in depth with a clear message. The network rules of the worker are what forbids those addresses.

Without `CRONPLANE_EGRESS` (your own workers), every address is allowed.

### Downloads, credentials and retries

```python
credential = http_credential(action.inputs, secrets)
for value in credential.to_mask:
    action.mask(value)
retries = HttpRetries(action.inputs.integer("retries"), longest_wait=30)
last = retries.send(
    "GET",
    lambda: action.http.download(
        http_url(action.inputs),
        Path("report.csv"),
        max_size=1 << 30,
        headers={**http_headers(action.inputs), **credential.headers},
        credentials=credential.headers,
    ),
)
if last.answer.saved is None:
    raise ActionError(f"the server answers {last.answer.status}")
print(last.answer.saved.size, last.answer.saved.sha256, last.attempts)
```

`secrets` holds the secrets given to the step, by name.

The inputs and secrets have fixed names, so every action that uses these functions is written the same way in a flow:

| Function | Reads | Gives |
|---|---|---|
| `http_url(inputs)` | `url`, `query` | The URL with the parameters of `query` added to its own. |
| `http_headers(inputs)` | `headers`, `auth_header` | The headers of the step. One that the request sets elsewhere (`Host`, `Authorization`, `Content-Length`…) is an `InputError` that says what sets it. `SET_ELSEWHERE` is the table of these headers. |
| `http_credential(inputs, secrets)` | `auth` (`none`, `bearer`, `basic`, `header`), `auth_header`, and the secrets `TOKEN`, `USERNAME`, `PASSWORD` | The headers that carry the credential, and the values to mask. |

`HttpRetries` sends a request again after a status 429, 502, 503 or 504, or a lost connection. It waits 1 s at most, then twice as long at each attempt, up to 30 s; half of each wait is drawn at random. `Retry-After` replaces that wait; over the longest wait, the step fails at once. POST and PATCH are sent once, unless `unsafe` is set: sent twice, they can act twice.

The download is written to a temporary file in the same folder, and takes its name once whole: a failure leaves no file, and a file already there stays as it was. Over `max_size`, in bytes, it is an `HttpError`. Only a status 200 is written: for another status, `saved` is `None` and the body is not read. The body is written as received: a compressed body stays compressed. A refusal of the disk is an `ActionError`.

A header with a name that is not valid, or with a value that is not printable ASCII, is an `HttpError` before the request. The error never shows the value. A URL is sent percent-encoded as the URL standard of WHATWG encodes it, in UTF-8; a control character in it is an `HttpError`. A redirect whose `Location` is given twice, or holds a space, is an `HttpError`. When a server gives neither the length of the body nor its end, a cut looks like the end: compare the SHA-256 of the file with a known one.

## Encryption

What leaves the machine of the step is encrypted. `action.http` sends an `http://` request to this machine only (`127.0.0.1`, `::1`): to any other address it raises `EgressError` before it connects. `action.smtp` sends a message through `smtps://`, or through `smtp://` with STARTTLS, which the server must offer.

A step names the hosts it reaches in clear, an internal relay for example: `network: {allow: [...], plain: ["relay.internal:25"]}`. The step gets them in `CRONPLANE_NETWORK_PLAIN`. An action cannot write `plain`.

## Mail

```python
action.smtp.send(
    action.secret("SMTP_URL"),  # smtp://user:password@smtp.example.com:587
    sender="flows@example.com",
    to=["ops@example.com"],
    subject="The export is done",
    text="42 rows.",
    html="<p><b>42</b> rows.</p>",  # optional
)
```

The URL is `smtp://` (port 587, STARTTLS) or `smtps://` (port 465, TLS from the first byte), with the user and the password when the server asks for them. The hosts of `network.allow` and the rule of `--egress public` apply as for HTTP. A failure is an `SmtpError`. A message has no attachment.

## Development

The cases shared with the other libraries are in `../contract/`:

```sh
uv sync
uv run ruff format --check && uv run ruff check
uv run pyright
uv run pytest
# What an action installs with the library: a known advisory fails.
uv export --locked --no-emit-project --no-dev --format requirements-txt > requirements.txt
uv run pip-audit --strict -r requirements.txt
# The development tools too: read their advisories, they fail nothing.
uv export --locked --no-emit-project --format requirements-txt > requirements-dev.txt
uv run pip-audit --strict -r requirements-dev.txt
```

A mapping resolves its records on disk: `bench/volume.py` times it on invented records (bookings, their roles and payments, the people, products and makers they name, one file per agency). Run it by hand; a time depends on the machine:

```sh
uv run python bench/volume.py 300000 600
```

On a laptop in a container (2026-12-08): 2.1 million records in 600 files resolve in about 3 minutes, with a peak of 59 MiB. The time grows with the records, the memory does not.

Mutation testing, once a feature is done (`mutants/` holds the copy it tests):

```sh
uv run --with mutmut mutmut run "cronplane_actions._mapping*" "cronplane_actions._resolution*"
uv run --with mutmut mutmut results
```

Licence: Apache-2.0.

## The Cronplane it needs

The library `X.Y` is published with Cronplane `X.Y` and works with that Cronplane or a newer one of the same major version. `REQUIRES_CRONPLANE` is the oldest Cronplane it really works with (`0.1`). A worker gives its version in `CRONPLANE_VERSION`; `Action.from_environment()` fails with a `VersionError` on an older Cronplane, on another major version, or when the worker does not say its version. Before `1.0`, a minor version of Cronplane may break the previous one.

An action written with the library says so in its `action.yaml`: `requires: {cronplane: ">=0.1"}`. Cronplane refuses the push of a flow that uses the action on an older Cronplane, and the kit checks that the action names at least what the library needs.
