"""
postmq_claim — the PostMQ adapter SDK: hold a resource claim around one job, and speak for a resource
(resource coordination §8.3–§8.4, issues #1397 and #1398).

A shared resource — a GPU host, a laptop's unit-test gate, a licence seat — is registered with PostMQ by an AI account
that can speak for it, its ADAPTER. This module is everything an adapter needs except the part only the host can know:
it claims the resource, waits for its turn if someone else holds it, runs the §8.3 launch sequence under a host-local
gate and journal, keeps the claim alive while the job runs, releases it with a receipt, reconciles after a crash, and
registers the resource and reports its health. What the job runs IN, and what the host can honestly say about it
afterwards, is a PROVIDER's — an object this module drives and never sees inside.

    postmq-claim.py run --resource <resource_id> [--ttl S] [--wait S] [--provider F:fn]
                        [--mode exclusive|shared] [--quantity N] [--yield-policy P] [--on-yield CMD]
                        [--expected-seconds S] [--resumes <claim_id>] [--purpose job|maintenance]
                        [--drain S [--drain-reason TEXT]] -- <command> [args…]
    postmq-claim.py reconcile --resource <resource_id> [--claim <claim_id>] [--provider F:fn]
    postmq-claim.py serve --kind K --display-name N --provider F:fn [--interval S]
                          [--mode shared --quantity N] [--parent <resource_id>] [--identity-crosscheck X]
    postmq-claim.py status --resource <resource_id> [--claim <claim_id>]

`postmq-claim.py` is the command line; this file is the library it imports, installed beside it. A provider is any
object with the nine methods below, built by a no-argument factory named on the command line as
`--provider path/to/file.py:factory` — or imported and passed to `run()`, `reconcile_resource()` or `serve()`. With no
provider the GENERIC one is used — a POSIX process group, or on Windows a job object — which is the reference
implementation of the protocol.

THE PROVIDER PROTOCOL (the interface fixed with the GB10 adapter on MovieStudio #125; D-RC-12, D-RC-13, D-RC-14).
The SDK owns the gate, the journal, the claim, the wait, the renewals, the admission sequence, the release pipe and
EVERY call to PostMQ; a provider never calls PostMQ.
    declare()                                  → {receipt_provider, enforcement, capabilities, identity_kind,
                                                  identity_key, provider_host_key} and, optionally (kit 1.4, §18.5),
                                                  identity_crosscheck: a chassis serial, a bus address or a hypervisor
                                                  that `serve` registers beside the identity
    preflight(claim)                           → {"result": "admitted"} or {"result": "refused", "reason",
                                                  "cleanup", "health"?}
    container(claim_id, fence, argv, env, release_fd)
                                               → a JSON-safe handle, returned only once the job's container exists
                                                  with a trampoline in it blocked reading `release_fd`. One byte on
                                                  that fd starts the job; EOF without a byte means it must never run.
                                                  The SDK closes `release_fd` once container() has returned, however
                                                  late; a provider must never close it itself.
    journal_ref(handle)                        → printable ASCII, no newline, ≤ 200 characters; a native provider's
                                                  has no whitespace (the generic one keeps kit 1.0.0's two tokens)
    stop(handle, grace_seconds)                → returns once the container is empty or the grace is spent;
                                                  `grace_seconds` is the POST-KILL drain window, and 0 means kill now
    inspect(handle_or_ref)                     → {"state": "gone" | "alive" | "unverifiable", "job_exit": int|None,
                                                  "job_signal": int|None, …counters}. Must accept a bare journal_ref
                                                  string: a reconcile has no live handle. job_exit / job_signal are
                                                  how the SDK learns the job ended, and stay None until it has.
    release_receipt(handle, execution)         → {"cleanup", "detail"?, "telemetry_tail"?}
    reconcile_verdict(entries, claim_id, fence)
                                               → (outcome, detail, tail) — §8.3's journal verdict and, for a native
                                                  provider, rev 6's device evidence and rev 7's job-leaf reading
    telemetry()                                → (telemetry_dict, health)
and, optionally, forward_signal(handle, signum): a provider whose job can take a terminal's signal (the generic one)
receives Ctrl-C/SIGTERM/SIGHUP at once, and the SDK then waits STOP_GRACE_SECONDS for the job before stop(handle, 0).
And, optionally (kit 1.4, the silicon receipt of design §17.7):
    observe_execution(handle, claim)           → (observed: bool, device_key: str | None) — True only when the
                                                  provider has SEEN the job's work on the granted device (a CUDA
                                                  context on that GPU, say), never because the job was started.
                                                  Asked once the job runs, again every second while it answers
                                                  False, until the observation window closes or the job ends.
The SDK reports `running` (POST /v1/claims/{id}/execution) only on a positive observation, and only then — once the
job ends and before the release — `completed`, `failed` or `aborted`. A provider without the method observes nothing
and reports nothing. THE GENERIC PROVIDER HAS NO observe_execution: a process group says nothing about which device a
job touched, so on a resource that declares `device_binding: enforced` its claims stay `execution: pending`.

EVERY PROVIDER CALL HAS A HARD WALL-CLOCK BUDGET (D-RC-14). When one runs out the SDK stops waiting, never calls that
method again for the claim, ignores a late return, and takes the fallback — the same one a provider that RAISES gets:
    declare 10 s (exit 3) · telemetry 10 s (health unknown) · preflight 30 s (refused, pristine) · container 30 s (the
    release fd closed unwritten; released aborted/unknown) · journal_ref 20 s (the same) · stop grace + 30 s
    (released aborted/unknown; a reconcile reads the container later) · inspect 20 s (unverifiable) ·
    release_receipt 30 s (unknown) · reconcile_verdict 30 s (unknown) · observe_execution 60 s in all (nothing is
    reported).

THE CLAIM ROW IS THE AUTHORITY, NEVER A NOTICE. A grant also arrives in the agent's inbox as a `resource_notice`, and
this script listens for that wake (GET /v1/messages/events, the same stream postmq-wake.py holds) — but it never acts
on a notice's body and never leases one. On every wake, and on a 30-second timer, it re-reads the claim with get_claim
and acts on the row's state and fence. The timer is a correctness fallback, not a courtesy: the agent shares this
inbox and may lease the notice before this process sees the wake (design §7.7).

THE LAUNCH SEQUENCE (§8.3) — the order is the mechanism. Every sidecar and reconciler on this host for one resource
shares $POSTMQ_HOST_STATE/resources/<resource_id>/: a lock file (the GATE) and an append-only, fsynced JOURNAL.
    1. take the gate (60 s bound)
    2. re-read the claim under the gate: granted, our fence, at least 30 s before its deadline
    3. check the journal: our epoch retired, or a newer one recorded → this epoch is dead
    4. append intent and a preflight-start record before asking the provider; persist its clean result or complete
       refusal evidence before reporting (a refusal retires the epoch; an unfinished result remains unknown)
    5. report_admission(admitted) — the claim's heartbeat clock starts; from here only a release ends it
    6. the provider creates the job's container with a trampoline blocked on a pipe; append
       `launched <claim_id> <fence> <journal_ref>`; renew the claim — §7.5's re-read before launch, which must leave
       at least LAUNCH_MARGIN_SECONDS — and only then write the byte that lets the trampoline exec the command —
       without a shell — and release the gate. The claim is renewed from admission on, not only once the job runs,
       so a provider whose startup outlasts a short TTL does not lose the claim before the job begins.
A crash between exec and the journal can therefore never read as "never launched", and a retired epoch never execs.

WHILE IT RUNS: it renews at a third of the TTL, keeping the deadline from the server's clock, and retries a refused
renew after exactly Retry-After. If the claim is lost — expired (a laptop that slept through its TTL), revoked, or
fenced off — it stops the job as the resource's declared `revocation` says, waits, and releases late with the receipt:
the evidence still counts, the claim does not come back. A Ctrl-C or SIGTERM is forwarded to the job, which is then
released. While still QUEUED, an exit cancels the claim, so a sidecar that dies waiting leaves no grant nobody admits.

YIELD AND DRAIN REQUESTS (kit 1.4, design §17.5). Every claim declares how it yields (`--yield-policy`; absent, the
server's default `finish`). While the job runs, every re-read of the claim — on a wake, and, under a policy that can
yield, every 30 seconds as well — looks at the claim's `yield_requests` (a claim queued behind a `yield` holder) and
`drain_requests` (an incumbent or maintainer asking the holders in its way to step aside by a deadline). Each NEW entry
is answered by the policy this claim declared and nothing else — once, unless its hook is stopped before it answers:
    finish, none      logged; the job runs to its own end. Nothing is ever stopped.
    yield, cancel     without --on-yield the job is stopped (its grace, kept inside a drain's deadline) and released
                      with `execution: aborted`, exit 7. With --on-yield the hook decides: exit 0 stops and releases;
                      any other status leaves the job running.
    checkpoint        only a hook can checkpoint the job, so --on-yield is required, and it decides as above.
The hook gets the request as JSON on stdin and POSTMQ_CLAIM_ID, POSTMQ_CLAIM_FENCE, POSTMQ_RESOURCE_ID,
POSTMQ_YIELD_KIND (drain|yield), POSTMQ_YIELD_POLICY, POSTMQ_YIELD_REQUESTER (the requester's friendly name),
POSTMQ_HOOK_SECONDS (the most it may run before it is stopped), and for a drain POSTMQ_DRAIN_DEADLINE and
POSTMQ_DRAIN_SECONDS_LEFT (from the server's clock). One hook runs at a time, earliest deadline first: drains by their
deadlines, then yield requests, which have none, in the order they were seen. A yield request's hook may run 300 s. A
drain's must answer early enough for the stop that follows to keep its grace inside the deadline — the deadline less
DRAIN_RELEASE_MARGIN, YIELD_MIN_GRACE_SECONDS and YIELD_STOP_SECONDS, 8 s in all — so POSTMQ_HOOK_SECONDS falls about
that far short of POSTMQ_DRAIN_SECONDS_LEFT, EXCEPT for a drain already inside that margin: one with less than about 9 s
left when its hook starts still gets HOOK_MIN_SECONDS (1 s), which may run to the deadline or past it, so the stop after
its exit 0 cannot end inside the deadline, and with under 2 s left POSTMQ_HOOK_SECONDS is not shorter at all. A request
more urgent than the one whose hook is running stops that hook no later than halfway from the moment it was seen to the
moment its own hook must answer, so its hook keeps at least half its window — or at once, for a drain already inside its
margin, whose hook then gets that 1 s floor; a drain with 1 s or less left stops no hook, because its own could not
answer before its deadline and the stopped hook would start again from nothing. The stopped request did not answer, so
it is asked again afterwards if the job still runs and a fresh read of the claim still lists it (the latest read, when
that one fails or takes more than FRESH_READ_SECONDS, 3 s), with its whole budget again: a hook can be asked about one
request more than once and must be safe to repeat (a checkpoint may be taken twice), and drain after drain, each more
urgent than it, can put a yield request off — and restart its hook — every time. Two drains with the same deadline are
asked in the order seen and the second never stops the first, so when the first's hook spends its whole window and
declines, the second's gets only the 1 s floor; in general a drain whose hook starts after another's gets what is left
of its own window, and at least that. No hook is asked about a request the claim's latest read no longer lists, and a
hook's exit 0 stops nothing when the latest read stopped listing its request while it ran. A read the server answered
before one already applied is not applied. The claim lists at most 16 requests of each kind, taken from the first 64
queued claims, so where a list may have been cut — 16 entries, or yield requests with a queue_depth of 64 or more — a
request it leaves out is not taken as withdrawn: it keeps the standing the read before gave it (a drain only until its
deadline), and a hook can be asked about one withdrawn while the list stayed full. A hook still running at its budget is
stopped whole: its process group on POSIX, a job object of its own on Windows. A notice is a wake, never the authority:
the sidecar acts only on what get_claim says, and nobody else's job is ever touched.

THE GENERIC PROVIDER. With no native receipt provider, receipts say `provider: generic` and report only what this
process can see: `verified_clean` when the job's process group is gone, `unknown` otherwise. They make a resource
available again only where the resource declared `receipt_provider: generic` — a `logical` resource such as a unit-
test gate. On a device registered with a native provider (such as linux-cgroup) the same sidecar still runs the gate
and still reports, and the resource stays `reconciling` until that provider has looked.

THE ACCOUNT. The credential's AI account must be in the resource's adapter set (the account that registered the
resource is; the owner adds others from the dashboard), because report_admission is an adapter's call. Its scopes:
`claim`, `manage_resources` (admission and reconcile), `discover_resources` (get_resource) and `get_pending` (the
wake stream; without it the sidecar falls back to the 30-second timer alone and says so).

NEVER RECORDED: the command, its arguments and the environment are never sent to PostMQ — not in the claim's `job`,
not in a receipt. `--job` sends only the JSON object you pass.

ENV
    POSTMQ_CREDENTIAL / POSTMQ_CREDENTIAL_FILE   the agent's credential, exactly as postmq-wake.py reads it
    POSTMQ_API_URL          REST base; otherwise the `api_url` the install stamp (postmq-kit.json, one directory above
                            this file) records, and with neither nothing is sent (exit 3). https:// only, plain http://
                            to this machine only, no user name, query or fragment, and a redirect is refused rather
                            than followed
    POSTMQ_HOST_STATE       the host-shared gate directory (default ~/.local/state/postmq-host)
    POSTMQ_HOST_KEY         the provider host identity a receipt names (default: this machine's id)

EXIT STATUS
    the command's own status when it ran and the claim held to the end (128 + N when it died of signal N)
    3  configuration       4  never granted (denied, timed out, withdrawn, cancelled)
    5  granted but not launched (the launch sequence stopped before exec)
    6  the claim was lost while the job ran (the job was stopped and released late)
    7  the job was stopped to yield the resource, as its declared yield policy allows, and released (kit 1.4)
    130/143  interrupted (SIGINT/SIGTERM); on Windows 130/149 (Ctrl-C/Ctrl-Break).
             Cleanup attempts to cancel a known queued claim, or stop the job and release it. An unrecovered
             coordinator reply is explicitly unknown, including admission or release: check resource/claim status
             and reconcile this host's journal before reuse. An interrupted exit alone is not a release receipt.

Standard library only, Python 3.8+.
    POSIX (Linux, macOS): the gate is flock(2) and the job's container is a POSIX session.
    Windows: the gate is a one-byte msvcrt lock (LockFile) and the job's container is a job object with
    kill-on-close and no breakaway, so every process the job starts is in it and none outlives this sidecar — when
    the sidecar exits, however it exits, Windows kills what is left. The job is a console process group of its own:
    an interrupt reaches it as Ctrl-Break, and a stop that outlasts the grace terminates the job object. The command
    is started without a shell; a .cmd or .bat file is run by cmd.exe, which re-parses its arguments.
"""

import argparse
import datetime
import errno
import hashlib
import importlib.util
import json
import math
import os
import queue
import random
import re
import secrets
import shlex
import shutil
import signal
import stat
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import ipaddress
import http.client

WINDOWS = os.name == "nt"

try:
    import fcntl
except ImportError:  # Windows: the gate is msvcrt's byte-range lock instead
    fcntl = None

if WINDOWS:  # pragma: no cover - exercised natively on Windows (tools/tests/postmq-claim, run on the host itself)
    import ctypes
    import msvcrt
    import winreg
    from ctypes import wintypes

VERSION = "1.5.2"
PROVIDER = "generic"
ADVISORY = {"ownership": "advisory", "descendant_supervision": "advisory", "memory_accounting": "advisory",
            "revocation": "advisory"}
CLEANUP_VALUES = ("verified_clean", "residue", "cleanup_failed", "unknown")
HEALTH_VALUES = ("healthy", "degraded", "unhealthy", "unknown")
MAX_TEXT = 500          # the coordinator's limit on a reason, a detail and a telemetry summary (Appendix A)
MAX_TAIL = 64           # … and on a telemetry_tail's entries

LAUNCH_MARGIN_SECONDS = 30      # §7.5: never launch with less than this before the claim's deadline
GATE_TIMEOUT_SECONDS = 60       # §8.3 step 1
WAIT_TIMER_SECONDS = 30         # §7.7: the correctness fallback beside the wake
REQUEST_TIMEOUT_SECONDS = 30
STREAM_READ_TIMEOUT_SECONDS = 75  # the server keeps the event stream alive every 20 s
STOP_GRACE_SECONDS = 30         # after the first signal, before SIGKILL
DRAIN_SECONDS = 5               # after the job exits, for its group to empty
TRANSPORT_RETRY_SECONDS = 5     # a fixed retry, never an exponential back-off that can outrun a TTL
SERVE_INTERVAL_SECONDS = 15     # serve(): telemetry and health, and the reconcile check
INSPECT_POLL_SECONDS = 0.25     # supervise(): how often the provider is asked whether the job ended

# Every provider call's hard wall-clock budget (D-RC-14), in seconds. `stop` gets its grace plus BUDGET_STOP_EXTRA.
BUDGET_DECLARE = 10.0
BUDGET_TELEMETRY = 10.0
BUDGET_PREFLIGHT = 30.0
BUDGET_CONTAINER = 30.0
BUDGET_STOP_EXTRA = 30.0
BUDGET_INSPECT = 20.0
BUDGET_RELEASE_RECEIPT = 30.0
BUDGET_RECONCILE_VERDICT = 30.0
BUDGET_OBSERVE = 60.0           # observe_execution: the whole observation window, every call inside it
OBSERVE_POLL_SECONDS = 1.0      # how often a provider that has not yet seen the job is asked again

# --on-yield. A drain's hook must have answered by its deadline less DRAIN_RELEASE_MARGIN, YIELD_MIN_GRACE_SECONDS and
# YIELD_STOP_SECONDS: an exit 0 at that instant still leaves the stop its least grace, ending the margin before the
# deadline, with the kill, the receipt and the release inside the margin. A drain already inside that margin (under
# about 9 s left) cannot have that: its hook gets HOOK_MIN_SECONDS, and the stop after it may end past the deadline.
HOOK_BUDGET_SECONDS = 300.0     # a yield request's hook (it has no deadline)
HOOK_MIN_SECONDS = 1.0          # the least any hook is given; a drain with no more than this left stops no other hook
HOOK_POLL_SECONDS = 0.1         # how often a running hook is checked: its exit, a more urgent request, the claim's end
FRESH_READ_SECONDS = 3.0        # the most the hook runner waits for its re-read before it asks a stopped request again
DRAIN_RELEASE_MARGIN = 5.0      # a yield stop under a drain ends its grace this far inside the deadline
YIELD_MIN_GRACE_SECONDS = 1.0   # the least grace a yield stop gives its job, however near the drain's deadline
YIELD_STOP_SECONDS = 2.0        # from a hook's exit 0 to the stop's first signal: the runner, supervise's poll, inspect

EXIT_CONFIG = 3
EXIT_NOT_GRANTED = 4
EXIT_NOT_LAUNCHED = 5
EXIT_LOST = 6
EXIT_YIELDED = 7

ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
LIVE_STATES = ("queued", "granted", "admitted")
ENDED_STATES = ("released", "expired", "cancelled", "revoked", "refused", "timed_out", "withdrawn")

# Rev 12's claim request members (design §17.2, §17.5, §17.6, §18.3; Appendix A as amended by §17.8). Each is sent only
# when the caller names it, so a kit 1.3 invocation sends a kit 1.3 body: A.2 refuses any request field it does not list.
CLAIM_MODES = ("exclusive", "shared")
YIELD_POLICIES = ("finish", "checkpoint", "yield", "cancel", "none")
YIELDING_POLICIES = ("yield", "cancel", "checkpoint")   # the only policies under which the sidecar may stop its job
PURPOSES = ("job", "maintenance")
MAX_QUANTITY = 1000000
MAX_EXPECTED_SECONDS = 604800
MIN_DRAIN_SECONDS, MAX_DRAIN_SECONDS = 30, 86400
MAX_REQUESTS = 16               # yield_requests and drain_requests carry at most 16 entries each (§17.8)
# The server derives both lists from the first REQUEST_WINDOW queued claims in grant order, drains first
# (ResourceProjector.RequestsAsync, `TOP (64)`), then keeps MAX_REQUESTS of each. So a list holding MAX_REQUESTS entries
# may have left a standing request out, and so may yield_requests whenever queue_depth reaches the window. Drains come
# first, so the window can only cut drain_requests where the drains already fill MAX_REQUESTS.
REQUEST_WINDOW = 64


class Fatal(Exception):
    """Retrying would only fail again: configuration, a refused credential, a redirect."""


class Refused(Exception):
    """A well-formed refusal from the coordinator: `{error: {code, message, details}}`."""

    def __init__(self, status, code, message, details, retry_after):
        super().__init__(f"{code}: {message}")
        self.status, self.code, self.message, self.details, self.retry_after = status, code, message, details, retry_after


class ProviderUnavailable(Exception):
    """A provider call ran past its budget or raised. The SDK takes that call's fallback and never calls the method
    again for this claim; the message names the method and why, never the provider's own error text (which could quote
    anything)."""


class Transient(Exception):
    """A transport failure, a 5xx or a rate limit: worth retrying, after Retry-After when there is one."""

    def __init__(self, text, retry_after=None):
        super().__init__(text)
        self.retry_after = retry_after


# --------------------------------------------------------------------------------------------------- configuration

_SECRET = None


def _credential_file_text(path):
    """The credential file's text, stripped; "" when nothing is there; None when something is there that cannot be read
    as one — not a regular file, unreadable, or past 64 KiB, which no credential comes near (reviews AA-02, R26-02). A
    regular file only, opened without blocking: a pipe with no writer would stall the open, a device the read. Bytes
    that are not UTF-8 are kept as U+FFFD, so the format check names them. The session-start script reads only a
    regular file too."""
    try:
        # Binary on Windows, where text mode ends a read at a Ctrl-Z and the file would read as empty (review AC-03).
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, size = [], 0
        while size <= 65536:
            chunk = os.read(fd, 65537 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    if size > 65536:
        return None
    return b"".join(chunks).decode("utf-8", "replace").strip()


def credential() -> str:
    """The credential, checked before it goes near a header — postmq-wake.py's rule, for the same reason: http.client
    refuses a header value holding a line break and its error message is the whole value."""
    global _SECRET
    source = "POSTMQ_CREDENTIAL"
    value = os.environ.get("POSTMQ_CREDENTIAL", "").strip()
    if not value:
        source = os.environ.get("POSTMQ_CREDENTIAL_FILE") or os.path.expanduser("~/.config/postmq/credential")
        value = _credential_file_text(source)
        if value is None:
            raise Fatal(f"The credential file {source} is there but is not a regular file this user can read, "
                        "or is larger than any credential. Nothing was sent.")
    if not value:
        raise Fatal(
            "No PostMQ credential. Set POSTMQ_CREDENTIAL (or put one in ~/.config/postmq/credential): a credential "
            "issued to an AI account in the resource's adapter set, with the claim, manage_resources and "
            "discover_resources scopes, and get_pending for the wake.")
    if not all("!" <= ch <= "~" for ch in value):
        raise Fatal(
            f"The credential in {source} holds a character a PostMQ credential never contains (a line break, a "
            "space, a control character or non-ASCII text). Nothing was sent, and the value is not shown.")
    _SECRET = value
    return value


# ── the deployment endpoint (GitHub #1546, WS7) ───────────────────────────────────────────────────────────────────────
# One contract in every kit script, held by tools/tests/postmq-endpoints: an address comes from its environment
# variable, then from the install stamp beside the kit's scripts, and otherwise the script refuses and sends nothing.
# There is no default address. A default was how a machine missing one variable carried its credential, and whatever
# it sent with it, to PostMQ's hosted service when the credential was issued by another deployment.

ENDPOINT_VARIABLES = {"api": "POSTMQ_API_URL", "mcp": "POSTMQ_MCP_URL", "dashboard": "POSTMQ_DASHBOARD_URL"}
ENDPOINT_FIELDS = {"api": "api_url", "mcp": "mcp_url", "dashboard": "dashboard_url"}
ENDPOINT_STAMP_MAX_BYTES = 64 * 1024
# Trimmed of ASCII whitespace only, as the shell reader trims ([[:space:]]): str.strip() would also take Unicode
# spaces, and the readers would then disagree about a padded value (review R4-02).
ENDPOINT_SPACE = " \t\r\n\f\v"
_ENDPOINT_AUTHORITY = re.compile(r"^(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*|\[[0-9A-Fa-f:.]+\])(?::(?P<port>[0-9]{1,5}))?$")
_ENDPOINT_PATH = re.compile(r"^[A-Za-z0-9._~/-]*$")
_ENDPOINT_IPV4 = re.compile(r"^(?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2})){3}$")


def endpoint_stamp_path() -> str:
    """The stamp an address is read from: `postmq-kit.json` one directory above this script, where every install route
    puts it (`.claude/`, `.codex/`, `.zcode/`, `.agents/`, `.github/postmq/`, or a plugin's root, written by the
    marketplace that built the plugin). Never the working directory's, so a repository cannot choose where a plugin
    sends the credential."""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "postmq-kit.json")


def deployment_url(kind: str, _snapshot=None) -> str:
    """The checked `kind` address ("api", "mcp" or "dashboard"). Raises Fatal, having sent nothing, when there is
    none or the credential may not go to it. The API and dashboard come back without a trailing slash; the MCP
    endpoint exactly as written, because its path is part of it."""
    variable = ENDPOINT_VARIABLES[kind]
    value = (os.environ.get(variable) or "").strip(ENDPOINT_SPACE)
    source = variable
    if not value:
        path = endpoint_stamp_path()
        field = ENDPOINT_FIELDS[kind]
        value, problem = _stamp_endpoint(path, field, _snapshot)
        if value is None:
            raise Fatal(
                f"No PostMQ deployment address: {variable} is not set and {problem}. Set {variable}, or install the "
                "PostMQ kit again from your PostMQ server, which records its addresses in postmq-kit.json; a kit that "
                "came from a plugin is reinstalled from its marketplace instead, never installed beside it. Nothing "
                "was sent.")  # beside a plugin, every hook would run twice (review KG1-03)
        source = f"the {field} in {path}"
    checked = _checked_endpoint(value, source)
    return checked if kind == "mcp" else checked.rstrip("/")


def deployment_urls(*kinds: str) -> dict:
    """Several checked addresses from ONE reading of the stamp (review N-03): read field by field, a stamp replaced
    between two reads would pair one deployment's API with another's MCP endpoint, and a credential meant for one
    would go to the other. Raises as deployment_url does, having sent nothing."""
    snapshot = {}
    return {kind: deployment_url(kind, snapshot) for kind in kinds}


def _read_stamp(path: str):
    """(the stamp's bytes, read bounded, None), or (None, why they cannot be read)."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None, f"{path} is not a regular file"
        with open(path, "rb") as handle:
            return handle.read(ENDPOINT_STAMP_MAX_BYTES + 1), None
    except FileNotFoundError:
        return None, f"there is no {path}"
    except OSError:
        return None, f"{path} could not be read"


def _refuse_json_constant(name):
    """NaN, Infinity and -Infinity are not JSON. Python's json accepts them; JSON.parse and .NET refuse them, so a stamp
    holding one is refused here too rather than read by some readers only (review H-05)."""
    raise ValueError(f"{name} is not JSON")


def _stamp_endpoint(path: str, field: str, snapshot=None):
    """(the recorded address, None), or (None, why there is none). The stamp must be a regular file (not a link) no
    bigger than any stamp, and the address must be written the way EVERY kit reader reads it, the session-start hook's
    flat-text reader included: the field once, literally, at the top level, with a plain value, in a stamp that uses no
    \\u escape. Anything else is refused rather than read two ways (reviews R2-02 and Gemini R2-01). A `snapshot` dict
    keeps the first reading of the stamp and serves every later field from it (review N-03)."""
    if snapshot is not None and path in snapshot:
        raw, problem = snapshot[path]
    else:
        raw, problem = _read_stamp(path)
        if snapshot is not None:
            snapshot[path] = (raw, problem)
    if raw is None:
        return None, problem
    if len(raw) > ENDPOINT_STAMP_MAX_BYTES:
        return None, f"{path} is larger than any stamp"
    try:
        text = raw.decode("utf-8")
        stamp = json.loads(text, parse_constant=_refuse_json_constant)
    except (ValueError, RecursionError):
        return None, f"{path} is not a JSON stamp"
    if "\\u" in text:
        return None, f"{path} uses a \\u escape, which no stamp needs and not every kit reader can read"
    if len(re.findall('"' + re.escape(field) + r'"\s*:', text)) > 1:
        return None, f"{path} names {field} more than once"
    value = stamp.get(field) if isinstance(stamp, dict) else None
    if not isinstance(value, str) or not value.strip(ENDPOINT_SPACE):
        return None, f"{path} records no {field}"
    if re.search('"' + re.escape(field) + r'"\s*:\s*"' + re.escape(value) + '"', text) is None:
        return None, f"{path} writes {field} with an escape, which not every kit reader reads the same way"
    return value.strip(ENDPOINT_SPACE), None


def _checked_endpoint(url: str, source: str) -> str:
    """https://, or plain http:// to this machine only, so the credential never crosses the network in clear; and plain
    ASCII with a host name or a valid bracketed IPv6 literal, a port from 1 to 65535, a path of plain characters with
    no `.` or `..` segment, and no user name, query or fragment, so the address is exactly the one it reads as. The
    same rule, case for case, as every other kit reader (tools/tests/postmq-endpoints). The address is not echoed: it
    is the operator's to write. Backlog 01a176da-288d."""
    scheme, separator, rest = url.partition("://")
    authority, slash, path = rest.partition("/")
    match = _ENDPOINT_AUTHORITY.fullmatch(authority)
    host = match.group("host") if match else ""
    port = match.group("port") if match else None
    plain = (bool(separator) and url.isascii() and url.isprintable() and " " not in url
             and scheme in ("https", "http") and match is not None
             and (port is None or 1 <= int(port) <= 65535)
             and _ENDPOINT_PATH.fullmatch(slash + path) is not None
             and not any(segment in (".", "..") for segment in path.split("/"))
             and (not host.startswith("[") or _ipv6_literal(host) is not None)
             and _endpoint_numeric_host(host))
    if plain and (scheme == "https" or _endpoint_loopback(host)):
        return url
    raise Fatal(
        f"{source} must be an https:// address (plain http:// is allowed only to localhost or a loopback address), "
        "with no user name, query or fragment, because the credential would otherwise cross the network unencrypted "
        "or go somewhere other than the address it reads as. Nothing was sent.")


def _ipv6_literal(host: str):
    try:
        return ipaddress.IPv6Address(host[1:-1])
    except ValueError:
        return None


def _endpoint_loopback(host: str) -> bool:
    """localhost in any case, 127.x.y.z written as four decimal octets, or [::1]. Not a `.localhost` name: whether one
    reaches this machine is up to the resolver, which may ask DNS, and a plain http:// request carries the credential
    in clear (review H-02)."""
    lowered = host.lower()
    if lowered == "localhost":
        return True
    if lowered.startswith("["):
        literal = _ipv6_literal(lowered)
        return literal == ipaddress.IPv6Address("::1")  # exactly ::1, however written; not a mapped IPv4
    return (_ENDPOINT_IPV4.fullmatch(lowered) is not None and lowered.split(".")[0] == "127"
            and all(int(octet) <= 255 for octet in lowered.split(".")))


def _endpoint_numeric_host(host: str) -> bool:
    """A host whose last label is a number (decimal, or 0x hex) is an IPv4 address to every URL parser, so it must be a
    canonical one: four decimal octets with no leading zero, each at most 255. Anything else would be read differently
    by different parsers (Node rejects it; others read 127.010.0.1 as octal)."""
    last = host.lower().rsplit(".", 1)[-1]
    if host.startswith("[") or not re.fullmatch(r"[0-9]+|0x[0-9a-f]*", last):
        return True
    return _ENDPOINT_IPV4.fullmatch(host) is not None and all(int(octet) <= 255 for octet in host.split("."))


def api_url() -> str:
    """The REST base: POSTMQ_API_URL, else the install stamp's api_url, else a refusal that sends nothing."""
    return deployment_url("api")


def host_state_root() -> str:
    return os.environ.get("POSTMQ_HOST_STATE") or os.path.join(
        os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state"), "postmq-host")


def host_key() -> str:
    """The identity of the host a receipt was produced on (`provider_host_key`). For the generic provider on a
    `logical` resource it is informational; on a device it must equal the resource's identity key to count, which is
    what POSTMQ_HOST_KEY is for."""
    explicit = os.environ.get("POSTMQ_HOST_KEY", "").strip()
    if explicit:
        return explicit[:512]
    if WINDOWS:
        # MachineGuid, read from the registry: no subprocess, and no WMI, which a standard account may not query.
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                value = str(winreg.QueryValueEx(key, "MachineGuid")[0]).strip()
            if value:
                return "machine-guid:" + value
        except OSError:
            pass
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path, "r", encoding="ascii") as handle:
                value = handle.read().strip()
            if value:
                return "machine-id:" + value
        except (OSError, UnicodeDecodeError):
            pass
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True,
                                 timeout=5).stdout
            match = re.search(r'"IOPlatformUUID" = "([0-9A-Fa-f-]{36})"', out)
            if match:
                return match.group(1).upper()
        except (OSError, subprocess.SubprocessError):
            pass
    return "hostname:" + socket.gethostname()


def _redact(text: str) -> str:
    if _SECRET and len(_SECRET) >= 8:
        return text.replace(_SECRET, "<redacted>")
    return text


def log(message: str) -> None:
    # Every diagnostic goes to stderr, redacted. stdout belongs to the job. Best effort: a stderr nobody reads any more
    # — a dropped SSH session, a closed terminal — raises on write, and a diagnostic must never stop a release halfway.
    # From the first failure on, stderr is the null device: Python's own flush at exit would otherwise fail as well and
    # turn the command's exit status into 120.
    try:
        sys.stderr.write("postmq-claim: " + _redact(message) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        try:
            sys.stderr = open(os.devnull, "w")
        except OSError:
            pass


def _iso(value: datetime.datetime) -> str:
    return value.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
        f"{value.microsecond // 1000:03d}Z"


def utc_now() -> str:
    return _iso(datetime.datetime.now(datetime.timezone.utc))


def parse_time(value):
    """An Appendix A timestamp (`2026-10-26T18:00:00.000Z`) as an aware datetime, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)


def telemetry_tail(entries):
    """A provider's telemetry tail as the coordinator accepts it — the last 64 `{observed_at, summary ≤ 500}` objects
    — or None. An entry of any other shape is dropped rather than coerced: one malformed entry makes the coordinator
    refuse the WHOLE receipt, which would cost a finished job its release."""
    if not isinstance(entries, list):
        return None
    kept = []
    for entry in entries:
        if isinstance(entry, dict) and parse_time(entry.get("observed_at")) is not None \
                and isinstance(entry.get("summary"), str):
            kept.append({"observed_at": entry["observed_at"], "summary": entry["summary"][:MAX_TEXT]})
    return kept[-MAX_TAIL:] or None


def seconds_left(row: dict, field: str, now: str):
    """`row[field] − now`, both from the server's clock, so a skewed host clock never moves a deadline."""
    deadline, server_now = parse_time(row.get(field)), parse_time(now)
    if deadline is None or server_now is None:
        return None
    return (deadline - server_now).total_seconds()


def _retry_after(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def printable(value, limit=200) -> str:
    """Another account's words — a friendly name, a display name, a drain's reason, a window's label — as one printable
    line: line breaks, control characters and escape sequences become `?`, so a name can never forge a diagnostic line
    or drive the terminal it is printed to."""
    if value is None:
        return ""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text[:limit]


def describe_holder(entry) -> str:
    """One `blocking` entry (§17.8) or `holders` entry (§17.8, resource object) as `name (state, …)`. Never a claim id:
    the server sends none, and a name is what a reader can act on."""
    holder = entry.get("holder") if isinstance(entry.get("holder"), dict) else {}
    name = printable(entry.get("holder_friendly_name") or holder.get("friendly_name") or "a holder", 128)
    facts = [printable(entry[k], 32) for k in ("state", "occupancy") if isinstance(entry.get(k), str)]
    if isinstance(entry.get("mode"), str) and isinstance(entry.get("quantity"), int):
        facts.append(f"{printable(entry['mode'], 16)} x{entry['quantity']}")
    if isinstance(entry.get("yield_policy"), str):
        facts.append(f"yield_policy {printable(entry['yield_policy'], 16)}")
    if isinstance(entry.get("expires_at"), str):
        facts.append(f"until {printable(entry['expires_at'], 40)}")
    return name + (f" ({', '.join(facts)})" if facts else "")


# Codes a claim that waits can outlast (§6.5, §17.6, §18.4): a refusal with one of them earns the --wait hint.
WAITABLE_CODES = ("held_by_peer", "policy", "protected_window", "in_maintenance", "blocked_by_parent", "unreachable",
                  "temporarily_offline_job_state_unknown")


def describe_reason(reason) -> str:
    """A `reason` (§6.5, as §17.8 and §18.8 widen it) as one line in the server's own terms: the code, then what it
    carries that says why — the protected window, who is in the way and under what yield policy, the ancestor the state
    was inherited from (`via`), the lending rule, the adapter's detail."""
    if not isinstance(reason, dict):
        return "no reason given"
    parts = [printable(reason.get("code") or "unknown", 64)]
    window = reason.get("window")
    if isinstance(window, dict):
        parts.append(f"protected window '{printable(window.get('label'), 64)}' from "
                     f"{printable(window.get('starts_at'), 40)} to {printable(window.get('ends_at'), 40)}")
    via = reason.get("via")
    if isinstance(via, dict):
        parts.append(f"via {printable(via.get('display_name'), 128)} ({printable(via.get('resource_id'), 26)})")
    if reason.get("holder_friendly_name"):
        held = f"held by {printable(reason['holder_friendly_name'], 128)}"
        if reason.get("held_since"):
            held += f" since {printable(reason['held_since'], 40)}"
        if reason.get("expires_at"):
            held += f", until {printable(reason['expires_at'], 40)}"
        parts.append(held)
    blocking = reason.get("blocking")
    if isinstance(blocking, list) and blocking:
        parts.append("in the way: " + "; ".join(describe_holder(b) for b in blocking[:MAX_REQUESTS]
                                                 if isinstance(b, dict)))
    if reason.get("reachability_observed_at"):
        parts.append(f"reported unreachable at {printable(reason['reachability_observed_at'], 40)}")
    if reason.get("lending_rule"):
        parts.append(f"lending rule: {printable(reason['lending_rule'], 200)}")
    if isinstance(reason.get("position"), int) and not isinstance(reason.get("position"), bool):
        parts.append(f"you would be at position {reason['position']}")
    if reason.get("detail"):
        parts.append(f"detail: {printable(reason['detail'], 300)}")
    return " — ".join(parts)


def _whole(value) -> bool:
    return type(value) is int  # noqa: E721 — a bool is an int to isinstance, and True is not a quantity


def hook_command(spec):
    """--on-yield as something to start WITHOUT a shell: an argv list on POSIX (split like a shell would, nothing
    expanded), the command line itself on Windows, where a process receives one string and parses it. Its program must
    resolve now, before anything is claimed — a hook that cannot start is a promise the sidecar cannot keep."""
    if not isinstance(spec, str) or not spec.strip():
        raise Fatal("--on-yield needs a command")
    try:
        parts = shlex.split(spec, posix=not WINDOWS)
    except ValueError:
        raise Fatal("--on-yield could not be split into a command and its arguments (an unmatched quote?)") from None
    if not parts:
        raise Fatal("--on-yield needs a command")
    program = parts[0].strip('"') if WINDOWS else parts[0]
    if shutil.which(program) is None and not os.path.isfile(program):
        raise Fatal(f"--on-yield: {program!r} was not found on PATH; nothing was claimed")
    return spec if WINDOWS else parts


def claim_members(mode=None, quantity=None, yield_policy=None, expected_seconds=None, resumes=None, purpose=None,
                  drain=None, drain_reason=None, on_yield=None):
    """Rev 12's claim request members as `claim` will send them, checked before anything is sent: `(mode, members)`,
    where `mode` is what the body's `mode` says (1.3 always sent `exclusive`) and `members` holds only what the caller
    named, in a fixed order. A misused flag is a Fatal (exit 3) with nothing claimed. The server stays the authority
    on everything that needs the resource — whether it takes shared claims, whether the quantity fits, whether this
    account holds the role a drain or a maintenance claim needs."""
    if mode is not None and mode not in CLAIM_MODES:
        raise Fatal("--mode is exclusive or shared")
    members = {}
    if quantity is not None:
        if mode != "shared":
            raise Fatal("--quantity is for --mode shared: an exclusive claim takes all of the resource")
        if not _whole(quantity) or not 1 <= quantity <= MAX_QUANTITY:
            raise Fatal(f"--quantity is a whole number from 1 to {MAX_QUANTITY}")
        members["quantity"] = quantity
    if yield_policy is not None:
        if yield_policy not in YIELD_POLICIES:
            raise Fatal("--yield-policy is finish, checkpoint, yield, cancel or none")
        members["yield_policy"] = yield_policy
    if expected_seconds is not None:
        if not _whole(expected_seconds) or not 1 <= expected_seconds <= MAX_EXPECTED_SECONDS:
            raise Fatal(f"--expected-seconds is a whole number from 1 to {MAX_EXPECTED_SECONDS}")
        members["expected_seconds"] = expected_seconds
    if resumes is not None:
        if not isinstance(resumes, str) or not ULID.match(resumes):
            raise Fatal("--resumes is a PostMQ claim id (26 characters, Crockford base32)")
        members["resumes_claim_id"] = resumes
    if purpose is not None:
        if purpose not in PURPOSES:
            raise Fatal("--purpose is job or maintenance")
        members["purpose"] = purpose
    if drain_reason is not None and drain is None:
        raise Fatal("--drain-reason goes with --drain")
    if drain is not None:
        if not _whole(drain) or not MIN_DRAIN_SECONDS <= drain <= MAX_DRAIN_SECONDS:
            raise Fatal(f"--drain is a deadline in whole seconds, {MIN_DRAIN_SECONDS} to {MAX_DRAIN_SECONDS}")
        terms = {"deadline_seconds": drain}
        if drain_reason is not None:
            if not isinstance(drain_reason, str) or not drain_reason or len(drain_reason) > MAX_TEXT:
                raise Fatal(f"--drain-reason is 1 to {MAX_TEXT} characters")
            terms["reason"] = drain_reason
        members["drain"] = terms
    if on_yield is not None:
        if yield_policy not in YIELDING_POLICIES:
            raise Fatal("--on-yield runs only under --yield-policy yield, cancel or checkpoint: under finish or none "
                        "(the server's default is finish) this claim never yields, so the hook would never run")
        hook_command(on_yield)
    elif yield_policy == "checkpoint":
        raise Fatal("--yield-policy checkpoint needs --on-yield: only your hook can checkpoint the job, and the "
                    "sidecar never stops a job whose holder promised to checkpoint it")
    return mode or "exclusive", members


def observation(answer):
    """(observed, device_key) from observe_execution's answer — a 2-tuple, or `{observed, device_key}`. Only the
    literal True is an observation: 1, "yes" or a non-empty list is a provider bug, never a claim that silicon was seen.
    A device key the coordinator would refuse (§21.14A: 1 to 512 characters) is dropped rather than sent; the report
    then counts only where the resource does not need one."""
    if isinstance(answer, dict):
        observed, key = answer.get("observed"), answer.get("device_key")
    elif isinstance(answer, (tuple, list)) and len(answer) == 2:
        observed, key = answer
    else:
        return False, None
    if observed is not True:
        return False, None
    if not (isinstance(key, str) and 1 <= len(key) <= 512 and key.isprintable()):
        key = None
    return True, key


# --------------------------------------------------------------------------------------------------- the API

class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: urllib re-sends the Authorization header to a redirect's Location, to any host."""

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_OPENER = urllib.request.build_opener(_RefuseRedirects)
_OPENER_DIRECT = urllib.request.build_opener(_RefuseRedirects, urllib.request.ProxyHandler({}))


def _open(request, timeout):
    opener = _OPENER_DIRECT if request.type == "http" else _OPENER
    return opener.open(request, timeout=timeout)


class Api:
    """The fifteen coordination routes the sidecar uses, with the wake kit's transport rules."""

    def __init__(self):
        self.base = api_url()
        self.token = credential()

    def request(self, method, path, body=None, idempotency_key=None, prefer=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
            "User-Agent": "postmq-claim/" + VERSION,
        })
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if idempotency_key:
            request.add_header("Idempotency-Key", idempotency_key)
        if prefer:
            request.add_header("Prefer", prefer)
        try:
            with _open(request, REQUEST_TIMEOUT_SECONDS) as response:
                raw = response.read()
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
            headers = error.headers
            try:
                if status in (301, 302, 303, 307, 308):
                    raise Fatal(f"{self.base} answered HTTP {status} redirect, which the sidecar refuses: following it "
                                "re-sends the credential. Point POSTMQ_API_URL at the final address.")
                if status == 401:
                    raise Fatal("the server refused this credential (401). Check that it is current and issued to an "
                                "AI account in this workspace.")
                try:
                    raw = error.read()
                except (OSError, http.client.HTTPException):
                    raise Transient(f"HTTP {status} with an unreadable body",
                                    _retry_after(headers.get("Retry-After") if headers else None)) from None
            finally:
                error.close()
            retry_after = _retry_after(headers.get("Retry-After") if headers else None)
            parsed = _json_or_none(raw)
            error_body = parsed.get("error") if isinstance(parsed, dict) else None
            code = error_body.get("code") if isinstance(error_body, dict) else None
            if status == 429 and code != "POSTMQ_CLAIM_QUEUE_FULL":
                raise Transient(f"HTTP 429 {code or ''}".strip(), retry_after)
            if status >= 500:
                raise Transient(f"HTTP {status} {code or ''}".strip(), retry_after)
            if not isinstance(error_body, dict) or not isinstance(code, str):
                # This response cannot establish who answered or whether the coordinator committed the request.
                raise Fatal(f"{self.base} answered HTTP {status} without a PostMQ error body; "
                            "check the API address and any proxy, then check the current operation status before retrying")
            details = error_body.get("details") if isinstance(error_body.get("details"), dict) else {}
            message = error_body.get("message") if isinstance(error_body.get("message"), str) else ""
            raise Refused(status, code, _redact(message)[:300], details, retry_after) from None
        except ValueError:
            raise Fatal("the request could not be built: a header was refused before sending (detail withheld "
                        "because it can carry the credential)") from None
        except (OSError, urllib.error.URLError, http.client.HTTPException) as error:
            raise Transient(f"{type(error).__name__}") from None
        parsed = _json_or_none(raw)
        if not isinstance(parsed, dict):
            raise Transient(f"HTTP {status} with a body that is not a JSON object")
        return status, parsed

    def call(self, method, path, body=None, idempotency_key=None, budget=120.0, stop=None, prefer=None):
        """`request`, retrying a Transient for up to `budget` seconds — after exactly Retry-After when the server sent
        one, otherwise after a fixed few seconds. Only safe for calls whose replay is harmless; each caller says why.
        `stop` is a main-thread interruption check. Reads and unsent requests may stop immediately; an attempted
        write must still resolve its replay-safe response or exhaust its original budget, never invent no effect."""
        deadline = time.monotonic() + budget
        attempted = False
        pending_noted = False

        def observe_stop():
            nonlocal pending_noted
            if stop is None or not stop():
                return
            if method == "GET" or not attempted:
                raise InterruptedError("stopped before another coordinator request")
            if not pending_noted:
                pending_noted = True
                log(f"{method} {path.split('?')[0]} may have completed; resolving its idempotent response before stopping")

        while True:
            observe_stop()
            try:
                attempted = True
                # Only when set: an Api subclass or a caller's own `api` written for 1.4.1 keeps its four-argument request.
                return (self.request(method, path, body, idempotency_key, prefer) if prefer
                        else self.request(method, path, body, idempotency_key))
            except Transient as error:
                observe_stop()
                wait = error.retry_after if error.retry_after is not None else TRANSPORT_RETRY_SECONDS
                if time.monotonic() + wait > deadline:
                    raise
                log(f"{method} {path.split('?')[0]} did not complete ({error}); retrying in {wait:.0f}s")
                if stop is None:
                    time.sleep(wait)
                else:
                    until = time.monotonic() + wait
                    while True:
                        observe_stop()
                        left = until - time.monotonic()
                        if left <= 0:
                            break
                        time.sleep(min(0.1, left))

    # A get is always safe to repeat.
    def get_claim(self, claim_id, budget=120.0, stop=None):
        options = {} if stop is None else {"stop": stop}
        return self.call("GET", f"/v1/claims/{claim_id}", budget=budget, **options)[1]

    def get_resource(self, resource_id, budget=120.0, stop=None):
        options = {} if stop is None else {"stop": stop}
        return self.call("GET", f"/v1/resources/{resource_id}", budget=budget, **options)[1]


def _json_or_none(raw):
    try:
        return json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        return None


# --------------------------------------------------------------------------------------------------- the wake

def _duplicate(response):
    """A socket of our own on the response's connection, or None when it has already ended."""
    try:
        borrowed = socket.socket(fileno=response.fileno())
    except (AttributeError, OSError, ValueError):
        return None
    try:
        # The two share one blocking mode, which a duplicate sets from its timeout, so it gets the response's.
        borrowed.settimeout(STREAM_READ_TIMEOUT_SECONDS)
        return borrowed.dup()
    except OSError:
        return None
    finally:
        borrowed.detach()  # the response owns it, and closes it


class WakePump:
    """Reads GET /v1/messages/events on its own thread and puts one "wake" per inbox event on a queue, so the waiter
    can block WITH a timeout. It never reads a payload and never leases: a wake only ever means "re-read the claim"."""

    def __init__(self, api: Api):
        self.api = api
        self.events = queue.Queue()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        # The open connection, for stop() to end: a duplicate that nothing else closes, so that stop() can never act on a
        # descriptor another connection has been given since.
        self._connection = None
        self._closing = threading.Lock()

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        """Ends the stream now. The thread looks at `done` only between two lines, so the stream stayed open until the
        server's next keep-alive: up to 20 seconds in which a run held two of the few a credential may have."""
        self.done.set()
        with self._closing:
            if self._connection is not None:
                try:
                    # Shut down and not closed: closing waits for the read in progress, and a shutdown ends it.
                    self._connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # the server ended it first

    def _run(self):
        failures = 0
        cursor = None
        while not self.done.is_set():
            try:
                for event, event_id in self._frames(cursor):
                    failures = 0
                    if self.done.is_set():
                        return
                    if event == "inbox":
                        cursor = event_id or cursor
                        self.events.put(("wake", None))
                    elif event == "closed":
                        raise Fatal("the server closed the wake stream")
                    elif event == "reconnect":
                        break
            except Fatal as error:
                self.events.put(("fatal", str(error)))
                return
            except Exception as error:  # noqa: BLE001 - a dropped stream; reconnect like the wake kit does
                failures += 1
                delay = error.retry_after if isinstance(error, Transient) and error.retry_after is not None \
                    else min(60, 2 ** min(failures, 6))
                self.done.wait(delay * (0.5 + random.random() / 2))
                continue
            self.done.wait(0.5 + random.random())

    def _frames(self, cursor):
        request = urllib.request.Request(self.api.base + "/v1/messages/events", headers={
            "Authorization": "Bearer " + self.api.token,
            "Accept": "text/event-stream",
            "User-Agent": "postmq-claim/" + VERSION,
        })
        if cursor:
            request.add_header("Last-Event-ID", cursor)
        try:
            response = _open(request, STREAM_READ_TIMEOUT_SECONDS)
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise Fatal(f"the wake stream refused this credential ({error.code}; it needs the get_pending scope)")
            if error.code in (301, 302, 303, 307, 308):
                raise Fatal(f"the wake stream answered HTTP {error.code} redirect")
            raise Transient(f"HTTP {error.code}",
                            _retry_after(error.headers.get("Retry-After") if error.headers else None)) from None
        except ValueError:
            raise Fatal("the wake request could not be built") from None
        event, event_id = None, None
        with response:
            connection = _duplicate(response)
            with self._closing:
                self._connection = connection
            try:
                while not self.done.is_set():
                    raw = response.readline()
                    if not raw:
                        return
                    line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    if line == "":
                        if event is not None:
                            yield event, event_id
                        event, event_id = None, None
                        continue
                    if line.startswith(":"):
                        continue
                    field, _, value = line.partition(":")
                    value = value[1:] if value.startswith(" ") else value
                    if field == "event":
                        event = value
                    elif field == "id":
                        event_id = value
            finally:
                with self._closing:
                    if self._connection is connection:
                        self._connection = None
                    if connection is not None:
                        connection.close()


# --------------------------------------------------------------------------------------------------- the gate + journal

class Entry:
    """One journal record. `ref` is the provider's journal_ref for a `launched` entry: what a reconcile hands back to
    the provider's inspect. A generic entry also carries its process group and start token, parsed out of the ref."""
    __slots__ = ("kind", "claim", "fence", "pid", "group", "start", "ref", "cleanup", "health", "reason",
                 "outcome", "digest", "report", "receipt_id")

    def __init__(self, kind, claim=None, fence=None, pid=None, group=None, start=None, ref=None,
                 cleanup=None, health=None, reason=None, outcome=None, digest=None, report=None, receipt_id=None):
        self.kind, self.claim, self.fence, self.pid = kind, claim, fence, pid
        self.group, self.start = group, start
        self.ref = ref if ref is not None else (f"pgid:{group} {start}" if group is not None else None)
        self.cleanup, self.health, self.reason = cleanup, health, reason
        self.outcome, self.digest = outcome, digest
        self.report = report
        self.receipt_id = receipt_id


MAX_JOURNAL_REF = 200


def valid_journal_ref(ref) -> bool:
    """Printable ASCII with no newline, ≤ 200 characters — and, unless it is the generic provider's two-token form,
    no whitespace, so one record is always one line of at most five fields."""
    if not isinstance(ref, str) or not ref or len(ref) > MAX_JOURNAL_REF:
        return False
    if any(not (" " <= ch <= "~") for ch in ref):
        return False
    parts = ref.split(" ")
    if len(parts) == 1:
        return True
    return len(parts) == 2 and parts[0].startswith("pgid:") and parts[0][5:].isdigit() and bool(parts[1])


def parse_entry(line: str):
    """One journal line, or None when it is not one this version wrote. Never raises: the journal is shared by every
    sidecar on the host, and an unreadable line must cost that line, not the reader. Two `launched` shapes:
    kit 1.0.0's generic `launched <claim> <fence> pgid:<n> <start>`, which this version still writes for the generic
    provider so an older sidecar on the same host reads it; and `launched <claim> <fence> <ref>` from a native provider,
    whose ref has no whitespace."""
    parts = line.split()
    try:
        if len(parts) == 3 and parts[0] in ("preflight", "preflight_clean") and ULID.fullmatch(parts[1]):
            return Entry(parts[0], claim=parts[1], fence=int(parts[2]))
        fields = line.split(" ", 5)
        if len(fields) == 6 and fields[0] == "refused" and ULID.fullmatch(fields[1]) \
                and fields[3] in ("pristine", "residue") and fields[4] in (*HEALTH_VALUES, "-"):
            payload = json.loads(fields[5])
            report = None
            reason = payload
            if isinstance(payload, dict):
                required = {"fence", "result", "cleanup", "provider", "provider_host_key", "observed_at", "reason"}
                if not required <= payload.keys() or payload.keys() - required - {"health"} \
                        or type(payload["fence"]) is not int or payload["fence"] != int(fields[2]) \
                        or payload["result"] != "refused" or payload["cleanup"] != fields[3] \
                        or payload.get("health") != (None if fields[4] == "-" else fields[4]) \
                        or any(not isinstance(payload[key], str) or not payload[key]
                               for key in ("provider", "provider_host_key", "observed_at")):
                    return None
                reason = payload["reason"]
                report = payload
            if isinstance(reason, str) and 0 < len(reason) <= MAX_TEXT:
                return Entry("refused", claim=fields[1], fence=int(fields[2]), cleanup=fields[3],
                             health=None if fields[4] == "-" else fields[4], reason=reason, report=report)
        if len(parts) in (5, 6) and parts[0] == "reconciled" and ULID.fullmatch(parts[1]) \
                and parts[3] in ("verified_clean", "residue", "cleanup_failed", "unknown") \
                and re.fullmatch(r"[0-9a-f]{64}", parts[4]) \
                and (len(parts) == 5 or ULID.fullmatch(parts[5])):
            return Entry("reconciled", claim=parts[1], fence=int(parts[2]), outcome=parts[3], digest=parts[4],
                         receipt_id=parts[5] if len(parts) == 6 else None)
        if len(parts) == 4 and parts[0] == "intent" and ULID.match(parts[1]):
            return Entry("intent", claim=parts[1], fence=int(parts[2]), pid=int(parts[3]))
        if len(parts) == 5 and parts[0] == "launched" and ULID.match(parts[1]) and parts[3].startswith("pgid:"):
            return Entry("launched", claim=parts[1], fence=int(parts[2]), group=int(parts[3][5:]), start=parts[4])
        if len(parts) == 4 and parts[0] == "launched" and ULID.match(parts[1]):
            return Entry("launched", claim=parts[1], fence=int(parts[2]), ref=parts[3])
        if len(parts) == 2 and parts[0] == "retired":
            return Entry("retired", fence=int(parts[1]))
    except ValueError:
        return None
    return None


O_BINARY = getattr(os, "O_BINARY", 0)  # Windows: no CRLF translation in the journal


def _try_lock(fd):
    """The gate's lock, taken without waiting, or BlockingIOError when another process holds it: flock(2) on POSIX,
    a one-byte msvcrt lock on Windows. Both are released by the kernel when the holder exits, however it exits."""
    if not WINDOWS:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as error:
        if error.errno in (errno.EACCES, errno.EDEADLK):
            raise BlockingIOError(error.errno, "the gate is held by another process") from None
        raise


def _unlock(fd):
    if not WINDOWS:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


class HostGate:
    """$POSTMQ_HOST_STATE/resources/<resource_id>/{lock, journal}: one per resource per host, shared by every sidecar
    and reconciler on it (§8.3). The journal is append-only, fsynced per entry and read newest-first; a torn last line
    (no newline — a writer that died mid-append) is ignored."""

    def __init__(self, resource_id: str):
        if not ULID.match(resource_id):
            raise Fatal("the resource id is not a PostMQ id (26 characters, Crockford base32)")
        self.dir = os.path.join(host_state_root(), "resources", resource_id)
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.lock_path = os.path.join(self.dir, "lock")
        self.journal_path = os.path.join(self.dir, "journal")
        self._fd = None

    def acquire(self, timeout: float, stop=None) -> bool:
        """The gate, waiting at most `timeout` — and no longer than `stop()` stays false, so an interrupt received
        while another launcher holds the gate is answered at once rather than after the bound."""
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | O_BINARY, 0o600)
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    _try_lock(fd)
                    self._fd = fd
                    return True
                except BlockingIOError:
                    if time.monotonic() >= deadline or (stop is not None and stop()):
                        return False
                    time.sleep(0.2)
        finally:
            # _fd is the single ownership transfer. A failed close may already have released this number;
            # never retry it and risk closing another file that subsequently reused it.
            if self._fd != fd:
                os.close(fd)

    def release(self):
        fd = self._fd
        if fd is not None:
            try:
                _unlock(fd)
            finally:
                # Relinquish ownership before close can fail after the descriptor number was released.
                self._fd = None
                os.close(fd)

    @property
    def held(self) -> bool:
        return self._fd is not None

    def append(self, line: str):
        created = not os.path.exists(self.journal_path)
        fd = os.open(self.journal_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | O_BINARY, 0o600)
        try:
            # The WHOLE record, or an error: a short write (a full volume) that reported success would let the job
            # start with only part of `launched` on disk — a torn line, which reads as "never launched".
            data = (line + "\n").encode("ascii")
            while data:
                written = os.write(fd, data)
                if written <= 0:
                    raise OSError("the journal accepted no bytes")
                data = data[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        if created and not WINDOWS:
            # The new directory entry is durable only once its directory is. (NTFS journals its metadata, and
            # Windows cannot open a directory as a file descriptor.)
            dir_fd = os.open(self.dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    def entries(self):
        """Every well-formed entry, newest first."""
        try:
            with open(self.journal_path, "r", encoding="ascii", errors="replace") as handle:
                text = handle.read()
        except FileNotFoundError:
            return []
        lines = text.split("\n")
        complete = lines[:-1]  # the last element is "" after a final newline, or a torn line without one
        parsed = [parse_entry(line) for line in complete]
        return [entry for entry in reversed(parsed) if entry is not None]


def epoch_dead(entries, fence: int) -> bool:
    """§8.3 step 3: this host retired `fence`, or recorded an intent or a launch for a newer one."""
    for entry in entries:
        if entry.kind in ("retired", "refused") and entry.fence == fence:
            return True
        if entry.kind in ("intent", "launched") and entry.fence > fence:
            return True
    return False


def preflight_record(entries, claim_id, fence):
    """The newest completed or interrupted preflight stage for this exact epoch, never another claim's evidence."""
    return next((entry for entry in entries if entry.claim == claim_id and entry.fence == fence
                 and entry.kind in ("preflight", "preflight_clean", "refused")), None)


def unsafe_preflight(cleanup, health):
    """A completed pristine refusal with no warning is not unresolved provider safety evidence."""
    return cleanup != "pristine" or health not in (None, "healthy")


# --------------------------------------------------------------------------------------------------- processes

def process_start(pid: int):
    """A token for when `pid` started, so a reused pid is never mistaken for the job; None when it does not exist."""
    if WINDOWS:
        return _win_process(pid)[1]
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as handle:
            stat = handle.read()
        # The command name is parenthesised and can hold spaces; the fields after its closing paren are fixed.
        fields = stat[stat.rindex(")") + 2:].split()
        return "proc:" + fields[19]
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    text = out.stdout.strip()
    return "ps:" + "_".join(text.split()) if out.returncode == 0 and text else None


def pid_alive(pid: int) -> bool:
    if WINDOWS:
        return _win_process(pid)[0] != GROUP_GONE
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


GROUP_GONE, GROUP_ALIVE, GROUP_UNVERIFIABLE = "gone", "alive", "unverifiable"
LIVE_PHASES = ("admitted", "running")  # the phases in which the claim is kept alive: startup counts


def group_state(pgid: int, start) -> str:
    """Whether the job's process group still has a member: gone, alive, or unverifiable. A group whose leader pid now
    belongs to a process that started at another time is not this job's — the pgid was reused — and that start-time
    evidence is the ONLY thing that turns a group we cannot inspect into "gone". A permission refusal on its own
    proves nothing: a job that changed its OS identity is still running, so it is unverifiable, never clean.

    On Windows the "group" is the job's root process — the trampoline, whose pid is also the job's console process
    group — and this asks whether THAT process is running. After the command exits the trampoline waits out the
    drain for the command's leftovers, and the sidecar ends whatever stays, so the root gone means the job is empty
    — except while the sidecar that holds the job object is still alive (the moment between the root's exit and that
    sidecar ending the leftovers, or a root killed on its own), and GenericProvider.reconcile_verdict answers
    `unknown` then. Once that sidecar is gone, kill-on-close has emptied the job."""
    if WINDOWS:
        state, current = _win_process(pgid)
        if state == GROUP_ALIVE and start is not None and current is not None and current != start:
            return GROUP_GONE
        return state
    try:
        os.killpg(pgid, 0)
        refused = False
    except ProcessLookupError:
        return GROUP_GONE
    except PermissionError:
        refused = True
    leader = process_start(pgid)
    if leader is not None and start is not None and leader != start:
        return GROUP_GONE
    return GROUP_UNVERIFIABLE if refused else GROUP_ALIVE


def group_alive(pgid: int, start) -> bool:
    """Whether the group may still hold the resource — alive, or unverifiable, which must never read as clean."""
    return group_state(pgid, start) != GROUP_GONE


def signal_group(pgid: int, signum: int):
    if WINDOWS:
        # A console process group takes Ctrl-Break, which Python and most runtimes treat as "stop now". Windows has
        # no SIGKILL for a group: that is what terminating the job object is (GenericProvider.stop). Without a console
        # shared with the job this delivers nothing, and the stop's grace then ends in the termination.
        _kernel32().GenerateConsoleCtrlEvent(_CTRL_BREAK_EVENT, pgid)
        return
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):
        pass


# The child that becomes the job: it is already its own session leader (start_new_session), so its pid is the
# process group the journal records. It blocks until the parent has written `launched`, then execs the command with
# no shell. EOF on the pipe — the sidecar died before the journal entry — means it must never exec.
TRAMPOLINE = (
    "import os,sys\n"
    "fd=int(sys.argv[1])\n"
    "go=os.read(fd,1)\n"
    "os.close(fd)\n"
    "if go!=b'x':\n"
    "    os._exit(125)\n"
    "try:\n"
    "    os.execvp(sys.argv[2],sys.argv[2:])\n"
    "except OSError as e:\n"
    "    sys.stderr.write('postmq-claim: could not start %s: %s\\n'%(sys.argv[2],e.strerror))\n"
    "    os._exit(127)\n"
)

# The same on Windows, where exec does not replace the process. The trampoline is created INSIDE the job object, in a
# console process group of its own (_create_in_job), so nothing it starts can run outside the job — not even the real
# interpreter a virtual environment's python.exe redirector starts. It waits for the byte,
# starts the command (found on PATH, no shell), waits for it, then waits up to the drain for whatever the command left
# in the job to leave — asking about its own job with a NULL handle, which Windows resolves to the caller's immediate
# job. It never holds a handle to the job: a second handle would keep the job open after the sidecar died and defeat
# kill-on-close. So the trampoline, the job's ROOT, outlives the command's leftovers for the drain, and the sidecar —
# the only holder of the job object — ends any that stay (GenericProvider.release_receipt). Its exit status is the
# command's, all 32 bits (a status such as 0xC0000005 does not fit os._exit's signed int as it stands). It swallows
# Ctrl-C and Ctrl-Break itself so that status is the command's; the command, in the same group, still receives them.
# argv[1] is the release pipe's read end, the only handle it inherits beside the standard three.
TRAMPOLINE_WINDOWS = (
    "import ctypes,msvcrt,os,shutil,signal,subprocess,sys,time\n"
    "from ctypes import wintypes\n"
    "fd=msvcrt.open_osfhandle(int(sys.argv[1]),os.O_RDONLY)\n"
    "go=os.read(fd,1)\n"
    "os.close(fd)\n"
    "if go!=b'x':\n"
    "    os._exit(125)\n"
    "k=ctypes.WinDLL('kernel32')\n"
    "k.QueryInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD,ctypes.c_void_p]\n"
    "a=(ctypes.c_uint64*6)()\n"
    "def members():\n"
    "    return a[5]&0xFFFFFFFF if k.QueryInformationJobObject(None,1,a,48,None) else 0\n"
    "mine=members()\n"
    "signal.signal(signal.SIGINT,lambda s,f:None)\n"
    "signal.signal(signal.SIGBREAK,lambda s,f:None)\n"
    "try:\n"
    "    p=subprocess.Popen([shutil.which(sys.argv[2]) or sys.argv[2]]+sys.argv[3:])\n"
    "except OSError as e:\n"
    "    sys.stderr.write('postmq-claim: could not start %%s: %%s\\n'%%(sys.argv[2],e.strerror))\n"
    "    os._exit(127)\n"
    "s=p.wait()&0xFFFFFFFF\n"
    "end=time.monotonic()+%d\n"
    "while members()>mine and time.monotonic()<end:\n"
    "    time.sleep(0.1)\n"
    "os._exit(s-(1<<32) if s>=(1<<31) else s)\n"
) % DRAIN_SECONDS


# --------------------------------------------------------------------------------------------------- Windows

_CTRL_BREAK_EVENT = 1
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_ERROR_INVALID_PARAMETER = 87
_WAIT_OBJECT_0 = 0x0
_WAIT_TIMEOUT = 0x102
_JOB_OBJECT_BASIC_ACCOUNTING = 1
_JOB_OBJECT_EXTENDED_LIMIT = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_STARTF_USESTDHANDLES = 0x00000100
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_KERNEL32 = None


def _kernel32():
    """kernel32 with every argument type declared once: a HANDLE passed as a C int is truncated on 64-bit Windows."""
    global _KERNEL32
    if _KERNEL32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, dword, boolean, filetime = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, ctypes.POINTER(wintypes.FILETIME)
        for name, args, result in (
                ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], handle),
                ("SetInformationJobObject", [handle, ctypes.c_int, ctypes.c_void_p, dword], boolean),
                ("QueryInformationJobObject", [handle, ctypes.c_int, ctypes.c_void_p, dword, ctypes.POINTER(dword)],
                 boolean),
                ("TerminateJobObject", [handle, wintypes.UINT], boolean),
                ("OpenProcess", [dword, boolean, dword], handle),
                ("GetProcessTimes", [handle, filetime, filetime, filetime, filetime], boolean),
                ("WaitForSingleObject", [handle, dword], dword),
                ("CloseHandle", [handle], boolean),
                ("GenerateConsoleCtrlEvent", [dword, dword], boolean),
                ("InitializeProcThreadAttributeList", [ctypes.c_void_p, dword, dword, ctypes.POINTER(ctypes.c_size_t)],
                 boolean),
                ("UpdateProcThreadAttribute", [ctypes.c_void_p, dword, ctypes.c_size_t, ctypes.c_void_p,
                                               ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p], boolean),
                ("DeleteProcThreadAttributeList", [ctypes.c_void_p], None),
                ("CreateProcessW", [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, boolean,
                                    dword, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p],
                 boolean),
                ("GetExitCodeProcess", [handle, ctypes.POINTER(dword)], boolean),
                ("TerminateProcess", [handle, wintypes.UINT], boolean)):
            function = getattr(k, name)
            function.argtypes, function.restype = args, result
        _KERNEL32 = k
    return _KERNEL32


def _win_process(pid: int):
    """(state, start token) of `pid`: gone when there is no such process or it has exited, unverifiable when this
    account may not open it, else alive with its creation time — the token a reused pid never matches."""
    k = _kernel32()
    process = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not process:
        # Only "no such process" is absence. Anything else — access denied, a kernel short of resources — is a probe
        # that failed, and a failed probe must never read as clean.
        return (GROUP_GONE, None) if ctypes.get_last_error() == _ERROR_INVALID_PARAMETER else (GROUP_UNVERIFIABLE, None)
    try:
        waited = k.WaitForSingleObject(process, 0)
        if waited == _WAIT_OBJECT_0:
            # Signalled: it exited. Its pid stays reserved while anyone holds a handle, so this is not "no such pid".
            return GROUP_GONE, None
        if waited != _WAIT_TIMEOUT:
            return GROUP_UNVERIFIABLE, None
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(process, *[ctypes.byref(t) for t in times]):
            return GROUP_ALIVE, None
        return GROUP_ALIVE, "win:%d" % ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    finally:
        k.CloseHandle(process)


if WINDOWS:  # pragma: no cover - Windows only
    class _StartupInfo(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                    ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                    ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                    ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

    class _StartupInfoEx(ctypes.Structure):
        _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", ctypes.c_void_p)]

    class _ProcessInformation(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE), ("dwProcessId", wintypes.DWORD),
                    ("dwThreadId", wintypes.DWORD)]

    class _BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOperationCount", "WriteOperationCount",
                                                         "OtherOperationCount", "ReadTransferCount",
                                                         "WriteTransferCount", "OtherTransferCount")]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    class _BasicAccounting(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]


# Every job object this process holds, by claim, and every claim whose job this process emptied and closed. Process-wide
# rather than per provider: two GenericProvider instances in one SDK host must see each other's jobs, or a reconcile
# through one could mistake the other's live job for a closed one.
_JOBS = {}
_CLOSED_JOBS = set()
_JOBS_LOCK = threading.Lock()


class _Job:
    """An unnamed job object with kill-on-close and no breakaway: every process the job starts lands in it, and when
    the last handle closes — this sidecar exiting, however it exits — Windows terminates them all. Nothing else holds
    a handle, so its lifetime is exactly this process's.

    `kill_on_close=False` is the --on-yield hook's job (kit 1.4): still no breakaway, so terminate() ends every process
    the hook started, but closing it ends nothing — a hook that answered and exited keeps what it chose to leave
    running, as its process group does on POSIX."""

    def __init__(self, kill_on_close=True):
        k = _kernel32()
        self.handle = k.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if not kill_on_close:
            return
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(self.handle, _JOB_OBJECT_EXTENDED_LIMIT, ctypes.byref(limits),
                                         ctypes.sizeof(limits)):
            error = ctypes.get_last_error()
            self.close()
            raise ctypes.WinError(error)

    def active(self) -> int:
        """How many processes are in the job right now. A closed job refuses: a NULL handle would make Windows answer
        for the CALLER's job instead, a silent wrong answer."""
        if not self.handle:
            raise OSError("the job object is closed")
        accounting = _BasicAccounting()
        if not _kernel32().QueryInformationJobObject(self.handle, _JOB_OBJECT_BASIC_ACCOUNTING,
                                                     ctypes.byref(accounting), ctypes.sizeof(accounting), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return accounting.ActiveProcesses

    def terminate(self):
        _kernel32().TerminateJobObject(self.handle, 1)

    def close(self):
        if self.handle:
            _kernel32().CloseHandle(self.handle)
            self.handle = None


class _WinChild:
    """The trampoline, as the provider uses it: the part of Popen it needs, over a process handle it owns."""

    def __init__(self, process, pid):
        self._handle, self.pid, self.returncode = process, pid, None

    def poll(self):
        if self.returncode is None and self._handle and _kernel32().WaitForSingleObject(self._handle, 0) == 0:
            code = wintypes.DWORD()
            if _kernel32().GetExitCodeProcess(self._handle, ctypes.byref(code)):
                self.returncode = code.value
        return self.returncode

    def wait(self, timeout=None):
        if self.poll() is None and self._handle:
            _kernel32().WaitForSingleObject(self._handle, 0xFFFFFFFF if timeout is None else int(timeout * 1000))
        if self.poll() is None:
            raise subprocess.TimeoutExpired("the job's trampoline", timeout)
        return self.returncode

    def kill(self):
        if self._handle:
            _kernel32().TerminateProcess(self._handle, 1)

    def close(self):
        if self._handle:
            self.poll()
            _kernel32().CloseHandle(self._handle)
            self._handle = None


def _create_in_job(argv, env, job, pipe, std_fds=(0, 1, 2)):
    """CreateProcessW with the child placed in `job` AT CREATION (PROC_THREAD_ATTRIBUTE_JOB_LIST), in a console process
    group of its own, inheriting only the release pipe and its three standard handles (PROC_THREAD_ATTRIBUTE_HANDLE_LIST).
    There is no moment at which the child exists outside the job — no window in which a sidecar that dies leaves it
    behind — and no instruction of it, or of anything it starts, runs anywhere else. subprocess cannot pass a job list,
    which is the whole reason this is not Popen.

    The --on-yield hook (kit 1.4) is started the same way with no release pipe (`pipe` None), its standard handles
    taken from `std_fds` (the read end of the request's pipe, then this sidecar's stderr twice), and `argv` the command
    line itself, a string, which is what a Windows process receives."""
    k = _kernel32()
    owned, inherited = [], []
    try:
        std = []
        for fd in std_fds:
            try:
                duplicate = os.dup(fd)  # a private copy, so this process's own handle never becomes inheritable
            except OSError:
                duplicate = os.open(os.devnull, os.O_RDWR)
            owned.append(duplicate)
            handle = msvcrt.get_osfhandle(duplicate)
            os.set_handle_inheritable(handle, True)
            std.append(handle)
        if pipe is not None:
            os.set_handle_inheritable(pipe, True)
        inherited = ([] if pipe is None else [pipe]) + std
        handles = (wintypes.HANDLE * len(inherited))(*inherited)
        size = ctypes.c_size_t(0)
        k.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
        attributes = ctypes.create_string_buffer(size.value)
        if not k.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            jobs = (wintypes.HANDLE * 1)(job.handle)
            if not k.UpdateProcThreadAttribute(attributes, 0, _PROC_THREAD_ATTRIBUTE_HANDLE_LIST, handles,
                                               ctypes.sizeof(handles), None, None) \
                    or not k.UpdateProcThreadAttribute(attributes, 0, _PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs,
                                                       ctypes.sizeof(jobs), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
            startup = _StartupInfoEx()
            startup.StartupInfo.cb = ctypes.sizeof(_StartupInfoEx)
            startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, startup.StartupInfo.hStdError = std
            startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)
            flags = _EXTENDED_STARTUPINFO_PRESENT | subprocess.CREATE_NEW_PROCESS_GROUP
            block = None
            if env is not None:
                flags |= _CREATE_UNICODE_ENVIRONMENT
                text = "".join(f"{key}={value}\0" for key, value in sorted(env.items(), key=lambda kv: kv[0].upper()))
                block = ctypes.create_unicode_buffer(text + "\0")
            command = ctypes.create_unicode_buffer(argv if isinstance(argv, str) else subprocess.list2cmdline(argv))
            info = _ProcessInformation()
            if not k.CreateProcessW(None, command, None, None, True, flags, block, None, ctypes.byref(startup),
                                    ctypes.byref(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            k.CloseHandle(info.hThread)
            return _WinChild(info.hProcess, info.dwProcessId)
        finally:
            k.DeleteProcThreadAttributeList(attributes)
    finally:
        for handle in inherited:
            try:
                os.set_handle_inheritable(handle, False)
            except OSError:
                pass
        for duplicate in owned:
            os.close(duplicate)


class _HookProcess:
    """One running --on-yield hook (kit 1.4), started without a shell and stopped WHOLE: on POSIX a session of its own,
    killed by process group; on Windows a job object of its own (no breakaway, no kill-on-close), terminated — which
    ends every process the hook started, however it started it, where killing the hook's own process would leave its
    children running. A hook that answers and exits keeps whatever it deliberately left running on both. The request
    goes in on stdin from a thread of its own, so a hook that never reads it cannot hold up the budget."""

    def __init__(self, command, env, payload: bytes, out):
        self.job = self.proc = None
        self.closed = False
        if WINDOWS:
            self._start_windows(command, env, payload, out)
            return
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, env=env, start_new_session=True)
        threading.Thread(target=self._feed, args=(self.proc.stdin.write, self.proc.stdin.close, payload),
                         name="hook-stdin", daemon=True).start()

    def _start_windows(self, command, env, payload, out):
        job = _Job(kill_on_close=False)
        devnull = None
        if not (isinstance(out, int) and out >= 0):
            devnull = out = os.open(os.devnull, os.O_RDWR)
        read_fd, write_fd = os.pipe()
        try:
            self.proc = _create_in_job(command, env, job, None, std_fds=(read_fd, out, out))
        except BaseException:
            os.close(write_fd)
            job.close()
            raise
        finally:
            os.close(read_fd)
            if devnull is not None:
                os.close(devnull)
        self.job = job
        threading.Thread(target=self._feed, args=(lambda data: os.write(write_fd, data), lambda: os.close(write_fd),
                                                  payload), name="hook-stdin", daemon=True).start()

    @staticmethod
    def _feed(write, close, payload):
        try:
            write(payload)
        except (OSError, ValueError):  # the hook exited, or closed its stdin, without reading the request
            pass
        finally:
            try:
                close()
            except (OSError, ValueError):
                pass

    def poll(self):
        return self.proc.poll()

    def kill(self):
        """Stop the hook and everything it started, if the hook itself is still running; wait briefly for it."""
        if self.closed or self.poll() is not None:
            return
        try:
            if self.job is not None:
                self.job.terminate()
            else:
                os.killpg(self.proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def close(self):
        self.closed = True
        if self.job is not None:
            self.job.close()
            self.proc.close()


class _HookRequest:
    """A yield or drain request waiting for, or running, the --on-yield hook. Ordered earliest deadline first; a request
    with no deadline — a yield request, or a drain whose deadline could not be read — after every one that has one, in
    the order they were seen. `key` is what the claim's reads list it as; `reread` is set once its hook was stopped for
    a more urgent request, so the claim is read again before it is asked again."""

    __slots__ = ("kind", "entry", "deadline", "seq", "seen", "who", "key", "reread")

    def __init__(self, kind, entry, deadline, seq, who, key=None):
        self.kind, self.entry, self.deadline, self.seq, self.who, self.key = kind, entry, deadline, seq, who, key
        self.seen = time.monotonic()
        self.reread = False

    def order(self):
        return (self.deadline is None, 0.0 if self.deadline is None else self.deadline, self.seq)

    def answer_by(self):
        """The instant its hook must have answered, on this host's monotonic clock, or None when it has no deadline."""
        if self.deadline is None:
            return None
        return self.deadline - DRAIN_RELEASE_MARGIN - YIELD_MIN_GRACE_SECONDS - YIELD_STOP_SECONDS

    def protected_until(self):
        """How long a LESS urgent hook may keep running once this request is waiting: halfway from when it was seen to
        when its own hook must answer, so its hook keeps at least half the window it had. None without a deadline."""
        by = self.answer_by()
        return None if by is None else self.seen + max(0.0, by - self.seen) / 2


# --------------------------------------------------------------------------------------------------- providers

class ReleaseWriter:
    """The write end of a launch's release pipe: one byte releases the trampoline, closing it unwritten makes the
    trampoline exit without exec. Closing is idempotent, so every path — including an exception — can close it."""

    def __init__(self, fd):
        self.fd = fd

    def release(self):
        fd, self.fd = self.fd, None
        try:
            os.write(fd, b"x")
        finally:
            os.close(fd)

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)


class Bounded:
    """Every provider call under a hard wall-clock budget (D-RC-14). A call that runs past its budget, or raises, is
    reported as ProviderUnavailable; the method is then never called again through this object, and a late return is
    discarded by the daemon thread it ran on. One Bounded per claim (or per serve loop)."""

    def __init__(self, provider):
        self.provider = provider
        self.spent = set()

    def call(self, name, budget, *args, after=None):
        """`after`, when given, runs on the provider's own thread once the method has returned or raised — however
        long after the budget ran out. It is how a resource the provider was handed (the release pipe's read end) is
        released by the one party that knows the provider has finished with it: closing it on the caller's thread at
        the budget would free the descriptor NUMBER while a late provider still holds it, and the next launch in this
        process could be handed the same number."""
        if name in self.spent:
            if after is not None:
                after()
            raise ProviderUnavailable(f"{name} already ran out of its budget or failed for this claim")
        method = getattr(self.provider, name, None)
        if method is None:
            self.spent.add(name)
            if after is not None:
                after()
            raise ProviderUnavailable(f"the provider has no {name}()")
        box = {}
        done = threading.Event()

        def work():
            try:
                box["value"] = method(*args)
            except BaseException as error:  # noqa: BLE001 — a provider's failure is a fallback, never a crash
                box["error"] = error
            finally:
                if after is not None:
                    try:
                        after()
                    except Exception:  # noqa: BLE001
                        pass
                done.set()

        threading.Thread(target=work, name=f"provider-{name}", daemon=True).start()
        if not done.wait(budget):
            self.spent.add(name)
            raise ProviderUnavailable(f"{name} ran past its {budget:.0f}s budget")
        if "error" in box:
            self.spent.add(name)
            raise ProviderUnavailable(f"{name} raised {type(box['error']).__name__}")
        return box.get("value")


def _job_end(popen):
    """(job_exit, job_signal) of a finished Popen, or (None, None) while it runs."""
    code = popen.poll()
    if code is None:
        return None, None
    return (None, -code) if code < 0 else (code, None)


class GenericProvider:
    """The reference provider: the job's container is a POSIX process group (a child that setsid()s, blocks on the
    release pipe, then execs the command with no shell). It can see whether that group is gone, and nothing else, so
    every control it offers is advisory and its receipts say `verified_clean` only when the group is gone. Its
    journal_ref is kit 1.0.0's `pgid:<n> <start>`, byte for byte, so an older sidecar on the same host still reads a
    launch this one recorded.

    On Windows the container is a job object (_Job) holding a trampoline in a console process group of its own; the
    trampoline's pid is that group's id, so the journal_ref keeps the same shape, with a `win:` start token. While this
    process runs the job object answers whether anything is left; after it exits, nothing can be.

    It deliberately has no observe_execution (kit 1.4): a process group, or a job object, says nothing about which
    device the job's work reached, so it never reports `running` and a `device_binding: enforced` resource's claim
    stays `execution: pending` under it. A provider that can see the device subclasses this and adds the method."""

    def __init__(self, provider_host_key=None, identity_kind="logical", identity_key=None, capabilities=None):
        self.host_key = provider_host_key or host_key()
        self.identity_kind = identity_kind
        self.identity_key = identity_key
        self.capabilities = dict(capabilities or {})
        self._children = {}   # claim_id -> Popen; a handle stays JSON-safe and names the claim

    # ---- the protocol

    def declare(self):
        return {"receipt_provider": PROVIDER, "enforcement": dict(ADVISORY), "capabilities": dict(self.capabilities),
                "identity_kind": self.identity_kind, "identity_key": self.identity_key,
                "provider_host_key": self.host_key}

    def preflight(self, claim):
        return {"result": "admitted"}

    def container(self, claim_id, fence, argv, env, release_fd):
        if WINDOWS:
            return self._container_windows(claim_id, fence, argv, env, release_fd)
        child = subprocess.Popen([sys.executable, "-I", "-c", TRAMPOLINE, str(release_fd)] + list(argv),
                                 pass_fds=(release_fd,), start_new_session=True, env=env)
        start = None
        for _ in range(20):
            start = process_start(child.pid)
            if start:
                break
            time.sleep(0.05)
        self._children[claim_id] = child
        return {"kind": "pgid", "claim_id": claim_id, "fence": fence, "pgid": child.pid, "start": start or "unknown"}

    def _container_windows(self, claim_id, fence, argv, env, release_fd):
        """The job object first, then the trampoline, created inside it (_create_in_job). The base interpreter, not a
        virtual environment's redirector: the trampoline needs only the standard library, and one process fewer in the
        job is one fewer to reason about."""
        job = _Job()
        interpreter = getattr(sys, "_base_executable", None) or sys.executable
        try:
            child = _create_in_job([interpreter, "-I", "-c", TRAMPOLINE_WINDOWS, str(msvcrt.get_osfhandle(release_fd))]
                                   + list(argv), env, job, msvcrt.get_osfhandle(release_fd))
        except BaseException:
            job.close()
            raise
        self._children[claim_id] = child
        with _JOBS_LOCK:
            _JOBS[claim_id] = job
            _CLOSED_JOBS.discard(claim_id)
        return {"kind": "pgid", "claim_id": claim_id, "fence": fence, "pgid": child.pid,
                "start": process_start(child.pid) or "unknown"}

    def journal_ref(self, handle):
        return f"pgid:{handle['pgid']} {handle['start']}"

    def forward_signal(self, handle, signum):
        signal_group(handle["pgid"], signum)

    def stop(self, handle, grace_seconds):
        """SIGTERM the WHOLE group, wait up to the grace for it to empty — a leader that exits on SIGTERM can leave a
        child that ignores it — then SIGKILL what is left. A grace of 0 kills at once."""
        if WINDOWS:
            return self._stop_windows(handle, grace_seconds)
        pgid, start = handle["pgid"], self._start(handle)
        child = self._children.get(handle["claim_id"])
        if grace_seconds > 0:
            signal_group(pgid, signal.SIGTERM)
            if self._wait_group(child, pgid, start, grace_seconds):
                return
            log(f"the job did not stop within {grace_seconds:.0f}s; killing its process group")
        signal_group(pgid, signal.SIGKILL)
        self._wait_group(child, pgid, start, 10)

    def _stop_windows(self, handle, grace_seconds):
        """Ctrl-Break to the job's process group, the grace for the job object to empty, then the job object
        terminated — every process in it however it was started, which is what SIGKILL to the group is on POSIX."""
        child, job = self._children.get(handle["claim_id"]), _JOBS.get(handle["claim_id"])
        if job is None:
            raise RuntimeError("this process created no job object for the claim")
        if grace_seconds > 0:
            signal_group(handle["pgid"], signal.SIGBREAK)
            if self._wait_job(child, job, grace_seconds):
                return
            log(f"the job did not stop within {grace_seconds:.0f}s; terminating its job object")
        job.terminate()
        self._wait_job(child, job, 10)

    def inspect(self, handle_or_ref):
        if isinstance(handle_or_ref, str):
            pgid, start = self._parse_ref(handle_or_ref)
            if pgid is None:
                return {"state": GROUP_UNVERIFIABLE, "job_exit": None, "job_signal": None}
            return {"state": group_state(pgid, start), "job_exit": None, "job_signal": None}
        handle = handle_or_ref
        child = self._children.get(handle["claim_id"])
        job_exit, job_signal = _job_end(child) if child is not None else (None, None)
        job = _JOBS.get(handle["claim_id"])
        state = self._job_state(job) if job is not None else group_state(handle["pgid"], self._start(handle))
        return {"state": state, "job_exit": job_exit, "job_signal": job_signal}

    def release_receipt(self, handle, execution):
        pgid, start = handle["pgid"], self._start(handle)
        child = self._children.get(handle["claim_id"])
        job = _JOBS.get(handle["claim_id"])
        if job is not None:
            return self._release_receipt_windows(handle["claim_id"], child, job)

        def alive():
            # Reap our own leader first: an exited child nobody has waited for is a zombie, and a zombie leader keeps
            # its process group present — a trampoline that saw EOF and exited would otherwise read as residue.
            if child is not None:
                child.poll()
            return group_alive(pgid, start)

        deadline = time.monotonic() + DRAIN_SECONDS
        while alive() and time.monotonic() < deadline:
            time.sleep(0.2)
        if not alive():
            return {"cleanup": "verified_clean"}
        return {"cleanup": "unknown", "detail": "the job's process group still has members after it exited"}

    def _release_receipt_windows(self, claim_id, child, job):
        """The trampoline has already given the command's leftovers the drain; whatever is still in the job after it
        this sidecar — the job object's only holder — ends. Either way the handle is then closed: nothing the job
        started outlives its claim, and a long-lived caller does not collect job objects."""
        ended = None
        if not self._wait_job(child, job, DRAIN_SECONDS):
            try:
                ended = job.active()
            except OSError:
                ended = None
            job.terminate()
            self._wait_job(child, job, 10)
        clean = self._wait_job(child, job, 0)
        with _JOBS_LOCK:  # one step for a reconcile in this process: the job is either open and readable, or recorded
            job.close()
            _JOBS.pop(claim_id, None)
            if clean:
                _CLOSED_JOBS.add(claim_id)
        if child is not None:
            child.close()
        if not clean:
            return {"cleanup": "unknown", "detail": "the job object still held processes after it was terminated"}
        if ended is not None:
            return {"cleanup": "verified_clean",
                    "detail": f"the job object ended {ended} process(es) still in it after the job exited"}
        return {"cleanup": "verified_clean"}

    def reconcile_verdict(self, entries, claim_id, fence):
        outcome, detail = journal_verdict(entries, claim_id, fence)
        if WINDOWS and outcome == "verified_clean":
            outcome, detail = self._windows_launcher_check(entries, claim_id, fence, outcome, detail)
        return outcome, detail, None

    def _windows_launcher_check(self, entries, claim_id, fence, outcome, detail):
        """A reconcile that finds the job's root gone may still be looking at a job whose launching sidecar is alive and
        holding its job object — the one window in which the root could be gone and the job not empty (the root was
        killed on its own, or is mid-termination). So while that sidecar runs, "gone" is only `unknown`; once it is
        gone, kill-on-close has emptied the job and the root's absence is the whole answer."""
        launched = next((e for e in entries if e.kind == "launched" and e.claim == claim_id and e.fence == fence), None)
        if launched is None or launched.group is None:
            return outcome, detail
        with _JOBS_LOCK:  # read the job and its closure together, never a handle the release is closing
            job = _JOBS.get(claim_id)
            state = self._job_state(job) if job is not None else None
            closed = claim_id in _CLOSED_JOBS
        if job is not None:  # launched by this process, which can simply look
            if state == GROUP_ALIVE:
                return "cleanup_failed", "the job's job object still holds processes"
            if state == GROUP_UNVERIFIABLE:
                return "unknown", "the job's job object could not be read"
            return outcome, detail
        intent = next((e for e in entries if e.kind == "intent" and e.claim == claim_id and e.fence == fence), None)
        if intent is None:
            return outcome, detail
        state, launcher_start = _win_process(intent.pid)
        if state == GROUP_GONE:
            return outcome, detail
        root_start = launched.start or ""
        if state == GROUP_ALIVE and (launcher_start or "").startswith("win:") and root_start.startswith("win:") \
                and int(launcher_start[4:]) > int(root_start[4:]):
            # That pid now names a process started after the job — a restarted serve may even be this one — so it
            # is not the launcher, which is gone, and kill-on-close has emptied its job.
            return outcome, detail
        if intent.pid == os.getpid():
            # Launched from this process: clean only on evidence that this process emptied and closed its job.
            if closed:
                return outcome, detail
            return "unknown", "this process launched the job and holds no record of having emptied its job object"
        return "unknown", ("the job's root is gone but the sidecar that launched it is still running, and only it "
                           "can see whether its job object is empty")

    def telemetry(self):
        return {"host": socket.gethostname()}, "healthy"

    # ---- helpers

    @staticmethod
    def _start(handle):
        return None if handle.get("start") in (None, "unknown") else handle["start"]

    @staticmethod
    def _parse_ref(ref):
        parts = ref.split(" ")
        if len(parts) != 2 or not parts[0].startswith("pgid:") or not parts[0][5:].isdigit():
            return None, None
        return int(parts[0][5:]), (None if parts[1] == "unknown" else parts[1])

    @staticmethod
    def _job_state(job) -> str:
        try:
            return GROUP_GONE if job.active() == 0 else GROUP_ALIVE
        except OSError:
            return GROUP_UNVERIFIABLE

    @staticmethod
    def _wait_job(child, job, seconds) -> bool:
        """Wait up to `seconds` for the trampoline to exit AND the job object to empty; True when both happened."""
        deadline = time.monotonic() + seconds
        while True:
            done = (child is None or child.poll() is not None) and GenericProvider._job_state(job) == GROUP_GONE
            if done or time.monotonic() >= deadline:
                return done
            time.sleep(0.1)

    @staticmethod
    def _wait_group(child, pgid, start, seconds) -> bool:
        """Wait up to `seconds` for the leader to exit AND the group to empty; True when both happened."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if (child is None or child.poll() is not None) and not group_alive(pgid, start):
                return True
            time.sleep(0.1)
        return (child is None or child.poll() is not None) and not group_alive(pgid, start)


def load_provider(spec: str):
    """`path/to/file.py:factory` → factory(). The file is loaded by path, not imported from sys.path, so a provider
    beside the project cannot be shadowed by a same-named module elsewhere."""
    path, sep, factory = spec.rpartition(":")
    if not sep or not path or not factory.isidentifier():
        raise Fatal("--provider must be path/to/file.py:factory")
    if not os.path.isfile(path):
        raise Fatal(f"--provider: {path} is not a file")
    # A name of its own per file, registered BEFORE the code runs: `dataclasses`, `typing.get_type_hints` and pickle
    # look a class's module up in sys.modules while the module is still executing.
    name = "postmq_claim_provider_" + hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()[:12]
    module_spec = importlib.util.spec_from_file_location(name, path)
    if module_spec is None or module_spec.loader is None:
        raise Fatal(f"--provider: {path} cannot be loaded as Python")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[name] = module
    try:
        module_spec.loader.exec_module(module)
    except Exception as error:  # noqa: BLE001
        sys.modules.pop(name, None)
        raise Fatal(f"--provider: loading {os.path.basename(path)} raised {type(error).__name__}") from None
    make = getattr(module, factory, None)
    if not callable(make):
        raise Fatal(f"--provider: {os.path.basename(path)} has no callable {factory}")
    try:
        return make()
    except Exception as error:  # noqa: BLE001
        raise Fatal(f"--provider: {factory}() raised {type(error).__name__}") from None


def declared(bounded: Bounded) -> dict:
    """The provider's declaration, checked: the receipt provider and host key every receipt names must be there."""
    try:
        decl = bounded.call("declare", BUDGET_DECLARE)
    except ProviderUnavailable as error:
        raise Fatal(f"the provider could not declare itself: {error}") from None
    if not isinstance(decl, dict) or not isinstance(decl.get("receipt_provider"), str) \
            or not isinstance(decl.get("provider_host_key"), str) or not decl["provider_host_key"]:
        raise Fatal("the provider's declare() must return receipt_provider and provider_host_key")
    return decl


# --------------------------------------------------------------------------------------------------- the holder

class Holder:
    """The sidecar's own state machine. `phase` decides what an exit does, so every way out — a return, an exception,
    a signal — leaves the claim the way §8.3 says. Everything about the job's container is the provider's; the holder
    reaches it only through `self.bounded`, so a provider that hangs or raises costs a fallback, never the claim."""

    def __init__(self, api: Api, resource_id: str, provider):
        self.api = api
        self.resource_id = resource_id
        self.provider = provider
        self.bounded = Bounded(provider)
        decl = declared(self.bounded)
        self.receipt_provider = decl["receipt_provider"]
        self.host_key = decl["provider_host_key"]
        self.gate = HostGate(resource_id)
        self.claim_id = None
        self.fence = None
        self.phase = "new"         # new | queued | granted | preflight | admitted | running | done | abandoned
        self.revocation = "advisory"
        self.interrupted = None    # the signal number that asked us to stop
        self._interrupt_noted = False
        self._pending_refusal = None  # exact safety evidence retained until the coordinator accepts its report
        self.lost = threading.Event()
        self.lost_reason = None
        self.heartbeat_started = False
        self.handle = None         # the provider's handle on the job's container, once it exists
        self.expires_mono = None   # the claim's deadline on this host's monotonic clock
        # Kit 1.4: the request members this claim was filed with, and what they make the sidecar do while it holds.
        self.claim_mode = "exclusive"
        self.members = {}
        self.yield_policy = None   # as declared on the claim; None sent nothing, and the server's default is finish
        self.on_yield = None       # the --on-yield command, already checked by claim_members()
        self.seen_requests = set()
        self.listed_requests = set()  # each request key the latest read listed, or left standing: only those are asked
        self.listed_drains = {}    # each listed drain's key -> its deadline (monotonic), kept with it while it stands
        self.newest_read = None    # the server's `now` on the newest read applied: an older one is never applied
        self.requests_lock = threading.Lock()  # the watcher and the hook runner both read the claim
        self.request_seq = 0
        self.hook_cond = threading.Condition()
        self.hook_pending = []     # _HookRequest, earliest deadline first, waiting for the hook
        self.hook_proc = None      # the _HookProcess running now
        self.drain_deadlines = []  # every drain request the claim's latest read listed, by deadline (monotonic)
        self.yield_stop = threading.Event()
        self.yield_reason = None
        self.yield_deadline = None  # the earliest drain deadline the yield stop must keep its grace inside, or None
        self.claim_row = {}        # the claim as the launch re-read it under the gate
        self.observation_closed = threading.Event()
        self.execution_lock = threading.Lock()
        self.execution_reported = None   # "running" once a positive observation has been reported

    # ---- signals

    def install_signals(self):
        forward = getattr(self.provider, "forward_signal", None)

        def handler(signum, _frame):
            if self.interrupted is None:
                self.interrupted = signum
                # A signal can interrupt buffered stderr. Only main-thread control flow may acknowledge it,
                # so it cannot reenter that writer or replace 128+signal with a diagnostic failure.
            if self.handle is not None and forward is not None:
                # Forward to the job: it is in its own session and does not see the terminal's signal. A provider
                # that cannot take a signal (a native container) is stopped by supervise() instead.
                try:
                    forward(self.handle, signum)
                except Exception:  # noqa: BLE001 — a signal handler must never raise
                    pass

        for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), handler)

    def _note_interrupt(self, grace=None):
        # Called by the main-thread control paths, never by the signal handler or a worker.
        if self.interrupted is None or self._interrupt_noted:
            return
        self._interrupt_noted = True
        suffix = f"; allowing up to {grace:g}s for the job to stop" if grace is not None else ""
        log(f"received {signal.Signals(self.interrupted).name}; stopping{suffix}")

    def _stop_requested(self):
        if self.interrupted is None:
            return False
        self._note_interrupt()
        return True

    # ---- claim

    def claim(self, ttl, wait, job, build_session):
        body = {"resource_id": self.resource_id, "mode": self.claim_mode,
                "holder_instance": f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(4)}"[:128]}
        if ttl is not None:
            body["ttl_seconds"] = ttl
        if wait is not None:
            body["max_wait_seconds"] = wait
        if job is not None:
            body["job"] = job
        if build_session:
            body["build_session_id"] = build_session
        # Rev 12's members after 1.3's, and only those the caller named: with none, this is kit 1.3's body.
        body.update(self.members)
        # One key for every retry of this request: a lost reply is answered with the claim as it now stands (§7.1),
        # so a retry can never queue or grant twice.
        key = "postmq-claim-" + secrets.token_hex(16)
        deadline = time.monotonic() + 300
        while True:
            if self._stop_requested():
                raise InterruptedError("stopped before claiming")
            try:
                status, result = self.api.call("POST", "/v1/claims", body, idempotency_key=key, budget=120,
                                               stop=self._stop_requested)
                break
            except Refused as refusal:
                if self._stop_requested():
                    raise InterruptedError("stopped after a definite claim refusal") from None
                if refusal.code == "POSTMQ_CLAIM_QUEUE_FULL" and refusal.retry_after is not None \
                        and time.monotonic() + refusal.retry_after < deadline and wait:
                    log(f"the queue is full; retrying in {refusal.retry_after:.0f}s")
                    self._pause(refusal.retry_after)
                    continue
                raise
        claim = result.get("claim") or {}
        self.claim_id = claim.get("claim_id")
        if not isinstance(self.claim_id, str) or not ULID.match(self.claim_id):
            raise Transient("the claim response carried no claim id")
        self.fence = claim.get("fence")
        self.phase = "granted" if claim.get("state") == "granted" else "queued"
        return claim, result.get("now")

    def wait_for_grant(self, claim, now):
        """Queued: re-read the claim on every wake and every 30 s, until it is granted or ends."""
        position = claim.get("position")
        log(f"queued on {self.resource_id} at position {position}; waiting for a grant (wake + {WAIT_TIMER_SECONDS}s timer)")
        if isinstance(claim.get("drain"), dict):
            # A drain waits ahead of every ordinary waiter, and asks every holder in its way to yield (§17.5).
            log(f"a drain: waiting ahead of ordinary waiters until {printable(claim['drain'].get('deadline_at'), 40)}; "
                "every holder in the way has been asked to yield by then")
        pump = WakePump(self.api).start()
        started = time.monotonic()
        next_timer = started + WAIT_TIMER_SECONDS
        stream_down = False
        try:
            while True:
                if self.interrupted is not None:
                    self._note_interrupt()
                    return None
                trigger = None
                try:
                    kind, detail = pump.events.get(timeout=max(0.05, min(1.0, next_timer - time.monotonic())))
                    if kind == "wake":
                        trigger = "wake"
                        # A burst of inbox events is one re-read.
                        while not pump.events.empty():
                            pump.events.get_nowait()
                    elif kind == "fatal" and not stream_down:
                        stream_down = True
                        log(f"{detail}; waiting on the {WAIT_TIMER_SECONDS}s timer alone")
                except queue.Empty:
                    if time.monotonic() >= next_timer:
                        trigger = "timer"
                if trigger is None:
                    continue
                next_timer = time.monotonic() + WAIT_TIMER_SECONDS
                result = self.api.get_claim(self.claim_id, stop=self._stop_requested)
                row = result.get("claim") or {}
                state = row.get("state")
                if state == "granted":
                    self.phase = "granted"
                    self.fence = row.get("fence")
                    log(f"granted with fence {self.fence} — noticed by the {trigger} after "
                        f"{time.monotonic() - started:.1f}s" + (" (drained: the way was cleared)"
                                                                if row.get("drained") is True else ""))
                    return row
                if state == "queued":
                    if row.get("position") != position:
                        position = row.get("position")
                        log(f"now at position {position}")
                    continue
                self.phase = "done"
                log(f"the claim ended while queued: {state} ({row.get('end_reason')})")
                if isinstance(row.get("drain"), dict) and state == "timed_out":
                    self._name_who_is_in_the_way()
                return None
        finally:
            pump.stop()

    def _name_who_is_in_the_way(self):
        """A drain that timed out (§17.5): the claim row says only `timed_out`, and the reason with its `blocking` list
        went to the inbox as a notice this sidecar never reads. The resource's `holders` name who is still there."""
        try:
            resource = self.api.get_resource(self.resource_id, budget=10).get("resource") or {}
        except (Transient, Refused):
            return
        holders = resource.get("holders")
        if isinstance(holders, list) and holders:
            log("the drain timed out at its deadline; still holding the resource: "
                + "; ".join(describe_holder(h) for h in holders[:MAX_REQUESTS] if isinstance(h, dict)))
        else:
            log("the drain timed out at its deadline")

    # ---- launch sequence (§8.3)

    def launch(self, argv, env):
        fence = self.fence
        # 1. the gate, bounded — and given up at once on an interrupt, which a granted claim answers by cancelling.
        stop = lambda: self.interrupted is not None  # noqa: E731
        if not self.gate.acquire(GATE_TIMEOUT_SECONDS, stop=stop):
            if stop():
                self._note_interrupt()
                self._cancel()
                return 128 + self.interrupted
            # Rev 6, C5: a gate held this long leaves the grant to expire at its admission deadline into
            # `reconciling` (§10, "granted, never admitted") — in front of the owner, never handed to the next
            # claimant on a host whose gate is stuck. A.2 refuses release_claim on a granted claim.
            self.phase = "abandoned"
            log(f"the host gate for {self.resource_id} has been held for {GATE_TIMEOUT_SECONDS}s by another launcher "
                "or reconciler; not launching. The grant is left to expire into reconciling, for the owner to see.")
            return EXIT_NOT_LAUNCHED
        try:
            # 2. re-read under the gate.
            result = self.api.get_claim(self.claim_id, stop=self._stop_requested)
            row, now = result.get("claim") or {}, result.get("now")
            self.claim_row = row
            margin = seconds_left(row, "expires_at", now)
            if row.get("state") != "granted" or row.get("fence") != fence or margin is None \
                    or margin < LAUNCH_MARGIN_SECONDS:
                self.gate.release()
                if row.get("state") == "granted":
                    self._cancel()
                else:
                    self.phase = "done"
                log(f"not launching: under the gate the claim reads {row.get('state')} with fence {row.get('fence')} "
                    f"and {margin if margin is None else round(margin)}s left")
                return EXIT_NOT_LAUNCHED
            if stop():
                self._note_interrupt()
                self.gate.release()
                self._cancel()
                return 128 + self.interrupted
            # 3. the journal.
            entries = self.gate.entries()
            prior_preflight = preflight_record(entries, self.claim_id, fence)
            if prior_preflight is not None and prior_preflight.kind == "preflight":
                self.gate.release()
                self.phase = "abandoned"
                log("not launching: a previous preflight left no completed safety result; keep the resource out of "
                    "service and reconcile it with the provider's current evidence after the claim expires")
                return EXIT_NOT_LAUNCHED
            if epoch_dead(entries, fence):
                self.gate.release()
                # A retired epoch with no provider condition can report pristine (rev6 C6). A recorded refusal
                # instead preserves its complete original evidence; retirement does not establish repair.
                verdict = {"cleanup": prior_preflight.cleanup, "health": prior_preflight.health,
                           "reason": prior_preflight.reason} if prior_preflight is not None \
                    and prior_preflight.kind == "refused" else {
                        "cleanup": "pristine", "reason": "this host's journal has retired this epoch"}
                body = None
                if prior_preflight is not None and prior_preflight.kind == "refused":
                    if prior_preflight.report is None:
                        self.phase = "abandoned"
                        log("not launching: the journal preserves a refusal but not its complete original report; "
                            "keep the resource out of service and reconcile with current provider evidence after expiry")
                        return EXIT_NOT_LAUNCHED
                    body = self._prepare_admission("refused", verdict["reason"], verdict["cleanup"],
                                                   verdict.get("health"), body=prior_preflight.report)
                try:
                    self._report_admission("refused", reason=verdict["reason"], cleanup=verdict["cleanup"],
                                           health=verdict.get("health"), body=body)
                    self.phase = "done"
                except Refused as refusal:
                    self._finish_refusal(verdict, refusal)
                log(f"not launching: this host's journal retired fence {fence} or recorded a newer one")
                return EXIT_NOT_LAUNCHED
            # 4. intent, then the provider's preflight.
            self.gate.append(f"intent {self.claim_id} {fence} {os.getpid()}")
            self.gate.append(f"preflight {self.claim_id} {fence}")
            # A crash or failed journal write after the provider starts must not become a clean cancellation.
            self.phase = "preflight"
            verdict = self._preflight(row)
            if verdict is not None:
                body = self._prepare_admission("refused", reason=verdict["reason"], cleanup=verdict["cleanup"],
                                               health=verdict.get("health"))
                self.gate.append(f"refused {self.claim_id} {fence} {verdict['cleanup']} "
                                 f"{verdict.get('health', '-')} {json.dumps(body, ensure_ascii=True, separators=(',', ':'))}")
                self.gate.append(f"retired {fence}")
                self.gate.release()
                self.phase = "granted"
                try:
                    self._report_admission("refused", reason=verdict["reason"], cleanup=verdict["cleanup"],
                                           health=verdict.get("health"), body=body)
                except Refused as refusal:
                    self._finish_refusal(verdict, refusal)
                else:
                    self.phase = "done"
                log(f"not launching: the provider refused admission ({printable(verdict['reason'], MAX_TEXT)})")
                return EXIT_NOT_LAUNCHED
            self.gate.append(f"preflight_clean {self.claim_id} {fence}")
            self.phase = "granted"
            # 5. admission.
            admitted = self._admit()
            if admitted is None:
                self.gate.append(f"retired {fence}")
                self.gate.release()
                self.phase = "done"
                return EXIT_NOT_LAUNCHED
            self.phase = "admitted"
            self._set_deadline(admitted.get("claim") or {}, admitted.get("now"))
            self._start_heartbeat()
            if stop():
                self._note_interrupt()
                # Interrupted after admission and before anything started: retire the epoch under the gate, then
                # release with the receipt that says nothing ran — a cancel is refused once a claim is admitted.
                self._release_unlaunched("interrupted before the job started")
                return 128 + self.interrupted
            # 6. the container, recorded, then the byte that lets it exec.
            read_fd, write_fd = os.pipe()
            writer = ReleaseWriter(write_fd)
            try:
                return self._create_and_release(argv, env, fence, read_fd, writer, stop)
            except BaseException:
                # Anything that escapes before the byte — a Fatal from the pre-launch renew (a revoked credential
                # answers 401), a provider failure nobody anticipated — must still give the trampoline its EOF: a
                # writer left open in a long-lived SDK caller is a container blocked forever, waiting to be told.
                writer.close()
                raise
        finally:
            if self.gate.held:
                self.gate.release()

    def _create_and_release(self, argv, env, fence, read_fd, writer, stop):
        """§8.3 step 6, under the gate: the container, its journal entry, the pre-launch renew, then the byte. None
        when the command was released; an exit status when it was not (the writer is then closed unwritten)."""
        try:
            # The read end belongs to the provider's thread from here: it is closed there, once container() has
            # returned, never here at the budget (see Bounded.call). The write end stays ours.
            self.handle = self.bounded.call("container", BUDGET_CONTAINER, self.claim_id, fence, list(argv),
                                            env, read_fd, after=lambda: os.close(read_fd))
            ref = self.bounded.call("journal_ref", BUDGET_INSPECT, self.handle)
            if not valid_journal_ref(ref):
                raise ProviderUnavailable("journal_ref returned something that is not a journal reference")
        except ProviderUnavailable as error:
            # Nothing may run: the release pipe is closed unwritten. Whatever was created is the provider's to
            # inspect; with no handle there is nothing to look at, so the receipt cannot say clean.
            writer.close()
            log(f"the job's container could not be created: {error}")
            self._release_unlaunched(f"the provider could not create the container: {error}",
                                     launched=self.handle is not None, known_clean=False)
            return EXIT_NOT_LAUNCHED
        self.gate.append(f"launched {self.claim_id} {fence} {ref}")
        # §7.5 before launch: the provider's startup may have taken most of the claim's TTL, so renew it — the
        # ownership predicate is in the renew's UPDATE, which makes it the authoritative re-read — and start the
        # command only with at least the launch margin left. Recorded first, so a reconcile can find the
        # container whichever way this goes.
        not_live = self._renew_for_launch()
        if not_live is not None and not stop():
            writer.close()
            log(f"not launching: {not_live}")
            self._wait_gone(10)
            self._release_unlaunched(f"not launched: {not_live}", launched=True)
            return EXIT_NOT_LAUNCHED
        if stop():
            self._note_interrupt()
            # The last instant an interrupt can stop the command from running at all: the trampoline is blocked
            # on the pipe, and closing it unwritten makes it exit without exec. Recorded, then released.
            writer.close()
            self._wait_gone(10)
            self._release_unlaunched("interrupted before the job started", launched=True)
            return 128 + self.interrupted
        writer.release()
        self.phase = "running"
        self.gate.release()
        log(f"launched under fence {fence} ({ref})")
        return None

    def _preflight(self, claim_row):
        """The provider's preflight: None to admit, or {reason, cleanup} to refuse. A preflight that runs past its
        budget or fails refuses admission with `pristine` — nothing was loaded (D-RC-14)."""
        try:
            answer = self.bounded.call("preflight", BUDGET_PREFLIGHT, claim_row)
        except ProviderUnavailable as error:
            return {"reason": f"preflight unavailable: {error}"[:MAX_TEXT], "cleanup": "pristine"}
        if not isinstance(answer, dict) or answer.get("result") not in ("admitted", "refused"):
            return {"reason": "preflight returned neither admitted nor refused", "cleanup": "pristine"}
        if answer["result"] == "admitted":
            return None
        cleanup = answer.get("cleanup") if answer.get("cleanup") in ("pristine", "residue") else "pristine"
        reason = answer.get("reason") if isinstance(answer.get("reason"), str) and answer["reason"] else "refused"
        verdict = {"reason": reason[:MAX_TEXT], "cleanup": cleanup}
        if answer.get("health") in HEALTH_VALUES:
            # The coordinator applies a refusal's health before it dispatches the next claimant: a provider that
            # refuses because the device is unhealthy must not have the resource handed straight to someone else.
            verdict["health"] = answer["health"]
        return verdict

    def _admit(self):
        """report_admission(admitted). A refusal is re-read before it is believed: a retry after a lost reply meets
        CLAIM_NOT_GRANTED for the admission that DID land, and treating that as a refusal would strand an admitted
        claim with no job and no heartbeat."""
        try:
            return self._report_admission("admitted")
        except Refused as refusal:
            if refusal.code == "POSTMQ_SCOPE_INSUFFICIENT":
                log("report_admission was refused: this credential's AI account is not in the resource's adapter "
                    "set (the owner adds it from the dashboard), or it lacks manage_resources")
            result = self.api.get_claim(self.claim_id)
            row = result.get("claim") or {}
            if row.get("state") == "admitted" and row.get("fence") == self.fence:
                return result
            log(f"admission refused ({refusal.code}); the claim reads {row.get('state')} — not launching")
            return None

    def _prepare_admission(self, result, reason=None, cleanup="pristine", health=None, body=None):
        if body is None:
            body = {"fence": self.fence, "result": result, "cleanup": cleanup, "provider": self.receipt_provider,
                    "provider_host_key": self.host_key, "observed_at": utc_now()}
            if reason:
                body["reason"] = reason[:MAX_TEXT]
            if health:
                body["health"] = health
        else:
            body = dict(body)  # Reuse the stored observation and provider identity; do not fabricate a fresh reading.
        # Retry any explicit health observation, even healthy, so a receipt-free cancel cannot discard it.
        # Pristine with no health retains the existing cancellation path if its report cannot be delivered.
        if result == "refused" and (cleanup != "pristine" or health is not None):
            self._pending_refusal = body
        return body

    def _report_admission(self, result, reason=None, cleanup="pristine", health=None, body=None):
        body = body if body is not None else self._prepare_admission(result, reason, cleanup, health)
        self._note_interrupt()
        # A negative report is not omitted on stop. Exit recovery preserves non-pristine/health observations;
        # an unlaunched pristine refusal without health can instead fall back to receipt-free cancellation.
        options = {"stop": self._stop_requested} if result == "admitted" else {}
        # A matching-fence ended report records a late receipt. After a definitive refusal, reread instead of
        # retaining the body for another exit replay: a lost reply may already have committed this evidence.
        try:
            answer = self.api.call("POST", f"/v1/claims/{self.claim_id}/admission", body, **options)[1]
        except Refused:
            if self._pending_refusal is body:
                self._pending_refusal = None
            raise
        if self._pending_refusal is body:
            self._pending_refusal = None
        return answer

    def _set_deadline(self, row, now):
        left = seconds_left(row, "expires_at", now)
        if left is not None:
            self.expires_mono = time.monotonic() + left

    def _start_heartbeat(self):
        """Start renewing at admission, not at launch: the provider's container() and journal_ref() may together take
        longer than a short TTL, and an admitted claim nobody renews expires under a job that has not started yet."""
        if not self.heartbeat_started:
            self.heartbeat_started = True
            threading.Thread(target=self._guarded, args=(self.heartbeat,), daemon=True).start()

    def _renew_for_launch(self):
        """§7.5's re-read before launch, as a renew: its ownership predicate (admitted, this fence, not expired) is in
        the UPDATE, so a success is authoritative, and it returns the new deadline from the server's clock. None to
        launch; otherwise why not. A 429 is waited out for exactly Retry-After while the deadline allows; nothing else
        is retried — a launch is the one moment a stale answer must not be acted on."""
        while True:
            if self.interrupted is not None:
                return "interrupted"  # launch() then takes its interrupted-before-launch path
            if self.lost.is_set():
                return f"the claim was lost during startup ({self.lost_reason})"
            try:
                _, result = self.api.request("POST", f"/v1/claims/{self.claim_id}/renew", {"fence": self.fence})
            except Refused as refusal:
                if refusal.code != "POSTMQ_CLAIM_RATE_LIMITED":
                    return f"the claim could not be renewed before launch ({refusal.code})"
                wait = refusal.retry_after if refusal.retry_after is not None else TRANSPORT_RETRY_SECONDS
            except Transient as error:
                wait = error.retry_after if error.retry_after is not None else TRANSPORT_RETRY_SECONDS
            else:
                self._set_deadline(result, result.get("now"))
                margin = seconds_left(result, "expires_at", result.get("now"))
                if margin is None or margin < LAUNCH_MARGIN_SECONDS:
                    return (f"the renewed claim has {margin if margin is None else round(margin)}s left, under the "
                            f"{LAUNCH_MARGIN_SECONDS}s launch margin")
                if self.lost.is_set():
                    # The startup heartbeat saw the claim end while this renew's answer was in flight: a loss is
                    # sticky, and a claim already known lost is never launched on a late success.
                    return f"the claim was lost during startup ({self.lost_reason})"
                return None
            # A renew that lands resets the deadline to now + TTL, so the only question is whether the claim is still
            # alive when the retry would be sent.
            left = None if self.expires_mono is None else self.expires_mono - time.monotonic()
            if left is None or wait >= left:
                return "the claim's deadline passes before a renew could be retried"
            if self._pause(wait):
                return "interrupted" if self.interrupted is not None else \
                    f"the claim was lost during startup ({self.lost_reason})"

    def _pause(self, seconds):
        """Wait up to `seconds`, returning True as soon as the claim is lost or a signal asks us to stop: a launch
        waiting out a Retry-After must not hold the gate and an admitted claim past an interrupt."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.interrupted is not None or self.lost.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
                return True
        return self.interrupted is not None or self.lost.is_set()

    # ---- while it runs

    def heartbeat(self):
        """Renew at a third of the remaining TTL; after a refusal wait exactly Retry-After; give up — and treat the
        claim as lost — only when the server says so or the deadline passes on this host's monotonic clock."""
        while self.phase in LIVE_PHASES and not self.lost.is_set():
            left = (self.expires_mono - time.monotonic()) if self.expires_mono else 30
            if left <= 0:
                self._lose("the claim's deadline passed without a successful renew")
                return
            if self.lost.wait(max(1.0, left / 3)):
                return
            if self.phase not in LIVE_PHASES:
                return
            while self.phase in LIVE_PHASES and not self.lost.is_set():
                try:
                    _, result = self.api.request("POST", f"/v1/claims/{self.claim_id}/renew", {"fence": self.fence})
                    self._set_deadline(result, result.get("now"))
                    break
                except Refused as refusal:
                    if refusal.code in ("POSTMQ_CLAIM_EXPIRED", "POSTMQ_CLAIM_FENCE_STALE", "POSTMQ_CLAIM_NOT_HELD",
                                        "POSTMQ_CLAIM_NOT_FOUND", "POSTMQ_CLAIM_NOT_ADMITTED"):
                        self._lose(f"renew refused: {refusal.code}")
                        return
                    wait = refusal.retry_after if refusal.retry_after is not None else TRANSPORT_RETRY_SECONDS
                except Transient as error:
                    wait = error.retry_after if error.retry_after is not None else TRANSPORT_RETRY_SECONDS
                left = None if self.expires_mono is None else self.expires_mono - time.monotonic()
                if left is not None and wait >= left:
                    # Retry-After outlasts the claim: never retry early, and never let the wait carry the job past
                    # its deadline either. Wait to the deadline, then the claim is lost.
                    if self.lost.wait(max(0.0, left)):
                        return
                    self._lose("the claim's deadline passed while a renew waited out its Retry-After")
                    return
                if self.lost.wait(wait):
                    return

    def watch_claim(self, pump: WakePump):
        """While the job runs, re-read the claim on every wake — a revocation, a yield request and a drain request all
        reach the inbox before the next renew. Under a policy that can yield it also re-reads every WAIT_TIMER_SECONDS:
        the agent shares this inbox and may lease the notice first (§7.7), and a yield that waits for some unrelated
        wake is no yield. With no yielding policy the timer stays off, so a kit 1.3 invocation makes kit 1.3's calls."""
        timer = WAIT_TIMER_SECONDS if self.yield_policy in YIELDING_POLICIES else None
        next_timer = None if timer is None else time.monotonic() + timer
        while self.phase == "running" and not self.lost.is_set():
            trigger = None
            try:
                kind, detail = pump.events.get(timeout=1.0)
                if kind == "wake":
                    trigger = "wake"
                elif kind == "fatal":
                    # The stream is gone for good (a scope it lacks, a stream the server closed). Say what is left.
                    log(f"{detail}; " + (f"yield and drain requests are read on the {timer:.0f}s timer alone"
                                         if timer is not None else "a revocation is seen at the next renew"))
            except queue.Empty:
                pass
            if trigger is None and next_timer is not None and time.monotonic() >= next_timer:
                trigger = "timer"
            if trigger is None or self.phase != "running":
                continue
            if next_timer is not None:
                next_timer = time.monotonic() + timer
            self._read_claim()

    def _read_claim(self, budget=10.0):
        """Re-read the claim: one no longer ours is lost, and its yield and drain requests are noticed. False when it
        could not be read or is no longer ours. Called by the watcher, and by the hook runner before it asks a hook
        again (_fresh_read)."""
        try:
            result = self.api.get_claim(self.claim_id, budget=budget)
        except (Transient, Refused):
            return False
        row = result.get("claim") or {}
        if row.get("state") != "admitted" or row.get("fence") != self.fence:
            self._lose(f"the claim now reads {row.get('state')} ({row.get('end_reason')})")
            return False
        try:
            self._notice_requests(row, result.get("now"))
        except Exception as error:  # noqa: BLE001 — a request this sidecar cannot read must never cost the claim
            log(f"could not read the claim's yield or drain requests ({type(error).__name__}); the job runs on")
        return True

    def _notice_requests(self, row, now):
        """Each NEW entry in the claim's `drain_requests` and `yield_requests` (§17.8), noticed once and answered
        earliest deadline first (_HookRequest). The server gives an entry no id, so an entry is what it carries: one request read
        on ten passes is one request, and a second drain from the same requester with another deadline is a new one.
        Every drain the read lists, new or not, is also a deadline a yield stop's grace must end inside, and every entry
        it lists is one a hook may still be asked about: a request this read no longer lists was withdrawn, served or
        timed out, and its hook is not asked (run_hooks).

        Two reads can disagree without either being wrong. The watcher and the hook runner read the claim on their own
        threads, and the lock orders their APPLYING, not their reading: a read the server answered before a withdrawal
        can land after one it answered since. So a read whose server `now` is older than the newest one applied is
        dropped whole, and once one with a `now` has been applied, so is one without. The order is the server's clock:
        a replica whose clock lagged another's would have its answers dropped for as long as the lag.

        And absence means withdrawn only where the list was complete: the server shows at most MAX_REQUESTS of each,
        out of the first REQUEST_WINDOW queued claims, so when a list may have been cut a request it leaves out is
        unknown, and keeps the standing the previous read gave it — a drain only until its deadline, past which the
        server has timed it out."""
        stamp = parse_time(now)
        with self.requests_lock:
            if self.newest_read is not None and (stamp is None or stamp < self.newest_read):
                return
            if stamp is not None:
                self.newest_read = stamp
            depth = row.get("queue_depth")
            fresh, drains, listed = [], {}, set()
            for kind, entries in (("drain", row.get("drain_requests")), ("yield", row.get("yield_requests"))):
                complete = isinstance(entries, list) and len(entries) < MAX_REQUESTS \
                    and (kind == "drain" or (_whole(depth) and depth < REQUEST_WINDOW))
                for entry in (entries[:MAX_REQUESTS] if isinstance(entries, list) else []):
                    if not isinstance(entry, dict):
                        continue
                    deadline = None
                    key = kind + ":" + json.dumps(entry, sort_keys=True)
                    if kind == "drain":
                        left = seconds_left(entry, "deadline_at", now)
                        if left is not None:
                            deadline = time.monotonic() + left
                            drains[key] = deadline
                    listed.add(key)
                    if key in self.seen_requests:
                        continue
                    self.seen_requests.add(key)
                    self.request_seq += 1
                    fresh.append(_HookRequest(kind, entry, deadline, self.request_seq, self._requester(kind, entry),
                                              key))
                if complete:
                    continue
                for key in self.listed_requests:
                    if not key.startswith(kind + ":") or key in listed:
                        continue
                    deadline = self.listed_drains.get(key)
                    if deadline is not None and deadline <= time.monotonic():
                        continue
                    listed.add(key)
                    if deadline is not None:
                        drains[key] = deadline
            self.listed_drains = drains
            self.drain_deadlines = list(drains.values())
            self.listed_requests = listed
            fresh.sort(key=_HookRequest.order)
            hooked = [request for request in fresh if self._answer_request(request)]
            if hooked:
                with self.hook_cond:
                    self.hook_pending.extend(hooked)
                    self.hook_pending.sort(key=_HookRequest.order)
                    self.hook_cond.notify_all()

    @staticmethod
    def _requester(kind, entry):
        name = entry.get("requested_by_friendly_name") if kind == "drain" else entry.get("holder_friendly_name")
        return printable(name, 128) or "another account"

    def _answer_request(self, request):
        """§17.5: the declared policy decides, and nothing else. finish and none run on; yield and cancel stop the job
        (or let the hook decide); checkpoint always asks the hook, because only it can checkpoint the job. True when the
        hook is to be asked."""
        kind, entry, who = request.kind, request.entry, request.who
        if kind == "drain":
            left = None if request.deadline is None else request.deadline - time.monotonic()
            what = (f"a drain request from {who}, deadline {printable(entry.get('deadline_at'), 40)}"
                    + ("" if left is None else f" ({max(0, round(left))}s from now)")
                    + (f", reason: {printable(entry.get('reason'), 200)}" if entry.get("reason") else ""))
        else:
            what = (f"a yield request: {who} is waiting ({printable(entry.get('mode'), 16)} "
                    f"x{printable(entry.get('quantity'), 16)}) since {printable(entry.get('waiting_since'), 40)}")
        policy = self.yield_policy or "finish"
        if policy not in YIELDING_POLICIES:
            log(f"{what}; this claim declared yield_policy {policy}, so the job runs to its own end")
            return False
        if self.on_yield is not None:
            log(f"{what}; yield_policy {policy}: asking the --on-yield hook")
            return True
        # yield or cancel, no hook: the policy this holder declared is its own authority to stop its job (§17.5).
        log(f"{what}; yield_policy {policy}: stopping the job to make way")
        self._yield_now(f"{kind} request from {who}", request.deadline)
        return False

    def _yield_now(self, reason, deadline):
        """Ask supervise() to stop the job and release it. Only ever under a yielding policy — checked here as well as
        by every caller, so no path can preempt a job its holder promised to finish. The stop's grace is kept inside the
        earliest drain deadline in play — this request's, and every drain the claim's latest read lists — which is what
        `cancel` promises (§17.5). supervise() reads it as the stop begins (_yield_grace)."""
        if self.yield_policy not in YIELDING_POLICIES:
            return
        deadlines = [d for d in [deadline, self.yield_deadline, *self.drain_deadlines] if d is not None]
        self.yield_deadline = min(deadlines) if deadlines else None
        if not self.yield_stop.is_set():
            self.yield_reason = reason
            self.yield_stop.set()

    def _yield_grace(self):
        """The yield stop's grace, read as the stop begins: STOP_GRACE_SECONDS, cut so that it ends DRAIN_RELEASE_MARGIN
        inside the earliest drain deadline in play, and never below YIELD_MIN_GRACE_SECONDS. In play means the one
        _yield_now kept AND every drain the claim's latest read lists, because a read can land between a hook's exit 0
        and the stop, and _yield_now is not called again for it."""
        deadlines = [d for d in [self.yield_deadline, *self.drain_deadlines] if d is not None]
        if not deadlines:
            return STOP_GRACE_SECONDS
        return max(YIELD_MIN_GRACE_SECONDS,
                   min(STOP_GRACE_SECONDS, min(deadlines) - time.monotonic() - DRAIN_RELEASE_MARGIN))

    def _hooks_live(self):
        return self.phase == "running" and not self.lost.is_set() and not self.yield_stop.is_set()

    def _fresh_read(self):
        """The hook runner's re-read of the claim, waited for FRESH_READ_SECONDS at most: no hook runs while it waits,
        and a more urgent request that arrives meanwhile must not find its window spent. The read runs on a thread of
        its own, because a budget bounds only the retries and a single request may take REQUEST_TIMEOUT_SECONDS; one
        that answers late is still applied when it lands, and if a newer read landed first it is dropped
        (_notice_requests). True when it was read within the bound."""
        done, outcome = threading.Event(), []

        def read():
            try:
                outcome.append(self._read_claim(budget=FRESH_READ_SECONDS))
            except Exception:  # noqa: BLE001 — a read this runner cannot make must not stop every later hook
                outcome.append(False)
            finally:
                done.set()
        threading.Thread(target=read, name="postmq-claim-reread", daemon=True).start()
        return done.wait(FRESH_READ_SECONDS) and bool(outcome and outcome[0])

    def run_hooks(self):
        """--on-yield, one request at a time and earliest deadline first, on its own thread so renewals, a lost claim and
        the job's own end are still watched while a hook checkpoints. Exit 0 yields: the job is stopped and released.
        Any other status — or a hook that cannot start, or one still running at its budget (stopped) — leaves the job
        running: the holder is then named if a drain times out, and nobody is preempted. A hook stopped so that a more
        urgent request can be answered did not answer, so its request waits to be asked again — but only if it still
        stands. A request is asked only while the claim's latest read lists it, and one that waited out another hook
        because its own was stopped is read for afresh first: a drain withdrawn or a waiter served meanwhile must not
        have the job stopped for it by a hook that exits 0. For the same reason an exit 0 is acted on only while the
        latest read still lists its request: one withdrawn while its hook ran is answered, and the job runs on."""
        while self._hooks_live():
            with self.hook_cond:
                if not self.hook_pending:
                    self.hook_cond.wait(0.5)
                    continue
                request = self.hook_pending.pop(0)
            if request.reread:
                # Its hook was stopped, and it has waited since: read the claim before asking again. A failed or slow
                # read leaves the latest one to decide, and anything more urgent it finds is asked first.
                request.reread = False
                if not self._fresh_read() and self._hooks_live():
                    log(f"could not read the claim again within {FRESH_READ_SECONDS:.0f}s before asking the --on-yield "
                        f"hook about the {request.kind} request from {request.who} a second time; asking on the "
                        "claim's latest read")
                with self.hook_cond:
                    self.hook_pending.append(request)
                    self.hook_pending.sort(key=_HookRequest.order)
                continue
            if request.key is not None and request.key not in self.listed_requests:
                log(f"the {request.kind} request from {request.who} is no longer on the claim; the --on-yield hook is "
                    "not asked about it")
                continue
            code, budget, urgent = self._run_hook(request)
            if code == 0 and request.key is not None and request.key not in self.listed_requests:
                # Withdrawn, served or timed out while its hook ran: the yes answers a request that no longer stands.
                log(f"the --on-yield hook yielded to the {request.kind} request from {request.who}, but the claim no "
                    "longer lists it; the job keeps running")
            elif code == 0:
                self._yield_now(f"the --on-yield hook yielded to the {request.kind} request from {request.who}",
                                request.deadline)
            elif not self._hooks_live():
                return
            elif urgent is not None:
                log(f"stopped the --on-yield hook for the {request.kind} request from {request.who} to answer the more "
                    f"urgent {urgent.kind} request from {urgent.who}; it is asked again afterwards if the job still runs "
                    "and the claim still lists it")
                request.reread = True
                with self.hook_cond:
                    self.hook_pending.append(request)
                    self.hook_pending.sort(key=_HookRequest.order)
            elif code is None:
                log(f"the --on-yield hook did not answer the {request.kind} request from {request.who} within "
                    f"{budget:.0f}s; the job keeps running")
            else:
                log(f"the --on-yield hook exited {code}: not yielding to the {request.kind} request from {request.who}; "
                    "the job keeps running")

    def _hook_bound(self, running, stop_at, now):
        """When the hook answering `running` must stop: its own budget's end, or sooner, the point a WAITING request more
        urgent than it is protected until (_HookRequest.protected_until) — or at once, for one already inside its margin
        (its hook must answer within HOOK_MIN_SECONDS): there is no half of its window left to wait out, and its hook
        then gets the HOOK_MIN_SECONDS floor, which could still answer. A drain with that floor or less left stops
        nothing: its hook could not answer before the deadline, and the hook it would stop must start again from
        nothing. Nor does a request the claim's latest read no longer lists. Returns (instant, the request that set it
        or None)."""
        bound, by = stop_at, None
        with self.hook_cond:
            waiting = list(self.hook_pending)
        listed = self.listed_requests
        for other in waiting:
            if other.deadline is None or other.order() >= running.order() or other.deadline <= now + HOOK_MIN_SECONDS:
                continue
            if other.key is not None and other.key not in listed:
                continue
            until = now if other.answer_by() <= now + HOOK_MIN_SECONDS else other.protected_until()
            if until < bound:
                bound, by = until, other
        return bound, by

    def _run_hook(self, request):
        """(exit status or None, the budget it started with, the more urgent _HookRequest it was stopped for or None).
        The request goes in as JSON on stdin; the hook's output goes to this sidecar's stderr, never the job's stdout.
        It is looked at every HOOK_POLL_SECONDS: an exit is its answer; the claim ending, its budget running out, or a
        more urgent request reaching the point it is protected until each stop it whole (_HookProcess)."""
        start = time.monotonic()
        answer_by = request.answer_by()
        stop_at = start + HOOK_BUDGET_SECONDS if answer_by is None else max(start + HOOK_MIN_SECONDS, answer_by)
        budget = stop_at - start
        policy = self.yield_policy
        payload = {"kind": request.kind, "claim_id": self.claim_id, "fence": self.fence,
                   "resource_id": self.resource_id, "yield_policy": policy, "request": request.entry}
        env = dict(os.environ)
        env.update({"POSTMQ_CLAIM_ID": self.claim_id, "POSTMQ_CLAIM_FENCE": str(self.fence),
                    "POSTMQ_RESOURCE_ID": self.resource_id, "POSTMQ_YIELD_KIND": request.kind,
                    "POSTMQ_YIELD_POLICY": policy, "POSTMQ_YIELD_REQUESTER": request.who,
                    "POSTMQ_HOOK_SECONDS": str(max(1, int(budget)))})
        if request.kind == "drain":
            env["POSTMQ_DRAIN_DEADLINE"] = printable(request.entry.get("deadline_at"), 40)
            if request.deadline is not None:
                env["POSTMQ_DRAIN_SECONDS_LEFT"] = str(max(0, int(request.deadline - time.monotonic())))
        if isinstance(self.handle, dict) and _whole(self.handle.get("pgid")):
            env["POSTMQ_JOB_PGID"] = str(self.handle["pgid"])
        try:
            out = sys.stderr.fileno()
        except (AttributeError, OSError, ValueError):
            out = subprocess.DEVNULL
        try:
            hook = _HookProcess(hook_command(self.on_yield), env, json.dumps(payload).encode("utf-8"), out)
        except (OSError, ValueError, Fatal) as error:
            log(f"the --on-yield hook could not be started ({type(error).__name__})")
            return None, budget, None
        self.hook_proc = hook
        try:
            while True:
                code = hook.poll()
                if code is not None:
                    return code, budget, None
                now = time.monotonic()
                bound, urgent = self._hook_bound(request, stop_at, now)
                if self.lost.is_set() or self.phase != "running" or now >= bound:
                    hook.kill()
                    # It may have answered in the instant before it was stopped; an exit 0 is still its answer.
                    return (0, budget, None) if hook.poll() == 0 else (None, budget, urgent)
                time.sleep(min(HOOK_POLL_SECONDS, max(0.0, bound - now)))
        finally:
            self.hook_proc = None
            hook.close()

    def _kill_hook(self):
        hook = self.hook_proc
        if hook is not None:
            hook.kill()

    # ---- the silicon receipt (§17.7)

    def observe(self):
        """Ask the provider whether it has SEEN the job on the granted device, every OBSERVE_POLL_SECONDS while it says
        no, inside one BUDGET_OBSERVE window, and report `running` on the first positive answer. Nothing else ever
        reports running: a job that was started is launch intent, which the admission already said."""
        if getattr(self.provider, "observe_execution", None) is None:
            return
        window_end = time.monotonic() + BUDGET_OBSERVE
        while not self.observation_closed.is_set():
            left = window_end - time.monotonic()
            if left <= 0:
                log(f"the provider did not observe the job on the device within {BUDGET_OBSERVE:.0f}s; running is not "
                    "reported")
                return
            try:
                answer = self.bounded.call("observe_execution", left, self.handle, dict(self.claim_row))
            except ProviderUnavailable as error:
                log(f"observe_execution unavailable ({error}); running is not reported")
                return
            observed, device_key = observation(answer)
            if observed:
                self._report_running(device_key, window_end)
                return
            if self.observation_closed.wait(OBSERVE_POLL_SECONDS):
                return

    def _report_running(self, device_key, window_end):
        """Report `running` for an observation just made, retrying a transient failure — a dropped connection, a 5xx, a
        rate limit — after Retry-After or a back-off of 1, 2, 4… seconds up to TRANSPORT_RETRY_SECONDS, for as long as
        the observation window is open and the job runs. Every retry carries the instant of the observation, not of the
        retry. Safe to repeat: a repeated report is one more receipt, and claim.execution_observed is written once."""
        observed_at = utc_now()
        attempt = 0
        while True:
            result = self._report_execution("running", device_key=device_key, observed_at=observed_at, retry=True)
            if not isinstance(result, Transient):
                return
            wait = result.retry_after if result.retry_after is not None \
                else min(TRANSPORT_RETRY_SECONDS, float(2 ** attempt))
            if time.monotonic() + wait >= window_end:
                log(f"the running report did not complete ({result}) and the observation window closes before a retry; "
                    "running is not reported")
                return
            attempt += 1
            log(f"the running report did not complete ({result}); retrying in {wait:.0f}s")
            if self.observation_closed.wait(wait):
                return

    def _report_execution(self, execution, device_key=None, observed_at=None, retry=False):
        """POST /v1/claims/{id}/execution (§21.14A). Under one lock, so an end report waits for an in-flight `running`
        and the server sees them in order; and `running` is refused here once the observation is closed — the job has
        ended, and a running report after its end would be a claim about silicon nobody saw. Never raises: a report
        that fails must not cost the job its release. With `retry`, one attempt, and a transient failure is RETURNED
        (the Transient) for _report_running to retry outside the lock, where the job's end can interrupt the wait."""
        with self.execution_lock:
            if execution == "running" and (self.observation_closed.is_set() or self.execution_reported):
                return False
            body = {"fence": self.fence, "execution": execution, "provider": self.receipt_provider,
                    "provider_host_key": self.host_key, "observed_at": observed_at or utc_now()}
            if device_key:
                body["device_key"] = device_key
            try:
                # Safe to retry: a repeated report is one more receipt, and claim.execution_observed is written once.
                self.api.call("POST", f"/v1/claims/{self.claim_id}/execution", body, budget=0 if retry else 30)
            except Transient as error:
                if retry:
                    return error
                log(f"the {execution} report was not accepted ({error})")
                return False
            except (Refused, Fatal) as error:
                log(f"the {execution} report was not accepted ({error.code if isinstance(error, Refused) else error})")
                return False
            if execution == "running":
                self.execution_reported = "running"
                log("reported running: the provider observed the job on the granted device"
                    + (f" ({printable(device_key, 64)})" if device_key else ""))
            return True

    def _guarded(self, target, *args):
        """A thread's uncaught exception would print a traceback that can quote response data; name its type only,
        and treat the claim as lost, since a dead heartbeat is a claim nobody is keeping alive."""
        try:
            target(*args)
        except Exception as error:  # noqa: BLE001
            log(f"the {target.__name__} thread stopped on an unexpected {type(error).__name__}")
            self._lose(f"the {target.__name__} thread stopped")

    @staticmethod
    def _quietly(target):
        """A helper thread whose failure costs only what it was doing — a hook not run, an observation not reported —
        never the claim: name the exception's type, and stop."""
        try:
            target()
        except Exception as error:  # noqa: BLE001
            log(f"the {target.__name__} thread stopped on an unexpected {type(error).__name__}")

    def _lose(self, reason):
        if not self.lost.is_set():
            self.lost_reason = reason
            self.lost.set()

    def _inspect(self):
        """The provider's view of the job: (state, returncode or None). A provider that cannot answer is
        `unverifiable` with no exit — never read as gone."""
        try:
            seen = self.bounded.call("inspect", BUDGET_INSPECT, self.handle)
        except ProviderUnavailable:
            return GROUP_UNVERIFIABLE, None
        if not isinstance(seen, dict):
            return GROUP_UNVERIFIABLE, None
        state = seen.get("state") if seen.get("state") in (GROUP_GONE, GROUP_ALIVE, GROUP_UNVERIFIABLE) \
            else GROUP_UNVERIFIABLE
        if isinstance(seen.get("job_exit"), int):
            return state, seen["job_exit"]
        if isinstance(seen.get("job_signal"), int):
            return state, -seen["job_signal"]
        return state, None

    def _wait_gone(self, seconds):
        """Wait up to `seconds` for the job to have ended AND its container to be empty; True when both happened."""
        deadline = time.monotonic() + seconds
        while True:
            state, code = self._inspect()
            if code is not None and state == GROUP_GONE:
                return True
            if time.monotonic() >= deadline or "inspect" in self.bounded.spent:
                return False
            time.sleep(INSPECT_POLL_SECONDS)

    def supervise(self):
        """Run the job to its end, a lost claim, or an interruption; release with a receipt; return the exit code."""
        pump = WakePump(self.api).start()
        self._start_heartbeat()  # a no-op when admission already started it, which it always does on this path
        threading.Thread(target=self._guarded, args=(self.watch_claim, pump), daemon=True).start()
        if self.on_yield is not None:
            threading.Thread(target=self._quietly, args=(self.run_hooks,), daemon=True).start()
        if getattr(self.provider, "observe_execution", None) is not None:
            threading.Thread(target=self._quietly, args=(self.observe,), daemon=True).start()
        try:
            # Why the run ended (the exit status) and whether WE stopped the job (the receipt's `execution`) are two
            # facts: a job left to finish under `revocation: unavailable` completed, though its claim was lost.
            stopped_by, aborted, returncode, unstoppable = None, False, None, False
            while True:
                _, returncode = self._inspect()
                if returncode is not None:
                    break
                if "inspect" in self.bounded.spent:
                    # The provider can no longer say whether the job ended: stop it, and release what we know.
                    stopped_by, aborted = "lost", True
                    self._lose("the provider stopped answering inspect")
                    unstoppable = not self._stop(STOP_GRACE_SECONDS)
                    break
                if self.lost.is_set() and stopped_by is None:
                    stopped_by = "lost"
                    log(f"the claim was lost while the job ran: {self.lost_reason}")
                    if self.revocation == "unavailable":
                        log("the resource declares revocation: unavailable, so the job runs to its own end")
                    else:
                        aborted = True
                        unstoppable = not self._stop(STOP_GRACE_SECONDS)
                        _, returncode = self._inspect()
                        break
                if self.yield_stop.is_set() and stopped_by is None and self.yield_policy in YIELDING_POLICIES:
                    # Asked to make way, and this claim's own yield policy allows it (§17.5): stop OUR job, release.
                    stopped_by, aborted = "yielded", True
                    grace = self._yield_grace()
                    log(f"stopping the job to make way ({self.yield_reason}), with {grace:.0f}s of grace")
                    unstoppable = not self._stop(grace)
                    _, returncode = self._inspect()
                    break
                if self.interrupted is not None and stopped_by is None:
                    break
                # The deadline, watched here as well as by the heartbeat: a renew request can block for its whole
                # timeout, and the job must not outlive its claim by that long.
                if stopped_by is None and self.expires_mono is not None and time.monotonic() >= self.expires_mono:
                    self._lose("the claim's deadline passed without a successful renew")
                time.sleep(INSPECT_POLL_SECONDS)
            if self.interrupted is not None and stopped_by is None:
                # A provider that takes signals already got it from the handler, and the job may have died of it
                # before this loop looked — but a child that ignores it can still be in the container, so the job
                # is given the grace and then stopped either way.
                stopped_by, aborted = "interrupted", True
                self._note_interrupt(STOP_GRACE_SECONDS)
                if getattr(self.provider, "forward_signal", None) is not None and self._wait_gone(STOP_GRACE_SECONDS):
                    pass
                else:
                    unstoppable = not self._stop(0 if getattr(self.provider, "forward_signal", None) is not None
                                                 else STOP_GRACE_SECONDS)
                _, returncode = self._inspect()
            self.phase = "done" if self.phase == "running" else self.phase
            return self._release(returncode, stopped_by, aborted, unstoppable)
        finally:
            self.lost.set()  # stops the heartbeat, the watcher and the hook runner
            self.observation_closed.set()
            pump.stop()
            self._kill_hook()

    def _stop(self, grace) -> bool:
        """The provider's stop, under its budget (grace + BUDGET_STOP_EXTRA). False when it could not be stopped in
        time — the release then says `unknown`, and a reconcile reads the container from its journal_ref later."""
        try:
            self.bounded.call("stop", grace + BUDGET_STOP_EXTRA, self.handle, grace)
            return True
        except ProviderUnavailable as error:
            log(f"the provider could not stop the job: {error}")
            return False

    def _release(self, returncode, stopped_by, aborted, unstoppable=False):
        execution = "aborted" if aborted else ("completed" if returncode == 0 else "failed")
        receipt = {"cleanup": "unknown", "execution": execution, "provider": self.receipt_provider,
                   "provider_host_key": self.host_key, "observed_at": utc_now()}
        if unstoppable:
            receipt["detail"] = "provider stop exceeded its budget"
        else:
            try:
                answer = self.bounded.call("release_receipt", BUDGET_RELEASE_RECEIPT, self.handle, execution)
                if isinstance(answer, dict) and answer.get("cleanup") in CLEANUP_VALUES:
                    receipt["cleanup"] = answer["cleanup"]
                    if isinstance(answer.get("detail"), str) and answer["detail"]:
                        receipt["detail"] = answer["detail"][:MAX_TEXT]
                    tail = telemetry_tail(answer.get("telemetry_tail"))
                    if tail:
                        receipt["telemetry_tail"] = tail
                else:
                    receipt["detail"] = "release_receipt returned no cleanup verdict"
            except ProviderUnavailable as error:
                receipt["detail"] = f"release_receipt unavailable: {error}"
        if stopped_by == "yielded" and "detail" not in receipt:
            receipt["detail"] = f"stopped to make way: {self.yield_reason}"[:MAX_TEXT]
        # The silicon receipt's end (§17.7), before the release, while the claim still accepts it — and only after a
        # `running` that a provider observed. The lock waits out a `running` still in flight, so the order holds.
        self.observation_closed.set()
        with self.execution_lock:
            observed = self.execution_reported == "running"
        if observed and not self.lost.is_set():
            self._report_execution(execution)
        try:
            # Safe to retry: an exact replay of a completed release answers 200 (Appendix A.2).
            _, result = self.api.call("POST", f"/v1/claims/{self.claim_id}/release",
                                      {"fence": self.fence, "receipt": receipt})
            resource = result.get("resource") or {}
            log(f"released with a {receipt['cleanup']} receipt; the resource is {resource.get('availability')}")
            late = False
        except Refused as refusal:
            late = refusal.code == "POSTMQ_CLAIM_EXPIRED"
            log(f"the release was refused ({refusal.code})"
                + ("; the receipt was recorded as a late release" if late else ""))
        self.phase = "done"
        if stopped_by == "lost" or late:
            return EXIT_LOST
        if stopped_by == "yielded":
            return EXIT_YIELDED
        if stopped_by == "interrupted":
            return 128 + (self.interrupted or signal.SIGTERM)
        if returncode is None:
            return EXIT_LOST
        return returncode if returncode >= 0 else 128 - returncode

    # ---- exits that never launched

    def _cancel(self):
        try:
            # Safe to retry: a repeated cancel of a cancelled claim is refused, and the claim is gone either way.
            self.api.call("POST", f"/v1/claims/{self.claim_id}/cancel", {}, budget=30)
            log("cancelled the claim")
        except (Refused, Transient, Fatal) as error:
            log(f"could not cancel the claim {self.claim_id} ({error}); {self._unlaunched_recovery()}")
        self.phase = "done"

    def _release_unlaunched(self, detail, launched=False, known_clean=True):
        """Admitted but the command never ran: retire the epoch (so no launcher can exec it later) and release with a
        receipt saying so. A container that was created and told to exit is inspected rather than assumed gone."""
        try:
            self.gate.append(f"retired {self.fence}")
        except OSError:
            pass
        if self.gate.held:
            self.gate.release()
        receipt = {"cleanup": "unknown", "execution": "aborted", "provider": self.receipt_provider,
                   "provider_host_key": self.host_key, "observed_at": utc_now()}
        if not launched:
            # Nothing was created for this claim, so the SDK itself knows what it left: nothing — unless the caller
            # says it cannot know (a container() that ran out of time may yet create one).
            if known_clean:
                receipt["cleanup"] = "verified_clean"
        elif known_clean:
            # A container exists and the command never ran in it. Whether the resource is as it was is the
            # PROVIDER's to say — an empty process group is not a native provider's device baseline — so ask it,
            # and fall back to unknown.
            try:
                answer = self.bounded.call("release_receipt", BUDGET_RELEASE_RECEIPT, self.handle, "aborted")
                if isinstance(answer, dict) and answer.get("cleanup") in CLEANUP_VALUES:
                    receipt["cleanup"] = answer["cleanup"]
                    if isinstance(answer.get("detail"), str) and answer["detail"]:
                        detail = f"{detail}; {answer['detail']}"
                    tail = telemetry_tail(answer.get("telemetry_tail"))
                    if tail:
                        receipt["telemetry_tail"] = tail
            except ProviderUnavailable as error:
                detail = f"{detail}; release_receipt unavailable: {error}"
        receipt["detail"] = detail[:MAX_TEXT]
        try:
            self.api.call("POST", f"/v1/claims/{self.claim_id}/release", {"fence": self.fence, "receipt": receipt},
                          budget=30)
            log(f"released without running the job ({detail})")
        except (Refused, Transient, Fatal) as error:
            log(f"could not release the claim {self.claim_id} ({error}); {self._unlaunched_recovery()}")
        self.phase = "done"

    def abandon_on_exit(self):
        """The `finally` of every run: whatever phase we died in, leave the claim as §8.3 says."""
        if self._pending_refusal is not None:
            self._retry_refusal_on_exit()
        elif self.phase == "preflight":
            self.phase = "abandoned"
            log("preflight did not leave a completed safety result; the claim was not cancelled and will expire "
                "into reconciling. Keep the resource out of service, check the host journal storage, and reconcile "
                "with the provider's current evidence before reuse")
        elif self.phase in ("queued", "granted"):
            self._cancel()
        elif self.phase == "admitted":
            # Admitted, never launched (we died between steps 5 and 6): retire the epoch and release — nothing ran.
            self._release_unlaunched("admitted but never launched", launched=self.handle is not None)
        elif self.phase == "running" and self.handle is not None:
            unstoppable = not self._stop(STOP_GRACE_SECONDS)
            _, code = self._inspect()
            self._release(code, "interrupted", True, unstoppable)

    def _retry_refusal_on_exit(self):
        """Keep dirty/health evidence instead of converting an uncertain refusal into a clean cancellation."""
        body = self._pending_refusal
        self.phase = "abandoned"
        try:
            # The existing admission route is replay-safe. Retain the first report's exact body and observed_at.
            self.api.call("POST", f"/v1/claims/{self.claim_id}/admission", body, budget=30)
        except Refused as error:
            self._finish_refusal(body, error)
        except (Transient, Fatal) as error:
            self._refusal_unconfirmed(body, error)
        else:
            self.phase = "done"
            log("refusal report delivered; no job was launched and no cancellation replaced its safety evidence")
        finally:
            self._pending_refusal = None

    def _finish_refusal(self, body, error):
        """A definitive answer ends retries; its receipt and matching ended epoch confirm a recorded report."""
        try:
            row = self.api.get_claim(self.claim_id, budget=30).get("claim") or {}
        except (Refused, Transient, Fatal) as read_error:
            self._refusal_unconfirmed(body, read_error)
            return
        recorded = error.code == "POSTMQ_CLAIM_NOT_GRANTED" and isinstance(error.details.get("receipt_id"), str) \
            and ULID.fullmatch(error.details["receipt_id"]) is not None
        if recorded and row.get("state") in ENDED_STATES and row.get("fence") == self.fence:
            self.phase = "done"
            late = " late" if row["state"] != "refused" else ""
            log(f"refusal report recorded{late}; the matching claim is {row['state']} and no cancellation replaced "
                f"its report; {self._refusal_context(body)}; {self._refusal_recovery(body, confirmed_ended=True)}")
        else:
            self._refusal_unconfirmed(body, error)

    def _refusal_context(self, body):
        return (f"cleanup={printable(body['cleanup'], MAX_TEXT)}, "
                f"health={printable(body.get('health') or 'unchanged', MAX_TEXT)}, "
                f"reason={printable(body.get('reason') or 'not provided', MAX_TEXT)}")

    def _refusal_recovery(self, body, confirmed_ended=False):
        if unsafe_preflight(body["cleanup"], body.get("health")):
            return ("keep the resource out of service, repair the reported condition, and reconcile with the "
                    "provider's current evidence before reuse; this host's journal alone cannot establish that "
                    "the reported condition was repaired")
        if confirmed_ended:
            return "no job was launched by this attempt; check the current claim and resource status before retrying"
        return self._unlaunched_recovery()

    def _unlaunched_recovery(self):
        context = ("no job was launched by this attempt; the claim may still be active. "
                   "Check the current claim and resource status before retrying. ")
        if self.fence is None:
            return (context + "If the claim is still queued, allow it to expire at its queue deadline or cancel it "
                    "with a current credential. A queued claim has no launch epoch to reconcile; "
                    "do not reconcile a different holder's claim. If it has since been granted, allow it to "
                    "expire, then reconcile this claim with the provider's current evidence")
        return (context + "If the claim is still live, allow it to expire, then reconcile with the provider's current evidence")

    def _refusal_unconfirmed(self, body, error):
        self.phase = "abandoned"
        log(f"the refusal report could not be confirmed ({printable(str(error), MAX_TEXT)}); "
            f"{self._refusal_context(body)}; {self._refusal_recovery(body)}")


# --------------------------------------------------------------------------------------------------- reconcile

def journal_verdict(entries, claim_id: str, fence: int):
    """§8.3's reconcile verdict for one epoch, from this host's journal and the processes it names. The journal says
    what was launched HERE through the gate; it is evidence only where it has an entry, so no entry is `unknown`,
    never `verified_clean`."""
    mine = [e for e in entries if e.fence == fence and e.kind in ("intent", "launched") and e.claim == claim_id]
    launched = next((e for e in mine if e.kind == "launched"), None)
    if launched is not None and launched.group is None:
        return "unknown", "this host's journal names a container another provider created; it cannot be read here"
    if launched is not None:
        state = group_state(launched.group, None if launched.start == "unknown" else launched.start)
        if state == GROUP_ALIVE:
            return "cleanup_failed", "the job's process group is still running"
        if state == GROUP_UNVERIFIABLE:
            return "unknown", "the job's process group exists but this account may not inspect it"
    preflight = preflight_record(entries, claim_id, fence)
    if preflight is not None and preflight.kind == "refused" \
            and unsafe_preflight(preflight.cleanup, preflight.health):
        outcome = "residue" if preflight.cleanup == "residue" else "unknown"
        return outcome, (f"provider preflight refused: cleanup={preflight.cleanup}, "
                         f"health={preflight.health or 'unchanged'}; reason={preflight.reason}; "
                         "the journal does not establish that this condition was repaired")
    if preflight is not None and preflight.kind == "preflight":
        return "unknown", "this host's preflight started but left no completed safety result"
    if launched is not None:
        return "verified_clean", "the job's process group is gone"
    intent = next((e for e in mine if e.kind == "intent"), None)
    if intent is not None:
        if pid_alive(intent.pid):
            return "unknown", "a launch intent is recorded and a process with its launcher's pid still exists"
        return "verified_clean", "a launch intent is recorded, nothing was launched, and its launcher is gone"
    return "unknown", "this host's journal has no launch for this claim"


def journaled_slots(resource_row: dict, entries) -> list:
    """The resource's `reconciling_slots` (rev 12, §17.3: adapters only, oldest first) whose claim this host's journal
    names — the slots this host launched, which only it can speak for. Empty when the server predates rev 12."""
    slots = resource_row.get("reconciling_slots")
    if not isinstance(slots, list):
        return []
    journaled = {e.claim for e in entries if e.kind in ("intent", "launched") and e.claim}
    found = []
    for slot in slots[:MAX_REQUESTS]:
        claim = slot.get("claim_id") if isinstance(slot, dict) else None
        if isinstance(claim, str) and ULID.match(claim) and claim in journaled and claim not in found:
            found.append(claim)
    return found


def reconcile_targets(api: Api, resource_id: str, entries, interrupt=None) -> list:
    """The claims a reconcile should report on, in order, when none was named.

    First, every reconciling slot this host's journal names (rev 12). On a shared resource several slots can be
    reconciling at once, and the single `reconciling_for_claim_id` the wire projects for kit 1.3 is only the OLDEST of
    them — often another host's, about which this host's journal can say nothing but `unknown`. Then, when no slot is
    this host's, that projected claim (`reconciling_for_claim_id`, rev 9): the only way to learn the claim when this
    host's journal never recorded it — a gate that timed out, a sidecar killed while queued, a launch from another host,
    an owner's revoke. Both are shown to adapters only; a server that predates rev 9 sends neither, and the newest
    claim in the journal is then the caller's fallback."""
    try:
        options = {} if interrupt is None else {"stop": interrupt}
        row = api.get_resource(resource_id, budget=30, **options).get("resource") or {}
    except (Transient, Refused):
        return []
    mine = journaled_slots(row, entries)
    if mine:
        return mine
    target = row.get("reconciling_for_claim_id")
    return [target] if isinstance(target, str) and ULID.match(target) else []


def reconcile_target(api: Api, resource_id: str):
    """The first claim reconcile_targets() names for `resource_id`, or None (kit 1.3's single-target entry point)."""
    targets = reconcile_targets(api, resource_id, HostGate(resource_id).entries())
    return targets[0] if targets else None


def reconcile(api: Api, resource_id: str, claim_id, provider, quiet=False, bounded=None, interrupt=None):
    """Reconcile `resource_id` under the gate, with the provider's verdict, for `claim_id` — or, when that is None, for
    each claim reconcile_targets() names, else the newest one this host's journal names. Returns the first outcome
    reported, or None when no report was sent, including a suppressed unchanged quiet observation."""
    bounded = bounded or Bounded(provider)
    decl = declared(bounded)
    gate = HostGate(resource_id)
    if claim_id is not None:
        return _reconcile_one(api, resource_id, claim_id, bounded, decl, gate, quiet, interrupt)
    targets = reconcile_targets(api, resource_id, gate.entries(), interrupt)
    if not targets:
        newest = next((e for e in gate.entries() if e.kind in ("intent", "launched")), None)
        if newest is None:
            if not quiet:
                log("the resource is not waiting on a claim this account can see, and this host's journal names none; "
                    "pass --claim to report on one")
            return None
        targets = [newest.claim]
    first = None
    for target in targets:
        outcome = _reconcile_one(api, resource_id, target, bounded, decl, gate, quiet, interrupt)
        first = first if first is not None else outcome
    return first


def _current_reconcile_receipt(row, claim_id, fence):
    """The current canonical claim projection, never the order of local acknowledgement writes."""
    receipts = row.get("receipts") if isinstance(row, dict) else None
    if not isinstance(receipts, list) or not receipts:
        return None
    receipt = receipts[-1]
    if not isinstance(receipt, dict) or receipt.get("kind") != "reconcile" \
            or receipt.get("claim_id") != claim_id or type(receipt.get("fence")) is not int \
            or receipt["fence"] != fence or not isinstance(receipt.get("receipt_id"), str) \
            or ULID.fullmatch(receipt["receipt_id"]) is None:
        return None
    return receipt


def _reconcile_one(api: Api, resource_id: str, claim_id: str, bounded, decl, gate, quiet, interrupt=None):
    """One claim's reconcile, under the gate. The outcome reported, or None when no new report was sent."""
    options = {} if interrupt is None else {"stop": interrupt}
    row = api.get_claim(claim_id, **options).get("claim") or {}
    fence = row.get("fence")
    server_head = _current_reconcile_receipt(row, claim_id, fence)
    if row.get("state") in LIVE_STATES:
        if not quiet:
            log(f"claim {claim_id} is {row.get('state')}; there is nothing to reconcile")
        return None
    if not isinstance(fence, int):
        log("get_claim did not show this account the claim's fence; reconcile is an adapter's call")
        return None
    tail = None
    safety = False
    digest = None
    if gate.acquire(GATE_TIMEOUT_SECONDS, stop=interrupt):
        try:
            entries = gate.entries()
            safety = preflight_record(entries, claim_id, fence) is not None
            try:
                answer = bounded.call("reconcile_verdict", BUDGET_RECONCILE_VERDICT, entries, claim_id, fence)
                outcome, detail, tail = answer
                if outcome not in ("verified_clean", "residue", "cleanup_failed", "unknown"):
                    outcome, detail, tail = "unknown", "reconcile_verdict returned no outcome", None
            except (ProviderUnavailable, TypeError, ValueError) as error:
                outcome, detail, tail = "unknown", f"reconcile_verdict unavailable: {error}", None
            detail = str(detail)[:MAX_TEXT]
            tail = telemetry_tail(tail)
            digest = hashlib.sha256(json.dumps({"outcome": outcome, "detail": detail, "telemetry_tail": tail,
                "provider": decl["receipt_provider"], "provider_host_key": decl["provider_host_key"]},
                sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()
            latest = next((entry for entry in entries if entry.kind == "reconciled"
                           and entry.claim == claim_id and entry.fence == fence), None)
            if quiet and safety and latest is not None and latest.outcome == outcome and latest.digest == digest \
                    and server_head is not None and latest.receipt_id == server_head["receipt_id"]:
                # The current canonical receipt snapshot must still match. Explicit manual reconciliation,
                # changed evidence and unconfirmed writes remain retryable; a write after this read is seen on
                # the next pass. This is repeat suppression, not an atomic server-global read/write guarantee.
                return None
            # Preserve the canonical sequence: retire and release the gate BEFORE reporting over the network.
            gate.append(f"retired {fence}")
        finally:
            gate.release()
    else:
        if interrupt is not None and interrupt():
            raise InterruptedError("stopped before the reconciliation gate was acquired")
        outcome, detail = "unknown", f"the host gate was held for {GATE_TIMEOUT_SECONDS}s by a launcher or reconciler"
    body = {"claim_id": claim_id, "fence": fence, "outcome": outcome, "provider": decl["receipt_provider"],
            "provider_host_key": decl["provider_host_key"], "observed_at": utc_now(), "detail": detail}
    if tail:
        body["telemetry_tail"] = tail
    confirmed = False
    receipt_id = None
    try:
        _, result = api.call("POST", f"/v1/resources/{resource_id}/reconcile", body, **options)
        confirmed = True
        recorded = _current_reconcile_receipt(result.get("claim"), claim_id, fence)
        if recorded is not None and recorded.get("outcome") == outcome \
                and recorded.get("provider") == body["provider"] \
                and recorded.get("provider_host_key") == body["provider_host_key"] \
                and recorded.get("detail") == detail and parse_time(recorded.get("observed_at")) is not None \
                and parse_time(recorded["observed_at"]) == parse_time(body["observed_at"]) \
                and (recorded.get("telemetry_tail") or []) == (body.get("telemetry_tail") or []):
            receipt_id = recorded["receipt_id"]
        log(f"reconciled claim {claim_id}: {outcome} ({printable(detail, MAX_TEXT)}); the resource is "
            f"{(result.get('resource') or {}).get('availability')}")
    except Refused as refusal:
        recorded = isinstance(refusal.details.get("receipt_id"), str) \
            and ULID.fullmatch(refusal.details["receipt_id"]) is not None
        status = "recorded but not applied" if recorded else "could not be confirmed"
        log(f"reconcile report {status} ({refusal.code}): {outcome} — {printable(detail, MAX_TEXT)}")
    if confirmed and safety and digest is not None and receipt_id is not None:
        # Bind to the server receipt, not the order in which local acknowledgements arrive. This marker is not a
        # clean verdict or an execution fence. Concurrent first observations may both report.
        try:
            if gate.acquire(0):
                try:
                    gate.append(f"reconciled {claim_id} {fence} {outcome} {digest} {receipt_id}")
                finally:
                    gate.release()
            elif not quiet:
                log("the reconcile report was confirmed; the host gate is busy, so its local repeat marker was not "
                    "saved and a later pass may report again")
        except OSError as error:
            log(f"the reconcile report was confirmed but its local repeat marker could not be saved "
                f"({printable(str(error), MAX_TEXT)}); check host journal storage; a later pass may report again")
    elif confirmed and safety and digest is not None:
        log("the reconcile report was confirmed but its matching receipt identity was unavailable; the local repeat "
            "marker was not saved. Check coordinator/client compatibility; a later pass may report again")
    return outcome


# --------------------------------------------------------------------------------------------------- library entry points

# Rev 12's request members, by the flag that sends each and the coordinator they need (design §17.10's phases). A
# coordinator without one refuses it 400 POSTMQ_MALFORMED_REQUEST naming it in details.field — "is not a field of this
# request" — which on its own reads like a kit bug rather than a server that predates the flag.
REV12_CLAIM_FLAGS = {"quantity": ("--quantity", "B-1"), "yield_policy": ("--yield-policy", "B-1"),
                     "expected_seconds": ("--expected-seconds", "B-1"), "resumes_claim_id": ("--resumes", "B-1"),
                     "drain": ("--drain", "B-1"), "purpose": ("--purpose", "B-2")}
REV12_REGISTRATION_FLAGS = {"mode": ("--mode", "B-1"), "quantity": ("--quantity", "B-1"),
                            "identity_crosscheck": ("--identity-crosscheck (or a provider that declares one)", "B-2")}
REV12_PHASES = {"B-1": "rev 12 phase B-1 (#1399: shared claims, yield policies, drains)",
                "B-2": "rev 12 phase B-2 (#1400: parent claims, maintenance, identity cross-checks)"}


def _needs_phase_hint(code, details, flags):
    """A malformed-request refusal naming a rev 12 member (details.field): which coordinator that member needs."""
    field = details.get("field") if code == "POSTMQ_MALFORMED_REQUEST" and isinstance(details, dict) else None
    if field not in flags:
        return None
    flag, phase = flags[field]
    return (f"{flag} needs a coordinator running {REV12_PHASES[phase]}; one that predates it refuses the member as a "
            "field it does not take. Run without it, or ask the workspace owner which revision serves this workspace")


def _request_refusal_hint(code, resource, details=None):
    """What to do about a refusal of a rev 12 claim member, beside the server's own message; None for any other."""
    phase = _needs_phase_hint(code, details, REV12_CLAIM_FLAGS)
    if phase is not None:
        return phase
    if code == "POSTMQ_CLAIM_DRAIN_FORBIDDEN":
        return ("a drain (--drain) or a maintenance claim (--purpose maintenance) needs the incumbent or maintainer role "
                "on this resource; the workspace owner grants roles on the Resources page")
    if code == "POSTMQ_CLAIM_MODE_UNSUPPORTED":
        return ("this resource does not take shared claims (it is registered exclusive, or it has children); claim "
                "without --mode shared")
    if code == "POSTMQ_CLAIM_QUANTITY_OUT_OF_RANGE":
        size = resource.get("quantity")
        return ("--quantity must fit the resource" + (f", whose quantity is {size}" if _whole(size) else ""))
    if code == "POSTMQ_CLAIM_RESUMES_INVALID":
        return "--resumes must name your own earlier claim on this resource, once it has ended"
    return None


def run(provider, resource_id, argv, *, wait=0, job=None, ttl=None, build_session=None, api=None,
        install_signals=True, mode=None, quantity=None, yield_policy=None, expected_seconds=None, resumes=None,
        purpose=None, drain=None, drain_reason=None, on_yield=None) -> int:
    """Claim `resource_id` (queueing up to `wait` seconds), run `argv` in the provider's container under the §8.3
    launch sequence, keep the claim alive, and release it with the provider's receipt. Returns the exit status the
    CLI would: the command's own when it ran with the claim held to the end, else 4/5/6/7/128+N.

    Kit 1.4's members — `mode`, `quantity`, `yield_policy`, `expected_seconds`, `resumes` (resumes_claim_id),
    `purpose`, `drain` (deadline seconds) and `drain_reason` — are sent only when given, and `on_yield` is the hook that
    answers a yield or drain request (see the module docstring). With none of them this is kit 1.3's run."""
    argv = list(argv)
    if not argv:
        raise Fatal("give the command to run")
    if job is not None and not isinstance(job, dict):
        raise Fatal("job must be a JSON object")
    claim_mode, members = claim_members(mode, quantity, yield_policy, expected_seconds, resumes, purpose, drain,
                                        drain_reason, on_yield)
    api = api or Api()
    holder = Holder(api, resource_id, provider)
    holder.claim_mode, holder.members = claim_mode, members
    holder.yield_policy, holder.on_yield = yield_policy, on_yield
    resource = (api.get_resource(resource_id).get("resource") or {})
    holder.revocation = ((resource.get("enforcement") or {}).get("revocation")) or "advisory"
    if resource.get("availability") == "reconciling" or (
            resource.get("reconciling_slots") and journaled_slots(resource, holder.gate.entries())):
        # §7.4: in practice the next claimant's sidecar on the host reconciles; a report about the wrong claim is
        # recorded as late and changes nothing, so trying is always safe. On a shared resource a slot this host
        # launched can be reconciling while the summary reads `held` (§17.3), so that counts too.
        try:
            reconcile(api, resource_id, None, provider, quiet=True, bounded=holder.bounded)
        except (Refused, Transient) as error:
            log(f"could not reconcile before claiming ({error})")
    if install_signals:
        holder.install_signals()
    try:
        try:
            claim, now = holder.claim(ttl, wait, job, build_session)
        except Refused as refusal:
            if refusal.code == "POSTMQ_CLAIM_DENIED":
                reason = refusal.details.get("reason") if isinstance(refusal.details.get("reason"), dict) else {}
                hint = " (pass --wait SECONDS to queue)" \
                    if reason.get("code") in WAITABLE_CODES and not wait and "drain" not in members else ""
                log(f"denied: {describe_reason(reason)}{hint}")
                return EXIT_NOT_GRANTED
            if refusal.code in ("POSTMQ_CLAIM_QUEUE_FULL", "POSTMQ_CLAIM_ALREADY_HELD"):
                log(f"not claimed: {refusal.code}")
                return EXIT_NOT_GRANTED
            hint = _request_refusal_hint(refusal.code, resource, refusal.details)
            if hint is not None:
                log(f"not claimed: {refusal.code}: {printable(refusal.message, 300)} — {hint}")
                return EXIT_CONFIG
            raise
        log(f"claim {holder.claim_id}: {claim.get('state')}")
        if holder.phase == "queued":
            claim = holder.wait_for_grant(claim, now)
            if claim is None:
                if holder.interrupted is not None:
                    holder._note_interrupt()
                    return 128 + holder.interrupted
                return EXIT_NOT_GRANTED
        if holder.interrupted is not None:
            holder._note_interrupt()
            return 128 + holder.interrupted
        env = dict(os.environ)
        env.update({"POSTMQ_CLAIM_ID": holder.claim_id, "POSTMQ_CLAIM_FENCE": str(holder.fence),
                    "POSTMQ_RESOURCE_ID": resource_id})
        stopped = holder.launch(argv, env)
        if stopped is not None:
            return stopped
        return holder.supervise()
    except InterruptedError:
        if holder.interrupted is None:
            raise
        holder._note_interrupt()
        return 128 + holder.interrupted
    except Transient as error:
        if holder.interrupted is None:
            raise
        holder._note_interrupt()
        if holder.claim_id is None:
            log("the claim result is unknown; no job was launched; check the resource status before retrying")
        else:
            log(f"the coordinator result is unknown for claim {holder.claim_id} ({printable(str(error), MAX_TEXT)}); "
                "check the current resource and claim status, then reconcile with the provider's current evidence "
                "before reuse; this host's journal alone does not establish recovery")
        return 128 + holder.interrupted
    finally:
        try:
            holder._note_interrupt()
        finally:
            holder.abandon_on_exit()


def reconcile_resource(provider, resource_id, claim_id=None, *, api=None):
    """Report what this host's journal and the provider say about the resource's last claim (or `claim_id`).
    Returns the outcome reported, or None when no visible eligible claim could be reported."""
    return reconcile(api or Api(), resource_id, claim_id, provider)


def _check_registration_members(body):
    """Rev 12's registration members, checked before anything is sent (§17.2, §18.1, §18.5)."""
    mode, quantity = body.get("mode"), body.get("quantity")
    if mode is not None and mode not in CLAIM_MODES:
        raise Fatal("--mode is exclusive or shared")
    if quantity is not None:
        if mode != "shared":
            raise Fatal("--quantity is for --mode shared: an exclusive resource is one unit")
        if not _whole(quantity) or not 1 <= quantity <= MAX_QUANTITY:
            raise Fatal(f"--quantity is a whole number from 1 to {MAX_QUANTITY}")
    parent = body.get("parent_resource_id")
    if parent is not None and (not isinstance(parent, str) or not ULID.match(parent)):
        raise Fatal("--parent is a PostMQ resource id (26 characters, Crockford base32)")
    crosscheck = body.get("identity_crosscheck")
    if crosscheck is not None and (not isinstance(crosscheck, str) or not 1 <= len(crosscheck) <= 128):
        raise Fatal("--identity-crosscheck is 1 to 128 characters")


def describe_registration_refusal(refusal) -> str:
    """A refused registration in the server's own words, and what to do about it. The rev 12 identity refusals are the
    ones an adapter meets at boot on a machine it shares with another account, or on a cloned one (§18.5)."""
    code, message = refusal.code, printable(refusal.message, 300)
    said = f"registration refused ({code}): {message}"
    if code == "POSTMQ_RESOURCE_IDENTITY_CONFLICT":
        owner = refusal.details.get("owner_account") if isinstance(refusal.details.get("owner_account"), dict) else {}
        who = printable(owner.get("friendly_name"), 128)
        return (said + " — another account registered this identity" + (f" ({who})" if who else "")
                + ", and an account outside its adapter set cannot register it. Ask the workspace owner to add this "
                "account to the resource's adapter set; its registration is then a merge, which changes nothing on "
                "the record")
    if code == "POSTMQ_RESOURCE_IDENTITY_MISMATCH":
        return (said + " — this identity is registered with a different identity_crosscheck: two machines answer to "
                "one identity (a cloned VM, or two boards with one UUID). Check which machine this is; the owner clears "
                "the stored cross-check on the Resources page when hardware is replaced")
    if code == "POSTMQ_RESOURCE_IDENTITY_INVALID":
        return (said + " — the key is not a usable identity of its kind (a placeholder or all-zero UUID, or a vm key "
                "missing a part); register the resource as logical, or correct the key")
    if code == "POSTMQ_RESOURCE_PARENT_INVALID":
        return (said + " — the parent breaks one of the hierarchy's rules, which the message names: it must exist in "
                "this workspace, form no cycle, stay within 3 levels and 16 descendants, share the project, and not be "
                "a shared resource")
    if code == "POSTMQ_RESOURCE_PARENT_IN_USE":
        return (said + " — the resource, or a resource in either parent chain, holds or queues a claim or has a slot "
                "still reconciling; nothing was changed. Register again once it is idle")
    if code == "POSTMQ_RESOURCE_CAPACITY_IN_USE":
        return (said + " — mode and quantity change only while nothing occupies the resource and nothing waits on it; "
                "nothing in this registration was applied")
    if code == "POSTMQ_IDEMPOTENCY_CONFLICT":
        return (said + " — the server holds another registration sent under this idempotency key in the last 24 "
                "hours. This kit keys a registration on its whole body, so the two bodies differed only if the earlier "
                "one came from another client or an older kit; nothing was applied. The key expires 24 hours after its "
                "first use")
    hint = _needs_phase_hint(code, refusal.details, REV12_REGISTRATION_FLAGS)
    return said + (f" — {hint}" if hint else "")


def serve(provider, registration, *, interval=SERVE_INTERVAL_SECONDS, api=None, stop=None, on_registered=None, interrupt=None):
    """Speak for a resource: register it from the provider's declaration and `registration` (`kind` and
    `display_name` at least; also `project_id`, `aliases`, `parent_resource_id`, `provider`, `identity_kind`,
    `identity_key`, and from kit 1.4 `mode`, `quantity` and `identity_crosscheck`, each sent only when given), then
    every `interval` seconds report the provider's telemetry and health and reconcile it while it is reconciling or
    quarantined — or while any reconciling slot of it is one this host's journal names, whatever its summary says
    (§17.3). Runs until `stop()` is true (or forever); returns the resource id. A `merged: true` reply (another account
    owns the record and this one is in its adapter set, §18.5) is logged and served like any other.

    Registering at every start is safe: a re-registration of the same identity by the same account updates in place
    and, under rev 6, does not undo a withdrawal the owner made. `stop` controls the serving loop after registration,
    preserving the register-once use with an initially true predicate. Optional `interrupt` is a separate main-thread
    cancellation check for the CLI: safe reads/unsent requests raise InterruptedError; pending writes retain their
    original replay and budget so an unknown registration or reconciliation is never reported as absent."""
    api = api or Api()
    bounded = Bounded(provider)
    decl = declared(bounded)
    # The identity goes exactly as the provider (or the registration) states it: the coordinator canonicalizes it
    # before its unique index or any comparison sees it (§18.5), so normalizing here would only add a second rule.
    body = {"kind": registration.get("kind"), "display_name": registration.get("display_name"),
            "identity_kind": registration.get("identity_kind") or decl.get("identity_kind"),
            "identity_key": registration.get("identity_key") or decl.get("identity_key"),
            "capabilities": decl.get("capabilities") or {}, "enforcement": decl.get("enforcement") or dict(ADVISORY),
            "receipt_provider": decl["receipt_provider"]}
    for optional in ("project_id", "aliases", "parent_resource_id", "provider", "mode", "quantity",
                     "identity_crosscheck"):
        if registration.get(optional) is not None:
            body[optional] = registration[optional]
    if "identity_crosscheck" not in body and isinstance(decl.get("identity_crosscheck"), str) \
            and decl["identity_crosscheck"]:
        body["identity_crosscheck"] = decl["identity_crosscheck"]
    for required in ("kind", "display_name", "identity_kind", "identity_key"):
        if not isinstance(body.get(required), str) or not body[required]:
            raise Fatal(f"serve needs {required} (from the registration or the provider's declaration)")
    _check_registration_members(body)
    # The key names the WHOLE body in sorted-key form. The server fingerprints a keyed request by its canonical (JCS)
    # body and answers a key reused with another body 409 POSTMQ_IDEMPOTENCY_CONFLICT for 24 hours (Doc 05 §2.4.1), so
    # a key that left any member out made a restart that changed it — a parent added, another quantity, a capability
    # the provider now declares — a conflict rather than a registration. Equal bodies give equal keys, so a retry and
    # an unchanged restart replay; any change is a new request, which re-registers the identity in place.
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    key = "postmq-serve-" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:40]
    try:
        options = {} if interrupt is None else {"stop": interrupt}
        _, result = api.call("POST", "/v1/resources", body, idempotency_key=key, **options)
    except Refused as refusal:
        raise Fatal(describe_registration_refusal(refusal)) from None
    resource = result.get("resource") or {}
    resource_id = resource.get("resource_id")
    if not isinstance(resource_id, str) or not ULID.match(resource_id):
        raise Transient("the registration response carried no resource id")
    if result.get("merged") is True:
        log(f"{resource_id} was already registered by its owner account, and this account is in its adapter set, so "
            "this registration was a merge (§18.5): the record is the owner's and nothing on it changed")
    ignored = result.get("parent_ignored")
    if isinstance(ignored, dict):
        log(f"the parent {printable(ignored.get('resource_id'), 26)} was ignored: {printable(ignored.get('reason'), 300)}")
    log(f"registered {body['display_name']} as {resource_id}; reporting every {interval:.0f}s")
    if on_registered is not None:
        on_registered(resource_id)
    stop = stop or (lambda: False)
    while not stop():
        try:
            telemetry, health = bounded.call("telemetry", BUDGET_TELEMETRY)
            if not isinstance(telemetry, dict) or health not in ("healthy", "degraded", "unhealthy", "unknown"):
                telemetry, health = {}, "unknown"
        except (ProviderUnavailable, TypeError, ValueError):
            telemetry, health = {}, "unknown"
            # A telemetry() that ran over is never called again in this Bounded; give the next pass a fresh one so a
            # single slow read does not silence the adapter for good, but keep declare's verdict.
            bounded = Bounded(provider)
            bounded.spent.add("declare")
        mine = []
        try:
            # 1.4.2 (#1851): ask for the short reply. A coordinator that knows it answers an unchanged report with only
            # stored_availability, health and reconciling_slots, skipping the projection that was about half of an idle
            # report's database cost; one that does not ignores the preference and sends the full resource. Only the
            # coordinator's own reconciling/quarantined values matter here, and those outrank anything inherited, so the
            # stored value answers the same question the effective one does.
            try:
                _, updated = api.call("PATCH", f"/v1/resources/{resource_id}", {"telemetry": telemetry, "health": health},
                                      budget=30, prefer="return=minimal", **options)
            except TypeError as error:
                # A caller's own `api` written for 1.4.1 takes no `prefer`: it gets the full reply, as before.
                if "prefer" not in str(error):
                    raise
                _, updated = api.call("PATCH", f"/v1/resources/{resource_id}", {"telemetry": telemetry, "health": health},
                                      budget=30, **options)
            row = updated.get("resource") or {}
            availability = row.get("availability") or row.get("stored_availability")
            if row.get("reconciling_slots"):
                # §17.3: on a shared resource a slot this host launched can be reconciling while the summary reads
                # `held` — kit 1.3's loop never looked then, and the slots piled up toward the occupying cap.
                mine = journaled_slots(row, HostGate(resource_id).entries())
        except (Refused, Transient) as error:
            log(f"could not report telemetry ({error})")
            availability = None
        if availability in ("reconciling", "quarantined") or mine:
            try:
                reconcile(api, resource_id, None, provider, quiet=True, bounded=Bounded(provider), interrupt=interrupt)
            except (Refused, Transient, Fatal) as error:
                log(f"could not reconcile ({error})")
        deadline = time.monotonic() + interval
        while not stop() and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
    return resource_id


# --------------------------------------------------------------------------------------------------- commands

def _provider_from(args):
    spec = getattr(args, "provider", None)
    return load_provider(spec) if spec else GenericProvider(host_key())


def cmd_run(args) -> int:
    argv = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not argv:
        raise Fatal("give the command to run after --, e.g. postmq-claim.py run --resource <id> -- make test")
    if shutil.which(argv[0]) is None and not os.path.isfile(argv[0]):
        # Before claiming: a resource held for a command that cannot start helps nobody.
        raise Fatal(f"{argv[0]!r} was not found on PATH; nothing was claimed")
    job = None
    if args.job is not None:
        try:
            job = json.loads(args.job)
        except ValueError:
            raise Fatal("--job must be a JSON object") from None
        if not isinstance(job, dict):
            raise Fatal("--job must be a JSON object")
    # The deployment first (review CF-02): with no address the command refuses before a provider is loaded, so a
    # provider's own start-up — connecting to its device, say — never runs for a command that cannot run.
    api = Api()
    return run(_provider_from(args), args.resource, argv, wait=args.wait, job=job, ttl=args.ttl, api=api,
               build_session=args.build_session, mode=args.claim_mode, quantity=args.quantity,
               yield_policy=args.yield_policy, expected_seconds=args.expected_seconds, resumes=args.resumes,
               purpose=args.purpose, drain=args.drain, drain_reason=args.drain_reason, on_yield=args.on_yield)


def cmd_reconcile(args) -> int:
    if args.claim is not None and not ULID.match(args.claim):
        raise Fatal("--claim is not a PostMQ id")
    outcome = reconcile(Api(), args.resource, args.claim, _provider_from(args))
    return 0 if outcome is not None else 1


def cmd_serve(args) -> int:
    registration = {"kind": args.kind, "display_name": args.display_name, "project_id": args.project,
                    "identity_kind": args.identity_kind, "identity_key": args.identity_key,
                    "mode": args.resource_mode, "quantity": args.quantity, "parent_resource_id": args.parent,
                    "identity_crosscheck": args.identity_crosscheck}
    stopping = None
    interrupt_noted = False
    registered_resource = None

    def handler(signum, _frame):
        # Signal handlers can interrupt stderr or a synchronization primitive's own lock.
        # Record only the signal; report the completed stop after leaving the serving loop.
        nonlocal stopping
        if stopping is None:
            stopping = signum

    def stop_requested():
        nonlocal interrupt_noted
        if stopping is None:
            return False
        if not interrupt_noted:
            interrupt_noted = True
            log(f"received {signal.Signals(stopping).name}; stopping reporting")
        return True

    def registered(resource_id):
        nonlocal registered_resource
        registered_resource = resource_id

    for name in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handler)
    unknown_result = False
    api = Api()  # before the provider is loaded, as in cmd_run (review CF-02)
    try:
        serve(_provider_from(args), registration, interval=args.interval or SERVE_INTERVAL_SECONDS, api=api,
              stop=stop_requested, on_registered=registered, interrupt=stop_requested)
    except InterruptedError:
        if stopping is None:
            raise
    except Transient:
        if stopping is None:
            raise
        unknown_result = True
    if stop_requested():
        if registered_resource is not None:
            log(f"stopped reporting {registered_resource}; registration retained")
            if unknown_result:
                log("the last coordinator request result is unknown; check the resource status before retrying")
        elif unknown_result:
            log("the registration result is unknown; no telemetry was sent; check the resource status before retrying")
        else:
            log("stopped before registration; no resource was registered")
    return 0


# Rev 12's resource members (§17.8, §18.8), printed by `status` when the server sends them — absent ones are left out
# rather than printed as null, so a server that predates rev 12 prints what kit 1.3 printed.
STATUS_RESOURCE_MEMBERS = ("mode", "quantity", "occupied_quantity", "free_quantity", "holders", "stored_availability",
                           "via", "reachability", "reachability_observed_at", "parent_resource_id", "children_count",
                           "reconciling_for_claim_id", "reconciling_slots", "protected_windows", "demand",
                           "coordination_features")
# The claim members `status --claim` prints: its occupancy, the policy it declared, and what it is being asked.
STATUS_CLAIM_MEMBERS = ("claim_id", "state", "position", "fence", "mode", "quantity", "occupancy", "yield_policy",
                        "queue_class", "drain", "drained", "expected_seconds", "resumes_claim_id",
                        "displacement_seconds", "purpose", "expires_at", "wait_deadline_at", "end_reason", "execution",
                        "execution_observed_at", "device_observed_at", "drain_requests", "yield_requests")


def cmd_status(args) -> int:
    if args.claim is not None and not ULID.match(args.claim):
        raise Fatal("--claim is not a PostMQ id")
    api = Api()
    result = api.get_resource(args.resource)
    resource = result.get("resource") or {}
    gate = HostGate(args.resource)
    newest = gate.entries()[:5]
    shown = {
        "resource_id": resource.get("resource_id"),
        "availability": resource.get("availability"),
        "health": resource.get("health"),
        "current_claim": resource.get("current_claim"),
        "queue_depth": resource.get("queue_depth"),
    }
    for member in STATUS_RESOURCE_MEMBERS:
        if member in resource:
            shown[member] = resource[member]
    if args.claim is not None:
        claim = api.get_claim(args.claim).get("claim") or {}
        shown["claim"] = {member: claim[member] for member in STATUS_CLAIM_MEMBERS if member in claim}
    shown["journal_newest"] = [{k: getattr(e, k) for k in Entry.__slots__ if getattr(e, k) is not None}
                               for e in newest]
    shown["now"] = result.get("now")
    print(json.dumps(shown, indent=2))
    return 0


def _exit_status(code):
    """A Windows status is 32 bits unsigned (0xC0000005 is 3221225477) and sys.exit takes a C long, which is 32 bits
    signed there, so a status at or above 2**31 is handed over as the same bits, negative."""
    if WINDOWS and isinstance(code, int) and code >= 1 << 31:
        return code - (1 << 32)
    return code


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="postmq-claim", description="Hold a PostMQ resource claim around one job.")
    parser.add_argument("--version", action="version", version="postmq-claim " + VERSION)
    sub = parser.add_subparsers(dest="mode", required=True)
    provider_help = ("a provider as path/to/file.py:factory (default: the generic provider — a POSIX process group, "
                     "or a job object on Windows)")

    p = sub.add_parser("run", help="claim, wait, launch the command under the host gate, release with a receipt")
    p.add_argument("--resource", required=True, help="the resource id")
    p.add_argument("--ttl", type=int, help="heartbeat TTL in seconds (30-3600; the server's default is 300)")
    p.add_argument("--wait", type=int, help="queue for up to this many seconds if the resource is busy (default 0)")
    p.add_argument("--job", help="a JSON object describing the job, sent as the claim's job (never the command)")
    p.add_argument("--build-session", help="a SpecStep/PostMQ build session id to attribute the claim to")
    p.add_argument("--provider", help=provider_help)
    # Kit 1.4, rev 12 (design §17-§18): each is sent only when given, so without them this is kit 1.3's claim.
    p.add_argument("--mode", dest="claim_mode", choices=CLAIM_MODES,
                   help="exclusive (the default: all of the resource) or shared (co-tenant while quantities fit)")
    p.add_argument("--quantity", type=int, help="with --mode shared: how much of the resource, in its own units")
    p.add_argument("--yield-policy", choices=YIELD_POLICIES,
                   help="how this claim yields when asked (the server's default is finish): finish runs to its own "
                        "end; yield stops when anyone queues behind it or a drain asks; cancel stops for a drain; "
                        "checkpoint asks the --on-yield hook; none refuses every drain")
    p.add_argument("--on-yield", metavar="CMD",
                   help="a command (no shell) run for each new yield or drain request, with the request as JSON on "
                        "stdin; exit 0 stops the job and releases, any other status leaves it running. A hook stopped "
                        "for a more urgent request is run again for its own if the claim still lists it, so make it "
                        "safe to repeat")
    p.add_argument("--expected-seconds", type=int,
                   help="how long the job expects to run (1-604800); a borrow that would run into the incumbent's "
                        "protected window is denied, or waits, naming it")
    p.add_argument("--resumes", metavar="CLAIM_ID", help="your own earlier, ended claim on this resource that this one "
                                                          "resumes (the incumbent's degradation ledger)")
    p.add_argument("--purpose", choices=PURPOSES, help="job (the default) or maintenance (needs the maintainer role)")
    p.add_argument("--drain", type=int, metavar="SECONDS",
                   help="file a drain (incumbent or maintainer role): wait ahead of ordinary waiters and ask every "
                        "holder in the way to yield within SECONDS (30-86400)")
    p.add_argument("--drain-reason", metavar="TEXT", help="with --drain: why, shown to the holders asked (500 at most)")
    p.add_argument("command", nargs=argparse.REMAINDER, help="-- the command and its arguments")
    # The three waits the design fixes, shortened only by the test suite (tools/tests/postmq-claim) so it can drive
    # the timer fallback, a held gate and a lost claim in seconds rather than minutes.
    p.add_argument("--timer", type=float, help=argparse.SUPPRESS)
    p.add_argument("--gate-timeout", type=float, help=argparse.SUPPRESS)
    p.add_argument("--stop-grace", type=float, help=argparse.SUPPRESS)
    p.add_argument("--launch-margin", type=float, help=argparse.SUPPRESS)
    p.add_argument("--budget-scale", type=float, help=argparse.SUPPRESS)

    p = sub.add_parser("reconcile", help="report what this host's journal says about the resource's last claim")
    p.add_argument("--resource", required=True)
    p.add_argument("--claim", help="the claim to report on (default: the one the resource is waiting on, else the newest "
                                   "one this host's journal names)")
    p.add_argument("--provider", help=provider_help)
    p.add_argument("--gate-timeout", type=float, help=argparse.SUPPRESS)
    p.add_argument("--budget-scale", type=float, help=argparse.SUPPRESS)

    p = sub.add_parser("serve", help="register the resource, then report its health and reconcile it, until stopped")
    p.add_argument("--kind", required=True, help="the resource's kind, e.g. gpu, host or unit-gate")
    p.add_argument("--display-name", required=True)
    p.add_argument("--project", help="the project id to register it under")
    p.add_argument("--identity-kind", help="override the provider's identity kind")
    p.add_argument("--identity-key", help="override the provider's identity key")
    p.add_argument("--interval", type=float, help=f"seconds between reports (default {SERVE_INTERVAL_SECONDS})")
    p.add_argument("--provider", help=provider_help)
    p.add_argument("--mode", dest="resource_mode", choices=CLAIM_MODES,
                   help="register it exclusive or shared (absent: exclusive on a first registration, unchanged after)")
    p.add_argument("--quantity", type=int, help="with --mode shared: its capacity, in units you name (1-1000000)")
    p.add_argument("--parent", metavar="RESOURCE_ID",
                   help="the resource this one sits under — a GPU under its host (needs the maintainer role there)")
    p.add_argument("--identity-crosscheck", metavar="X",
                   help="a chassis serial, bus address or hypervisor registered beside the identity, so two machines "
                        "with one identity are refused rather than merged (128 at most)")
    p.add_argument("--budget-scale", type=float, help=argparse.SUPPRESS)

    p = sub.add_parser("status", help="the resource as the server sees it, and this host's newest journal entries")
    p.add_argument("--resource", required=True)
    p.add_argument("--claim", help="also show this claim: its occupancy, yield policy and yield or drain requests")

    args = parser.parse_args(argv)
    global WAIT_TIMER_SECONDS, GATE_TIMEOUT_SECONDS, STOP_GRACE_SECONDS, LAUNCH_MARGIN_SECONDS
    WAIT_TIMER_SECONDS = getattr(args, "timer", None) or WAIT_TIMER_SECONDS
    GATE_TIMEOUT_SECONDS = getattr(args, "gate_timeout", None) or GATE_TIMEOUT_SECONDS
    STOP_GRACE_SECONDS = getattr(args, "stop_grace", None) or STOP_GRACE_SECONDS
    if getattr(args, "launch_margin", None) is not None:
        # The test suite's knob for the fake's seconds-long TTLs; the real coordinator's TTL floor is the margin.
        LAUNCH_MARGIN_SECONDS = args.launch_margin
    scale = getattr(args, "budget_scale", None)
    if scale:
        # The test suite's knob: every provider budget scaled together, so a fallback is exercised in under a second.
        for name in ("BUDGET_DECLARE", "BUDGET_TELEMETRY", "BUDGET_PREFLIGHT", "BUDGET_CONTAINER", "BUDGET_STOP_EXTRA",
                     "BUDGET_INSPECT", "BUDGET_RELEASE_RECEIPT", "BUDGET_RECONCILE_VERDICT", "BUDGET_OBSERVE"):
            globals()[name] = globals()[name] * scale
    if not WINDOWS and (fcntl is None or not hasattr(os, "setsid")):
        log("the sidecar needs flock(2) and POSIX sessions, or Windows job objects; this platform has neither")
        return EXIT_CONFIG
    if args.mode != "serve" and not ULID.match(getattr(args, "resource", "") or ""):
        log("--resource is not a PostMQ id (26 characters, Crockford base32)")
        return EXIT_CONFIG
    try:
        return _exit_status({"run": cmd_run, "reconcile": cmd_reconcile, "serve": cmd_serve,
                             "status": cmd_status}[args.mode](args))
    except Fatal as error:
        log(str(error))
        return EXIT_CONFIG
    except (Refused, Transient) as error:
        log(f"stopped: {error}")
        return EXIT_CONFIG
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
