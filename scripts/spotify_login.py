"""One-time helper: get a Spotify refresh token for the account that OWNS your playlist.

Setup:
  1. https://developer.spotify.com/dashboard -> create an app.
  2. Add this Redirect URI to the app:  http://127.0.0.1:8888/callback
  3. Put SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET in .env (or export them).
  4. Run:  python scripts/spotify_login.py
  5. Log in as the playlist owner, then copy the printed SPOTIFY_REFRESH_TOKEN into .env.

Standard library only.
"""
import base64
import http.server
import json
import os
import secrets
import sys
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

REDIRECT = "http://127.0.0.1:8888/callback"
SCOPES = "playlist-read-private playlist-read-collaborative"


def load_env() -> None:
    env = Path(__file__).resolve().parent.parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def main() -> None:
    load_env()
    cid, secret = os.getenv("SPOTIFY_CLIENT_ID"), os.getenv("SPOTIFY_CLIENT_SECRET")
    if not cid or not secret:
        sys.exit("Set SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET first (see the top of this file).")

    state = secrets.token_urlsafe(16)
    url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(
        {"client_id": cid, "response_type": "code", "redirect_uri": REDIRECT, "scope": SCOPES, "state": state}
    )
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if query.get("state", [""])[0] != state or "code" not in query:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Login failed or state mismatch. Close this tab and retry.")
                return
            result["code"] = query["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"All set - you can close this tab and go back to the terminal.")

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 8888), Handler)
    print("Opening your browser. If nothing happens, open this URL manually:\n\n" + url + "\n")
    webbrowser.open(url)
    while "code" not in result:
        server.handle_request()

    body = urllib.parse.urlencode(
        {"grant_type": "authorization_code", "code": result["code"], "redirect_uri": REDIRECT}
    ).encode()
    req = urllib.request.Request("https://accounts.spotify.com/api/token", data=body)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{cid}:{secret}".encode()).decode())
    with urllib.request.urlopen(req) as resp:  # noqa: S310 - fixed https URL
        tokens = json.load(resp)
    print("Add this line to your .env:\n")
    print(f"SPOTIFY_REFRESH_TOKEN={tokens['refresh_token']}")


if __name__ == "__main__":
    main()
