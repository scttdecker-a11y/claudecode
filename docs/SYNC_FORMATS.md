# Sync record formats

The `mail`, `calendar`, `fireflies`, `quickbooks` and `drafts` jobs take normalized records. A provider is a
JSON array or JSONL file (`crm sync <job> --input file`), or a Python function named in `crm.toml`:

```toml
[crm.providers]
mail = "package.module:function"
```

```python
def function(cursor: str | None, config) -> tuple[list[dict], str | None]:
    """Return the records since cursor, and the new cursor to store."""
```

Jobs are idempotent: sending the same records again adds nothing, so a provider can safely
overlap its windows. Addresses can be `{"email": ..., "name": ...}`, `"Name <email>"` or a bare
address. Times are ISO 8601 (with an offset, or taken as Pacific) or Unix seconds/milliseconds.
Never include message bodies, transcript text or attachments: they are not read.

## mail

```json
{"id": "18c0a1b2c3d4e5f6", "thread_id": "18c0a1b2c3d4e5f0", "at": "2026-12-01T09:00:00-08:00",
 "from": {"email": "jane@acme.example", "name": "Jane Doe"},
 "to": [{"email": "owner@ownfirm.example"}], "cc": [], "bcc": [],
 "subject": "Q4 review", "account": "owner@ownfirm.example",
 "labels": ["INBOX"], "is_bulk": false, "signature_name": "Jane A. Doe"}
```

- `id` is the Gmail message ID; it is the touch's `source_ref` and `event_key` (`gmail:<id>`), shared
  with OpenClaw's observations of the same message so the two never double count.
- `account` in `excluded_accounts` is skipped. `is_bulk` or a Gmail category label
  (promotions, social, updates, forums) is skipped.
- Direction is `out` when `from` is one of `owner_emails`, else `in`.
- `signature_name`, when the provider parses one, outranks the From display name.

## calendar

```json
{"id": "abc123_20261208T180000Z", "ical_uid": "abc123@google.com", "start": "2026-12-08T10:00:00-08:00",
 "all_day": false, "summary": "Acme / Owner sync", "status": "confirmed", "self_response": "accepted",
 "attendees": [{"email": "jane@acme.example", "name": "Jane Doe", "response": "accepted",
                "self": false, "resource": false}],
 "calendar": "work"}
```

Skipped: cancelled events, all-day events (or a date-only `start`), events the owner declined, events
in the future, attendees who declined, resources, and meetings over `calendar_max_attendees`.

## fireflies

```json
{"id": "01HXYZ", "title": "Acme / Owner sync", "date": 1796752980000,
 "attendees": [{"email": "jane@acme.example", "name": "Jane Doe"}],
 "participants": ["jane@acme.example"], "organizer_email": "owner@ownfirm.example",
 "calendar_event_id": "abc123_20261208T180000Z"}
```

A transcript counts as the same touch as its calendar event: matched by `calendar_event_id`, by
`ical_uid`, or by the same person within `meeting_dedupe_minutes` (default 30) from a different source.

## drafts

The prepared notes agents wrote and what became of them. One provider returns all five kinds; the job
sorts them (log, draft, draft_gone, sent, reply, then by time), so order does not matter.

```json
{"id": "a1b2c3", "data": {"type": "follow_up", "status": "open", "messageId": "<draft message id>",
 "threadId": "18c0a1b2c3d4e5f0", "basedOnMessageId": "18c0a1b2c3d4e5f6",
 "to": "Jane Doe <jane@acme.example>", "created": "2026-12-01T08:00:00-08:00",
 "subject": "Next steps on the plan — what the note answers"}}
{"kind": "draft", "draft_id": "r-123", "message_id": "<draft message id>", "thread_id": "18c0a1b2c3d4e5f0",
 "edited": true}
{"kind": "draft_gone", "draft_id": "r-123"}
{"kind": "sent", "message_id": "18c0ffff00001111", "thread_id": "18c0a1b2c3d4e5f0", "draft_id": "r-123",
 "at": "2026-12-01T10:00:00-08:00", "to": ["jane@acme.example"], "subject": "Next steps on the plan"}
{"kind": "reply", "message_id": "18c0ffff00002222", "thread_id": "18c0a1b2c3d4e5f0",
 "at": "2026-12-02T09:00:00-08:00", "from": "Jane Doe <jane@acme.example>", "subject": "Re: Next steps"}
```

- A record with no `kind` is a document of the drafting task's log (`data/portfolio/drafts`), as
  `{id, data}` or flat. `type` is the note's format; `status` `open` is prepared, `gone` and
  `replaced` are not sent (until a send on the same draft or thread is seen); `flagged` entries were
  never drafted and are skipped. The first address in `to` that is not the owner's is the recipient.
- Only `subject` up to the first " — " is kept. Leave out `bodyStart`, `read`, `judgment` and any
  other body or assessment field; if they are present they are ignored, never stored.
- `draft` marks a note `edited` when the owner changed it before sending (`edited: true`).
- A `sent` message is matched to its note by draft ID, then message ID, then thread (the newest
  open note prepared before it). It becomes the note's `sent_touch_id`, under the same `gmail:<id>`
  key `mail` uses, so the two jobs never double count.
- The first `reply` on the thread after the send becomes the note's `reply_touch_id`.
- Notes logged by agents through `crm_log_outbound` with a Gmail draft ID or thread are matched the
  same way.

## quickbooks

```json
{"type": "customer", "id": "58", "display_name": "Acme Inc", "company_name": "Acme Inc",
 "email": "ap@acme.example", "given_name": "Robin", "family_name": "Hale"}
{"type": "invoice", "id": "900", "customer_id": "58", "txn_date": "2026-11-30", "doc_number": "1042"}
```

QuickBooks API field names (`Id`, `DisplayName`, `CompanyName`, `PrimaryEmailAddr`, `CustomerRef`,
`TxnDate`, `DocNumber`) are accepted too. Amounts are never stored.

## messages

Built in: `sync.apple.AppleMessagesProvider` reads `~/Library/Messages/chat.db` (handle, date,
sent/received only) and the AddressBook, and yields one record per handle per day:

```json
{"handle": "+15550102000", "date": "2026-12-01", "at": "2026-12-01T18:10:00-08:00",
 "directions": ["in", "out"], "count": 4,
 "contact": {"name": "Dana Reyes", "emails": ["dana@northwind.example"], "phones": ["+15550102000"]}}
```

The job never creates people: it links a handle to a person already in the CRM by email, by a phone
already on the person, or through the Contacts card (its emails, or a unique exact full name).

When the CRM runs on another host than the Mac, run `crm export-messages ~/path/messages.jsonl` on
the Mac (daily; `--days 7` by default), move the file across with OpenClaw's own sync, and run
`crm sync messages --input ~/path/messages.jsonl` on the CRM host. Re-exporting a day is harmless.

## openclaw

Reads `ie.db` directly. Column names are guessed from common spellings; override them per table:

```toml
[crm.openclaw_columns.engagement_observations]
observed_at = "seen_at"
source_ref = "gmail_message_id"
```

Fields per table: `entities` (id, name, type, domains), `engagement_orgs` (domain, suggested_type,
entity_id, name, created_at), `contacts` (id, name or first_name/last_name, email, phone, title, role,
entity_id, created_at), `engagement_observations` (id, email, name, source, observed_at, subject,
source_ref, direction, created_at), `contact_activities` (id, contact_id, type, date, subject, notes,
direction, created_at). Activity notes are scanned for a Gmail ID and never copied.
