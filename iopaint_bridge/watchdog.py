# IOPaint Bridge watchdog (stdlib only, ASCII).
# Version: 1.4.1
#
# Started by the plug-in right after it auto-starts the IOPaint server.
# It watches the GIMP process: when GIMP exits, it terminates the
# server process group and removes the pid file, so no orphan IOPaint
# server is left behind after GIMP quits.
#
# Usage: watchdog.py <server_pid> <gimp_pid> <pid_file>
#
# The watchdog exits quietly when:
#   - the pid file no longer records <server_pid> (superseded/stopped)
#   - the server process is already gone AND GIMP is gone

import json
import os
import signal
import subprocess
import sys
import time

POLL_SEC = 2.0


def pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def pid_gone(pid):
    """True when the pid is dead, counting zombies as dead.

    A killed process whose parent has not reaped it stays visible to
    kill(pid, 0) as a zombie; for our purposes it is gone.
    """
    if not pid_alive(pid):
        return True
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="],
            capture_output=True, text=True, timeout=5,
        )
        return (out.stdout or "").strip().startswith("Z")
    except Exception:
        return False


def recorded_pid(pid_file):
    try:
        with open(pid_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return int(data.get("pid", 0))
    except Exception:
        return 0


def kill_server(server_pid):
    # The server was started with start_new_session=True, so it leads
    # its own process group; kill the group to catch any children.
    try:
        os.killpg(server_pid, signal.SIGTERM)
    except Exception:
        try:
            os.kill(server_pid, signal.SIGTERM)
        except Exception:
            return
    for _ in range(5):
        if pid_gone(server_pid):
            return
        time.sleep(1.0)
    try:
        os.killpg(server_pid, signal.SIGKILL)
    except Exception:
        try:
            os.kill(server_pid, signal.SIGKILL)
        except Exception:
            pass


def main(argv):
    if len(argv) != 4:
        return 2
    server_pid = int(argv[1])
    gimp_pid = int(argv[2])
    pid_file = argv[3]

    while True:
        time.sleep(POLL_SEC)
        # Superseded or explicitly stopped: the pid file is the
        # source of truth for "the server the plug-in manages".
        rec = recorded_pid(pid_file)
        if rec != server_pid:
            return 0
        if not pid_alive(gimp_pid):
            kill_server(server_pid)
            if recorded_pid(pid_file) == server_pid:
                try:
                    os.unlink(pid_file)
                except OSError:
                    pass
            return 0
        if pid_gone(server_pid):
            # Server died on its own while GIMP still runs: nothing
            # to clean up beyond the stale pid file.
            if recorded_pid(pid_file) == server_pid:
                try:
                    os.unlink(pid_file)
                except OSError:
                    pass
            return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
