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
- The question has no answer yet. A second tap does nothing.
- The Linear issue is open and has the label `owner-question`. For a closed
  issue, Hermes posts nothing and tells the owner in the thread.

Hermes ignores all other reactions.

## Typed replies

The owner can type a reply in place of a tap:

| Reply | Comment on Linear |
| --- | --- |
| `BUS-65 2` | `Owner answer: 2. <option 2 text>` |
| `BUS-41: <own words>` | `Owner answer: <own words>` |

Use the second form for an older question that has no numbered options. The
agent does not see a typed reply. Other messages go to the agent as before.

## When a sync runs

- One time, 60 seconds after the Matrix adapter connects.
- Each time the file `$HERMES_HOME/owner-questions/sync-request` exists. The
  plugin looks for the file each 30 seconds and deletes it. The hermes-config
  cron job `owner-questions-sync` writes the file each 15 minutes.

A sync sends only the questions that the state file does not have. Thus a
question is sent one time only, also after a restart.

## State

The state file is `$HERMES_HOME/owner-questions/state.json`. In the cluster
that is `/opt/data/owner-questions/state.json` on the Hermes volume. It holds,
for each sent question: the Linear issue id, the BUS id, the room, the Matrix
event id, the option texts, the answer and a closed flag. A write goes to a
temporary file first and then replaces the file.

Do not delete the file. Without it, Hermes sends each open question again.

## Settings

The plugin needs no settings in the cluster. These environment variables
change the defaults:

| Variable | Default |
| --- | --- |
| `OWNER_QUESTIONS_MATRIX_USER` | The one user in `MATRIX_ALLOWED_USERS` |
| `OWNER_QUESTIONS_MATRIX_ROOM` | The Matrix home channel |
| `OWNER_QUESTIONS_TEAM` | `BUS` |
| `OWNER_QUESTIONS_LABEL` | `owner-question` |
| `OWNER_QUESTIONS_LINEAR_KEY` | The `Authorization` header of `mcp_servers.linear` in the Hermes config |
| `OWNER_QUESTIONS_LINEAR_OWNER_ID` | Not set. When set, Hermes posts only if the Linear key is this user. |

The comment must come from the owner's Linear user. The plugin imports only
such a comment as the answer. On 2026-12-09 the Hermes Linear key was the
owner's user (`viewer.id` 642f8798-c85c-4f8d-8305-991a1ffae0f7).

When the owner user, the room or the Linear key is missing, the plugin logs an
error and does not start. Hermes and Matrix work as before.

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
