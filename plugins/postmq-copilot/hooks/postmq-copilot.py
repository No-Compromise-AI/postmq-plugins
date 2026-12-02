#!/usr/bin/env python3
"""VS Code Copilot hook adapter. The hook's SDK session ID is authoritative."""
import datetime
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
BUILD_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")


def load(filename, name):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def git(cwd, *args, diagnostic=False):
    options = {"stderr": subprocess.DEVNULL, "errors": "strict"}
    if diagnostic:
        options.update(stderr=subprocess.PIPE, errors="replace",
                       env={**os.environ, "LC_ALL": "C", "LANGUAGE": "C"})
    return subprocess.check_output(["git", "-C", str(cwd), *args], encoding="utf-8", timeout=4,
                                   **options).strip()


def git_bash():
    if os.name != "nt":
        return shutil.which("bash")
    for part in os.get_exec_path():
        directory = Path(part)
        if directory.is_absolute() and (directory / "git.exe").is_file():
            root = directory.parent
            if (root / "bin/bash.exe").is_file() and (root / "usr/bin/bash.exe").is_file():
                return str(root / "bin/bash.exe")
    return None


def safe_replace(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def build_call(report, name, arguments):
    url = report._require_encrypted(os.environ.get("POSTMQ_MCP_URL") or report.DEFAULT_MCP_URL, "POSTMQ_MCP_URL")
    return report.McpClient(url, report._credential()).call_tool(name, arguments)


def transcript_for(hook, sdk_id):
    p = hook.get("transcriptPath")
    if not p:
        home = Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")
        p = home / "session-state" / sdk_id / "events.jsonl"
    path = Path(p)
    if path.is_absolute() and path.name == "events.jsonl" and path.parent.name == sdk_id:
        return path
    raise ValueError("Copilot supplied an unexpected usage transcript path.")


def plugin_workspace(cwd):
    # A user-level plugin can see other trusted repositories. Only an explicit local opt-in may use the inbox.
    try:
        root = git(cwd, "rev-parse", "--show-toplevel", diagnostic=True)
    except subprocess.CalledProcessError as error:
        if error.returncode == 128 and (error.stderr or "").startswith("fatal: not a git repository"):
            return None
        raise
    try:
        opted_in = git(cwd, "config", "--local", "--type=bool", "--get", "postmq.copilotPlugin", diagnostic=True)
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return None
        raise
    return Path(root).resolve(strict=True) if opted_in == "true" else None


def start(report, workspace, pointer, sdk_id):
    branch = git(workspace, "branch", "--show-current")
    if not branch:
        raise ValueError("Check out a branch before opening automatic PostMQ build state.")
    arguments = {
        "computer": f"{socket.gethostname()[:100]} (Copilot {sdk_id})",
        "branch": branch,
        "worktree_path": str(workspace),
        "client_name": "copilot",
        "intent": "VS Code Copilot workspace session",
    }
    project_id = os.environ.get("POSTMQ_PROJECT_ID")
    if project_id:
        arguments["project_id"] = project_id
    # The SDK timestamps are local. Keep the local request time through a timeout so
    # an idempotent retry can recover the boundary without using the server's clock.
    pending = pointer.with_name(f"pending-build-session-{sdk_id}")
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        timestamp = pending.read_text(encoding="utf-8").strip()
        elapsed = now - datetime.datetime.fromisoformat(timestamp)
        if not datetime.timedelta(0) <= elapsed <= datetime.timedelta(minutes=10):
            raise ValueError("The pending receipt is outside the retry window.")
    except (FileNotFoundError, ValueError, TypeError):
        timestamp = now.isoformat()
        safe_replace(pending, timestamp)
    response = build_call(report, "start_build_session", arguments)
    build_id = response.get("build_session_id")
    if not isinstance(build_id, str) or not BUILD_ID.fullmatch(build_id):
        raise ValueError("PostMQ did not return a build session ID.")
    old = pointer.read_text(encoding="utf-8").strip() if pointer.is_file() else None
    if old != build_id:
        boundary = pointer.with_name(f"build-session-boundaries-{sdk_id}")
        history = boundary.read_text(encoding="utf-8") if boundary.is_file() else ""
        if not history.strip().endswith(f" {build_id}"):
            safe_replace(boundary, history + f"{timestamp} {build_id}\n")
        safe_replace(pointer, build_id)
    pending.unlink(missing_ok=True)
    return build_id, response.get("current_state_markdown")


def run_report(report, hook, workspace, sdk_id):
    transcript = transcript_for(hook, sdk_id)
    if not transcript.is_file():
        return
    for inherited in ("CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR", "POSTMQ_BUILD_SESSION_ID"):
        os.environ.pop(inherited, None)
    return report.run({"session_id": sdk_id, "transcript_path": str(transcript), "cwd": str(workspace)},
                      explicit_transcript=True, agent="copilot")


def main():
    entered = time.monotonic()
    mode, *options = sys.argv[1:]
    if options not in ([], ["--plugin"]):
        raise ValueError("Unknown Copilot hook option.")
    hook = json.load(sys.stdin)
    sdk_id = hook.get("sessionId")
    if not isinstance(sdk_id, str) or not SESSION_ID.fullmatch(sdk_id):
        raise ValueError("Copilot hook did not provide its native session ID.")
    cwd = Path(hook["cwd"]).resolve(strict=True)
    # A plugin lives in the editor's cache. The SDK event selects the trusted workspace.
    try:
        workspace = plugin_workspace(cwd) if options else HERE.parents[2]
    except (OSError, subprocess.SubprocessError):
        if mode == "start":
            print(json.dumps({"additionalContext": "PostMQ could not read the local Git configuration. "
                              "Check that Git works in this workspace and that postmq.copilotPlugin is true, "
                              "then start a new Copilot chat."}))
        return
    if workspace is None:
        return
    if not cwd.is_relative_to(workspace):
        raise ValueError("Copilot hook workspace does not match its installed files.")

    if mode.startswith("wake-"):
        wake = load("postmq-copilot-wake.py", "postmq_copilot_wake")
        wake.lifecycle(mode, cwd if options else workspace, sdk_id, hook.get("timestamp"))
        return

    report = load("postmq-usage-reporter.py", "postmq_usage_reporter")
    # Use the reporter's existing timeout budget across MCP initialization and tools.
    # Reserve time before the native hook timeout to surface errors or write receipts.
    report._RUN.deadline = entered + (18 if mode == "start" else 12)
    common = Path(report._state_root(str(workspace)))
    pointer = common / ".agents/state" / f"active-build-session-{sdk_id}"
    if mode == "start":
        context = [f"PostMQ Copilot session ID: {sdk_id}."]
        try:
            build_id, state = start(report, workspace, pointer, sdk_id)
            context.append(f"PostMQ build session {build_id} is active. Use the start-session skill before material work.")
            if isinstance(state, str) and state:
                context.append(state[:12000])
        except (report.ReportError, subprocess.SubprocessError, ValueError, OSError):
            context.append("PostMQ could not open build state. Check the project credential, then resume the Copilot chat.")
        bash = git_bash()
        remaining = report._RUN.deadline - time.monotonic()
        if bash and remaining > 0:
            try:
                drift = subprocess.run([bash, (HERE / "postmq-session-start.sh").as_posix()],
                                       cwd=workspace, capture_output=True, encoding="utf-8",
                                       errors="replace", check=True, timeout=min(8, remaining))
                context.append(drift.stdout.strip())
            except (subprocess.SubprocessError, OSError):
                context.append("PostMQ could not read the local startup checks.")
        elif not bash:
            context.append("PostMQ startup checks require Git Bash on Windows.")
        else:
            context.append("PostMQ startup checks ran out of time. Run the startup checks from the start-session skill.")
        print(json.dumps({"additionalContext": "\n\n".join(context)}, ensure_ascii=True))
        return

    if not pointer.is_file():
        return
    build_id = pointer.read_text(encoding="utf-8").strip()
    if not BUILD_ID.fullmatch(build_id):
        raise ValueError("The local PostMQ build-session receipt is invalid.")
    try:
        if mode == "end":
            build_call(report, "end_build_session", {"build_session_id": build_id})
        elif mode == "usage":
            return run_report(report, hook, workspace, sdk_id)
        else:
            raise ValueError("Unknown Copilot hook event.")
    except report.ReportError as error:
        raise ValueError("PostMQ could not persist Copilot hook state.") from error


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, AttributeError, subprocess.SubprocessError) as error:
        print(f"PostMQ Copilot hook could not finish ({type(error).__name__}). Check the project credential and hook configuration.",
              file=sys.stderr)
        sys.exit(1)
