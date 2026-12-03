# Optional Hindsight index for private profiles

The local private memory bank remains authoritative. Hindsight is an
optional search index, not a source of truth, permission, or prompt text.
It is not connected to production or selected by the application yet.
The native HTTP adapter is tested against a disposable loopback contract
fixture. This is not acceptance against a live Hindsight installation.

## Transport contract

- Use the Hindsight [Memories HTTP API](https://hindsight.ai/oss/api-reference),
  not the separate knowledge-bank endpoints. Construct the bank path from
  the server-owned opaque ID of the profile instance. A renamed profile
  stays bound to its bank; a deleted and recreated profile gets a new ID.
- Synchronous retain writes **one** explicitly selected entry with its
  local UUID as `document_id`. The request also sets a context label
  derived from that UUID so recall can correlate results. A successful
  retain response confirms ingestion only, not that facts were extracted.
  The document upsert contract is described in
  [Ingest Data](https://hindsight.ai/oss/developer/api/retain).
  A separate opt-in transport primitive can submit one async operation
  with a caller-provided ID and read back only its exact status. The
  adapter never retries a write to recover a lost response. Its loopback
  contract tests do not enable a queue or a network connection in the
  running application.
- Recall accepts only facts bearing a matching local entry label and does
  not use observations. It returns at most four identifiers explicitly
  allowed by the caller's active local bank. Ignore remote prose and
  resolve those identifiers to the original local text. Revalidate the
  current profile, retention, and consent before prompt injection.
- Forgetting calls the native document delete API, not an invalidate or
  whole-bank wipe. Check the response's specified document ID and success
  marker. Don't consider a bad credential or ambiguous 404 proof of
  deletion. Confirm the deployed engine's behavior for derived data using
  its [observation deletion contract](https://hindsight.ai/oss/developer/observations).
- Use a fixed server-owned HTTPS origin, with plain HTTP limited to literal
  loopback for developer testing. Don't accept a URL or credentials from
  a chat message or profile document. Don't follow redirects or silently
  repeat requests whose effects are uncertain.

## Before wiring this into runtime

1. Verify the deployed API version and authentication/authorization
   extension. Per-profile IDs route requests; they aren't tenant
   authentication. Hindsight's basic API key extension uses the same
   database namespace. Use genuinely isolated credentials and
   namespaces, and verify with two synthetic principals that read, write,
   and delete cannot cross that boundary. See
   [Hindsight extensions](https://hindsight.ai/oss/developer/extensions).
2. Require separate, explicit owner opt-in to send saved entries and
   relevant recall queries to that configured service. Document its
   model providers and data handling. Do not backfill past records,
   capture chat transcripts, or send data when consent is missing.
3. Design durable tracking for a timed-out retain, remote deletion,
   disabled consent, and local expiration. A missing local record must
   never become recallable again from a remote hit, and local success
   cannot be represented as confirmed remote deletion.
4. For a version that supports caller-supplied async operation IDs, evaluate
   the [retain replay contract](https://hindsight.ai/oss/1.2/developer/api/retain)
   together with [bank-scoped operation status](https://hindsight.ai/oss/1.2/developer/api/operations).
   Persist the opaque operation ID before the first send. After an uncertain
   response or consent withdrawal, don't resend text just to discover whether
   the job ran. A missing operation is not evidence of absence after the
   server's operation retention window. Resolve outstanding retains before
   confirming remote erasure so a late write cannot recreate the deleted
   document. A `cancelled` status alone is not a fence: a processing
   operation can still commit its current batch after cancellation.
   The operation row may retain the submitted text after document deletion;
   verify the deployed payload retention and cleanup contract separately.
   Do not reconnect an old backup and replay external work by
   default. This lifecycle is a design requirement, not a supported runtime
   flow or an assertion about the installed Hindsight version.
5. Run a delete/restore/recall and restart test against a dedicated test
   instance using only synthetic facts. Keep normal local recall
   available on outage, and verify that the owner's actual backup
   content can be restored without depending on the external index.
