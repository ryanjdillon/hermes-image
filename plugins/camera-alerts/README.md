# camera-alerts

A Hermes plugin (DIL-1219). A camera alert while nobody is home gives one
Matrix message in the home room:

1. At once: the camera's `latest.jpg` and one line that no model wrote, for
   example "Person at the front door at 14:03 while nobody is home. A summary
   of the clip follows when the alert ends."
2. When the alert ends and Frigate's GenAI review summary is ready (Frigate
   0.18, `review.genai`, model Muse-Glimmer through the AI gateway): an edit
   (`m.replace`) of the same message. The edit keeps the picture and the line
   and adds the title, the short summary and the threat level.

No model runs in Hermes for an alert. The summary comes from Frigate.

## Where the messages come from

The webhook-handler sidecar in the Hermes pod writes one JSON file for each
message to the queue directory (`CAMERA_ALERTS_QUEUE_DIR`):

- `alert`, from Home Assistant's `camera_alert_to_hermes` automation: the
  camera, the object (`person` or `car`), Home Assistant's time and the time
  that the sidecar got it.
- `summary`, from Home Assistant's `camera_summary_to_hermes` automation on
  MQTT `frigate/reviews` with `type: "genai"`: the review id, the camera, the
  start and end time of the review, `title`, `shortSummary` and
  `potential_threat_level`.

The contract and the checks of the sidecar are in nix-config
`docs/hermes/webhooks.md`, "Home Assistant camera relay". The plugin checks
each field again: a camera that is not `frontdoor` or `driveway` is refused,
because the name goes into the snapshot URL.

## Rules

- A second alert of the same camera within 60 s gets no second message.
- An alert that waited more than 300 s (Matrix down) is dropped.
- If the snapshot pull fails, the message is text only and says so. The edit
  then adds the summary to that text.
- A summary edits each message of the same camera whose time is in the review
  (30 s slack on each side) and that is not older than
  `CAMERA_ALERTS_SUMMARY_WAIT_SECONDS` (default 1800). A message gets one edit
  only. A review id is used one time only, so a repeated MQTT message makes no
  second edit. A summary that matches no message is dropped.
- The summary text is plain text: control characters become spaces, the
  title is cut at 120 characters and the summary at 600, and the HTML is
  escaped. Each message has an empty `m.mentions`, so a text cannot ping.
- A file that Matrix does not take is tried again after 10 s, until it is
  600 s old. A file that can never be handled is renamed to `.bad-<name>`.

## Snapshot

The plugin pulls `/api/<camera>/latest.jpg?h=720` through the edge gateway's
read-only route `frigate-snapshots` (GET only, Basic auth), with the netrc
that the camera-snapshot skill also uses. It follows no redirect and uses no
proxy. It reads the netrc at each pull, so a rotated secret works without a
restart. There is no path to Frigate's port 5000.

## Matrix

The plugin uses the upload and send steps of the Hermes Matrix adapter
(`_room_needs_encrypted_upload`, `_client.upload_media`, `_send_content_event`
in `plugins/platforms/matrix/adapter.py` of Hermes v0.21.5), so an encrypted
room gets an encrypted attachment. These are private methods: check them at
each base bump. The plugin builds the `m.image` content itself, because the
edit must repeat the media of the first message.

The image has a caption: `filename` differs from `body` (Matrix spec v1.10).
A client that does not show captions shows the file name only; the text is
still in `body`.

## State

`$HERMES_HOME/camera-alerts/state.json` (in the cluster
`/opt/data/camera-alerts/state.json`): for each alert message, the event id,
the room, the camera, the time, the line and the content; and the review ids
used. Entries older than 24 h are removed. A restart between an alert and its
summary still gives the edit. A file that is not valid JSON is moved to
`state.json.bad-<time>`.

## Settings

| Variable | Default | What |
| --- | --- | --- |
| `CAMERA_ALERTS_QUEUE_DIR` | none | The queue directory. Without it the plugin is off. |
| `CAMERA_ALERTS_SNAPSHOT_URL` | none | The edge gateway base URL. Without it alerts go out without a picture. |
| `CAMERA_ALERTS_SNAPSHOT_HOST` | none | The `Host` header of the snapshot route (`frigate-snapshots.lan`). |
| `CAMERA_ALERTS_NETRC` | `/run/frigate-snapshots/netrc` | The netrc of the snapshot route. |
| `CAMERA_ALERTS_MATRIX_ROOM` | the Matrix home channel | The room of the alerts. |
| `CAMERA_ALERTS_SUMMARY_WAIT_SECONDS` | `1800` | How long a message waits for its summary. |

The plugin starts only when the Hermes config lists `camera-alerts` in
`plugins.enabled`.

## Tests

```bash
cd plugins/camera-alerts
PYTHONPATH=.:tests python3 -m unittest discover -s tests -v
```
