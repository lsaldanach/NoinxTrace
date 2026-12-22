# Encryption of captured content

Optional, per project, off by default. An encrypted project stores captured span `input` and `output` sealed with a key that is held outside PostgreSQL. Projects that are not encrypted behave as before.

## What it protects, and what it does not

It protects captured values against someone who obtains the database, a dump or a volume copy **without** the operator key, and it detects a sealed value that was altered or moved to another span, column or project.

It does not protect:

- A compromised API host, process or operator account with the key loaded. Plaintext passes through API memory.
- Metadata, which stays plaintext: project, trace and span IDs, span `name`, event names and offsets, `kind`, `status`, times, `provider`, `model`, token counts, costs, capture states and `error.class` and `error.code` (safe identifiers only). Keep sensitive text out of names. Span and event `attributes` are not stored at all, and the OTLP adapter turns prompt and response attributes into `masked` captures without a value.
- Text that a user sends outside span capture: synthetic dataset cases, candidate outputs of regression runs and names or labels.
- Sizes and timing. The length of a sealed value follows the length of the captured value.
- Copies made before activation: WAL, dead rows and older backups (see [Activation](#activation)).
- Integrity of the whole database. Someone who can write to it can delete or omit rows.

## Keys

| Key | Count | Stored |
| --- | --- | --- |
| Operator key (KEK), 32 bytes with an ID | One current, others accepted for rotation | Mounted file or environment, never the database |
| Data key, 32 bytes | One current per project, older ones during a rotation | `project_keys`, wrapped by a KEK |
| Fingerprint key, 32 bytes | One per encrypted project | `project_keys`, wrapped by a KEK |

Sealing uses AES-256-GCM from `cryptography` with a random 96-bit nonce per value. The associated data binds a sealed value to its format version, data key, project, trace, span and column, and a wrapped key to its project, ID and purpose. A value holds the format version, nonce, ciphertext and tag; the data key ID is a column beside it. Schema constraints keep sealed columns and plaintext columns apart: a row with a sealed value holds only the capture state in the plain column.

A data key is limited to 2^28 encryptions, far below the 2^32 bound for random GCM nonces. The count is kept in `project_keys.uses`, which a trigger never lets decrease. At the limit, ingestion for the project answers `503` until the key is rotated. The count is approximate: values are sealed before the count commits, so a batch that is rolled back (a span conflict, a timeout, the limit itself) has used nonces that are not counted, at most two per span in the request. The 16-fold margin to 2^32 covers this.

The ingest fingerprint used for retries is an HMAC under the fingerprint key in an encrypted project, because a plain SHA-256 of a short span would let a database reader test guesses.

### Configure the operator key

Set **one** of:

- `NOINXTRACE_KEKS_FILE`: path of a file with the keys (preferred).
- `NOINXTRACE_KEKS`: the same text in the environment. It is visible to whoever can inspect the process or container.

The text is a list of `id:base64` entries separated by spaces, commas or new lines. An ID is 1 to 32 letters, digits, `_` or `-`; the key is 32 bytes. The **first entry is current** and wraps new keys. An invalid list stops startup. Keys are read at startup, so restart after changing them.

Create a new file without printing the key:

```sh
(umask 077; set -o noclobber; python3 -c 'import base64,secrets;print("kek1:"+base64.b64encode(secrets.token_bytes(32)).decode())' > .compose-secrets/capture_keks)
```

The API instances that ingest (`api`, and `api-replica` if used) and the owner commands (`migrate`) need it. **Proposed, not run** (Docker was not available), an override for the shipped Compose stack, used with every command:

```yaml
services:
  api:
    environment: {NOINXTRACE_KEKS_FILE: /run/secrets/capture_keks}
    secrets: [capture_keks]
  migrate:
    environment: {NOINXTRACE_KEKS_FILE: /run/secrets/capture_keks}
    secrets: [capture_keks]
secrets:
  capture_keks:
    file: ./.compose-secrets/capture_keks
```

A list-valued `secrets` in an override is merged with the base file. Add the same two entries under `api-replica` when the replica file is used. Give the file the owner and mode of its siblings.

### Custody and loss

Keep a copy of every operator key off the host, **apart from the database backups** and from the backup decryption identity. A restored database needs the key that was current, or still accepted, when the dump was taken.

**Losing the operator key is unrecoverable.** Without it the data keys cannot be unwrapped, every sealed value is lost, and ingestion for encrypted projects is refused. Nobody can reset or recover it.

## Behaviour of an encrypted project

- **Captured values are retained.** Unlike a plaintext project without search opt-in, which keeps only the capture state, an encrypted project stores each captured `input` and `output`, sealed. No HTTP route or command returns them in this version; `app.encryption.read_capture` is the only reader. Retention and trace deletion remove them with their spans.
- **Text search is off** and cannot be turned on (`set-search --enable` is refused; a database constraint enforces it). A ciphertext cannot feed a full-text or GIN index. Metadata filters of the trace list still work.
- **Replay, captured dataset cases and judging of captured cases are unavailable**, because they copy search text. Synthetic dataset cases and regression runs on them work.
- Without the key, or with a wrong one, ingestion answers `503 temporarily_unavailable` and stores nothing. It never falls back to plaintext. Errors and logs carry no key and no captured text. Projects that are not encrypted are unaffected.
- Turning encryption off is not supported. The `0014_encryption` downgrade is refused while project keys exist.

## Copy inventory

| Copy | In an encrypted project |
| --- | --- |
| `spans.input`, `spans.output` | Capture state only; the value is sealed in `input_sealed`, `output_sealed` |
| `spans.ingest_fingerprint` | Keyed |
| `span_search_text` | Deleted at activation, never written again |
| `dataset_capture_content` | Deleted at activation; new captured cases are refused |
| `eval_run_outputs` of runs over captured cases | Deleted at activation with those cases |
| `replay_results` (prompt and output) | Deleted at activation; new replays are refused |
| Judge calls on captured cases | Refused |
| Jobs, judge verdicts, evaluation results, deletion markers, retention events, idempotency data | Hold no captured text |
| Synthetic dataset cases, candidate outputs for synthetic cases, and candidate digests | **Plaintext.** Sent by the user, not taken from capture by NoinxTrace. Do not paste captured content into them |
| `spans.name`, `provider`, `model`, event names, `error` class and code, identifiers | **Plaintext** (metadata) |
| Span and event attributes | Not stored |
| API logs | No captured text |

## Activation

Before you start: upgrade **every** API instance to this version and give it the operator key.

**Activation permanently deletes** the project's search text, replay results, captured dataset cases and the evaluation outputs derived from them. It cannot be turned off, and from then on captured input and output are retained, encrypted. Take a verified backup if you need what is deleted.

```sh
python -m app.cli encrypt-project --project-id <uuid> --delete-derived-copies [--batch-size 50] [--batches 10000] --apply
python -m app.cli encryption-status
```

With Compose, prefix commands with `docker compose run --rm --no-deps migrate`. The command runs as the schema owner:

1. Creates the project keys and turns search off, in one commit. The state is `activating`, ingestion seals from this moment and no new plaintext copy can be made.
2. Deletes the copies listed above, one transaction per batch.
3. Seals existing values and keys existing fingerprints, one transaction per batch (100 spans or fewer). Ingestion for the project waits during a batch.
4. Sets the state to `active` only when no copy, no plaintext capture and no unkeyed fingerprint remains.

Without `--delete-derived-copies`, the first start changes nothing and reports how much it would delete; resuming does not need the flag. It is safe to interrupt and run again. Treat the project as protected only when the status is `active`.

An API instance of an earlier version that writes to an `active` project stores no captured value (it keeps the state only, so that content is lost) but leaves an unkeyed fingerprint. `encryption-status` counts such spans as `unprotected_spans`. Remove the old instance, then run `encrypt-project` again to key them.

**Activation does not reach earlier copies.** Old row versions stay in the tables until `VACUUM` reuses or rewrites them, and earlier plaintext stays in WAL archives, replicas, dumps and volume copies until they expire. **Proposed, not run:** after activation, during maintenance, run `VACUUM (FULL, ANALYZE)` on `spans`, `span_search_text`, `dataset_capture_content` and `replay_results` (exclusive locks), then expire older backups. File system blocks may still hold old data.

## Rotation

### Operator key

Rewraps the project keys. Spans are not rewritten and reads continue.

1. Put a new entry **first** in the key list and keep the old one.
2. Restart every API instance, so all of them accept the new key.
3. `python -m app.cli rewrap-keys --apply`. It is safe to repeat.
4. `python -m app.cli encryption-status` must show only the new key ID.
5. Remove the old entry from the running configuration. **Keep it in custody** until the last backup wrapped under it has expired.

### Data key

Rewrites the sealed values in batches. Reads and ingestion continue.

```sh
python -m app.cli rotate-data-key --project-id <uuid> [--batch-size 50] [--batches 10000] --apply
```

A new data key becomes current, ingestion uses it at once, and old values are sealed again. An interrupted or limited run resumes with the same command and does not create another key. An old data key is deleted only when no value uses it; foreign keys enforce that. The fingerprint key does not rotate.

### A leaked operator key

Rewrapping does not undo a leak: whoever holds the old key and an old copy of the database can still open that copy. Rotate the operator key, then each data key, destroy the affected backups once new verified ones exist, and treat content captured until then as exposed if the database may also have been read.

## Backup and restore

Dumps contain sealed values and wrapped keys, never operator keys. Keep encrypting the backup itself ([hardening guide](HARDENING.md#32-create-an-encrypted-dump)): metadata is plaintext. After a restore, supply a key list that contains the keys the dump was wrapped with, then check `encryption-status`. Restoring a dump from before activation brings the plaintext back.

## Verification

`apps/server/tests/test_crypto.py` covers the primitives, and `apps/server/tests/db/test_encryption_db.py` covers, against PostgreSQL: tampered and moved values, missing and wrong keys, activation with concurrent ingestion, interrupted rotation of both keys, the use limit, retention, migration, and a marker scan of a dump, a restored copy and the logs.
