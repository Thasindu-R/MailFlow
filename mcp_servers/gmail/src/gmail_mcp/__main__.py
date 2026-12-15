"""Entry point: ``gmail-mcp`` or ``python -m gmail_mcp``."""

import argparse
import logging
import sys

from .config import get_settings
from .server import create_server


def main(argv: list[str] | None = None) -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="MailFlow Gmail MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default=settings.transport)
    parser.add_argument("--host", default=settings.host)
    parser.add_argument("--port", type=int, default=settings.port)
    args = parser.parse_args(argv)

    # stdout carries the MCP protocol on stdio, so logs must go to stderr.
    logging.basicConfig(
        level=settings.log_level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    server = create_server(settings)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
