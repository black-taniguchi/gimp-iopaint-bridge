# IOPaint Bridge — a GIMP 3 plug-in for IOPaint

[日本語版 README](README.ja.md)

Erase the selected area of a GIMP image with a locally running
[IOPaint](https://github.com/Sanster/IOPaint) server (LaMa etc.) and get
the result back as a **new layer** — without leaving GIMP, and without
the clunky IOPaint web UI.

```
GIMP ──(image PNG + selection as mask)──▶ this plug-in (thin client)
                                              │ POST /api/v1/inpaint
                                              ▼
                                IOPaint server (your own venv)
                                              │ result PNG
                                              ▼
                                new layer "IOPaint Bridge Result"
```

The plug-in itself is written with **Python's standard library only**.
It never imports torch / SciPy / PIL, so IOPaint's Python environment
(venv, system, whatever you use) is completely decoupled from GIMP's
bundled Python. If the server is not running, the plug-in can start it
for you using a **configurable start command** from its settings
dialog, e.g.:

```
/path/to/iopaint_venv/bin/iopaint start --model=lama --device=mps --port=9090
```

## Requirements

- GIMP **3.0 or later**
- IOPaint 1.6, already running or startable via the start command
- RGB images (convert grayscale via Image > Mode > RGB)

## Installation

1. Quit GIMP.
2. Copy the `iopaint_bridge` folder into GIMP's plug-ins folder
   (check Preferences > Folders > Plug-Ins for the exact location):
   - macOS: `~/Library/Application Support/GIMP/3.2/plug-ins/`
   - Linux: `~/.config/GIMP/3.2/plug-ins/`
   - or run `./install.sh` and let it detect the folder.
3. Make the plug-in executable:
   `chmod +x ".../plug-ins/iopaint_bridge/iopaint_bridge.py"`
   - Note: GIMP 3 requires the folder name to match the file name
     exactly (`iopaint_bridge/iopaint_bridge.py`), otherwise the
     plug-in is silently ignored.
4. Restart GIMP. The menu **Filters > Enhance > IOPaint Bridge Erase...**
   appears.

## First-time settings

The settings dialog opens when you run the plug-in. Values are
remembered by GIMP.

| Setting | Example |
|---|---|
| Server URL | `http://127.0.0.1:9090` |
| Start command | `/path/to/iopaint_venv/bin/iopaint start --model=lama --device=mps --port=9090` |
| Auto-start server | on |
| Stop server after run | off (recommended; restarting is slow) |
| HD strategy | `Crop` (one of Original / Resize / Crop) |
| Crop margin (px) | `128` — margin around the mask included in the crop |
| Crop trigger size (px) | `800` — Crop runs when the image's longer side exceeds this |
| Resize limit (px) | `1280` — longer-side limit for the Resize strategy |
| Result layer opacity (%) | `100` — below 100, the erase blends with the original |
| Result mask feather (px) | `0` — Gaussian blur on the result layer's mask; softens the fill boundary on smooth gradients such as sky |
| Finish blur (px) | `0` — blurs the result layer itself and grows its layer mask by the same amount, so the flat fill mixes with the real surroundings across the whole erased band, not just at the edge |
| Finish grain | `0` — monochrome RGB noise added to the result layer so the smooth fill matches the photo's grain (noise standard deviation = half the value, as a fraction of the full channel range; a clean daylight sky is around 0.01) |
| Finish tone (px) | `0` — tone correction: a copy of the pre-erase image, blurred by this amount so the surrounding colors diffuse across the erased band, is stacked over the result as an "IOPaint Bridge Tone" layer in LCh Color mode, masked to the band. Only hue and chroma are taken from it, replacing the fill's flat, desaturated tone (measured on sky: chroma −3.5, hue +5–8°) while the fill keeps its own lightness. Use at least the band width |
| Keep mask as channel | off — keeps the selection as a named channel (`IOPaint Bridge Mask ...`) and restores the selection after the run, so the same area can be re-run or adjusted |
| Keep debug files | off — keeps the PNGs sent to and received from IOPaint (`input.png`, `mask.png`, `result.png`) plus a `debug.txt` log of the color-profile handling, in a timestamped `debug` subfolder of the plug-in's config folder, for troubleshooting |

The result layer always carries a layer mask built from the erase mask: only the erased area comes from IOPaint, and every other pixel remains exactly the original. In addition, the ICC profile of the exported image is transplanted into the result PNG before it is loaded back: IOPaint returns an untagged PNG whose values are still in the source's value space (e.g. Display P3), and without the profile GIMP would assume sRGB and color-convert the values on load (measured on a sky erase as red +17 levels and saturation −0.05 inside the fill). With the transplant, the values round-trip unchanged. If the exported PNG carries no profile, the profile of the file the image was opened from (e.g. the camera JPEG) is used instead; if no profile is found anywhere, the plug-in warns instead of failing silently.

**Wide-gamut photos (Display P3, Adobe RGB):** work on a duplicate converted to sRGB (choose "Convert" when opening, or convert the duplicate in GIMP). The IOPaint round trip is sRGB-based end to end, and keeping a P3 working space shifted the fill's colors in testing (red +13 levels, saturation −0.05 inside the erased sky). Converted to sRGB, the plug-in's fills measure the same as the IOPaint web UI's (red +0, saturation +0.01). The plug-in warns when the image's profile is not sRGB (the warning goes to GIMP's error console).

To stop a server that this plug-in started, use
**Filters > Enhance > IOPaint Bridge: Stop Server**. It only stops the
process recorded in its pid file, and refuses to kill a pid whose
command line does not look like IOPaint.

A server auto-started by this plug-in is also **stopped automatically
when GIMP quits**: a tiny watchdog process (`watchdog.py`, stdlib only)
monitors the GIMP process and terminates the server when GIMP exits,
so no orphan IOPaint is left behind. A server you started yourself is
never touched.

## Usage

1. Select the object to erase, with a little margin around it.
   A rough rectangle is usually enough — LaMa reads the surrounding
   context and reconnects lines and textures surprisingly well.
2. Run **Filters > Enhance > IOPaint Bridge Erase...**
3. The result lands on a new layer; delete the layer to undo.

If the border feels tight, grow the selection first
(Select > Grow by a few pixels) so shadows are included in the mask.

## Notes

- The exported source is the visible composite of the image
  ("what you see"). The mask is built on a temporary layer that is
  cleaned up automatically.
- Talks to IOPaint 1.6's `POST /api/v1/inpaint` (base64 JSON);
  liveness/model check via `GET /api/v1/model`.
- Server log and pid file live in GIMP's config directory
  (`iopaint-bridge-server.log` / `iopaint-bridge-server.json`).
- When spawning the server, `PYTHONHOME` / `PYTHONPATH` inherited from
  GIMP are scrubbed: GIMP sets `PYTHONHOME` for its own bundled
  Python, which otherwise kills a venv interpreter of a different
  version at startup (`No module named 'encodings'`).
- The plug-in source is intentionally **pure ASCII**; non-ASCII bytes
  in a GIMP Python plug-in have been observed to make GIMP silently
  drop the plug-in on some platforms (documented by the Deep Erase
  project).

## Tests

The client logic (auto-start → inpaint round-trip → stop) can be
tested without GIMP, against a mock IOPaint server:

```bash
python3 tests/test_client.py
```

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
