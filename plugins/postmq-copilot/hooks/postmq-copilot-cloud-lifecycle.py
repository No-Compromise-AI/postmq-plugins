"""Reconcile PostMQ build state from one bound GitHub-hosted Copilot task."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time


HERE = Path(__file__).resolve().parent
ULID = re.compile(r"[0-7][0-9A-HJKMNP-TV-Z]{25}")
RUNTIME = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DIGEST = re.compile(r"[a-f0-9]{64}")
ACCOUNTING_FIELDS = ("input_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
                     "cache_read_tokens", "output_tokens", "turns", "sidechain_turns")


class LifecycleError(RuntimeError):
    pass


def load_reporter():
    path = HERE / "postmq-usage-reporter.py"
    if not path.is_file():
        path = HERE.parent.parent / "tools/hooks/postmq-usage-reporter/postmq-usage-reporter.py"
    if not path.is_file():
        raise LifecycleError("Install the PostMQ usage reporter beside the Cloud Wake adapter.")
    spec = importlib.util.spec_from_file_location("postmq_cloud_usage_reporter", path)
    reporter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reporter)
    return reporter


def cloud_intent(runtime):
    return f"GitHub Copilot Cloud session {runtime}"


def valid(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def digest(snapshots, count):
    return hashlib.sha256(json.dumps([snapshots[i] for i in range(1, count + 1)],
                                     sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Lifecycle:
    def __init__(self, github, root, project, endpoint, read, call, replace=None):
        self.github = github
        self.project = project
        self.read = read
        self.call = call
        self.reporter = load_reporter()
        self.root = root
        self.path = root / f"{github.target.session}.lifecycle.json"
        self.replace = replace or self.atomic_replace
        binding = {"repository": github.repo_id, "task": github.target.task, "session": github.target.session,
                   "project": project, "endpoint": endpoint}
        try:
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.state = {"binding": binding, "runtime": None, "build": None,
                          "count": 0, "digest": digest({}, 0), "closed": False}
            return
        if (not isinstance(self.state, dict) or self.state.get("binding") != binding or
                type(self.state.get("closed")) is not bool or type(self.state.get("count")) is not int or
                self.state["count"] < 0 or not valid(DIGEST, self.state.get("digest")) or
                not valid(RUNTIME, self.state.get("runtime")) or not valid(ULID, self.state.get("build"))):
            raise LifecycleError("The Cloud lifecycle receipt does not match this repository, task, session or project.")

    @staticmethod
    def atomic_replace(path, content):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
            temporary = Path(temp.name)
            try:
                temp.write(content)
                temp.flush()
                os.fsync(temp.fileno())
            except BaseException:
                temp.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)

    def save(self, **updates):
        state = {**self.state, **updates}
        self.replace(self.path, json.dumps(state))
        self.state = state

    def check_build(self, row, build, runtime):
        if (row.get("build_session_id") != build or row.get("project_id") != self.project or
                row.get("opened_by_client_name") != "copilot" or row.get("intent") != cloud_intent(runtime) or
                row.get("computer") != f"GitHub Cloud (Copilot {runtime})" or
                row.get("status") not in ("active", "closed")):
            raise LifecycleError("PostMQ did not verify the bound Copilot build in this project.")
        return row["status"]

    def find_build(self, runtime, branch=None):
        if self.state["runtime"] is not None and self.state["runtime"] != runtime:
            raise LifecycleError("The authenticated SDK runtime changed. The existing PostMQ build remains bound.")
        build = self.state["build"]
        if build is None:
            result = self.call("search_build_sessions", {"project_id": self.project, "q": cloud_intent(runtime)})
            matches = [row for row in result["results"] if row.get("intent") == cloud_intent(runtime)]
            if not matches:
                # The trusted relay, rather than the hosted agent, holds the write credential.
                branch = branch or f"github-cloud/{self.github.target.task}"
                row = self.call("start_build_session", {"project_id": self.project, "branch": branch,
                                "computer": f"GitHub Cloud (Copilot {runtime})",
                                "client_name": "copilot", "intent": cloud_intent(runtime)})
                matches = [row]
            if len(matches) != 1 or not valid(ULID, matches[0].get("build_session_id")):
                raise LifecycleError("PostMQ could not identify a unique build for the authenticated Cloud runtime.")
            build = matches[0]["build_session_id"]
        row = self.call("get_build_session", {"build_session_id": build})
        return build, self.check_build(row, build, runtime)

    def report(self, snapshot, runtime, build, snapshots):
        totals = self.reporter.aggregate(str(snapshot), self.reporter.AGENT_COPILOT, client_session_id=runtime)
        if totals.get("_unreadable") or totals["turns"] != len(snapshots):
            raise LifecycleError("The latest Copilot accounting snapshot is incomplete.")
        # A timeout can follow a committed write. Save the full prefix before sending, so a restart
        # cannot overwrite that row with an older or changed snapshot.
        self.save(runtime=runtime, build=build, count=len(snapshots), digest=digest(snapshots, len(snapshots)))
        if not snapshots:
            return
        args = self.reporter.build_arguments(str(snapshot), runtime, build, totals, self.reporter.AGENT_COPILOT)
        usage = self.call(self.reporter.TOOL_NAME, args)["usage"]
        if any(usage.get(key) != args[key] for key in (*ACCOUNTING_FIELDS, "build_session_id", "client_session_id")):
            raise LifecycleError("PostMQ did not confirm the complete accounting row for the bound build.")

    def reconcile(self, observed):
        if self.state["closed"]:
            if not observed.archived_at:
                raise LifecycleError("This task was restored after its PostMQ build closed. Use a new Cloud task.")
            if self.find_build(self.state["runtime"])[1] != "closed":
                raise LifecycleError("PostMQ no longer confirms the previously closed hosted build.")
            return True
        if not observed.idle:
            return None
        with tempfile.TemporaryDirectory(prefix="usage-", dir=self.root) as directory:
            path = Path(directory) / "accounting.jsonl"
            self.read(path)
            runtime = self.reporter.copilot_session_id(str(path))
            if runtime is None:
                raise LifecycleError("Copilot did not supply its authenticated SDK session identifier.")
            with path.open(encoding="utf-8") as source:
                had_turns = json.loads(source.readline()).get("data", {}).get("hadUserMessages")
            snapshots, complete = self.reporter._copilot_snapshots(str(path), runtime)
            if (not complete or type(had_turns) is not bool or (had_turns and not snapshots) or
                    len(snapshots) < self.state["count"] or digest(snapshots, self.state["count"]) != self.state["digest"]):
                raise LifecycleError("Copilot accounting is incomplete or changed. Existing usage remains intact.")
            if self.github.observe(allow_archived=True) != observed:
                return None
            build, status = self.find_build(runtime, observed.branch)
            self.report(path, runtime, build, snapshots)
        if not observed.archived_at or self.github.observe(allow_archived=True) != observed:
            return False
        if status == "active":
            self.call("end_build_session", {"build_session_id": build, "session_history_entry_markdown":
                      "Automatically closed after GitHub archived the bound hosted task."})
        if self.find_build(runtime)[1] != "closed":
            raise LifecycleError("PostMQ did not verify closure. Restart the relay to reconcile this archived task.")
        self.save(closed=True)
        return True


def create_lifecycle(github, root, reader, project, safe_env, *, server):
    reporter = load_reporter()
    credential = os.environ.get("POSTMQ_CLOUD_LIFECYCLE_CREDENTIAL")
    if not credential or not valid(ULID, project):
        raise LifecycleError("Set the project-scoped POSTMQ_CLOUD_LIFECYCLE_CREDENTIAL and pass --postmq-project.")
    endpoint = reporter._require_encrypted(os.environ.get("POSTMQ_MCP_URL") or reporter.DEFAULT_MCP_URL,
                                           "POSTMQ_MCP_URL")
    dotnet = shutil.which("dotnet")
    if not dotnet or not reader.is_absolute() or reader.name != "PostMQ.CopilotCloudUsage.dll" or not reader.is_file():
        raise LifecycleError("Build the pinned Copilot usage reader and pass its absolute DLL path.")
    mcp = reporter.McpClient(endpoint, credential)

    def read(path):
        # The SDK receives only the authenticated GitHub token on stdin. It never sees PostMQ keys.
        args = [dotnet, str(reader), github.target.repository, github.target.task, github.user, str(path), server]
        with subprocess.Popen(args, stdin=subprocess.PIPE, cwd=path.parent, env=safe_env, encoding="utf-8",
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=subprocess.CREATE_NO_WINDOW) as process:
            try:
                process.communicate(github.token + "\n", timeout=65)
            except subprocess.TimeoutExpired as error:
                # Kill the owned reader tree while its SDK runtime still has a parent.
                if process.poll() is None:
                    killer = Path(os.environ["SYSTEMROOT"]) / "System32/taskkill.exe"
                    try:
                        subprocess.run([str(killer), "/PID", str(process.pid), "/T", "/F"], timeout=5, check=True,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
                    finally:
                        process.kill()
                raise LifecycleError("The SDK accounting reader exceeded its deadline.") from error
            if process.returncode == 2:
                raise LifecycleError("The SDK reader rejected its arguments. Rebuild the reader from this kit version.")
            if process.returncode or not path.is_file():
                raise LifecycleError(f"The SDK could not read the bound hosted accounting snapshot (reader exit {process.returncode}).")

    def call(name, args):
        reporter._RUN.deadline = time.monotonic() + 12
        try:
            return mcp.call_tool(name, args)
        except reporter.ReportError as error:
            raise LifecycleError(f"PostMQ {name} failed. Check the Cloud lifecycle project credential.") from error

    return Lifecycle(github, root, project, endpoint, read, call)


class LifecycleMonitor:
    def __init__(self, lifecycle):
        self.lifecycle = lifecycle
        self.stop = threading.Event()
        self.archived = threading.Event()
        self.terminal_ready = threading.Event()
        self.turn_lock = threading.Lock()
        self.worker = threading.Thread(target=self.watch, name="postmq-cloud-lifecycle", daemon=True)

    def __enter__(self):
        self.worker.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.worker.join()

    def watch(self):
        previous = None
        noted = None
        failures = 0
        next_attempt = 0
        while not self.stop.is_set():
            try:
                with self.turn_lock:
                    if self.stop.is_set():
                        return
                    observed = self.lifecycle.github.observe(allow_archived=True)
                    if observed.archived_at:
                        self.archived.set()
                        return
                    if (self.terminal_ready.is_set() and observed.idle and observed != previous and
                            time.monotonic() >= next_attempt):
                        if self.lifecycle.reconcile(observed) is not None:
                            previous = observed
                            noted = None
                            failures = 0
            except Exception as error:
                message = str(error) if isinstance(error, LifecycleError) else type(error).__name__
                if message != noted:
                    print(f"Cloud usage reconciliation will retry. {message}", file=sys.stderr, flush=True)
                noted = message
                failures += 1
                next_attempt = time.monotonic() + min(60, 10 * failures)
            if self.stop.wait(10):
                return

    def finish_archive(self):
        for delay in (0, 2, 5):
            time.sleep(delay)
            try:
                observed = self.lifecycle.github.observe(allow_archived=True)
                if observed.archived_at and self.lifecycle.reconcile(observed):
                    print("PostMQ reconciled final usage and verified the archived Cloud build is closed.", flush=True)
                    return
            except Exception as error:
                message = str(error) if isinstance(error, LifecycleError) else type(error).__name__
                print(f"Cloud archive reconciliation will retry. {message}", file=sys.stderr, flush=True)
                continue
        raise LifecycleError("Archive stopped Wake. Final usage or closure is unconfirmed. Restart this relay to retry.")
