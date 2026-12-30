# Hermes orchestrator + Matrix E2EE dependencies.
#
# The upstream image ships the Matrix adapter (gateway/platforms/matrix.py) but
# none of its runtime dependencies: mautrix is imported lazily and is absent
# from /opt/hermes/.venv, so the adapter's check_matrix_requirements() returns
# False and the platform never starts. Matrix therefore needs a derived image
# whether or not E2EE is wanted; the encryption extra is the only delta for
# E2EE on top of that.
#
# Pinned by digest, never by tag: upstream's :latest has rebuilt and broken
# downstream deployments before (config schema change, memory growth, an auth
# change), so bumping the base must be a deliberate edit.
# v0.21.5 (v2026.9.24).
FROM nousresearch/hermes-agent@sha256:fca358f12efd65bfaaca05884166f15c0e2788375ca30d77061ac1ebc96452b7

USER root

# python-olm has no cp313 wheel (last release 2023-11, wheels stop at cp312) and
# the image runs Python 3.13, so it compiles from source: its setup.py builds
# the bundled libolm through make, hence build-essential and cmake, not just the
# libolm-dev headers.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      libolm-dev \
      build-essential \
      cmake \
 && rm -rf /var/lib/apt/lists/*

# Install into the venv hermes actually runs from, not the system python:
# Debian marks the system environment externally-managed, so uv --system is
# refused outright (PEP 668).
#
# Versions are pinned to match gateway/tools/lazy_deps.py exactly. That table is
# the gate: the adapter calls feature_missing("platform.matrix") and refuses to
# start unless every pin matches, so a newer mautrix is a failure, not an
# upgrade. aiohttp and aiohttp-socks are in the same table and equally
# required, despite neither being needed for encryption itself. Re-read the
# table on every base bump: v0.21.5 moved mautrix to 0.21.1, added aiohttp and
# dropped Markdown.
#
# asyncpg and aiosqlite are likewise not optional: the E2EE check imports
# mautrix.crypto.store.asyncpg.PgCryptoStore, which also drives the sqlite
# crypto store.
RUN uv pip install --python /opt/hermes/.venv/bin/python3 \
      "mautrix[encryption]==0.21.1" \
      "aiosqlite==0.22.1" \
      "asyncpg==0.31.0" \
      "aiohttp-socks==0.11.0" \
      "aiohttp==3.14.3"

# Fail the build rather than the gateway. This runs the adapter's own
# requirement check, not a hand-written import list: an import can succeed while
# the pinned-version gate still rejects the environment, which is precisely how
# a previous build produced an image that ran but never started Matrix.
RUN cd /opt/hermes && /opt/hermes/.venv/bin/python3 -c "\
import sys; sys.path.insert(0, '/opt/hermes'); \
from tools.lazy_deps import feature_missing; \
missing = feature_missing('platform.matrix'); \
print('platform.matrix missing:', missing); \
sys.exit(1) if missing else print('E2EE deps OK')"

# The owner-questions plugin (DIL-1139): the owner answers Linear owner
# questions on Matrix with one reaction tap, and chats with the Paperclip leads
# (DIL-1150). It is a Hermes plugin, not a patch of the upstream source. It
# uses the plugin API (register_platform_handler and the pre_gateway_dispatch
# hook), so a base bump does not need a rebase. It is
# an entry-point plugin, so the config must list it in plugins.enabled. See
# plugins/owner-questions/README.md. The build fails when a test fails or when
# Hermes does not find the entry point.
COPY plugins/owner-questions /opt/owner-questions
RUN uv pip install --python /opt/hermes/.venv/bin/python3 /opt/owner-questions \
 && cd /opt/owner-questions \
 && PYTHONPATH=tests /opt/hermes/.venv/bin/python3 -m unittest discover -s tests \
 && cd /opt/hermes && /opt/hermes/.venv/bin/python3 -c "\
import sys; sys.path.insert(0, '/opt/hermes'); \
from hermes_cli.plugins_discovery import discover_entrypoint_manifests; \
names = [m.name for m in discover_entrypoint_manifests()]; \
print('entry-point plugins:', names); \
sys.exit(0 if 'owner-questions' in names else 1)"

# The camera-alerts plugin (DIL-1219): a camera alert goes to the Matrix home
# room at once, with the camera's latest.jpg and one line that no model wrote.
# When Frigate's GenAI review summary of the alert comes, the plugin edits the
# same message to add it. The webhook-handler sidecar writes both to a queue
# directory. See plugins/camera-alerts/README.md. Same checks as above.
COPY plugins/camera-alerts /opt/camera-alerts
RUN uv pip install --python /opt/hermes/.venv/bin/python3 /opt/camera-alerts \
 && cd /opt/camera-alerts \
 && PYTHONPATH=tests /opt/hermes/.venv/bin/python3 -m unittest discover -s tests \
 && cd /opt/hermes && /opt/hermes/.venv/bin/python3 -c "\
import sys; sys.path.insert(0, '/opt/hermes'); \
from hermes_cli.plugins_discovery import discover_entrypoint_manifests; \
names = [m.name for m in discover_entrypoint_manifests()]; \
print('entry-point plugins:', names); \
sys.exit(0 if 'camera-alerts' in names else 1)"
