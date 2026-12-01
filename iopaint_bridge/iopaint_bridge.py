#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Version: 1.9.7
#
# IOPaint Bridge - a GIMP 3 plug-in that sends the current selection to a
# locally running IOPaint server (LaMa etc.) and inserts the result as a
# new layer. Deep Erase style, but the heavy lifting lives in IOPaint:
#
#   GIMP plug-in (thin client, stdlib only)
#     -> HTTP  http://127.0.0.1:9090/api/v1/inpaint
#     -> IOPaint server (its own venv, started with a configurable command)
#
# The plug-in never imports torch/scipy/PIL, so the Python environment of
# IOPaint (venv, system, docker, ...) is fully decoupled from GIMP's own
# bundled Python. If the server is not running, the plug-in can start it
# with the "start command" from the settings dialog, e.g.:
#
#   /Users/you/Documents/iopaint_venv/bin/iopaint start --model=lama --device=mps --port=9090
#
# NOTE: keep this file pure ASCII. Non-ASCII bytes in a GIMP Python
# plug-in have been observed to make GIMP silently drop the plug-in on
# some platforms (documented by the Deep Erase project).
#
# License: GPL-3.0-or-later.

import base64
import json
import os
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib

# ---------------------------------------------------------------------------
# GIMP imports are guarded so that the pure-stdlib client logic below can
# be imported and unit-tested outside GIMP (see tests/).
# ---------------------------------------------------------------------------
GIMP_AVAILABLE = False
try:
    import gi

    gi.require_version("Gimp", "3.0")
    from gi.repository import Gimp

    gi.require_version("Gegl", "0.4")
    from gi.repository import Gegl
    from gi.repository import Gio
    from gi.repository import GLib
    from gi.repository import GObject

    GIMP_AVAILABLE = True
except Exception:  # pragma: no cover - outside GIMP there is no typelib
    Gimp = None
    Gegl = None
    Gio = None
    GLib = None
    GObject = None

PLUGIN_ID = "iopaint-bridge"
PLUGIN_VERSION = "1.9.7"
PROC_ERASE = "plug-in-iopaint-bridge-erase"
PROC_STOP = "plug-in-iopaint-bridge-stop-server"

DEFAULT_SERVER_URL = "http://127.0.0.1:9090"
HD_STRATEGIES = ("Original", "Resize", "Crop")


# ===========================================================================
# Pure-stdlib IOPaint client / server management.
# Nothing in this section touches GIMP, so it can be tested standalone.
# ===========================================================================

def state_dir():
    """Directory for the pid file and the server log.

    Prefers the GIMP config directory when running inside GIMP, falls
    back to ~/.config/iopaint-bridge for standalone testing.
    """
    if GIMP_AVAILABLE:
        try:
            d = Gimp.directory()
            if d:
                return d
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), ".config", PLUGIN_ID)


def pid_file_path():
    return os.path.join(state_dir(), PLUGIN_ID + "-server.json")


def log_file_path():
    return os.path.join(state_dir(), PLUGIN_ID + "-server.log")


def normalize_base_url(url):
    url = (url or "").strip()
    if not url:
        url = DEFAULT_SERVER_URL
    return url.rstrip("/")


def http_get_json(url, timeout=3):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
    return json.loads(body.decode("utf-8"))


def server_model(base_url, timeout=3):
    """Return the current model name if an IOPaint server answers, else None."""
    base = normalize_base_url(base_url)
    try:
        info = http_get_json(base + "/api/v1/model", timeout=timeout)
        if isinstance(info, dict):
            return str(info.get("name") or "unknown")
    except Exception:
        pass
    try:
        cfg = http_get_json(base + "/api/v1/server-config", timeout=timeout)
        if isinstance(cfg, dict) and cfg:
            return "unknown"
    except Exception:
        pass
    return None


def read_pid_record():
    try:
        with open(pid_file_path(), "r", encoding="utf-8") as f:
            rec = json.load(f)
        if isinstance(rec, dict) and "pid" in rec:
            return rec
    except Exception:
        pass
    return None


def write_pid_record(pid, command, base_url, watchdog_pid=None):
    os.makedirs(state_dir(), exist_ok=True)
    rec = {
        "pid": pid,
        "command": command,
        "server_url": base_url,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "plugin_version": PLUGIN_VERSION,
        "watchdog_pid": watchdog_pid,
    }
    with open(pid_file_path(), "w", encoding="utf-8") as f:
        json.dump(rec, f, indent=2)
    return rec


def process_command_line(pid):
    """Best-effort command line of a pid (POSIX), '' when unknown."""
    try:
        out = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=5,
        )
        return (out.stdout or "").strip()
    except Exception:
        return ""


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def watchdog_script_path():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "watchdog.py")


def gimp_host_pid():
    """PID of the GIMP process hosting this plug-in.

    Plug-in processes are spawned by GIMP, so our parent pid is GIMP.
    When that is not usable (already reparented to init), fall back to
    looking up a process named like GIMP via pgrep. Returns 0 when
    unknown; the watchdog is only started with a plausible pid.
    """
    ppid = os.getppid()
    if ppid > 1:
        return ppid
    try:
        out = subprocess.run(
            ["pgrep", "-x", "GIMP"],
            capture_output=True, text=True, timeout=5,
        )
        for token in (out.stdout or "").split():
            return int(token)
    except Exception:
        pass
    return 0


def start_watchdog(server_pid):
    """Spawn the watchdog that stops the server when GIMP exits.

    Returns the watchdog pid, or None when it could not be started
    (the server still works; it just will not auto-stop with GIMP).
    The watchdog runs on the same interpreter as this plug-in (inside
    GIMP that is GIMP's bundled Python) and needs stdlib only.
    """
    script = watchdog_script_path()
    gimp_pid = gimp_host_pid()
    if not os.path.isfile(script) or gimp_pid <= 1:
        return None
    try:
        log = open(log_file_path(), "ab")
        try:
            proc = subprocess.Popen(
                [sys.executable, script, str(server_pid),
                 str(gimp_pid), pid_file_path()],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            log.close()
        return proc.pid
    except Exception:
        return None


def start_server(command, base_url, timeout_s=120, progress=None):
    """Start IOPaint with the user-configured command and wait for it.

    Returns (pid, model_name). Raises RuntimeError on failure.
    The server is detached (new session) so it survives the plug-in
    process, which exits after every run.
    """
    command = (command or "").strip()
    if not command:
        raise RuntimeError(
            "IOPaint server is not running and no start command is set.\n"
            "Start IOPaint yourself, or set the start command in the "
            "plug-in dialog, e.g.:\n"
            "/path/to/iopaint_venv/bin/iopaint start --model=lama "
            "--device=mps --port=9090"
        )
    argv = shlex.split(os.path.expanduser(os.path.expandvars(command)))
    if not argv:
        raise RuntimeError("Start command is empty after parsing.")

    # Scrub Python-related environment variables inherited from the
    # host process. When this plug-in runs inside GIMP, GIMP sets
    # PYTHONHOME to its own bundled Python (e.g. 3.14), which fatally
    # breaks the venv interpreter of IOPaint (e.g. 3.10) at startup:
    # it looks for its stdlib under GIMP's tree and dies with
    # "No module named 'encodings'".
    child_env = {
        k: v for k, v in os.environ.items()
        if k not in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE")
    }

    os.makedirs(state_dir(), exist_ok=True)
    log = open(log_file_path(), "ab")
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            cwd=os.path.expanduser("~"),
            env=child_env,
        )
    finally:
        log.close()

    write_pid_record(proc.pid, command, base_url)

    deadline = time.time() + max(5, int(timeout_s))
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                "IOPaint exited immediately with code %s.\n"
                "See the server log: %s" % (proc.returncode, log_file_path())
            )
        model = server_model(base_url, timeout=2)
        if model is not None:
            # Arm the watchdog: when GIMP exits, it stops this server
            # so no orphan IOPaint is left running.
            watchdog_pid = start_watchdog(proc.pid)
            write_pid_record(proc.pid, command, base_url,
                             watchdog_pid=watchdog_pid)
            return proc.pid, model
        if progress:
            progress("Waiting for IOPaint server to start...")
        time.sleep(0.5)
    raise RuntimeError(
        "IOPaint did not answer within %s seconds.\n"
        "See the server log: %s" % (timeout_s, log_file_path())
    )


def ensure_server(base_url, command, auto_start, timeout_s=120, progress=None):
    """Return (model_name, started_pid_or_None)."""
    base = normalize_base_url(base_url)
    model = server_model(base, timeout=3)
    if model is not None:
        return model, None
    if not auto_start:
        raise RuntimeError(
            "IOPaint server is not answering at %s and auto-start is off.\n"
            "Start IOPaint first, or enable auto-start." % base
        )
    pid, model = start_server(command, base, timeout_s, progress=progress)
    return model, pid


def stop_server():
    """Stop the server recorded in the pid file. Returns a message string."""
    rec = read_pid_record()
    if not rec:
        return "No IOPaint server started by this plug-in was found."
    pid = int(rec.get("pid", 0))
    if pid <= 0 or not pid_alive(pid):
        try:
            os.remove(pid_file_path())
        except OSError:
            pass
        return "Recorded server (pid %s) is no longer running." % pid
    cmdline = process_command_line(pid)
    if cmdline and "iopaint" not in cmdline.lower():
        return (
            "Refusing to stop pid %s: its command line does not look like "
            "IOPaint (%s)." % (pid, cmdline)
        )
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except Exception:
        os.kill(pid, signal.SIGTERM)
    for _ in range(20):
        if not pid_alive(pid):
            break
        time.sleep(0.25)
    watchdog_pid = rec.get("watchdog_pid")
    if watchdog_pid:
        try:
            os.kill(int(watchdog_pid), signal.SIGTERM)
        except Exception:
            pass
    try:
        os.remove(pid_file_path())
    except OSError:
        pass
    return "IOPaint server (pid %s) stopped." % pid


def _clamp_int(value, lo, hi, default):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


def inpaint(base_url, image_bytes, mask_bytes, hd_strategy="Crop",
            crop_margin=128, crop_trigger_size=800, resize_limit=1280,
            timeout_s=900):
    """POST image+mask (PNG bytes) to IOPaint, return result image bytes."""
    if hd_strategy not in HD_STRATEGIES:
        hd_strategy = "Crop"
    payload = {
        "image": base64.b64encode(image_bytes).decode("ascii"),
        "mask": base64.b64encode(mask_bytes).decode("ascii"),
        "hd_strategy": hd_strategy,
        "hd_strategy_crop_margin": _clamp_int(crop_margin, 0, 4096, 128),
        "hd_strategy_crop_trigger_size": _clamp_int(
            crop_trigger_size, 0, 32768, 800),
        "hd_strategy_resize_limit": _clamp_int(
            resize_limit, 0, 32768, 1280),
    }
    data = json.dumps(payload).encode("utf-8")
    url = normalize_base_url(base_url) + "/api/v1/inpaint"
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:500]
        except Exception:
            pass
        raise RuntimeError("IOPaint returned HTTP %s. %s" % (e.code, detail))
    except urllib.error.URLError as e:
        raise RuntimeError("Could not reach IOPaint at %s: %s" % (url, e))


def _png_chunks(data):
    """Split PNG bytes into (chunk_type, raw_chunk) pairs, or None
    when the data is not a well-formed PNG stream."""
    if len(data) < 8 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    chunks = []
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        end = pos + 8 + length + 4
        if end > len(data):
            return None
        chunks.append((ctype, data[pos:end]))
        pos = end
        if ctype == b"IEND":
            break
    return chunks


def transplant_png_profile(src_path, dst_path):
    """Copy the ICC profile (iCCP chunk) of src_path's PNG into
    dst_path's PNG, replacing any profile the destination already
    has. Returns True when a profile was transplanted.

    Why: GIMP exports the source image with its ICC profile (e.g.
    Display P3) embedded and the pixel values untouched. IOPaint
    (PIL) ignores the profile and returns an UNTAGGED PNG whose
    values are still in the source's value space. When GIMP then
    loads that untagged result as a layer, it assumes sRGB and
    color-converts the values into the image's profile -- measured
    on a sky erase as red +17 levels and saturation -0.05 inside
    the fill, while the same erase through the IOPaint web UI (a
    true sRGB pipeline) stays clean. Stamping the result with the
    source's own profile makes GIMP read the values back with the
    same interpretation it wrote them with, so no conversion
    happens. The chunk is copied verbatim, so its CRC stays valid.
    """
    try:
        with open(src_path, "rb") as f:
            src_chunks = _png_chunks(f.read())
        if not src_chunks:
            return False
        iccp = None
        for ctype, raw in src_chunks:
            if ctype == b"iCCP":
                iccp = raw
                break
        if iccp is None:
            return False
        with open(dst_path, "rb") as f:
            dst_data = f.read()
        dst_chunks = _png_chunks(dst_data)
        if not dst_chunks:
            return False
        out = [dst_data[:8]]
        inserted = False
        for ctype, raw in dst_chunks:
            if ctype == b"iCCP":
                continue  # replaced by the transplanted profile
            out.append(raw)
            if ctype == b"IHDR" and not inserted:
                out.append(iccp)
                inserted = True
        if not inserted:
            return False
        with open(dst_path, "wb") as f:
            f.write(b"".join(out))
        return True
    except Exception:
        return False


def copy_debug_files(dest_dir, named_paths):
    """Copy the existing files among named_paths ({name: source})
    into dest_dir under their fixed names, so the exact bytes sent
    to and received from the server survive the temp cleanup for
    troubleshooting. Returns the names actually copied."""
    copied = []
    try:
        os.makedirs(dest_dir, exist_ok=True)
    except Exception:
        return copied
    for name, src in named_paths.items():
        try:
            if src and os.path.isfile(src):
                with open(src, "rb") as f:
                    data = f.read()
                with open(os.path.join(dest_dir, name), "wb") as f:
                    f.write(data)
                copied.append(name)
        except Exception:
            pass
    return copied


def extract_icc_from_jpeg(data):
    """Concatenate the ICC_PROFILE APP2 segments of JPEG bytes.
    Returns the raw ICC profile, or None."""
    if len(data) < 2 or data[:2] != b"\xff\xd8":
        return None
    parts = {}
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            break
        marker = data[pos + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        length = struct.unpack(">H", data[pos + 2:pos + 4])[0]
        seg = data[pos + 4:pos + 2 + length]
        if marker == 0xE2 and seg[:12] == b"ICC_PROFILE\x00":
            parts[seg[12]] = seg[14:]
        if marker == 0xDA:  # SOS: compressed data begins
            break
        pos += 2 + length
    if not parts:
        return None
    return b"".join(parts[k] for k in sorted(parts))


def looks_like_icc(data):
    """True when data has the shape of an ICC profile: at least
    128 bytes, the size declared in the first 4 bytes matches the
    actual length, and the 'acsp' signature sits at offset 36."""
    if not data or len(data) < 128:
        return False
    try:
        declared = struct.unpack(">I", bytes(data[:4]))[0]
    except Exception:
        return False
    return declared == len(data) and bytes(data[36:40]) == b"acsp"


def extract_icc_from_file(path):
    """Read a raw ICC profile from an image file: a PNG iCCP chunk
    (zlib-compressed) or JPEG APP2 ICC_PROFILE segments."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        chunks = _png_chunks(data)
        if chunks:
            for ctype, raw in chunks:
                if ctype == b"iCCP":
                    payload = raw[8:-4]
                    nul = payload.find(b"\x00")
                    if nul >= 0 and payload[nul + 1:nul + 2] == b"\x00":
                        try:
                            return zlib.decompress(payload[nul + 2:])
                        except Exception:
                            return None
        return None
    if data[:2] == b"\xff\xd8":
        return extract_icc_from_jpeg(data)
    return None


def _build_iccp_chunk(icc_bytes):
    payload = b"ICC profile\x00\x00" + zlib.compress(icc_bytes)
    return (struct.pack(">I", len(payload)) + b"iCCP" + payload
            + struct.pack(
                ">I", zlib.crc32(b"iCCP" + payload) & 0xFFFFFFFF))


def stamp_png_with_icc(dst_path, icc_bytes):
    """Insert (or replace) the iCCP chunk of the PNG at dst_path
    with a profile built from raw ICC bytes. True on success."""
    try:
        iccp = _build_iccp_chunk(icc_bytes)
        with open(dst_path, "rb") as f:
            dst_data = f.read()
        dst_chunks = _png_chunks(dst_data)
        if not dst_chunks:
            return False
        out = [dst_data[:8]]
        inserted = False
        for ctype, raw in dst_chunks:
            if ctype == b"iCCP":
                continue  # replaced by the stamped profile
            out.append(raw)
            if ctype == b"IHDR" and not inserted:
                out.append(iccp)
                inserted = True
        if not inserted:
            return False
        with open(dst_path, "wb") as f:
            f.write(b"".join(out))
        return True
    except Exception:
        return False


def coerce_to_bytes(data):
    """Normalize whatever a GI binding hands back for a byte blob
    (bytes, bytearray, a GLib.Bytes, or a list/tuple of ints) to
    bytes. Returns b"" when the shape is unrecognized."""
    if data is None:
        return b""
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    if isinstance(data, (list, tuple)):
        try:
            return bytes(int(x) & 0xFF for x in data)
        except Exception:
            return b""
    try:
        inner = data.get_data()
    except Exception:
        return b""
    if inner is data:
        return b""
    return coerce_to_bytes(inner)


def _call_bytes(getter):
    """Call a GI byte-blob getter and coerce the result to bytes,
    retrying once on an empty result: on GIMP 3.2.8 the first
    GimpParasite.get_data() call on a fresh object yielded
    nothing while the second returned the full byte list, so a
    single call cannot be trusted."""
    for _attempt in range(2):
        try:
            raw = getter()
        except Exception:
            raw = None
        data = coerce_to_bytes(raw)
        if data:
            return data
    return b""


def _parasite_bytes(par):
    """The parasite's data as bytes (with the first-call retry
    described in _call_bytes)."""
    return _call_bytes(par.get_data)


def probe_image_parasites(image, log):
    """Look for raw ICC bytes in the image's parasites. GIMP keeps
    the image's color profile as the "icc-profile" parasite, whose
    data is the ICC profile itself -- unlike the exported PNG
    (which carries no profile) and the image's file (which an
    export re-points), this is the profile in GIMP's own hands.
    Logs every parasite name; returns the ICC bytes when found
    and plausible, else None."""
    try:
        names = image.get_parasite_list()
    except Exception as e:
        log.append("parasites: list failed: %s" % e)
        return None
    names = list(names) if names else []
    log.append("parasites: %s"
               % (", ".join(str(n) for n in names)
                  if names else "(none)"))
    for name in names:
        lname = str(name).lower()
        if "icc" not in lname and "profile" not in lname:
            continue
        try:
            par = image.get_parasite(name)
            if par is None:
                continue
            raw = _parasite_bytes(par)
            log.append("parasite %s: %d bytes, ICC-like: %s"
                       % (name, len(raw), looks_like_icc(raw)))
            if not raw:
                # The data accessor came back empty; record what
                # the binding actually offers so the right one can
                # be used next round.
                try:
                    got = par.get_data()
                    log.append(
                        "parasite %s: get_data() -> type %s, repr %.80r"
                        % (name, type(got).__name__, got))
                except Exception as e:
                    log.append(
                        "parasite %s: get_data() raised: %s" % (name, e))
                try:
                    log.append(
                        "parasite %s: get_length() -> %r"
                        % (name, par.get_length()))
                except Exception as e:
                    log.append(
                        "parasite %s: get_length() raised: %s" % (name, e))
                try:
                    log.append(
                        "parasite %s: methods: %s"
                        % (name, ", ".join(
                            m for m in dir(par)
                            if not m.startswith("_"))))
                except Exception:
                    pass
            if str(name) == "icc-profile" and looks_like_icc(raw):
                return raw
        except Exception as e:
            log.append("parasite %s: read failed: %s" % (name, e))
    return None


def probe_profile_object(image, log):
    """Log the ColorProfile object's public methods: the sRGB
    predicate used for the not-sRGB warning turned out not to
    exist under its expected name in one GIMP build, so record
    what this build actually offers."""
    try:
        prof = image.get_color_profile()
        if prof is None:
            log.append("profile object: none")
            return
        log.append("profile object methods: %s"
                   % ", ".join(m for m in dir(prof)
                               if not m.startswith("_")))
    except Exception as e:
        log.append("profile object probe failed: %s" % e)


# ===========================================================================
# GIMP side. Only defined when the Gimp typelib is present.
# ===========================================================================

if GIMP_AVAILABLE:

    def safe_export(image, drawables, gio_file):
        """Export the image to gio_file, tolerating file_save signatures
        that differ between GIMP 3.x bindings."""
        attempts = [
            (Gimp.RunMode.NONINTERACTIVE, image, gio_file),
            (Gimp.RunMode.NONINTERACTIVE, image, drawables, gio_file),
            (Gimp.RunMode.NONINTERACTIVE, image, gio_file, drawables),
        ]
        last_err = None
        for args in attempts:
            try:
                Gimp.file_save(*args)
                return
            except TypeError as e:
                last_err = e
        raise RuntimeError("Could not export image: %s" % last_err)

    def selection_is_empty(image):
        try:
            return Gimp.Selection.is_empty(image)
        except AttributeError:
            return image.get_selection().is_empty()

    def selection_save(image):
        try:
            return Gimp.Selection.save(image)
        except AttributeError:
            return image.selection_save()

    def selection_none(image):
        try:
            Gimp.Selection.none(image)
        except AttributeError:
            image.select_none()

    def selection_load(image, channel):
        try:
            Gimp.Selection.load(channel)
        except AttributeError:
            image.select_item(Gimp.ChannelOps.REPLACE, channel)

    def insert_layer(image, layer, parent, position):
        try:
            image.insert_layer(layer, parent, position)
        except AttributeError:
            image.add_layer(layer, position)

    def set_layer_opacity(layer, percent):
        """Best-effort result-layer opacity (GIMP 3 uses 0.0-1.0)."""
        value = max(0.0, min(1.0, float(percent) / 100.0))
        try:
            layer.set_opacity(value)
        except Exception:
            pass

    def blur_drawable(drawable, px, name):
        """Gaussian-blur a drawable via a GEGL filter.
        Returns True when the filter was merged."""
        try:
            filt = Gimp.DrawableFilter.new(
                drawable, "gegl:gaussian-blur", name)
            config = filt.get_config()
            config.set_property("std-dev-x", float(px))
            config.set_property("std-dev-y", float(px))
            drawable.merge_filter(filt)
            return True
        except Exception:
            return False

    def grain_layer(layer, amount):
        """Add subtle monochrome grain (gegl:noise-rgb) to the result
        layer so the smooth fill carries the same texture as the
        surrounding photo; the layer mask confines it to the erased
        band. The amount is the GEGL value: the applied noise's
        standard deviation is amount/2 of the full channel range.
        Returns True when the filter was merged."""
        try:
            filt = Gimp.DrawableFilter.new(
                layer, "gegl:noise-rgb", "IOPaint Bridge grain")
            config = filt.get_config()
            config.set_property("correlated", False)
            config.set_property("independent", False)
            config.set_property("linear", False)
            config.set_property("gaussian", True)
            config.set_property("red", float(amount))
            config.set_property("green", float(amount))
            config.set_property("blue", float(amount))
            config.set_property("alpha", 0.0)
            layer.merge_filter(filt)
            return True
        except Exception:
            return False

    def feather_result_mask(layer, px):
        """Gaussian-blur the result layer's mask so the boundary
        between the inpainted fill and the original cross-fades
        instead of stepping (visible as stripes on smooth gradients
        such as sky)."""
        try:
            mask = layer.get_mask()
        except Exception:
            mask = None
        if mask is not None:
            blur_drawable(mask, px, "IOPaint Bridge feather")

    def add_result_mask_grown(image, layer, channel, grow_px,
                              feather_px=0):
        """Like add_result_mask, but the mask is built from a copy of
        the erase channel grown by grow_px, using the same
        channel-based mask creation as the plain path (the
        selection-based variant proved unreliable). The temporary
        grown channel is removed again before this returns, well
        before the end-of-run active-drawable restoration.
        Returns True on success."""
        grown = None
        try:
            selection_load(image, channel)
            try:
                Gimp.Selection.grow(image, grow_px)
            except Exception:
                selection_none(image)
                return False
            grown = selection_save(image)
            selection_none(image)
            if grown is None:
                return False
            return add_result_mask(image, layer, grown,
                                   feather_px=feather_px)
        except Exception:
            return False
        finally:
            if grown is not None:
                try:
                    image.remove_channel(grown)
                except Exception:
                    pass

    def add_result_mask(image, layer, channel, feather_px=0):
        """Give the result layer a layer mask built from the erase mask
        channel, so only the erased area comes from IOPaint and every
        other pixel stays exactly the original. This confines any
        color-profile round-trip shift to the erased area."""
        added = False
        try:
            mask = layer.create_mask(Gimp.AddMaskType.CHANNEL, channel)
            layer.add_mask(mask)
            added = True
        except Exception:
            pass
        if not added:
            try:
                selection_load(image, channel)
                mask = layer.create_mask(Gimp.AddMaskType.SELECTION)
                layer.add_mask(mask)
                selection_none(image)
                added = True
            except Exception:
                pass
        if added:
            # GIMP makes a freshly created mask the active drawable
            # ("edit mask" state). A grayscale mask as the active
            # drawable disables RGB-only plug-ins -- including this
            # one -- so hand editing back to the layer itself.
            try:
                layer.set_edit_mask(False)
            except Exception:
                pass
            if feather_px and feather_px > 0:
                feather_result_mask(layer, feather_px)
        return added

    def set_tone_mode(layer, warnings):
        """Put a layer into a color-only mode (hue + chroma from
        this layer, lightness from below), LCh Color preferred.

        v1.8.0 probed two fixed enum names and trusted set_mode()
        when it did not raise -- on the target GIMP the call
        "succeeded" yet the layer stayed in Normal mode, silently.
        So now the candidates are discovered by introspecting the
        LayerMode enum at runtime, and every set is verified by
        reading the mode back and checking its name really is a
        color mode. On failure the available color-ish mode names
        are reported in the warning, and the caller removes the
        layer (a Normal-mode tone layer would paint the blurred
        original over the band -- worse than no tone layer)."""
        try:
            names = [n for n in dir(Gimp.LayerMode)
                     if not n.startswith("_")]
        except Exception:
            names = []
        candidates = []
        for subs in (("LCH", "COLOR"), ("HSL", "COLOR"), ("COLOR",)):
            for n in names:
                if all(s in n for s in subs) and n not in candidates:
                    candidates.append(n)
                    break
        for n in ("LCH_COLOR", "HSL_COLOR"):
            if n not in candidates:
                candidates.append(n)
        for n in candidates:
            mode = getattr(Gimp.LayerMode, n, None)
            if mode is None:
                continue
            try:
                layer.set_mode(mode)
            except Exception:
                continue
            try:
                back = layer.get_mode()
                back_name = (getattr(back, "value_name", "")
                             or str(back)).lower()
                if "color" not in back_name:
                    continue  # set accepted, but not a color mode
            except Exception:
                pass  # cannot read back; accept the set
            return True
        avail = [n for n in names
                 if ("COLOR" in n or "LCH" in n or "HSL" in n)]
        warnings.append(
            "tone mode did not apply (color modes here: %s)"
            % (", ".join(avail[:12]) if avail else "none found"))
        return False

    def add_tone_layer(image, tone_file, channel, tone_px, grow_px,
                       feather_px, warnings):
        """Build the tone-correction layer (finish tone).

        Inpainting fills are systematically flatter than their
        surroundings: measured on a sky erase, the fill was short on
        chroma (-3.5 LCh) and shifted in hue (+5 to +8 degrees),
        because excess red (+17 levels) washes the blue out. No edge
        finish can fix an interior tone, so this takes the tone from
        the surroundings instead: load the pre-erase composite (the
        exact PNG that was sent to IOPaint), blur it hard so the
        surrounding colors diffuse across the erased band, and stack
        it over the result in LCh Color mode with the erase mask, so
        only hue and chroma are transplanted into the band while the
        fill keeps its own lightness and detail.
        Returns the list of tone layers created (usually one)."""
        tone_layers = []
        try:
            loaded = Gimp.file_load_layers(
                Gimp.RunMode.NONINTERACTIVE, image, tone_file)
        except Exception:
            warnings.append("tone layer could not be loaded")
            return tone_layers
        for layer in loaded:
            try:
                insert_layer(image, layer, None, 0)
                layer.set_name("IOPaint Bridge Tone")
                if not blur_drawable(layer, tone_px,
                                     "IOPaint Bridge tone"):
                    warnings.append("tone blur did not apply")
                if not set_tone_mode(layer, warnings):
                    # A tone layer stuck in Normal mode paints the
                    # blurred original (cables and all) over the
                    # band. Remove it instead of leaving harm.
                    try:
                        image.remove_layer(layer)
                    except Exception:
                        pass
                    continue
                masked = False
                if grow_px and grow_px > 0:
                    masked = add_result_mask_grown(
                        image, layer, channel, grow_px,
                        feather_px=feather_px)
                if not masked:
                    masked = add_result_mask(
                        image, layer, channel, feather_px=feather_px)
                if not masked:
                    warnings.append("tone mask did not apply")
                tone_layers.append(layer)
            except Exception:
                warnings.append("tone layer failed")
        return tone_layers

    def erase_run(procedure, run_mode, image, drawables, config, data):
        temp_files = []
        warnings = []
        profile_log = []
        context_pushed = False
        undo_open = False
        saved_sel = None
        temp_mask_layer = None
        try:
            if len(drawables) != 1:
                Gimp.message("IOPaint Bridge: select exactly one active layer.")
                return procedure.new_return_values(
                    Gimp.PDBStatusType.CALLING_ERROR, GLib.Error())

            gi.require_version("GimpUi", "3.0")
            from gi.repository import GimpUi

            GimpUi.init(PLUGIN_ID)

            # The settings dialog comes first, before the selection
            # check, so the plug-in can be configured on first use
            # without preparing a selection.
            if run_mode == Gimp.RunMode.INTERACTIVE:
                dialog = GimpUi.ProcedureDialog.new(procedure, config)
                dialog.fill(None)
                if not dialog.run():
                    dialog.destroy()
                    return procedure.new_return_values(
                        Gimp.PDBStatusType.CANCEL, GLib.Error())
                dialog.destroy()

            if selection_is_empty(image):
                Gimp.message(
                    "IOPaint Bridge: nothing is selected. Select the area "
                    "to erase first (a little margin helps).")
                return procedure.new_return_values(
                    Gimp.PDBStatusType.CALLING_ERROR, GLib.Error())

            server_url = config.get_property("server-url")
            start_command = config.get_property("start-command")
            auto_start = config.get_property("auto-start")
            stop_after = config.get_property("stop-server-after")
            startup_timeout = config.get_property("startup-timeout")
            request_timeout = config.get_property("request-timeout")
            hd_strategy = config.get_property("hd-strategy")
            crop_margin = config.get_property("crop-margin")
            crop_trigger_size = config.get_property("crop-trigger-size")
            resize_limit = config.get_property("resize-limit")
            result_opacity = config.get_property("result-opacity")
            keep_mask = config.get_property("keep-mask")
            debug_keep = config.get_property("debug-keep-files")
            mask_feather = config.get_property("result-mask-feather")
            finish_blur = config.get_property("finish-blur")
            finish_grain = config.get_property("finish-grain")
            finish_tone = config.get_property("finish-tone")

            Gimp.progress_init("IOPaint Bridge...")
            image.undo_group_start()
            undo_open = True
            Gimp.context_push()
            context_pushed = True

            tmp_dir = tempfile.gettempdir()
            suffix = "_%s.png" % os.getpid()
            path_in = os.path.join(tmp_dir, PLUGIN_ID + "_in" + suffix)
            path_mask = os.path.join(tmp_dir, PLUGIN_ID + "_mask" + suffix)
            path_out = os.path.join(tmp_dir, PLUGIN_ID + "_out" + suffix)
            temp_files.extend([path_in, path_mask, path_out])
            file_in = Gio.File.new_for_path(path_in)
            file_mask = Gio.File.new_for_path(path_mask)
            file_out = Gio.File.new_for_path(path_out)

            try:
                # --- Export the source image (visible composite) --------
                Gimp.progress_set_text("IOPaint Bridge: exporting image...")
                saved_sel = selection_save(image)
                selection_none(image)
                safe_export(image, drawables, file_in)

                # --- Build the mask: black canvas, white selection ------
                Gimp.progress_set_text("IOPaint Bridge: building mask...")
                base_type = image.get_base_type()
                layer_type = (Gimp.ImageType.RGBA_IMAGE
                              if base_type == Gimp.ImageBaseType.RGB
                              else Gimp.ImageType.GRAYA_IMAGE)
                temp_mask_layer = Gimp.Layer.new(
                    image, "iopaint_bridge_temp_mask",
                    image.get_width(), image.get_height(),
                    layer_type, 100.0, Gimp.LayerMode.NORMAL)
                insert_layer(image, temp_mask_layer, None, 0)

                Gimp.context_set_background(Gegl.Color.new("black"))
                temp_mask_layer.edit_fill(Gimp.FillType.BACKGROUND)

                selection_load(image, saved_sel)
                Gimp.context_set_background(Gegl.Color.new("white"))
                temp_mask_layer.edit_fill(Gimp.FillType.BACKGROUND)
                selection_none(image)

                safe_export(image, [temp_mask_layer], file_mask)
            finally:
                if temp_mask_layer is not None and image.is_valid():
                    try:
                        image.remove_layer(temp_mask_layer)
                    except Exception:
                        pass
                # NOTE: saved_sel is kept alive here; the result layer
                # still needs it as its layer-mask source. It is renamed
                # (keep-mask) or removed in the outer finally.

            # --- Make sure the IOPaint server is up ----------------------
            Gimp.progress_set_text("IOPaint Bridge: contacting server...")
            model, started_pid = ensure_server(
                server_url, start_command, auto_start,
                timeout_s=startup_timeout,
                progress=Gimp.progress_set_text)

            # --- Run the inpainting --------------------------------------
            Gimp.progress_set_text(
                "IOPaint Bridge: inpainting with %s..." % model)
            with open(path_in, "rb") as f:
                image_bytes = f.read()
            with open(path_mask, "rb") as f:
                mask_bytes = f.read()
            result_bytes = inpaint(
                server_url, image_bytes, mask_bytes,
                hd_strategy=hd_strategy, crop_margin=crop_margin,
                crop_trigger_size=crop_trigger_size,
                resize_limit=resize_limit, timeout_s=request_timeout)
            with open(path_out, "wb") as f:
                f.write(result_bytes)
            # IOPaint returns an untagged PNG whose values are still
            # in the exported image's value space. Stamp it with the
            # image's ICC profile so GIMP loads the result layer
            # without color-converting the values (see
            # transplant_png_profile). First choice is the profile
            # of the exported PNG itself; GIMP's PNG save does not
            # always embed one, so fall back to the profile of the
            # file the image was opened from (e.g. the camera
            # JPEG). If neither exists, warn -- a silent no-op here
            # is what made the v1.8.x tone hunt take so long.
            profile_log.append(
                "result format: %s"
                % ("PNG" if result_bytes[:8] == b"\x89PNG\r\n\x1a\n"
                   else "NOT PNG (first bytes %s)"
                   % result_bytes[:8].hex()))
            stamped = False
            # (a) The image's ColorProfile object: get_icc_profile
            # is the official route to the profile's raw bytes.
            prof_icc = b""
            try:
                prof_obj = image.get_color_profile()
            except Exception:
                prof_obj = None
            if prof_obj is not None:
                prof_icc = _call_bytes(prof_obj.get_icc_profile)
                profile_log.append(
                    "profile object ICC: %s"
                    % ("none" if not prof_icc else
                       "%d bytes, ICC-like: %s"
                       % (len(prof_icc), looks_like_icc(prof_icc))))
            if prof_icc and looks_like_icc(prof_icc):
                stamped = stamp_png_with_icc(path_out, prof_icc)
                profile_log.append(
                    "profile: stamp from profile object: %s" % stamped)
            # (b) The image's own embedded profile data (the
            # "icc-profile" parasite): the same profile, held as
            # raw bytes in the image's parasite list.
            par_icc = None
            if not stamped:
                par_icc = probe_image_parasites(image, profile_log)
            probe_profile_object(image, profile_log)
            if par_icc is not None:
                stamped = stamp_png_with_icc(path_out, par_icc)
                profile_log.append(
                    "profile: stamp from image parasite: %s" % stamped)
            # (c) The exported PNG's own profile, if it has one.
            if not stamped and transplant_png_profile(path_in, path_out):
                stamped = True
                profile_log.append(
                    "profile: transplanted from the exported PNG")
            # (d) The profile of the file the image is currently
            # associated with (an export may have re-pointed it
            # away from the camera original).
            if not stamped:
                icc = None
                src_path = None
                try:
                    gio_src = image.get_file()
                    if gio_src is not None:
                        src_path = gio_src.get_path()
                        icc = extract_icc_from_file(src_path)
                except Exception as e:
                    profile_log.append(
                        "profile: source lookup error: %s" % e)
                profile_log.append(
                    "profile: source file: %s; ICC extracted: %s"
                    % (src_path,
                       "no" if icc is None
                       else "yes (%d bytes)" % len(icc)))
                if icc is not None:
                    stamped = stamp_png_with_icc(path_out, icc)
                    profile_log.append(
                        "profile: stamp result: %s" % stamped)
            if not stamped:
                warnings.append(
                    "no ICC profile found; result colors may shift")

            # The stamping above is best-effort and cannot cover
            # every case: the exported PNG may carry no profile,
            # and the image's file may no longer be the camera
            # original (an export re-points it -- a debug log once
            # showed it aimed at the user's own profile-less PNG
            # export in a temp folder). The reliable guard is
            # detection: if the image itself is not sRGB, warn,
            # because the IOPaint round trip is sRGB-based and
            # GIMP color-converts the untagged result on load
            # (measured: red +13 levels, saturation -0.05).
            try:
                img_profile = image.get_color_profile()
                is_srgb = None
                if img_profile is not None:
                    try:
                        is_srgb = img_profile.is_equal(
                            Gimp.ColorProfile.new_rgb_srgb())
                    except Exception:
                        is_srgb = None
                if is_srgb is False:
                    profile_log.append("image profile: not sRGB")
                    warnings.append(
                        "image is not sRGB; IOPaint colors may shift "
                        "(convert a duplicate to sRGB -- see README)")
                else:
                    profile_log.append(
                        "image profile: sRGB or undetermined")
            except Exception as e:
                profile_log.append(
                    "image profile check failed: %s" % e)

            # --- Insert the result as a new layer -------------------------
            Gimp.progress_set_text("IOPaint Bridge: inserting result...")
            new_layers = Gimp.file_load_layers(
                Gimp.RunMode.NONINTERACTIVE, image, file_out)
            for layer in new_layers:
                insert_layer(image, layer, None, 0)
                layer.set_name("IOPaint Bridge Result (%s)" % model)
                if finish_blur and finish_blur > 0:
                    # Finish blur: blur the result layer itself, and
                    # build its layer mask from the erase selection
                    # grown by the same amount, so the flat fill and
                    # the real surroundings mix inside the layer
                    # across the whole band, not just at its edge.
                    if not blur_drawable(layer, finish_blur,
                                         "IOPaint Bridge finish blur"):
                        warnings.append("finish blur did not apply")
                masked = False
                if (finish_blur and finish_blur > 0
                        and saved_sel is not None):
                    masked = add_result_mask_grown(
                        image, layer, saved_sel, finish_blur,
                        feather_px=mask_feather)
                    if not masked:
                        warnings.append(
                            "grown mask failed; plain mask used")
                if not masked and saved_sel is not None:
                    add_result_mask(image, layer, saved_sel,
                                    feather_px=mask_feather)
                if finish_grain and finish_grain > 0:
                    # Grain goes on last, after any finish blur, so
                    # the blur cannot smooth it away again.
                    if not grain_layer(layer, finish_grain):
                        warnings.append("grain did not apply")
                if result_opacity < 100:
                    set_layer_opacity(layer, result_opacity)
            tone_layers = []
            if (finish_tone and finish_tone > 0 and new_layers
                    and saved_sel is not None):
                # Tone correction goes on top of everything: a layer
                # holding the pre-erase colors diffused across the
                # band, in a color-only mode, masked to the band.
                tone_layers = add_tone_layer(
                    image, file_in, saved_sel, finish_tone,
                    finish_blur if finish_blur else 0,
                    mask_feather, warnings)
            if keep_mask and saved_sel is not None and image.is_valid():
                # Restore the selection from the kept mask channel so
                # the same area can be re-run or adjusted right away.
                try:
                    selection_load(image, saved_sel)
                except Exception:
                    pass

            if new_layers:
                # Make sure the result layer (not its mask) is the
                # active drawable when the plug-in finishes;
                # otherwise RGB-only plug-ins -- including this one
                # -- stay greyed out for the next run.
                try:
                    image.set_selected_layers(list(new_layers))
                except Exception:
                    pass
                for layer in list(new_layers) + tone_layers:
                    try:
                        layer.set_edit_mask(False)
                    except Exception:
                        pass

            if stop_after and started_pid is not None:
                stop_server()

            if warnings:
                # Finish steps used to fail silently, which made
                # their results impossible to judge. Say so.
                Gimp.message("IOPaint Bridge: "
                             + "; ".join(dict.fromkeys(warnings)))

            Gimp.displays_flush()
            return procedure.new_return_values(
                Gimp.PDBStatusType.SUCCESS, GLib.Error())

        except Exception as e:
            Gimp.message("IOPaint Bridge error: %s" % e)
            return procedure.new_return_values(
                Gimp.PDBStatusType.EXECUTION_ERROR, GLib.Error())
        finally:
            if saved_sel is not None:
                try:
                    if image.is_valid():
                        if keep_mask:
                            # Keep the mask as a named channel so the
                            # selection can be reused (and saved in XCF).
                            saved_sel.set_name(
                                "IOPaint Bridge Mask (%s)"
                                % time.strftime("%H:%M:%S"))
                        else:
                            image.remove_channel(saved_sel)
                except Exception:
                    pass
            if locals().get("debug_keep"):
                # Preserve the exact bytes exchanged with the
                # server before the temp cleanup below deletes
                # them (the sent image settles questions like the
                # Display P3 round-trip shift).
                try:
                    dbg_dir = os.path.join(
                        state_dir(), "debug",
                        time.strftime("%Y%m%d-%H%M%S"))
                    copy_debug_files(dbg_dir, {
                        "input.png": locals().get("path_in"),
                        "mask.png": locals().get("path_mask"),
                        "result.png": locals().get("path_out")})
                    try:
                        with open(os.path.join(dbg_dir, "debug.txt"),
                                  "w", encoding="utf-8") as f:
                            f.write("IOPaint Bridge %s\n" % PLUGIN_VERSION)
                            log = locals().get("profile_log") or []
                            f.write("\n".join(log) if log
                                    else "(no profile log)")
                            f.write("\n")
                    except Exception:
                        pass
                except Exception:
                    pass
            for p in temp_files:
                if p and os.path.isfile(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            if context_pushed:
                try:
                    Gimp.context_pop()
                except Exception:
                    pass
            if undo_open:
                try:
                    image.undo_group_end()
                except Exception:
                    pass
            try:
                Gimp.progress_end()
            except Exception:
                pass

    def stop_run(procedure, run_mode, config, data):
        try:
            msg = stop_server()
        except Exception as e:
            msg = "IOPaint Bridge: could not stop server: %s" % e
        Gimp.message(msg)
        return procedure.new_return_values(
            Gimp.PDBStatusType.SUCCESS, GLib.Error())

    class IOPaintBridge(Gimp.PlugIn):
        def do_set_i18n(self, procname):
            return True, "gimp30-python", None

        def do_query_procedures(self):
            return [PROC_ERASE, PROC_STOP]

        def do_create_procedure(self, name):
            Gegl.init(None)
            if name == PROC_STOP:
                procedure = Gimp.Procedure.new(
                    self, name, Gimp.PDBProcType.PLUGIN, stop_run, None)
                procedure.set_documentation(
                    "Stop the IOPaint server started by IOPaint Bridge",
                    "Stops the IOPaint server process that IOPaint "
                    "Bridge started (recorded in its pid file).",
                    name)
                procedure.set_menu_label("IOPaint Bridge: Stop Server")
                procedure.set_attribution(
                    "IOPaint Bridge", "IOPaint Bridge", "2026")
                procedure.add_menu_path("<Image>/Filters/Enhance")
                return procedure

            procedure = Gimp.ImageProcedure.new(
                self, name, Gimp.PDBProcType.PLUGIN, erase_run, None)
            procedure.set_image_types("RGB*")
            procedure.set_sensitivity_mask(
                Gimp.ProcedureSensitivityMask.DRAWABLE
                | Gimp.ProcedureSensitivityMask.DRAWABLES)
            procedure.set_documentation(
                "Erase the selection with a local IOPaint server",
                "Sends the image and the selection as a mask to a "
                "locally running IOPaint server (LaMa etc.) and inserts "
                "the inpainted result as a new layer. The server runs "
                "in its own Python environment; if it is not running, "
                "the start command from the settings is used.",
                name)
            procedure.set_menu_label("IOPaint Bridge Erase...")
            procedure.set_attribution(
                "IOPaint Bridge", "IOPaint Bridge", "2026")
            procedure.add_menu_path("<Image>/Filters/Enhance")

            procedure.add_string_argument(
                "server-url", "Server _URL",
                "Base URL of the IOPaint server",
                DEFAULT_SERVER_URL, GObject.ParamFlags.READWRITE)
            procedure.add_string_argument(
                "start-command", "_Start command",
                "Full command used to start IOPaint when the server "
                "is not running. Example: "
                "/path/to/iopaint_venv/bin/iopaint start --model=lama "
                "--device=mps --port=9090",
                "", GObject.ParamFlags.READWRITE)
            procedure.add_boolean_argument(
                "auto-start", "_Auto-start server",
                "Start IOPaint with the start command when the server "
                "is not answering",
                True, GObject.ParamFlags.READWRITE)
            procedure.add_boolean_argument(
                "stop-server-after", "Stop server _after run",
                "Stop the server again after this run (only when this "
                "plug-in started it)",
                False, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "startup-timeout", "Startup _timeout (seconds)",
                "How long to wait for the server to come up",
                5, 600, 120, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "request-timeout", "Inpaint timeout (_seconds)",
                "How long to wait for the inpainting result",
                10, 3600, 900, GObject.ParamFlags.READWRITE)
            procedure.add_string_argument(
                "hd-strategy", "_HD strategy",
                "IOPaint HD strategy for erase models: "
                "Original, Resize or Crop",
                "Crop", GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "crop-margin", "Crop _margin (px)",
                "Margin around the mask included in the crop when "
                "the Crop HD strategy runs",
                0, 4096, 128, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "crop-trigger-size", "Crop _trigger size (px)",
                "Crop strategy is used when the longer side of the "
                "image is larger than this value",
                0, 32768, 800, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "resize-limit", "Resize _limit (px)",
                "Longer side limit when the Resize HD strategy runs",
                0, 32768, 1280, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "result-opacity", "Result layer _opacity (%)",
                "Opacity applied to the inserted result layer; "
                "below 100 the erase blends with the original",
                0, 100, 100, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "result-mask-feather", "Result mask _feather (px)",
                "Gaussian blur applied to the result layer's mask; "
                "softens the fill boundary on smooth gradients "
                "such as sky (0 = hard edge)",
                0, 500, 0, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "finish-blur", "Finish _blur (px)",
                "Blur the result layer itself by this amount and "
                "grow its layer mask by the same amount, so the "
                "flat fill mixes with the real surroundings across "
                "the whole erased band (0 = off)",
                0, 500, 0, GObject.ParamFlags.READWRITE)
            procedure.add_double_argument(
                "finish-grain", "Finish _grain",
                "Monochrome RGB noise added to the result layer so "
                "the smooth fill matches the photo's grain; the "
                "noise standard deviation is half this value of the "
                "full channel range (0 = off; a clean daylight sky "
                "is around 0.01, a high-ISO photo much more)",
                0.0, 1.0, 0.0, GObject.ParamFlags.READWRITE)
            procedure.add_int_argument(
                "finish-tone", "Finish _tone (px)",
                "Tone correction: stack a copy of the pre-erase "
                "image, blurred by this amount so the surrounding "
                "colors diffuse across the erased band, over the "
                "result in LCh Color mode, masked to the band. Only "
                "hue and chroma are taken from it, so the fill's "
                "flat, desaturated tone is replaced by the "
                "surroundings while its lightness stays (0 = off; "
                "use at least the band width)",
                0, 1000, 0, GObject.ParamFlags.READWRITE)
            procedure.add_boolean_argument(
                "keep-mask", "_Keep mask as channel",
                "Keep the selection as a named channel "
                "(IOPaint Bridge Mask) and restore the selection "
                "after the run, so the same area can be re-run",
                False, GObject.ParamFlags.READWRITE)
            procedure.add_boolean_argument(
                "debug-keep-files", "Keep _debug files",
                "Keep the PNG files sent to and received from "
                "IOPaint (input.png, mask.png, result.png) in a "
                "timestamped debug subfolder of the plug-in "
                "config folder, for troubleshooting",
                False, GObject.ParamFlags.READWRITE)
            return procedure

    if __name__ == "__main__":
        Gimp.main(IOPaintBridge.__gtype__, sys.argv)
