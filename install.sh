#!/bin/sh
# Install IOPaint Bridge into a GIMP 3 plug-ins directory.
#
# Usage:
#   ./install.sh [plug-ins-dir]
#
# Without an argument, common locations are probed:
#   macOS: ~/Library/Application Support/GIMP/3.*/plug-ins
#   Linux: ~/.config/GIMP/3.*/plug-ins
# Check the exact folder in GIMP: Preferences > Folders > Plug-Ins.
set -e
SRC_DIR="$(cd "$(dirname "$0")" && pwd)/iopaint_bridge"

DEST=""
if [ -n "$1" ]; then
    DEST="$1"
else
    for d in "$HOME/Library/Application Support/GIMP"/3.*/plug-ins \
             "$HOME/.config/GIMP"/3.*/plug-ins; do
        if [ -d "$d" ]; then
            DEST="$d"
            break
        fi
    done
fi

if [ -z "$DEST" ] || [ ! -d "$DEST" ]; then
    echo "Plug-ins directory not found. Pass it as an argument:" >&2
    echo "  ./install.sh \"/path/to/GIMP/3.0/plug-ins\"" >&2
    exit 1
fi

mkdir -p "$DEST/iopaint_bridge"
cp "$SRC_DIR/iopaint_bridge.py" "$DEST/iopaint_bridge/iopaint_bridge.py"
cp "$SRC_DIR/watchdog.py" "$DEST/iopaint_bridge/watchdog.py"
chmod +x "$DEST/iopaint_bridge/iopaint_bridge.py"
echo "Installed: $DEST/iopaint_bridge/iopaint_bridge.py"
echo "Installed: $DEST/iopaint_bridge/watchdog.py"
echo "Restart GIMP, then use Filters > Enhance > IOPaint Bridge Erase..."
