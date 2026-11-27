# `manifest.json` (schema 3)

The manifest is the artifact. It exists so that someone else — or you, two years
from now — can tell what was fetched, from where, under which license, and can
re-check that the bytes are the ones the repository published.

A manifest always describes **the record**, not the run. Every file the record
lists gets a row, whether or not this run asked for it.

## Top-level fields

| Field | Type | Meaning |
| --- | --- | --- |
| `schema` | int | `3`. Readers accept `1`, `2` and `3`. |
| `generated_at` | RFC 3339 | When the file was written, UTC. |
| `tool` | object | `{"name": "acadfetch", "version": …}`. |
| `source` | string | Adapter that produced the record (`zenodo`, `arxiv`, `direct`, …). |
| `target` | string | Exactly what the user typed. |
| `doi`, `title`, `license`, `publisher`, `version`, `landing` | string | Repository metadata, `""` when absent. |
| `selected_only` | bool | `true` when a run deliberately left part of the record alone (`--only`). |
| `url_redacted` | bool | `true` when a credential query parameter was stripped from a URL below. |
| `remote_checked_at` | RFC 3339 \| null | When a remote re-check happened; `null` until `verify --against-remote` is run. |
| `auth` | object \| null | `{"env": "ZENODO_TOKEN", "origin": "env", "hint": "…9f2c"}` — never the secret. `env` is `null` for a token from `mendeley-login` (`origin: "store"`) or client credentials (`origin: "app"`). |
| `files` | array | One row per file of the record. |

## File rows

| Field | Type | Meaning |
| --- | --- | --- |
| `name` | string | The name **on disk**, after sanitising and duplicate resolution. |
| `url` | string | The URL the record published, credentials stripped. |
| `final_url` | string \| null | The URL the bytes actually came from, after redirects. |
| `etag` | string \| null | Validator the server sent, useful for `If-Range`. |
| `http_status` | int \| null | Final status of the transfer (`200`, `206`, or the failure). |
| `retrieved_at` | RFC 3339 \| null | When the last byte (or the failure) arrived. |
| `size` | int \| null | Published size, when there is one. |
| `checksum` | string \| null | `algo:hex`, as published. |
| `checksum_source` | string \| null | `"cli"` for `--checksum`, `"header"` when the server sent one, `null` for a published checksum or none. |
| `sha256` | string \| null | Hash of the bytes on disk, computed while the transfer ran rather than by reading the finished file again. |
| `bytes` | int | Bytes written by this run. |
| `state` | string | See below. |
| `selected` | bool | Whether this run asked for the file. |
| `verified` | bool \| null | `true` matched, `false` mismatch, `null` nothing to check. |
| `verified_reason` | string | Machine-readable reason; see below. |

### States

| `state` | `verify` treats it as | Meaning |
| --- | --- | --- |
| `downloaded` | hash it | Bytes were fetched and renamed into place. |
| `skipped` | hash it | A verified copy was already on disk. |
| `failed` | hash it (hash may be `null`) | The transfer failed; `sha256` is `null`. |
| `missing` | **bad** | Selected, no result, no file. |
| `not-selected` | skipped | `--only` did not include it. |
| `planned` | skipped | Written by `acadfetch manifest`; nothing fetched yet. |

An unknown `state` is hashed rather than skipped: skipping is the exception, so a
future state does not quietly turn `verify` green.

### `verified_reason`

`matched-<algo>` · `mismatch` · `no-checksum-published` · `unparseable-checksum`
· `unchecked` · `transfer-failed` · `not-selected` · `planned`.

## Credentials in URLs

A presigned URL is a bearer credential in query form. The manifest is meant to be
committed, so `X-Amz-Signature`, `X-Amz-Credential`, `X-Amz-Security-Token`,
`signature`, `sig`, `token` and `access_token` are stripped from `target`,
`landing`, `url`, `final_url` and from what the CLI prints. `url_redacted` says
whether it happened.

Stripping is lossy: the recorded URL may no longer be replayable. Pass
`--record-full-url` when you need the original string (and accept that the
signature may have expired by the time anyone reads it).

## What `verify` guarantees

- A name outside the manifest's directory is reported `escaped`, not hashed.
- `ok` means the file exists and its SHA-256 equals the recorded one.
- `skipped` rows do not fail the run; `--require-all` counts them as failures.
- An empty manifest is a failure, and `ok_run` is then `false`.

`verify` cannot prove the manifest itself is authentic — it is unsigned. What it
proves is that the bytes on disk are the bytes the manifest records.

## Remote re-check

`--against-remote` closes that gap as far as it can be closed: it resolves
`target` again and compares each row's recorded `checksum` with what the source
publishes **now**. It is off by default and makes network requests only when
asked.

| `remote` | Meaning | Fails? |
| --- | --- | --- |
| `remote_match` | the source agrees, algorithm and digest | no |
| `remote_mismatch` | the row and the source disagree in the same algorithm | **yes, even if the local hash is `ok`** |
| `remote_no_checksum` | nothing published, nothing recorded, or published under a different algorithm | no |
| `remote_unavailable` | could not ask: removed source, 404, network, or a URL that was redacted on the way in | only with `--require-remote` |

A successful check writes `remote_checked_at`. `remote_no_checksum` and
`remote_unavailable` are the honest answers — they are never reported as a
match.

A changed algorithm is **not** evidence of tampering: comparing an `md5` with a
`sha256` proves nothing either way, so the row is reported `remote_no_checksum`
with both algorithms in the detail. Failing there would accuse a legitimate
change. Likewise a manifest written without `--record-full-url` has its
credential parameters stripped, so such a URL cannot be resolved again; the
command says so on stderr rather than reporting a silent wall of
`remote_unavailable`.
