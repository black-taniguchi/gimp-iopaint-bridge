#!/bin/sh
# Stands in for a venv "iopaint" binary: ignores start args, runs the mock.
exec python3 "$(dirname "$0")/mock_iopaint.py" --port 9199
