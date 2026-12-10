# owner-questions

A Hermes plugin. The owner answers a Linear owner question on Matrix with one
reaction tap (DIL-1139).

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
  the owner in the thread. A question that is opened again can be answered
  again.
- The issue has no comment from the owner's Linear user and no comment that
  starts with `Owner answer:`. Hermes reads the comments before each post,
  also after a post that failed or timed out. Thus a retry never posts a
  second answer.
- The Linear key writes as the owner (see "Settings").

Hermes ignores all other reactions.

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
On 2026-12-09 the Hermes Linear key was the owner's user.

When the owner user, the room, the owner id or the Linear key is missing, the
plugin logs an error and does not start. An error in the plugin never stops
the Matrix connect. Hermes and Matrix work as before.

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
