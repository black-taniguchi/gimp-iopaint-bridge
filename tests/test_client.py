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

# 9. PNG ICC profile transplant: the result PNG must carry the
# source image's profile so GIMP does not color-convert its values
# when loading it back as a layer.
import struct as _struct
import zlib as _zlib


def _mk_chunk(ctype, data):
    return (_struct.pack(">I", len(data)) + ctype + data
            + _struct.pack(">I", _zlib.crc32(ctype + data) & 0xFFFFFFFF))


def _mk_png(extra_chunks):
    ihdr = _mk_chunk(b"IHDR",
                     _struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    idat = _mk_chunk(b"IDAT", _zlib.compress(b"\x00\x00\x00\x00"))
    iend = _mk_chunk(b"IEND", b"")
    return (b"\x89PNG\r\n\x1a\n" + ihdr + b"".join(extra_chunks)
            + idat + iend)


_iccp_data = b"FakeProfile\x00\x00" + _zlib.compress(b"FAKE-ICC-BYTES")
_png_dir = tempfile.mkdtemp(prefix="iopaint_bridge_png_")
_src_png = os.path.join(_png_dir, "src.png")
_dst_png = os.path.join(_png_dir, "dst.png")
with open(_src_png, "wb") as f:
    f.write(_mk_png([_mk_chunk(b"iCCP", _iccp_data)]))
with open(_dst_png, "wb") as f:
    f.write(_mk_png([]))
check("png transplant: reports success",
      ib.transplant_png_profile(_src_png, _dst_png) is True)
with open(_dst_png, "rb") as f:
    _chunks = ib._png_chunks(f.read())
check("png transplant: iCCP inserted verbatim",
      _chunks is not None
      and any(c == b"iCCP" and raw[8:-4] == _iccp_data
              for c, raw in _chunks))
check("png transplant: IHDR first, IDAT preserved",
      _chunks is not None and _chunks[0][0] == b"IHDR"
      and any(c == b"IDAT" for c, raw in _chunks))
with open(_src_png, "wb") as f:
    f.write(_mk_png([]))
with open(_dst_png, "wb") as f:
    f.write(_mk_png([]))
_before = open(_dst_png, "rb").read()
check("png transplant: no profile in source -> False",
      ib.transplant_png_profile(_src_png, _dst_png) is False)
check("png transplant: destination untouched on no-op",
      open(_dst_png, "rb").read() == _before)
with open(_dst_png, "wb") as f:
    f.write(b"not a png at all")
check("png transplant: non-PNG destination -> False",
      ib.transplant_png_profile(_src_png, _dst_png) is False)

# 10. ICC extraction (JPEG APP2 / PNG iCCP) and PNG stamping: the
# fallback profile source when the exported PNG carries none.
_fake_icc = b"\x00\x00\x02\x18lcms" + b"FAKE-PROFILE-BODY" * 4
_seg_data = b"ICC_PROFILE\x00" + bytes([1, 1]) + _fake_icc
_jpeg_bytes = (b"\xff\xd8"
               + b"\xff\xe2" + _struct.pack(">H", len(_seg_data) + 2)
               + _seg_data
               + b"\xff\xda")
_src_jpg = os.path.join(_png_dir, "src.jpg")
with open(_src_jpg, "wb") as f:
    f.write(_jpeg_bytes)
check("icc: extracted from JPEG APP2 segments",
      ib.extract_icc_from_file(_src_jpg) == _fake_icc)
with open(_src_png, "wb") as f:
    f.write(_mk_png([_mk_chunk(b"iCCP", _iccp_data)]))
check("icc: extracted from PNG iCCP",
      ib.extract_icc_from_file(_src_png) == b"FAKE-ICC-BYTES")
with open(_dst_png, "wb") as f:
    f.write(_mk_png([]))
check("icc: stamp PNG with raw ICC bytes",
      ib.stamp_png_with_icc(_dst_png, _fake_icc) is True)
check("icc: stamped PNG reads back the same profile",
      ib.extract_icc_from_file(_dst_png) == _fake_icc)
check("icc: missing file -> None",
      ib.extract_icc_from_file(os.path.join(_png_dir, "nope.jpg")) is None)

# 11. Debug file keeping: the exact sent/received bytes survive.
_dbg_src = os.path.join(_png_dir, "dbg_src.bin")
with open(_dbg_src, "wb") as f:
    f.write(b"sent-bytes")
_dbg_dir = os.path.join(_png_dir, "debug", "20261202-020000")
_copied = ib.copy_debug_files(_dbg_dir, {
    "input.png": _dbg_src,
    "mask.png": os.path.join(_png_dir, "missing.png"),
    "result.png": None})
check("debug: only existing files copied", _copied == ["input.png"])
check("debug: copied bytes identical",
      open(os.path.join(_dbg_dir, "input.png"), "rb").read()
      == b"sent-bytes")

# 12. ICC shape check: the gate for trusting parasite bytes as a
# profile before stamping them into the result PNG.
_fake_profile = bytearray(256)
_fake_profile[0:4] = _struct.pack(">I", 256)
_fake_profile[36:40] = b"acsp"
check("icc shape: well-formed header accepted",
      ib.looks_like_icc(bytes(_fake_profile)) is True)
_bad = bytearray(_fake_profile)
_bad[0:4] = _struct.pack(">I", 999)
check("icc shape: size mismatch rejected",
      ib.looks_like_icc(bytes(_bad)) is False)
check("icc shape: too short rejected",
      ib.looks_like_icc(b"\x00\x00\x02\x18") is False)
check("icc shape: None rejected", ib.looks_like_icc(None) is False)

# 13. GI byte-blob coercion and the first-call retry: bindings
# hand back lists of ints, GLib.Bytes-like objects, or nothing on
# the first call of a fresh object.
check("coerce: bytes pass through",
      ib.coerce_to_bytes(b"\x01\x02") == b"\x01\x02")
check("coerce: int list, values masked to bytes",
      ib.coerce_to_bytes([0, 0, 2, 24, 300]) == b"\x00\x00\x02\x18\x2c")
check("coerce: None -> empty", ib.coerce_to_bytes(None) == b"")


class _FakeBytes:
    def get_data(self):
        return b"\xaa\xbb"


check("coerce: GLib.Bytes-like unwrapped",
      ib.coerce_to_bytes(_FakeBytes()) == b"\xaa\xbb")
_flaky_calls = []


def _flaky():
    _flaky_calls.append(1)
    return [] if len(_flaky_calls) == 1 else [65, 66]


check("call_bytes: empty first call retried",
      ib._call_bytes(_flaky) == b"AB" and len(_flaky_calls) == 2)
check("call_bytes: raising getter -> empty",
      ib._call_bytes(lambda: 1 / 0) == b"")

print()
if failures:
    print("FAILURES:", failures)
    sys.exit(1)
print("ALL TESTS PASSED")
