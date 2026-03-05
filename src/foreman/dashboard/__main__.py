"""Entry point for `python -m foreman.dashboard` or `uv run foreman-dashboard`."""

import argparse

from foreman.dashboard.server import run_server


def main():
    parser = argparse.ArgumentParser(description="Foreman Dashboard")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to serve on (default: config or 8099)",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="Host to bind to (default: config or 127.0.0.1)",
    )
    parser.add_argument(
        "--logs-dir",
        default=None,
        help="Path to foreman logs directory (default: auto-detect)",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Auth token for API access (default: from config file)",
    )
    args = parser.parse_args()
    run_server(
        host=args.host,
        port=args.port,
        logs_dir=args.logs_dir,
        auth_token=args.token,
    )


if __name__ == "__main__":
    main()
