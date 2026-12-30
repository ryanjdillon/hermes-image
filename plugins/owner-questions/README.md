# owner-questions

A Hermes plugin. The owner answers a Linear owner question on Matrix with one
reaction tap (DIL-1139). The owner also chats with the Paperclip leads in
Matrix (DIL-1150): see "Owner chat with the Paperclip leads".

## What it does

1. Hermes finds the open owner questions in Linear: team `BUS`, label
   `owner-question`, assigned to the user of the Linear key, state not
   `completed` and not `canceled`.
2. For each question in the owner question format that Hermes did not send
   yet, Hermes sends one Matrix message to the owner. The message has the BUS
   id, the question and the numbered options. Hermes adds one keycap reaction
   (1️⃣ to 🔟) for each option.
3. The owner taps a keycap. Hermes posts one comment on the Linear issue:
   `Owner answer: <n>. <option text>`. Hermes then confirms in the Matrix
   thread of the question.
4. The paperclip-linear plugin imports the comment into Paperclip and wakes
   the agent.

The format is in paperclip-company `skills/owner-approval/SKILL.md`, section
"The format". A question that is not in the format gets no picker. The daily
briefing (hermes-config) lists it with a typed-reply hint.

## Rules for a tap

Hermes posts an answer only when all of these are true:

- The tap is from the owner's Matrix user.
- The tap is on a question message that Hermes sent, in the same room.
- The key is the keycap of an option of that question.
- The key is a keycap with or without U+FE0F.
- The question has no answer yet. A second tap does nothing.
- The Linear issue is open and has the label `owner-question`. For a closed
  issue, or for an issue without the label, Hermes posts nothing and tells
  the owner in the thread. See "Reopened questions".
- The issue has no comment that starts with `Owner answer:`. Hermes reads
  the comments before each post, also after a post that failed or timed out.
  Thus a retry never posts a second answer. Other comments do not count. For
  example, an owner comment "What does option 2 cost?" does not stop a tap.
- The Linear key writes as the owner (see "Settings").

Hermes ignores all other reactions.

Hermes handles a tap in a background task, so the Linear calls do not stop
the Matrix sync.

## Typed replies

The owner can type an answer in place of a tap. Hermes accepts a typed
answer only from the owner and only in the owner-questions room.

| Where | Text | Comment on Linear |
| --- | --- | --- |
| Anywhere in the room | `BUS-65 answer 2` | `Owner answer: 2. <option 2 text>` |
| Anywhere in the room | `BUS-41 answer: <own words>` | `Owner answer: <own words>` |
| A reply or a thread message on a question message | `2` or `answer 2` | `Owner answer: 2. <option 2 text>` |
| A reply or a thread message on a question message | `answer: <own words>` | `Owner answer: <own words>` |

Use `BUS-41 answer: <own words>` for an older question that has no numbered
options. Each form needs the word "answer" or only a number. Thus a message
such as `BUS-65: can you summarise it?` goes to the agent. The agent does not
see a typed answer. When Linear fails, Hermes tells the owner and the agent
does not see the text. Other messages go to the agent as before.

## Reopened questions

When a closed question is opened again, the sync marks it as open in the
state file. Then:

- A question with no answer can be answered with a tap or a typed answer, as
  before.
- A question with an answer gets no new picker, and Hermes posts no second
  `Owner answer:` comment. A tap does nothing. A typed answer gets the reply
  that the question has an answer. To change the answer, comment in Linear.

A typed answer before the sync also counts: the sync sends no picker for a
question that has an answer.

## When a sync runs

- One time, 60 seconds after the Matrix adapter connects. Before that, at
  the connect, Hermes reads the Linear user of the key and logs it.
- Each time the file `$HERMES_HOME/owner-questions/sync-request` exists. The
  plugin looks for the file each 30 seconds and deletes it. The hermes-config
  cron job `owner-questions-sync` writes the file each 15 minutes.

A sync sends only the questions that the state file does not have. Thus a
question is sent one time only, also after a restart.

A sync reads at most 500 open questions (5 pages of 100). Above that it logs
a warning, and the other questions wait.

## State

The state file is `$HERMES_HOME/owner-questions/state.json`. In the cluster
that is `/opt/data/owner-questions/state.json` on the Hermes volume. It holds,
for each sent question: the Linear issue id, the BUS id, the room, the Matrix
event id, the option texts, the answer and a closed flag. A write goes to a
temporary file first and then replaces the file.

A file that is not valid JSON or that has an unknown version does not stop
the Matrix connect. Hermes moves it to `state.json.bad-<time>`, logs an error
and starts with an empty state. Then Hermes sends each open question one more
time.

Do not delete the file. Without it, Hermes sends each open question again.

## Settings

One setting is necessary: `OWNER_QUESTIONS_LINEAR_OWNER_ID`, the owner's
Linear user id (642f8798-c85c-4f8d-8305-991a1ffae0f7). Set it in the
container environment or in `$HERMES_HOME/.env`. Without it the plugin does
not start. The other environment variables change the defaults:

| Variable | Default |
| --- | --- |
| `OWNER_QUESTIONS_MATRIX_USER` | The one user in `MATRIX_ALLOWED_USERS` |
| `OWNER_QUESTIONS_MATRIX_ROOM` | The Matrix home channel |
| `OWNER_QUESTIONS_TEAM` | `BUS` |
| `OWNER_QUESTIONS_LABEL` | `owner-question` |
| `OWNER_QUESTIONS_LINEAR_KEY` | The `Authorization` header of `mcp_servers.linear` in the Hermes config |
| `OWNER_QUESTIONS_LINEAR_OWNER_ID` | None. Necessary. |

The Linear key can be the value itself or a `${NAME}` reference to an
environment variable. The `Bearer ` prefix is removed for a personal key.

The comment must come from the owner's Linear user, because the
paperclip-linear plugin takes only such a comment as the answer. Thus the
plugin fails closed: it reads `viewer { id }` with the key, and it sends and
posts nothing when that id is not `OWNER_QUESTIONS_LINEAR_OWNER_ID`. When
Linear cannot be read, Hermes tries the check again at the next sync or tap.
Hermes keeps the result of a check until the pod restarts. A wrong user stays
wrong until then, so after a key rotation, restart the pod.
On 2026-12-09 the Hermes Linear key was the owner's user.

When the owner user, the room, the owner id or the Linear key is missing, the
plugin logs an error and does not start. An error in the plugin never stops
the Matrix connect. Hermes and Matrix work as before.

## Owner chat with the Paperclip leads

The owner chats with each Paperclip lead in one Matrix room (DIL-1150). The
module is `owner_questions/chat.py`. It starts only when
`OWNER_CHAT_LEAD_ROOMS` is set. The Linear owner questions above work as
before, with or without it.

### Owner to lead

- The hook skips each message in a lead room, so the agent never sees one.
  The owner's text goes to the Paperclip plugin as `owner_message`. A
  message from another user is dropped and logged. A `BUS-n answer` form,
  or a message without text, gets a short notice and does not go to the
  lead.
- The POST runs in a background task, so the hook does not hold the
  session. Hermes puts ✅ on the owner's message only after the plugin
  takes it. When the plugin, or Hermes, refuses the message, Hermes puts ❌
  and a notice that names the cause in the room (a reply, not a thread).
  For other failures (no response, a 5xx) Hermes puts ⚠️ and a notice.
  When the plugin takes longer than 2 s, Hermes puts ⏳ on the message
  while it waits, and removes it after the reply.
- A keycap tap on a card, or a reply to a card, goes as `answer`. A number
  is the option. Other text is the answer in the owner's words. A card with
  `multi: true` has no keycaps: reply with the numbers, for example `1, 3`.
  After a tap Hermes adds ✅ to the card. A second tap, or a reply to a card
  that has an answer, sends nothing and gets the notice
  `Already answered: <answer>. I did not send it again.` Each card has its
  own lock, so taps on two cards do not wait for each other.
- The Matrix event id is the idempotency key. The delivery id is a UUID made
  from it, so the same event always has the same delivery id, also after a
  restart. Hermes also keeps the last 2000 sent event ids and does not send
  one again.
- The Matrix adapter batches quick text messages: it merges them into one
  event with the event id of the first message and the whole text. Hermes
  sends that whole text with that first event id.
- Each POST is signed: `X-Owner-Chat-Signature: sha256=<hex>`, an
  HMAC-SHA256 over `<timestamp>.<raw body>`, with `X-Owner-Chat-Timestamp`
  and `X-Owner-Chat-Delivery`. The plugin reply is in the next section.

### Plugin reply (contract v1.2, also v1.3)

The Paperclip host writes the whole webhook reply, not the plugin
(`server/src/routes/plugins.ts` in Paperclip v2026.1117.0). A plugin that
throws gives a 502 with the thrown message in `error`. Thus a refusal is a
502 with an `error` that starts with `owner-chat refused:`.

| Reply | Meaning | Hermes |
| --- | --- | --- |
| `200 {"deliveryId":"…","status":"success"}` | The plugin took the message. `{"ok":true}` is also a success. | ✅ |
| 2xx with a different body, or a body that is not JSON | A refusal (fail closed), reason `bad_reply`. | ❌, no retry. |
| `502 {"deliveryId":"…","status":"failed","error":"owner-chat refused: <reason>"}` | The plugin refused the message and did nothing. | ❌ and `Paperclip refused your message (<reason>).` No retry. |
| A different 5xx, a 502 with a different `error`, or no full response (for example a truncated body) | A transient failure. | 2 more tries, after 1 s and 3 s, under the same delivery id. Each try has a new timestamp and signature. Then ⚠️. |
| A different 4xx | A refusal, reason `HTTP <status>`. | ❌, no retry. |

The plugin reasons are `bad_signature`, `missing_headers`, `stale`,
`invalid`, `unknown_lead`, `not_found`, `not_for_owner`, `bad_choice` and
`not_configured`; v1.3 adds `bad_answer`, `not_current` and `no_queue` (see
"Decision queue"). Hermes reads at most 64 KiB of the body, also of an error
body. The reason is the first word after the colon. Only a reason of 1 to
64 characters from `A-Z a-z 0-9 _ . -` goes to the owner. Hermes shows a
different reason as `refused`.

### Decision queue (contract v1.3)

The plugin can send the owner's decisions to a lead room one at a time
(DIL-1158; the plugin's README has the queue rules). Hermes keeps the mode
of each room's queue in `chat.json` (`queues`): active or not, the current
decision id, and `since`, the time when that decision came. A decision card
makes the queue active with its decision. A `queue_state` sets the mode as
the plugin says. The same decision keeps its first `since`.

While the room's queue is active, an owner message in the room answers the
current decision. Hermes sends it as
`{"type":"answer","decisionId","issueId","interactionId","choice":null,"text","matrixEventId"}`,
with the raw text. The plugin parses it: `1` or `1, 3` are options, other
text is the owner's own words. These messages keep their meaning, also in
answer mode:

- `pause` and `decide` (below);
- a `BUS-n answer` form: the notice as before;
- a reply to another card: an answer to that card, as before. A reply to
  the current decision card answers the decision;
- a message that the owner sent before the current decision came: chat
  with the lead. Hermes compares the Matrix `origin_server_ts` of the
  message with `since`. The gateway event has no `origin_server_ts`, so a
  Matrix handler keeps it for each lead-room message (the last 1000);
  without it, Hermes uses the time of the gateway event. The same handler
  sees the echo of Hermes's own decision card, and sets `since` to the
  card's `origin_server_ts`, so both sides use the homeserver clock. Until
  the echo comes, `since` is the time when Hermes sent the card.

Two commands, as the whole message, in any case, with an optional full
stop:

| Owner sends | Hermes sends | Then |
| --- | --- | --- |
| `pause` | `queue_pause` | The room is chat at once. The plugin answers with `queue_state` `paused`. |
| `decide` | `queue_resume` | The plugin sends the current decision again, or says that none waits. |

The commands go to the plugin also when the queue is not active: `pause`
before a decision arrives keeps the room in chat.

A keycap tap on a decision card sends `answer` with the decision id and the
choice. The plugin takes it only while the queue is active (else
`not_current`). Taps on cards without a decision work as before.

On upgrade, the plugin puts the cards and owner questions that are open
already in the queue, so they come again as decisions. This is expected.

| `queue_state` `event` | Line for the owner |
| --- | --- |
| `started`, `resumed` | None. The decision card follows or came first. |
| `paused` | ``Paused. N decisions waiting — send `decide` to go on.`` |
| `waiting` | ``N decisions waiting — send `decide` `` (new decisions while paused) |
| `done` | `done: N decided`. The room is chat again. |
| `empty` | `No decisions waiting.` |

| Refusal reason | Line for the owner |
| --- | --- |
| `bad_answer` | The cause, then the same decision again (the text of the decision card, without new keycaps). The queue waits. See below. |
| `not_current` | ``That decision is not open now. Send `decide` to see the current one.`` |
| `no_queue` | `This room has no decision queue.` |
| `already_answered` | `This question has an answer already. Your answer did not count.` |

The plugin does not say why it refused an answer (`bad_answer`). Hermes
finds the cause with the same rules as the plugin, from the decision card:

| Owner sends | Cause for the owner |
| --- | --- |
| Text, on a decision with options and no own words | `"Thursday" is not an option. This question takes only a number.` (`only numbers, for example 1, 3` for a multi decision) |
| A number that is not an option | `7 is not an option. The options are 1 to 3.` |
| More than one number, on a decision that is not multi | `This question takes one number only.` |
| Text, on a decision with no options and no own words | `This question takes no answer in your own words.` |
| Other | `Reply with an option number or your own words.` (or `Reply with an option number.`) |

Hermes quotes at most 40 characters of the owner's text. When the plugin
takes an answer to a decision, Hermes keeps the answer on the decision
card. A later tap on that card gets `Already answered: <answer>`.

The webhook-handler sidecar must take `queue_state` (nix-config
`OWNER_CHAT_TYPES`); an older one refuses it with 400.

### Matrix writes and rate limits

All Matrix writes of the owner chat go through one outbox
(`owner_questions/outbox.py`, DIL-1182): the notices, the reactions, the
removal of ⏳ (a redaction), and the messages from the queue directory.

- The outbox does one write at a time, in the order of the calls, with at
  least 0.5 s between two writes. Thus one answer does not cause a burst.
  A quick answer is one write (✅), because ⏳ comes only after 2 s.
- When Matrix answers 429 (`M_LIMIT_EXCEEDED`), the outbox waits for the
  `retry_after_ms` of the homeserver and tries the same write again. Without
  `retry_after_ms` it waits 2 s, 4 s, 8 s and so on, at most 60 s for each
  wait. It does not drop a write for a 429. Only after one hour of 429s does
  it give up and log an error.
- Other failures: a send is tried 3 times, a reaction or a redaction 2
  times, with the same backoff. A notice that still fails is logged as an
  error with its text (`owner-chat: could not tell the owner`).
- mautrix does not keep `retry_after_ms` in its error. At the connect, the
  plugin wraps `mautrix.api.make_request_error`, so a 429 error keeps the
  value. Reactions and redactions use the adapter's mautrix client
  directly, because the adapter's own methods log a failure and return
  None. A send uses the adapter's `send` (format and E2EE retry), which
  gives only the error text; the outbox then uses the last
  `retry_after_ms` of the last 10 s.

### Matrix settings for the lead rooms

The adapter drops a room message without an @mention when `require_mention`
is true, before the hook sees it. Thus each lead room must be in
`MATRIX_FREE_RESPONSE_ROOMS` (or `free_response_rooms` under `matrix.extra`).
The hook then keeps the agent out of these rooms. When `MATRIX_ALLOWED_ROOMS`
is set, it must also hold the lead rooms. A room with 2 members or fewer is a
DM for the adapter: it needs neither setting.

### Lead to owner

The webhook-handler sidecar verifies each plugin message and writes it as one
JSON file to the queue directory, with a temporary name that starts with a dot
and then a rename. Hermes watches the directory with inotify. There is no
timer. For each file, in name order:

| Type | In the lead room |
| --- | --- |
| `agent_message` | `**<author>:** <text>` |
| `card` | The prompt, the numbered options and one keycap for each option. `owner_question` cards get the same keycaps. |
| `card_resolved` | `Answered: <answer>`, a reply to the card. Taps then do nothing. |
| `card` with `decision` (v1.3) | `**Decision <position> of <total> from <lead>**`, the prompt, the options (the recommended one marked, each with its effect), `Context: …`, and how to answer. Keycaps as for a card. The room's queue is then active with this decision. |
| `queue_state` (v1.3) | Keeps the room's queue mode; a short line for the owner, see "Decision queue". |

Hermes deletes a file after the send. When Matrix fails, the file stays and
Hermes sends it at the next file event or the next Matrix connect. A file that
can never be sent (bad JSON, an unknown type or lead, a `card_resolved` for an
unknown card) is renamed to `.bad-<name>` and logged. Hermes keeps only the
newest 100 such files.

The map from a card's event id to the card is in
`$HERMES_HOME/owner-questions/chat.json`. A card older than 30 days is
dropped, answered or not, with a log line. Above 2000 cards the oldest are
dropped too, resolved cards first.

### Settings

| Variable | Default |
| --- | --- |
| `OWNER_CHAT_LEAD_ROOMS` | None. JSON, lead to room id, for example `{"cos": "!abc:matrix.org"}`. Without it the chat is off. |
| `OWNER_CHAT_PLUGIN_URL` | `http://paperclip.paperclip.svc.cluster.local:3100/api/plugins/ryanjdillon.paperclip-matrix/webhooks/owner-chat` |
| `OWNER_CHAT_SECRET_FILE` | `/run/owner-chat-secret/outbound`. Hermes reads it for each message, so a rotation needs no restart. |
| `OWNER_CHAT_QUEUE_DIR` | `/run/owner-chat/queue`. It must exist, or the chat does not start. |

The owner is the same Matrix user as for the owner questions.

## Enable

The plugin is an entry-point plugin. Add it to the Hermes config:

```yaml
plugins:
  enabled:
    - owner-questions
```

## Test

```bash
cd plugins/owner-questions
PYTHONPATH=.:tests python3 -m unittest discover -s tests -v
```

The tests use the standard library only. The image build runs them again in
the Hermes virtualenv.
