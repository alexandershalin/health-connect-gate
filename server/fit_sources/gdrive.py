"""Google Drive API v3 read-only FIT source (stdlib urllib only, lazy-imported).

Scope is strictly minimal: ``https://www.googleapis.com/auth/drive.readonly``.
OAuth credentials and refresh tokens must live outside the repository (mode 0600).
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import FitItem

DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"

_FILE_MODE = 0o600
_DEFAULT_TIMEOUT = 30
_EXPIRY_MARGIN_S = 60

_REDACT_RE = re.compile(
    r"(Bearer\s+|ya29\.[A-Za-z0-9._-]+|GOCSPX-[A-Za-z0-9_-]+|client_secret=[^&\s]+|refresh_token=[^&\s]+|access_token=[^&\s]+)",
    re.IGNORECASE,
)


class GDriveError(RuntimeError):
    """Raised on OAuth or Google Drive API failures (with secrets redacted)."""


def _redact(text: str) -> str:
    return _REDACT_RE.sub("<redacted>", text)


def _chmod_0600(path: Path) -> None:
    try:
        os.chmod(path, _FILE_MODE)
    except OSError:
        pass


def _write_json_0600(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.close(fd)
        _chmod_0600(tmp_path)
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        _chmod_0600(tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    _chmod_0600(path)


def load_client_config(credentials_path: str | Path) -> Tuple[str, Optional[str], str]:
    """Load OAuth client config from a Google Desktop/installed or web JSON file."""
    path = Path(credentials_path).expanduser()
    if not path.is_file():
        raise GDriveError(f"OAuth credentials file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise GDriveError(f"failed to parse OAuth credentials JSON: {exc}") from exc

    section = raw.get("installed") or raw.get("web") or raw
    client_id = section.get("client_id")
    client_secret = section.get("client_secret")
    token_uri = section.get("token_uri") or TOKEN_URL
    if not client_id:
        raise GDriveError("OAuth credentials JSON missing client_id")
    return str(client_id), (str(client_secret) if client_secret else None), str(token_uri)


def _generate_pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_auth_url(
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scope: str = DRIVE_READONLY_SCOPE,
) -> str:
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def _http_open(req: urllib.request.Request, timeout: int = _DEFAULT_TIMEOUT) -> bytes:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        raise GDriveError(f"HTTP {exc.code} from {exc.url.split('?')[0]}: {_redact(body)}") from exc
    except urllib.error.URLError as exc:
        raise GDriveError(f"network error: {_redact(str(exc.reason))}") from exc


class GoogleDriveClient:
    """Minimal Google Drive v3 read-only client using stdlib ``urllib.request``."""

    def __init__(
        self,
        *,
        credentials_path: str | Path,
        token_path: str | Path,
        timeout: int = _DEFAULT_TIMEOUT,
        opener: Optional[Callable[[urllib.request.Request, int], bytes]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.credentials_path = Path(credentials_path).expanduser()
        self.token_path = Path(token_path).expanduser()
        self.timeout = timeout
        self._opener = opener or _http_open
        self._clock = clock
        self._token_data: Optional[Dict[str, Any]] = None
        self._client_cfg: Optional[Tuple[str, Optional[str], str]] = None

    def _get_client_cfg(self) -> Tuple[str, Optional[str], str]:
        if self._client_cfg is None:
            self._client_cfg = load_client_config(self.credentials_path)
        return self._client_cfg

    def _load_token_data(self) -> Dict[str, Any]:
        if self._token_data is None:
            if not self.token_path.is_file():
                raise GDriveError(
                    f"OAuth token file not found: {self.token_path} (run auth-gdrive first)"
                )
            try:
                self._token_data = json.loads(self.token_path.read_text(encoding="utf-8"))
            except Exception as exc:
                raise GDriveError(f"failed to parse OAuth token JSON: {exc}") from exc
        return self._token_data

    def refresh_access_token(self) -> str:
        token_data = self._load_token_data()
        refresh_val = token_data.get("refresh_token")
        if not refresh_val:
            raise GDriveError("OAuth token JSON missing refresh_token (re-run auth-gdrive)")
        client_id, client_secret, token_uri = self._get_client_cfg()
        form: Dict[str, str] = {
            "client_id": client_id,
            "refresh_token": str(refresh_val),
            "grant_type": "refresh_token",
        }
        if client_secret:
            form["client_secret"] = client_secret
        req = urllib.request.Request(
            token_uri,
            data=urllib.parse.urlencode(form).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        raw = self._opener(req, self.timeout)
        refreshed = json.loads(raw.decode("utf-8"))
        access_val = refreshed.get("access_token")
        if not access_val:
            raise GDriveError("token refresh response missing access_token")
        expires_in = int(refreshed.get("expires_in", 3600))
        token_data["access_token"] = access_val
        token_data["expires_at"] = self._clock() + expires_in
        if refreshed.get("refresh_token"):
            token_data["refresh_token"] = refreshed["refresh_token"]
        token_data.setdefault("scope", DRIVE_READONLY_SCOPE)
        self._token_data = token_data
        _write_json_0600(self.token_path, token_data)
        return str(access_val)

    def get_access_token(self) -> str:
        token_data = self._load_token_data()
        access_val = token_data.get("access_token")
        expires_at = float(token_data.get("expires_at", 0) or 0)
        if access_val and expires_at > self._clock() + _EXPIRY_MARGIN_S:
            return str(access_val)
        return self.refresh_access_token()

    def list_items(self, folder_id: str) -> List[FitItem]:
        if not folder_id or not folder_id.strip():
            raise GDriveError("HEALTH_FIT_GDRIVE_FOLDER_ID is required for source=gdrive")
        fid = folder_id.strip().replace("'", "\\'")
        query = f"'{fid}' in parents and trashed = false"
        token = self.get_access_token()
        items: List[FitItem] = []
        page_token: Optional[str] = None
        while True:
            params: Dict[str, str] = {
                "q": query,
                "fields": "nextPageToken,files(id,name,size,modifiedTime,mimeType)",
                "pageSize": "100",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            url = f"{DRIVE_FILES_URL}?{urllib.parse.urlencode(params)}"
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {token}"},
                method="GET",
            )
            payload = json.loads(self._opener(req, self.timeout).decode("utf-8"))
            for entry in payload.get("files", []):
                name = str(entry.get("name", ""))
                if not name.lower().endswith(".fit"):
                    continue
                file_id = str(entry.get("id", ""))
                if not file_id:
                    continue
                raw_size = entry.get("size")
                size_bytes = int(raw_size) if raw_size is not None else 0
                mtime = entry.get("modifiedTime")
                items.append(
                    FitItem(
                        source_key=f"gdrive:{file_id}",
                        source="gdrive",
                        remote_id=file_id,
                        filename=name,
                        size_bytes=size_bytes,
                        remote_mtime=str(mtime) if mtime else None,
                    )
                )
            page_token = payload.get("nextPageToken")
            if not page_token:
                break
        return items

    def fetch_bytes(self, file_id: str) -> bytes:
        if not file_id:
            raise GDriveError("missing Google Drive file_id")
        token = self.get_access_token()
        quoted = urllib.parse.quote(file_id, safe="")
        url = f"{DRIVE_FILES_URL}/{quoted}?alt=media&supportsAllDrives=true"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}"},
            method="GET",
        )
        return self._opener(req, self.timeout)


class GDriveFitSource:
    """FitSource adapter backed by Google Drive API v3 (drive.readonly)."""

    source_name = "gdrive"

    def __init__(
        self,
        *,
        folder_id: str,
        credentials_path: str | Path,
        token_path: str | Path,
        client: Optional[GoogleDriveClient] = None,
    ) -> None:
        self.folder_id = folder_id
        self.client = client or GoogleDriveClient(
            credentials_path=credentials_path,
            token_path=token_path,
        )

    def list_items(self) -> List[FitItem]:
        return self.client.list_items(self.folder_id)

    def fetch_bytes(self, item: FitItem) -> bytes:
        if not item.remote_id:
            raise GDriveError(f"gdrive FitItem missing remote_id: {item.source_key}")
        return self.client.fetch_bytes(item.remote_id)


def run_oauth_pkce(
    *,
    credentials_path: str | Path,
    token_path: str | Path,
    port: int = 0,
    timeout: int = 300,
    opener: Optional[Callable[[urllib.request.Request, int], bytes]] = None,
) -> Path:
    """Interactive OAuth2 PKCE flow using a loopback HTTP callback server."""
    client_id, client_secret, token_uri = load_client_config(credentials_path)
    verifier, challenge = _generate_pkce_pair()
    state = secrets.token_urlsafe(24)
    captured: Dict[str, Optional[str]] = {"code": None, "error": None, "state": None}

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            captured["state"] = (qs.get("state") or [None])[0]
            captured["code"] = (qs.get("code") or [None])[0]
            captured["error"] = (qs.get("error") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if captured["code"]:
                self.wfile.write(b"Authorization received. You can close this tab.\n")
            else:
                self.wfile.write(b"Authorization failed or cancelled. You can close this tab.\n")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", port), _CallbackHandler)
    try:
        bound_port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{bound_port}/callback"
        auth_url = build_auth_url(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=challenge,
        )
        print("Open this URL in your browser to authorize drive.readonly access:")
        print(auth_url)
        print(f"Waiting up to {timeout}s on {redirect_uri} ...", flush=True)
        server.timeout = timeout
        server.handle_request()
    finally:
        server.server_close()

    if captured["error"]:
        raise GDriveError(f"OAuth error: {_redact(captured['error'])}")
    if captured["state"] != state:
        raise GDriveError("OAuth state mismatch or callback timed out")
    if not captured["code"]:
        raise GDriveError("OAuth callback did not contain authorization code")

    form: Dict[str, str] = {
        "client_id": client_id,
        "code": captured["code"],
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if client_secret:
        form["client_secret"] = client_secret

    req = urllib.request.Request(
        token_uri,
        data=urllib.parse.urlencode(form).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    http_fn = opener or _http_open
    raw = http_fn(req, _DEFAULT_TIMEOUT)
    payload = json.loads(raw.decode("utf-8"))
    if not payload.get("refresh_token"):
        raise GDriveError("OAuth exchange returned no refresh_token (try prompt=consent again)")
    expires_in = int(payload.get("expires_in", 3600))
    token_doc = {
        "access_token": payload.get("access_token"),
        "refresh_token": payload["refresh_token"],
        "expires_at": time.time() + expires_in,
        "scope": payload.get("scope", DRIVE_READONLY_SCOPE),
        "token_uri": token_uri,
    }
    out_path = Path(token_path).expanduser()
    _write_json_0600(out_path, token_doc)
    return out_path
