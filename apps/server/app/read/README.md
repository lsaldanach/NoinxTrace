# Read paths and search

[Repository map](../../../../docs/STRUCTURE.md) · [Contracts](../../../../docs/CONTRACTS.md#read-replay-and-evaluation-surface) · [Threat model](../../../../docs/THREAT-MODEL.md)

Bounded SQL for the dashboard routes. `repository.py` lists traces and span
metadata, `metrics.py` aggregates usage and `search.py` searches permitted text.
Every query takes the project from the authorized session, never from a body.

## Prompt and response search

`POST /v1/traces/search?project_id=<id>` takes only the project in the query
string. Terms, fields and the window travel in a JSON body of at most 8 KiB, so
they stay out of access logs, proxies and browser history. The route needs a
session cookie, an allowed `Origin` and the CSRF token like any write.

```json
{
  "terms": ["refund policy", "timeout"],
  "fields": ["input", "output"],
  "started_from": "2026-01-01T00:00:00Z",
  "started_before": "2026-01-15T00:00:00Z",
  "limit": 20,
  "cursor": null
}
```

| Member | Rule |
| --- | --- |
| `terms` | Required, 1–8 strings of 2–64 characters. No control characters or edge whitespace, and at least one letter or digit. A term that PostgreSQL's `simple` parser reduces to no word at all is rejected too (see below). |
| `fields` | Optional subset of `input` and `output`. Default both. |
| `started_from`, `started_before` | Optional UTC timestamps. The same window rules as `GET /v1/traces`: at most 31 days, default the last 31 days. |
| `limit`, `cursor` | Page size 1–50 (default 20) and the opaque cursor from `next_cursor`. |

Unknown members, duplicate members, non-strict types, `NaN` and terms without an
indexable word are rejected with `400 malformed_json` and no detail. There is no regular expression, wildcard,
prefix, boolean operator, JSON path or `ts_headline` syntax. Each term is bound
as a parameter to `phraseto_tsquery('simple', …)`, so punctuation and operator
characters are ordinary separators. A term is a phrase (word order and
adjacency), and all terms must match inside one field of one span. A hit is one
span: `trace_id`, `span_id`, `started_at` and, per matching field, a plain-text
snippet of at most about 200 characters. Render snippets as text, never as HTML.

**Terms without lexemes.** `phraseto_tsquery` on a term that has no word (for
example punctuation only) returns an empty query and raises a `NOTICE` that
quotes the term; the empty query would then widen the match. So after the
opt-in check and before the match query, the same transaction runs
`length(to_tsvector('simple', term)) = 0` for each term. `to_tsvector` uses the
same parser and dictionary but stays silent on empty input, so a bad term is
rejected (`400 malformed_json`, no echo of the term) and `phraseto_tsquery` never
sees it. The word rules of the parser depend on the database encoding and
locale, which is why the database check, and not the Python `_WORD` test,
decides. `_WORD` stays as a cheap first filter.

### Read concurrency share

Each project may have at most 2 searches in flight across all API instances. The
share is taken after authorization and the opt-in, so a stranger, a viewer or an
unknown project always sees the same `404 forbidden` and can neither probe nor
use up another project's share. A project at its limit gets
`429 rate_limited` with `Retry-After: 1` before the search query runs, and other
projects are unaffected. The slot is a PostgreSQL advisory lock held by the read
transaction, so it is released on success, error or process exit. Set the limit
with `NOINXTRACE_SEARCH_MAX_CONCURRENT_PER_PROJECT` (1–32).

### Who may search, and what can be found

* `READ_CONTENT` applies: operator or administrator on the project. A viewer, a
  stranger, an unknown project and a project without the opt-in all receive the
  same `404 forbidden`. Roles and the opt-in are rechecked on every page.
* The project must opt in. An administrator on the host runs
  `python -m app.cli set-search --project-id <uuid> --enable`. Turning it off with
  `--disable` deletes every projected row of that project in one transaction.
* Only the projection `span_search_text` is searched. It holds one row per span
  field: `captured` and `truncated` text that arrived with its value, strings
  only (object keys are not indexed), at most 16,384 characters per row. The span
  row itself never stores the value. Text is extracted only after the project's
  opt-in is confirmed inside the ingestion transaction, so a project without the
  opt-in has none of its text processed.
* Never projected: `masked` and `omitted` captures, spans without a capture
  envelope, text captured before the opt-in, text of other projects, strings under a
  credential key and strings that match a credential shape. A value is skipped
  when its nearest object key (case and `_`, `-`, `.`, space ignored) contains
  `password`, `passwd`, `secret`, `token`, `apikey`, `authorization`, `cookie`,
  `credential`, `privatekey`, `sessionid`, `passphrase`, `signature`,
  `connectionstring`, `accesskey`, `cardnumber`, `bearer` or `authkey`, has
  `auth`, `cvv`, `dni`, `dsn`, `jwt`, `oauth`, `pwd` or `ssn` as a whole word,
  or ends in the word `otp`, `pass`, `pin`, `refresh`, `session` or `sig` (words
  are split on separators and camelCase steps, so `author`, `shipping` and
  `pass_rate` are kept). A sensitive key is inherited by everything nested under
  it. Shapes dropped: provider keys and
  tokens (`sk-`, Stripe `sk_live_`, `sk_test_`, `rk_live_`, Google `AIza…` and
  `ya29.`, AWS `AKIA…`, GitHub, GitLab, Slack, `whsec_`, `hf_`, `gsk_`, `npm_`),
  bearer and `Basic <base64>` credentials, JWTs, private-key headers, URLs with a
  password in their userinfo (`user:password@` or `:password@`), assignments such
  as `password=`, `pwd:`, `pass=` (not `pass:`) or `AccountKey=` with at least six characters, cookie
  headers, signed URLs, Slack webhook URLs, payment card numbers (Luhn-checked)
  and NoinxTrace ingest keys. The same checks reject dataset and evaluation
  content, where a boolean or null value is accepted under any key. That filter is a second line, not a guarantee, and it does not detect
  names, e-mail addresses, phone numbers or postal addresses. The opt-in is the
  control: enable it only for projects whose capture policy is understood.
* A deleted span removes its rows through `ON DELETE CASCADE`. A key query joins
  `spans`, `projects` (opt-in flag) and filters on `project_id`, so a stale row
  still cannot match.
* Writers share a per-project advisory lock and `--disable` takes it exclusively,
  so no row appears after a disable commits.

### Logging

Nothing in the search path logs the body, terms, snippets or the SQL parameters.
Validation errors carry no cause (`raise … from None`), the shared error handlers
return only a code and a request ID, the unhandled-error middleware logs the
exception type, and the engine uses `hide_parameters=True`. Tests inspect log
records for markers on success, validation failure, denial and internal error.
PostgreSQL itself can still write parameters: keep `log_statement` at `none` or
`ddl`, leave `log_min_duration_statement` off (or set `log_parameter_max_length`
to `0` and `log_parameter_max_length_on_error` to `0`) on the server. Keep
`log_min_messages` at `warning` or higher: server-side notices and statement
errors can quote text, and `SET LOCAL client_min_messages` only changes what the
client receives, not the server log. The lexeme check above is what keeps the
term-quoting notice from being raised at all. Reverse proxies
must not log request bodies. The search index and its backups hold plaintext,
so apply the [lifecycle plan](../../../../docs/OPERATIONS.md) to them.

### Why a separate full-text projection

Both representations were compared on the same synthetic text:

| | JSONB containment (`tokens @> '["a","b"]'`, GIN `jsonb_path_ops`) | Full text (`document @@ phraseto_tsquery(…)`, GIN on a generated `tsvector`) |
| --- | --- | --- |
| Matching | Exact tokens split by the writer. No phrase order, no language rules. | Parser tokens, phrase adjacency (`<->`), one parser in the writer and the reader. |
| Writer work | Tokenize and deduplicate in Python, store the token array and the text for snippets. | Store the text. PostgreSQL derives the `tsvector` in a generated column. |
| Operators reachable | `@>` accepts any JSON the caller builds. | Only `@@` against a query built by the server. |

The server uses full text. The choice rests on matching and on a smaller
caller-controlled surface. Index bytes and write cost depend on the data, so
measure them: `tests/db/search_bench.py` loads the same generated rows into
scratch tables for a no-index baseline, a full-text GIN index and a JSONB
`jsonb_path_ops` GIN index, then prints `EXPLAIN (ANALYZE, BUFFERS)` output,
index and heap bytes and load seconds as Markdown.

From `apps/server`, set `NOINXTRACE_TEST_DATABASE_URL` using the
[disposable PostgreSQL 16 setup](../../../../CONTRIBUTING.md#api-and-job-runner).
The benchmark creates and drops its own database.

```sh
uv run --no-sync python tests/db/search_bench.py --rows 100000
```

`tests/db/test_search_plans.py` runs a 4,000-row version in CI with
sequential scans off, prints the same report to the test log, asserts both GIN
indexes serve an unscoped lookup and that both representations select the same
rows for single-word terms. It also explains the real projection query on 600
rows and prints index bytes. The CI log is the recorded evidence for the
checked-in code.

Treat the measured figures as specific to the synthetic fixture (40 words per
row, 5,000-word Zipf vocabulary, four projects).

### Known limits

* **Encrypted projects have no text search.** See
  [encryption](../../../../docs/ENCRYPTION.md). The fingerprint remark below
  does not apply to them: their fingerprints are keyed.
* **The GIN index is global, not project-scoped.** One index spans all projects,
  so a term common in one project and rare in another can scan many foreign
  entries before the `project_id` filter applies. The 2 s `statement_timeout`,
  the 31-day window, the 50-row page and the per-project concurrency share bound
  the cost. A composite `btree_gin (project_id, document)` index would scope it,
  but it needs the `btree_gin` extension and is deferred to avoid adding one.
* **`--disable` does not erase every trace of the text.** It deletes the
  projection rows, but the span fingerprint (`spans.ingest_fingerprint`, a
  SHA-256 over the complete submitted span, used for idempotent retries) stays.
  It is a one-way digest, not the text, yet a guess of a whole span can be
  confirmed against it. Deleting the rows also leaves dead tuples in the table
  and its GIN index until `VACUUM` reclaims them, and the text remains in backups
  and WAL archives until they expire. Plan [retention](../../../../docs/OPERATIONS.md)
  with that in mind.
* Operators keep PostgreSQL `log_min_messages` at `warning` or higher and do not
  log statement parameters (see Logging).
* Search is exact on lowercase `simple` tokens. There is no stemming, accent
  folding or typo tolerance.
* The concurrency share is shared across replicas through PostgreSQL.
