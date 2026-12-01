#!/usr/bin/env python3
"""Standalone test of the plug-in's client logic (no GIMP needed).

Run: python3 tests/test_client.py
Uses a fake 'iopaint' start command that launches tests/mock_iopaint.py,
exactly like the real flow: server down -> plug-in starts it via the
configured command -> inpaint round-trip -> stop via pid file.
"""
import base64
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_DIR = os.path.join(HERE, "..", "iopaint_bridge")
sys.path.insert(0, PLUGIN_DIR)

# Isolate the pid/log state into a temp dir.
os.environ["XDG_CONFIG_HOME"] = tempfile.mkdtemp(prefix="iopaint_bridge_test_")

import iopaint_bridge as ib  # noqa: E402

# Force the fallback state dir (no GIMP in this environment).
assert ib.GIMP_AVAILABLE is False
ib.state_dir = lambda: os.path.join(  # noqa: E731
    os.environ["XDG_CONFIG_HOME"], "iopaint-bridge")

URL = "http://127.0.0.1:9199"
PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAE"
    "hQGAhKmMIQAAAABJRU5ErkJggg=="
)

failures = []


def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        failures.append(name)


# 0. Plug-in source must be pure ASCII (GIMP drops some plug-ins otherwise).
src = open(os.path.join(PLUGIN_DIR, "iopaint_bridge.py"), encoding="utf-8").read()
check("plugin source is pure ASCII", all(ord(c) < 128 for c in src))
wsrc = open(os.path.join(PLUGIN_DIR, "watchdog.py"), encoding="utf-8").read()
check("watchdog source is pure ASCII", all(ord(c) < 128 for c in wsrc))

# 1. Server is down: model lookup returns None.
check("server down -> model None", ib.server_model(URL, timeout=1) is None)

# 2. ensure_server with a start command brings it up and writes a pid file.
# Simulate the GIMP host environment: a bogus PYTHONHOME pointing at a
# foreign Python tree must be scrubbed, or the child interpreter dies.
os.environ["PYTHONHOME"] = "/nonexistent/foreign-python"
start_cmd = "sh %s start --model=lama --port=9199" % os.path.join(
    HERE, "fake_iopaint.sh")
model, started_pid = ib.ensure_server(URL, start_cmd, True, timeout_s=30)
check("auto-start returned model 'lama'", model == "lama")
check("auto-start returned a pid", isinstance(started_pid, int))
check("pid file written", ib.read_pid_record() is not None)

# 3. Second call sees the running server and does not start another one.
model2, started2 = ib.ensure_server(URL, start_cmd, True, timeout_s=5)
check("second ensure_server reuses server", model2 == "lama" and started2 is None)

# 4. Inpaint round-trip: mock echoes the image after validating the mask.
result = ib.inpaint(URL, PNG_1PX, PNG_1PX, hd_strategy="Crop", timeout_s=10)
check("inpaint round-trip echoes image", result == PNG_1PX)

# 5. Bad hd_strategy falls back to Crop instead of failing.
result2 = ib.inpaint(URL, PNG_1PX, PNG_1PX, hd_strategy="bogus", timeout_s=10)
check("bad hd_strategy falls back to Crop", result2 == PNG_1PX)

# 5b. HD strategy numeric parameters are passed through to the server.
ib.inpaint(URL, PNG_1PX, PNG_1PX, hd_strategy="Crop", crop_margin=64,
           crop_trigger_size=500, resize_limit=1024, timeout_s=10)
last = ib.http_get_json(URL + "/api/v1/last-request", timeout=5)
check("crop params passed through",
      last.get("hd_strategy_crop_margin") == 64
      and last.get("hd_strategy_crop_trigger_size") == 500
      and last.get("hd_strategy_resize_limit") == 1024)

# 6. stop_server kills exactly the recorded process and cleans up.
msg = ib.stop_server()
check("stop_server reports stopped", "stopped" in msg)
check("pid file removed", ib.read_pid_record() is None)
check("server down after stop", ib.server_model(URL, timeout=1) is None)

# 7. ensure_server without a command fails with a helpful message.
try:
    ib.ensure_server(URL, "", True, timeout_s=5)
    check("no command -> RuntimeError", False)
except RuntimeError as e:
    check("no command -> RuntimeError", "no start command" in str(e))

# 8. Watchdog: when the (fake) GIMP process exits, the server it was
# watching is terminated and the pid file is removed.
import subprocess as _sp
import time as _time

# Children here must not inherit the bogus PYTHONHOME set in test 2;
# a real interpreter dies on it (that is the point of test 2).
clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONHOME"}
fake_gimp = _sp.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                      env=clean_env)
fake_server = _sp.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True, env=clean_env)
ib.write_pid_record(fake_server.pid, "sleep", URL)
watchdog = _sp.Popen(
    [sys.executable, os.path.join(PLUGIN_DIR, "watchdog.py"),
     str(fake_server.pid), str(fake_gimp.pid), ib.pid_file_path()],
    stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, start_new_session=True,
    env=clean_env)
_time.sleep(0.5)
check("watchdog: server alive while GIMP alive",
      fake_server.poll() is None)
fake_gimp.kill()
fake_gimp.wait()
deadline = _time.time() + 15
while _time.time() < deadline and fake_server.poll() is None:
    _time.sleep(0.25)
check("watchdog: server stopped after GIMP exit",
      fake_server.poll() is not None)
check("watchdog: pid file removed", ib.read_pid_record() is None)
try:
    watchdog.wait(timeout=10)
except Exception:
    watchdog.kill()
    check("watchdog: exits after cleanup", False)
else:
    check("watchdog: exits after cleanup", True)

print()
if failures:
    print("FAILURES:", failures)
    sys.exit(1)
print("ALL TESTS PASSED")
