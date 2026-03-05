#!/usr/bin/env bash
# Start the dashboard with mock session data for local development/testing.
#
# Usage:
#   bash tests/dashboard/run_dev_server.sh
#
# This will:
#   1. Generate mock session logs in a temp directory
#   2. Start the dashboard server on http://127.0.0.1:8098
#   3. Clean up the temp directory on exit
#
# To test with real session logs instead:
#   python -m foreman.dashboard --logs-dir ~/foreman-logs

set -euo pipefail

TMPDIR=$(mktemp -d)
trap "rm -rf $TMPDIR" EXIT

echo "Generating mock session logs in $TMPDIR..."
python -m tests.dashboard.mock_sessions "$TMPDIR"

echo ""
echo "Starting dashboard server..."
echo "Open http://127.0.0.1:8098 in your browser"
echo "Press Ctrl+C to stop"
echo ""

python -m foreman.dashboard --logs-dir "$TMPDIR" --port 8098
