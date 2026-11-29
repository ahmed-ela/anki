# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit


def sign_in(server, open_browser, exchange):
    """Return credentials only to the local app that started this browser flow."""
    verifier = secrets.token_urlsafe(32)
    state = secrets.token_urlsafe(32)
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            parts = urlsplit(self.path)
            params = parse_qs(parts.query)
            if parts.path != "/donkie/callback" or not hmac.compare_digest(
                params.get("state", [""])[0], state
            ):
                self.send_error(404)
                return
            result["code"] = params.get("code", [""])[0]
            message = (
                b"Return to donkie to finish signing in."
                if result["code"]
                else b"Sign-in cancelled. Return to donkie."
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(message)

    with HTTPServer(("127.0.0.1", 0), Callback) as listener:
        listener.timeout = 1
        proof = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        params = urlencode(
            {
                "challenge": proof,
                "state": state,
                "callback": f"http://127.0.0.1:{listener.server_port}/donkie/callback",
            }
        )
        open_browser(server + "/auth/google/start?" + params)
        deadline = time.monotonic() + 600
        while not result and time.monotonic() < deadline:
            listener.handle_request()
    if not result.get("code"):
        raise ValueError("Google sign-in was cancelled or expired.")
    return exchange({"code": result["code"], "verifier": verifier})


def load_credentials(file):
    import json
    import subprocess

    if not file.exists():
        return {}
    record = json.loads(file.read_text())
    if key := record.get("keychain"):
        proc = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                "donkie.google",
                "-a",
                key,
                "-w",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode:
            raise ValueError(
                "Unlock the Mac login keychain or sign in with Google again."
            )
        record["token"] = proc.stdout.strip()
    return record


def save_credentials(file, record):
    import json
    import os
    import re
    import subprocess
    import sys
    import tempfile

    stored = record.copy()
    if sys.platform == "darwin" and stored.get("email"):
        token = stored.pop("token")
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            raise ValueError("The sign-in service returned an invalid credential.")
        key = secrets.token_hex(20)
        # Use stdin so the token never appears in the process argument list.
        cmd = f"add-generic-password -s donkie.google -a {key} -w {token}\n"
        subprocess.run(
            ["/usr/bin/security", "-i"],
            input=cmd,
            text=True,
            capture_output=True,
            check=True,
        )
        result = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                "donkie.google",
                "-a",
                key,
                "-w",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode or not hmac.compare_digest(result.stdout.strip(), token):
            raise ValueError(
                "Could not save the Google session to your Mac login keychain."
            )
        stored["keychain"] = key
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=file.parent, delete=False) as f:
            json.dump(stored, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, file)
    except BaseException:
        forget_key(stored)
        raise
    record.update(stored)


def forget_key(record):
    import subprocess

    if key := record.get("keychain"):
        subprocess.run(
            [
                "/usr/bin/security",
                "delete-generic-password",
                "-s",
                "donkie.google",
                "-a",
                key,
            ],
            capture_output=True,
            check=False,
        )
