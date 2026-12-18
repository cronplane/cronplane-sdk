# The contract

The contract between the steps of a [Cronplane](https://github.com/cronplane/cronplane-ce) flow, as data: the cases every library for actions must pass. The contract itself is in Cronplane's `SPEC.md` (§18: streams, state and allowed hosts). The libraries (`python/` and `typescript/`) run its cases in their tests, so that a rule is declared once and both libraries agree.

## `schema/cases.json`: the schema of a record

A stream carries a `schema.json` whose `schema` is a JSON Schema of one record. The libraries check each record against it when they write it and when they read it. They read a subset of JSON Schema, the same in every language, and refuse a schema that uses anything else: a keyword is never ignored.

| Field | Content |
|---|---|
| `version` | The version of this file: 1. |
| `keywords` | The keywords a schema may use, each with what it means. |
| `annotations` | The keywords accepted and not checked. |
| `limits.depth` | The deepest schema accepted: a schema nested deeper is refused. |
| `schemas` | Schemas accepted, each with records that are `valid` and records that are `invalid`. |
| `refused` | Schemas refused, each with one flaw. |

The rules, beyond the meaning of each keyword:

- The schema of a record has `type: object`, alone.
- A keyword applies to the values of its type only (`minLength` to a string, `minimum` to a number), as in JSON Schema. A schema without `type` accepts any value.
- An `integer` is a number without a fraction (`1.0` is one). A boolean is never a number.
- An `enum` compares values as JSON does: `1` equals `1.0`, `true` does not equal `1`.
- A length is counted in Unicode code points.
- `format: date-time` is RFC 3339 with ASCII digits: a real date (leap years by the Gregorian rule, year `0000` included), an hour up to 23, minutes and seconds up to 59, a zone `Z` or `±hh:mm` up to `23:59`.

An invalid record lists **every** problem it has: `at`, the place of the value in the record as a JSON Pointer (RFC 6901, `""` for the record itself; a property missing is at the place it would have), and `keyword`, the keyword it breaks. A library reports the same set, in any order.

A refused schema has one problem: `at`, the place of the schema at fault within the schema, as a JSON Pointer, and `keyword`, the keyword at fault (`""` when the schema is not an object).

A library builds its own test of `limits.depth`: a schema nested that deep is accepted, one level deeper is refused.

## `mapping/cases.json`: the mapping of records to a document

An action that writes a document (XML now, YAML or JSON later) reads a mapping: one tree, the tree of the document, whose nodes name the streams and the columns its values come from. The action decodes the mapping file; the libraries check the decoded value against the columns of each stream the step consumes, the variables the flow gives and its time zone.

| Field | Content |
|---|---|
| `version` | The version of this file: 1. |
| `accepted` | Mappings accepted, each with the `root` of its document. |
| `refused` | Mappings refused, each with every problem it has. A library reports the same set, in any order. |

Each case gives `mapping`, `columns` (the columns of each stream), `variables` (the variables the flow gives, by name) and `timezone` (an IANA name, or `null`). A problem is `at`, the place in the mapping (`document.a.@b`, `""` for the mapping itself), and `code`, what it breaks.

The rules:

- A mapping is an object with `version: 1` (a number: `1.0` is `1`, `true` is not), `document`, and `files` at most. `namespaces` is kept for a later version and refused until then.
- `document` is required and has one node at least.
- `files` holds `split_by` (`from`, a stream the step consumes, and `column`, one of its columns) and `name`, a text whose `{variable}` names a variable of the flow (`{{` and `}}` for a brace, `template` for a lone one), `split` with `split_by`, or `run_date` and `run_started_at` with a time zone (`timezone` without one).
- A node is an object. A node with `column`, `template`, `value` or `var` is a leaf; another node has children, at least one (`empty_node`); a child that is not an object is `source`.
- A node with `from` (a stream the step consumes) is repeated: one per record. Its `key` lists distinct columns of its stream. Under a repeated node, a repeated node has `parent`, which names the nearest repeated node above and the columns that hold its key, as many as that key has; that node then needs a `key`.
- `only_referenced: true` keeps the records of a node that a leaf names in `references`; the node needs a `key`, and a node that no leaf names is `only_referenced`.
- `reserved` lists the words of the format. A child named as one of them is written with `=` before its name (`"=value"` is a child named `value`). A reserved word whose value has the form of a child (an object; for `parent` and `table`, an object of objects) is `reserved`. A name that starts with `@` is an attribute: its value is a leaf (`source` otherwise).
- `parent` and `references` name a repeated node by its name, or by its path (`book/clients/client`, the names from the root down, `/` between them). A name two repeated nodes have is `ambiguous_name`: the path tells them apart. A name or a path no repeated node has is `references`; the node a `references` names has a key of one column.
- A leaf has one source: `column` (a column of the record of the nearest repeated node above; `no_row` without one), `template` (text whose `{column}` names columns of that record, `{{` and `}}` for a brace), `value` (text, a number or a boolean) or `var` (a variable, as in a file name). Two sources are `source`.
- A leaf may add `table` (an object of constants, one entry at least), `unmatched` (with `table` only), `default` (a constant), `references` (a repeated node) and `add_months` (a whole number). A key of the wrong form is `reserved`, a wrong `table` or an `unmatched` without `table` is `table`, any other key is `unknown_key`.
- With `files.split_by`, each repeated node at the top of its branch reads the stream split, or has `only_referenced`: any other is `split_unlinked`. Nodes below follow by `parent`.
- `limits` bounds the mapping, never the records: `depth` (the root of the document is at depth 1), `nodes` (nodes and leaves, attributes included; the problem is at `document`), `table` (the entries of one `table`) and `text_bytes` (a template, a value or a name, in UTF-8 bytes). Beyond a bound is `too_large`. A library builds its own tests of `limits`: at each bound accepted, one more refused.
- A problem is reported once, even when two rules find it.

`values` gives the value of one leaf for one record: `leaf` is its path (`@` before an attribute), `record` the record of the nearest repeated node above, `started_at` the time the run started and `split` the value of the file. A case expects `kept` (the value, `null` for a null one) or `rejected: true`. The rules:

- `column` gives the value of the record (`null` when it lacks the column). `template` writes its columns as text: a string as it is, a whole number without a fraction (`3.0` is `3`), other values as JSON writes them (`true`, `1.5`); a null column makes the whole value `null`.
- `var` gives a variable of the flow, `split`, or the time the run started in the time zone of the mapping: `run_date` (`YYYY-MM-DD`) and `run_started_at` (to the second, with its offset).
- Then, in order: `add_months` moves a date `YYYY-MM-DD` and keeps it within its month (the 31st becomes the last day of a shorter month); a value that is no date, or a year out of 1 to 9999, is rejected. A null value takes `default`, written as it is. Else `table` finds the value by its text, as `template` writes it; a value not in the table takes `unmatched`, or is rejected without it. An empty text is not null.

`documents` resolves the records of each stream (`streams`) into files. `required` lists the leaves whose target needs a value. A case expects `files`, each with its `name`, its `split` and its `document`, the elements at the top as `{"node", "values", "children"}` (values that are not null, `@` before an attribute; children in the order of the mapping), and `rejections`, the records left out (`stream`, `record`), in any order. The rules:

- A repeated node writes one element per record of its stream it keeps, in the order of the stream; under another repeated node, only the records whose `parent` holds the key of the record above.
- A record is left out, with its reason, when a leaf cannot write its value, when a value its target needs is null, when its key is null, when its parent is not kept (not found, or left out itself), when a value of `references` is not a key the target node keeps, or when its split value is null. Records of one key are one element when they write the same values; else the next ones are left out.
- `only_referenced` writes only the records a written record references, in a chain. A record no one references is not written, and is not left out.
- With `files.split_by`, there is one file per value of the column, in the order it first appears, with the records of that value, the records under them and what they reference. `files.name` fills its variables and keeps only `[A-Za-z0-9._-]`, each other character becoming `_`. Two files of one name, or a name longer than 255 bytes, fail the resolution.
- A key the format does not know is `unknown_key`; a key of the format in the wrong form (`files: "x"`) is `reserved`; a required key missing is `missing_key`.

## `network/cases.json`: the hosts a step may reach

A step with `network: {allow: [...]}` gets its hosts in `CRONPLANE_NETWORK_ALLOW`, one per line. The libraries refuse any other host before they connect.

| Field | Content |
|---|---|
| `version` | The version of this file: 1. |
| `variable` | The variable that carries the list. |
| `hosts.valid`, `hosts.invalid` | Lines the libraries read, and lines they refuse: a line they cannot read is an error, never a host ignored. |
| `lists` | Lists (`allow`), each with the hosts and ports it lets through (`allowed`) and those it stops (`refused`), as `[host, port]`. |

The rules:

- A host of the list is a name, a name under a domain (`*.example.com`: any name that ends with `.example.com`, never `example.com` itself) or an IP address, in lowercase, with an optional port. Without a port, any port.
- The host a step asks for is compared as a name: without its case nor a final dot. An address is compared as an address, whatever its writing; a name of the list never allows an address, nor an address a name.
- Without the variable, every host is allowed. A variable that is set carries one host at least: an empty one is an error.

## `streams/`: a stream as its files

`streams/golden/` is what a step `export` sends for the stream `contacts`: `streams/contacts/schema.json`, its records in two parts, and the records it rejected in `rejected/contacts/export/`. `streams/cases.json` says how it was written and how it reads.

| Field | Content |
|---|---|
| `limits` | A part is closed at `part_records` records or `part_bytes` bytes before compression, whichever comes first; a record is never larger than a part. |
| `write` | What the step gave (`stream`, `schema`, `key_properties`, `bookmark_properties`, `records`, with `max_rejected` rejected records allowed) and what a library writes from it: `schema_json`, the `lines` of its parts in order, and the `rejected_lines`. |
| `read` | What a library reads in `streams/golden/` for the stream `name`: its `parts`, its key and bookmark properties and its `records`, in order. |

The rules:

- A line is one JSON object in UTF-8, without spaces between its tokens, its properties in the order the step gave them, then a line feed. The cases hold no number with a fraction: languages write them differently, and a reader reads them all.
- `schema.json` is one line of the same form.
- A rejected line is `{"record": …, "reason": …}`, with `"key"` (the key properties the record has) when the stream has key properties. `reason` lists what the record breaks, each as `<place>: <keyword>` joined by `; `, in the order of the record: the properties missing first, then each property in the order the record holds them.
- The golden parts hold 3 records each, so that a reader meets several parts: a library does not have to write the same compressed bytes, only the same lines.

## Changing the cases

A case added is a rule both libraries must pass in the same commit. A case changed or removed changes the contract: say so in the commit, and in `SPEC.md`.

## `version/cases.json`: the version of Cronplane a library needs

A worker gives every step its version in `CRONPLANE_VERSION` (`0.1.0`). A library carries the oldest Cronplane it works with, a major and a minor (`0.1`), and refuses to start on an older one, or on another major.

| Field | Content |
|---|---|
| `version` | The version of this file: 1. |
| `variable` | The variable that carries the version of Cronplane. |
| `since` | Each part of the contract, with the minor of Cronplane it appeared in. |
| `accepted` | A version needed (`needs`) and a version of Cronplane it starts on. |
| `refused` | The same, with the `message` of the error; `cronplane: null` is a worker that does not give the variable. |
| `malformed` | Values of the variable that are not a version: each is refused. |

The rules:

- A version of Cronplane is `major.minor.patch`, three numbers; what follows a `-` or a `+` is not read.
- The library starts when the major is the same and the minor is the one needed or a later one. The patch is not compared.
- The version a library needs is the latest of `since` among the parts it implements: its tests check it.
- A part added to the contract enters `since` with the minor of Cronplane that brings it.


## `http/cases.json`: the request of an action, from the inputs of its step

An action that sends an HTTP request declares the inputs `url`, `query`, `headers`, `auth`, `auth_header`, `retries` and `timeout`, and the secrets `TOKEN`, `USERNAME` and `PASSWORD`. The libraries read them the same way.

| Field | Content |
|---|---|
| `version` | The version of this file: 1. |
| `url` | A `url` and a `query`, with the URL `asked`. |
| `headers.sent` | Headers of a step, with those `sent`. |
| `headers.set_elsewhere` | The headers a step does not set in `headers`, whatever their case, each with the reason its error gives. |
| `credential` | Inputs and secrets, with the `headers` that carry the credential and the values `to_mask`, or the `error`, `of` an input or a secret. |
| `client` | The names and the values of headers the client sends, and those it refuses before it resolves the host. `targets`: a `path` of a URL and the one `asked`. `locations_refused`: the Location lines of a redirect that gives no single URL, written as Latin-1 bytes. Two limits stay: a `%2e` segment of a Location is sent as it is by Python and read as `.` by Bun, and a Location that starts with a control character is followed by Python and refused by Bun. `redirects`: a `location` a server gives (`{address}` is its host and port) and the path `asked` next. `paths_refused`: a path with a control character, refused before the request. |
| `retry` | The `answers` a server gives in turn: a status, or a connection `lost`. Then the number of `attempts`, the `waits` between them, and the last `status` or the `error`. |

A parameter keeps its place in `query`, except a name made of digits only: the TypeScript library sends it first, in numeric order. Do not count on the order of such names.

In `retry`, times are in seconds, the clock stands at `now`, and `share` is the part of each random draw: 0 for the shortest wait, 1 for the longest.
