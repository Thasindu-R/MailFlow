"""OAuth 2.0 for Gmail.

The consent flow needs a browser, so it runs once from the command line (``gmail-mcp-auth``),
not inside the MCP server. The server then only loads and refreshes the stored token.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from .config import Settings, get_settings

log = logging.getLogger(__name__)


class AuthError(RuntimeError):
    pass


def _save_token(creds: Credentials, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(creds.to_json(), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)  # owner-only on POSIX; best effort on Windows
    except OSError:
        pass
    os.replace(tmp, path)


def load_credentials(settings: Settings) -> Credentials:
    token = settings.token_file
    if not token.exists():
        raise AuthError(f"No Gmail token at {token}. Run `gmail-mcp-auth` once to authorize MailFlow.")
    creds = Credentials.from_authorized_user_file(str(token), settings.scopes)
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as exc:
            raise AuthError(f"Refreshing the Gmail token failed ({exc}). Run `gmail-mcp-auth` again.") from exc
        _save_token(creds, token)
        return creds
    raise AuthError(f"The Gmail token at {token} is invalid. Run `gmail-mcp-auth` again.")


def authorize(settings: Settings, port: int = 0) -> Credentials:
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not settings.credentials_file.exists():
        raise AuthError(
            f"OAuth client file not found at {settings.credentials_file}. Download a Desktop-app "
            "OAuth client JSON from Google Cloud Console (APIs & Services > Credentials)."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(settings.credentials_file), settings.scopes)
    creds = flow.run_local_server(port=port, prompt="consent", access_type="offline")
    _save_token(creds, settings.token_file)
    return creds


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Authorize the MailFlow Gmail MCP server.")
    parser.add_argument("--port", type=int, default=0, help="Local port for the OAuth redirect (0 = any)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    settings = get_settings()
    try:
        creds = authorize(settings, args.port)
    except AuthError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"Authorized. Token saved to {settings.token_file} (scopes: {', '.join(creds.scopes or [])}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
