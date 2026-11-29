"""Observe an already-started worker; never read or write its ACP pipes."""

import os
from pathlib import Path
import select
import signal
import stat
import threading
import json
import sys
import subprocess

PROGRAM = "/opt/agensh-profiler"
HOME = Path("/opt/profiler-home")
STORE = Path("/profiler")


def prepare(uid, gid):
    # This private control HOME is separate from the archived Copilot HOME.
    # The one mounted data store is shared only by workers of this experiment.
    mounts = {
        row.split()[4] for row in Path("/proc/self/mountinfo").read_text().splitlines()
    }
    for path in (STORE, HOME):
        if str(path) not in mounts or not stat.S_ISDIR(path.lstat().st_mode):
            raise RuntimeError(f"missing profiler mount: {path}")
        os.chown(path, uid, gid, follow_symlinks=False)
    # Never follow worker-controlled links or write worker config as root.
    subprocess.run(
        ["python3", "-B", __file__], user=uid, group=gid, extra_groups=(), check=True
    )
    kind = os.environ.get("AGENT_KIND", "copilot")
    if kind == "copilot":
        return ["--plugin-dir", PROGRAM + "/plugin"]
    if kind == "codex":
        # Register native hooks in this worker's CODEX_HOME, not in the host or
        # the profiler's control HOME. The profiler owns registration and OTLP.
        subprocess.run(
            [PROGRAM + "/agent-profiler", "_prepare-codex-worker", str(HOME / ".agent-profiler")],
            user=uid, group=gid, extra_groups=(), check=True,
            env=dict(os.environ, PATH="/opt/codex/node_modules/.bin:/opt/agentrt/bin:/usr/bin:/bin"),
        )
        return []
    raise ValueError(f"unsupported profiling runtime: {kind}")


class Observation:
    """One connection; the status channel is independent of the ACP stream."""

    def __init__(self, process, status):
        self.proc, self.status = process, status
        self.bound = threading.Event()
        self.recording = None
        self.first_turn = False
        self.monitor = threading.Thread(target=self._monitor, daemon=True)
        self.monitor.start()

    def _monitor(self):
        with self.proc.stdout as lines:
            for line in lines:
                if line == b"bound\n" and not self.bound.is_set():
                    self.bound.set()
                else:
                    try:
                        ref = json.loads(line)
                        if (not self.bound.is_set() or self.recording is not None
                            or not isinstance(ref, dict) or set(ref) != {"provider", "session", "segment"}
                            or not all(isinstance(v, str) and v for v in ref.values())):
                            raise ValueError
                        self.recording = ref
                    except (ValueError, UnicodeError):
                        self.status.fail("observer rejected the native session binding or final receipt")
        if not self.bound.is_set():
            self.status.fail("observer exited without a verified session binding")

    def turn_finished(self):
        if self.first_turn:
            return
        self.first_turn = True

        def confirm():
            if not self.bound.wait(6):  # native hook deadline; never block ACP
                self.status.fail(
                    "first prompt completed without a verified session binding"
                )

        threading.Thread(target=confirm, daemon=True).start()

    def finish(self):
        try:
            rc = self.proc.wait(timeout=55)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait()
            self.status.fail("profiler finalization timed out")
            return
        self.monitor.join(timeout=1)
        if rc or self.monitor.is_alive() or self.recording is None:
            self.status.fail(
                f"profiler exited {rc} without a complete verified recording"
            )
        else:
            self.status.record(self.recording)


class Status:
    def __init__(self, archive):
        self.path = archive / "profiler.json"
        self.reason = ""
        self.recordings = []
        self.lock = threading.Lock()
        self._write("pending")

    def _write(self, state):
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps(
                    {
                        "status": state,
                        "reason": self.reason,
                        "completed_connections": len(self.recordings),
                        "recordings": self.recordings,
                    }
                )
                + "\n"
            )
            tmp.replace(self.path)
        except OSError as error:
            # Missing/unreadable receipts fail the launch summary. They must
            # not prevent the bridge from preserving HOME and /work.
            self.reason = f"cannot persist observation receipt: {error}"
            print(f"[profiler] {self.reason}", file=sys.stderr, flush=True)

    def fail(self, reason):
        with self.lock:
            if not self.reason:
                self.reason = str(reason)
                self._write("incomplete")
                print(
                    f"[profiler] incomplete: {self.reason}", file=sys.stderr, flush=True
                )

    def finish(self):
        with self.lock:
            if not self.recordings and not self.reason:
                self.reason = "no finalized recording"
            self._write("incomplete" if self.reason else "complete")

    def record(self, ref):
        with self.lock:
            self.recordings.append(ref)
            self._write("incomplete" if self.reason else "pending")


def attach(pid, uid, gid, name, status):
    proc = subprocess.Popen(
        [
            PROGRAM + "/agent-profiler",
            "attach",
            str(pid),
            "--data-root",
            str(STORE),
            "--name",
            name,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        user=uid,
        group=gid,
        extra_groups=(),
        start_new_session=True,
        env=dict(
            os.environ, HOME=str(HOME), AGENT_PROFILER_OBSERVER_DIR="/run/profiler-io"
        ),
    )
    if (
        select.select([proc.stdout], [], [], 10)[0]
        and proc.stdout.readline() == b"ready\n"
    ):
        return Observation(proc, status)
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    proc.stdout.close()
    raise RuntimeError("profiler did not register the worker PID")


if __name__ == "__main__":
    if not os.getuid():
        raise SystemExit(
            "initialize the worker profiler configuration as the worker UID"
        )
    os.umask(0o077)
    config = HOME / ".agent-profiler" / "config.toml"
    config.parent.mkdir(exist_ok=True)
    try:
        with config.open("x") as out:
            out.write("enabled = true\ninterval_seconds = 1.0\n")
    except FileExistsError:
        pass
