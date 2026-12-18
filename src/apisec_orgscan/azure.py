"""Azure DevOps Services REST helpers: bounded retries on throttling, loud failures otherwise."""

from __future__ import annotations

import base64
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_VERSION = "7.1"
MAX_RETRIES = 5
MAX_RETRY_SLEEP = 300


def org_url(raw: str) -> str:
    """``https://dev.azure.com/<org>/`` with exactly one trailing slash."""
    raw = raw.strip()
    if not raw:
        return ""
    return raw.rstrip("/") + "/"


def org_name(url: str) -> str:
    """The organization in ``dev.azure.com/<org>`` or ``<org>.visualstudio.com``."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host.endswith(".visualstudio.com"):
        return host.split(".", 1)[0]
    parts = [p for p in parsed.path.split("/") if p]
    return parts[0] if parts else ""


def request(url: str, token: str, kind: str) -> urllib.request.Request:
    """``kind`` is ``pat`` (Basic auth), or ``entra`` / ``bearer`` (Bearer: an Entra token or the
    job's System.AccessToken)."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    if kind == "pat":
        auth = "Basic " + base64.b64encode(f":{token}".encode()).decode()
    else:
        auth = f"Bearer {token}"
    req.add_unredirected_header("Authorization", auth)
    return req


def with_query(url: str, **params: str) -> str:
    sep = "&" if "?" in url else "?"
    return url + sep + urllib.parse.urlencode(params)


def _retry_wait(exc: urllib.error.HTTPError) -> int | None:
    if exc.code not in (429, 503):
        return None
    retry_after = exc.headers.get("Retry-After", "")
    return min(int(retry_after), MAX_RETRY_SLEEP) if retry_after.isdigit() else 30


def get(url: str, token: str, kind: str) -> tuple[dict | None, dict]:
    """(body, headers). None body on 404. Exits on other errors."""
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(request(url, token, kind)) as resp:
                raw = resp.read()
                # A sign-in page instead of JSON means the token was not accepted.
                ctype = resp.headers.get("Content-Type", "")
                if "json" not in ctype:
                    sys.exit(
                        f"Azure DevOps returned {ctype or 'no content type'} instead of JSON on {url}.\n"
                        "  Hint: the token was not accepted. Check that ADO_READ_PAT is valid and has "
                        "Code (Read), that the managed identity is a user in this organization, or that "
                        "the pipeline passes SYSTEM_ACCESSTOKEN."
                    )
                return json.loads(raw), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                print(f"  404 on {url}; skipping", file=sys.stderr)
                return None, {}
            wait = _retry_wait(exc)
            if wait is not None and attempt < MAX_RETRIES:
                print(f"  Throttled (attempt {attempt}/{MAX_RETRIES}); sleeping {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            body = exc.read().decode("utf-8", "replace")[:500] if exc.fp else ""
            sys.exit(
                f"Azure DevOps API error {exc.code} on {url}\n"
                f"  body: {body}\n"
                "  Hint: 401/403 means the token cannot read this. The job token reaches only "
                "repositories its build service identity may read; for other projects grant that "
                "identity Read, or set ADO_READ_PAT (Code: Read). A managed identity needs Basic "
                "access in the organization and Reader on each project."
            )
    return None, {}


def get_all(url: str, token: str, kind: str) -> list[dict]:
    """Every ``value`` item, following ``x-ms-continuationtoken``."""
    results: list[dict] = []
    next_url: str | None = url
    while next_url:
        body, headers = get(next_url, token, kind)
        if body is None:
            break
        results.extend(body.get("value", []))
        token_hdr = {k.lower(): v for k, v in headers.items()}.get("x-ms-continuationtoken")
        next_url = with_query(url, continuationToken=token_hdr) if token_hdr else None
    return results
