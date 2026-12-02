"""Own the VS Code Wake receiver and resolve the exact Copilot-backed chat."""
from collections import deque
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID, uuid4

HERE = Path(__file__).resolve().parent


def load_receiver():
    spec = importlib.util.spec_from_file_location("postmq_wake", HERE / "postmq-wake.py")
    wake = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = wake
    spec.loader.exec_module(wake)
    return wake


def session_resource(storage, sdk_id):
    """VS Code 1.147 stores the default chat's SDK id in this read-only mapping."""
    matches = []
    for folder in storage.iterdir():
        try:
            identifier = str(UUID(folder.name))
        except ValueError:
            continue
        database = folder / "session.db"
        if not database.is_file():
            continue
        try:
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
                rows = db.execute("SELECT value FROM session_metadata WHERE key = 'defaultChatProviderData'"
                                  " AND turn_id IS NULL").fetchall()
            if len(rows) == 1 and json.loads(rows[0][0]).get("sdkSessionId") == sdk_id:
                matches.append(identifier)
        except (sqlite3.Error, ValueError, TypeError, AttributeError):
            continue
    return f"ahp-session:/{matches[0]}" if len(matches) == 1 else None


def claim(path):
    import msvcrt
    handle = path.open("a+b")
    try:
        # Windows supports locking a region beyond EOF. There is no shared byte to initialize.
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        handle.close()
        return None


def wait_for_claim(path, stop):
    while not stop.is_set():
        lease = claim(path)
        if lease is not None:
            return lease
        if stop.wait(0.5):
            break
    return None


def is_enabled(path, generation):
    try:
        return path.read_text(encoding="utf-8") == generation
    except FileNotFoundError:
        return False


def write_registration(path, generation):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as marker:
            marker.write(generation)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def register(path, mode, timestamp):
    try:
        previous = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        previous = ""
    previous_timestamp, _, _ = previous.partition(":")
    if previous_timestamp.isdecimal() and int(previous_timestamp) >= timestamp:
        return None
    generation = f"{timestamp}:{uuid4().hex if mode == 'wake-start' else '-'}"
    write_registration(path, generation)
    return generation


def prune_retired(root):
    # Keep recent receipts against out-of-order hooks, and logs available for diagnosis.
    cutoff = time.time() - 30 * 24 * 60 * 60
    for marker in root.glob("copilot-*.registration"):
        if not re.fullmatch(r"copilot-[0-9a-f-]{36}", marker.stem) or marker.is_symlink():
            continue
        try:
            if marker.stat().st_mtime >= cutoff or not marker.read_text(encoding="utf-8").endswith(":-"):
                continue
            for suffix in (".cursor", ".log", ".registration"):
                marker.with_suffix(suffix).unlink(missing_ok=True)
        except (OSError, UnicodeError):
            # Windows can hold a log open during teardown. Try at the next startup.
            continue


def lifecycle(mode, workspace, sdk_id, timestamp):
    if os.name != "nt":
        raise ValueError("The VS Code Copilot Wake adapter requires the Windows editor.")
    wake = load_receiver()
    root = Path(wake.state_dir())
    if mode not in ("wake-start", "wake-end"):
        raise ValueError("Unknown Copilot Wake hook event.")
    # Native camelCase Copilot hooks use Unix milliseconds, as verified in VS Code 1.147.
    if type(timestamp) is not int or timestamp <= 0:
        raise ValueError("Copilot Wake requires the native hook timestamp.")
    enabled = root / f"copilot-{sdk_id}.registration"
    deadline = time.monotonic() + 2
    lock = root / "copilot-lifecycle.lock"
    lease = claim(lock)
    while lease is None and time.monotonic() < deadline:
        time.sleep(0.05)
        lease = claim(lock)
    if lease is None:
        raise ValueError("Another Copilot Wake lifecycle event is still registering.")
    # Serialize the receipt update and compare native hook times. A late end hook
    # from a previous run must not retire a generation that has already resumed.
    with lease:
        generation = register(enabled, mode, timestamp)
        if mode == "wake-start":
            prune_retired(root)
    if mode == "wake-end" or generation is None:
        return
    with (root / f"copilot-{sdk_id}.log").open("ab") as log:
        subprocess.Popen([sys.executable, str(__file__), str(workspace), sdk_id, generation],
                         cwd=workspace, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         close_fds=True, creationflags=subprocess.DETACHED_PROCESS |
                         subprocess.CREATE_NEW_PROCESS_GROUP)


def worker(workspace, sdk_id, generation):
    with tempfile.TemporaryDirectory(prefix="postmq-copilot-host-", ignore_cleanup_errors=True) as cache:
        listen(workspace, sdk_id, generation, Path(cache) / "PostMqCopilotAgentHost.dll")


def listen(workspace, sdk_id, generation, assembly):
    wake = load_receiver()
    root = Path(wake.state_dir())
    enabled = root / f"copilot-{sdk_id}.registration"
    powershell = shutil.which("pwsh")
    if not powershell or not shutil.which("code"):
        raise ValueError("VS Code Wake requires code and PowerShell 7 on PATH.")
    server = os.environ.get("POSTMQ_COPILOT_MCP_NAME", "postmq")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", server):
        raise ValueError("Invalid PostMQ Copilot MCP server name.")
    try:
        credential_hash = hashlib.sha256(wake.credential().encode()).hexdigest()
    except wake.FatalStreamError:
        raise ValueError("No usable PostMQ Wake credential.") from None
    storage = Path(os.environ["APPDATA"]) / "Code" / "agentSessionData"
    done = threading.Event()
    active = threading.Event()

    def bridge(target, notice=None):
        arguments = [powershell, "-NoLogo", "-NoProfile", "-File", str(HERE / "copilot-agent-host.ps1"),
                     "-Session", target, "-Directory", str(workspace),
                     "-Assembly", str(assembly)]
        if notice is None:
            arguments.append("-Check")
        try:
            result = subprocess.run(arguments, input=notice or "", encoding="utf-8",
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
        except (OSError, subprocess.SubprocessError):
            return 1
        return result.returncode

    def retire():
        registration = claim(root / "copilot-lifecycle.lock")
        if registration is not None:
            with registration:
                if is_enabled(enabled, generation):
                    write_registration(enabled, generation.partition(":")[0] + ":-")

    def watch():
        # SessionStart can arrive before the SDK mapping commits. After it is visible, an
        # archive retires this generation even if VS Code never sends SessionEnd.
        last_seen = time.monotonic()
        next_check = 0.0
        try:
            while not done.wait(0.5):
                if not is_enabled(enabled, generation):
                    return
                now = time.monotonic()
                if now < next_check:
                    continue
                target = session_resource(storage, sdk_id) if storage.is_dir() else None
                status = bridge(target) if target else 1
                if status == 2:
                    retire()
                    print("VS Code archived the Wake chat. Released its inbox.", flush=True)
                    return
                if status == 0:
                    active.set()
                    last_seen = time.monotonic()
                elif time.monotonic() - last_seen >= (180 if active.is_set() else 45):
                    retire()
                    print("VS Code no longer confirms the Wake chat. Resume it to reconnect.", flush=True)
                    return
                next_check = time.monotonic() + (60 if active.is_set() else 2)
        except OSError:
            print("Could not read the Copilot Wake registration. Resume the chat to reconnect.", flush=True)
        finally:
            done.set()

    threading.Thread(target=watch, daemon=True).start()
    while not done.is_set() and not active.wait(0.5):
        pass
    lease = wait_for_claim(root / f"copilot-inbox-{credential_hash}.lock", done)
    if lease is None:
        return
    with lease:
        cursor_path = root / f"copilot-{sdk_id}.cursor"
        told = cursor_path.read_text(encoding="utf-8") if cursor_path.is_file() else None
        turns = deque()
        try:
            for kind, body, cursor in wake.coalesced_wakes(stop=done.is_set, client="copilot"):
                if done.is_set():
                    return
                if kind != "wake" or not cursor or cursor == told:
                    continue
                now = time.monotonic()
                while turns and now - turns[0] >= 3600:
                    turns.popleft()
                if len(turns) >= 12:
                    wake.notify("PostMQ", wake.summary(body))
                    continue
                target = session_resource(storage, sdk_id)
                if done.is_set() or not is_enabled(enabled, generation):
                    return
                if not target:
                    print("Wake held: no unambiguous VS Code chat owns this Copilot session.", flush=True)
                    continue
                notice = (f"{wake.wake_prompt(body)} Use only the {server} MCP server for this wake. "
                          "If it is unavailable, report that and leave the inbox alone.")
                status = bridge(target, notice)
                if status == 2:
                    retire()
                    print("VS Code archived the Wake chat. Released its inbox.", flush=True)
                    return
                if status == 0:
                    cursor_path.write_text(cursor, encoding="utf-8")
                    told = cursor
                    turns.append(now)
                    print("Queued one PostMQ wake in the verified VS Code chat.", flush=True)
                else:
                    print("Wake held: VS Code did not confirm the queued input.", flush=True)
        except wake.FatalStreamError as error:
            raise RuntimeError("The PostMQ Wake stream could not stay connected.") from error
        finally:
            done.set()


if __name__ == "__main__":
    try:
        workspace, sdk_id, generation = sys.argv[1:]
        if str(UUID(sdk_id)) != sdk_id:
            raise ValueError("Invalid Copilot session identity")
        worker(Path(workspace).resolve(), sdk_id, generation)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"PostMQ Copilot Wake stopped ({type(error).__name__}). Check its credential and local VS Code host.",
              file=sys.stderr)
        sys.exit(1)
