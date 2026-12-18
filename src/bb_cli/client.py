from __future__ import annotations

import os
import tempfile
from pathlib import Path

import click
import httpx

from bb_cli.config import BB_API_BASE


class BBClient:
    """Thin wrapper around httpx for Blackboard REST API calls."""

    def __init__(self, cookies: list[dict]):
        jar = httpx.Cookies()
        for c in cookies:
            jar.set(c["name"], c["value"], domain=c.get("domain", ""))
        self._client = httpx.Client(
            base_url=BB_API_BASE,
            cookies=jar,
            timeout=30,
            follow_redirects=True,
        )
        self._raw_cookies = cookies

    # -- core helpers ----------------------------------------------------------

    def get(self, path: str, **params) -> dict:
        """GET and return parsed JSON. Raises on HTTP errors."""
        r = self._client.get(path, params=params or None)
        if r.status_code == 401:
            self._reauthenticate()
            r = self._client.get(path, params=params or None)
        if r.status_code == 404:
            raise click.ClickException(f"Not found: {path}")
        r.raise_for_status()
        return r.json()

    def get_paginated(self, path: str, **params) -> list[dict]:
        """GET with automatic pagination; returns all results."""
        results: list[dict] = []
        while True:
            data = self.get(path, **params)
            results.extend(data.get("results", []))
            paging = data.get("paging", {})
            next_page = paging.get("nextPage")
            if not next_page:
                break
            # nextPage is a relative URL like /learn/api/public/v1/...?offset=100
            # Strip the base so we can pass it to self.get()
            path = next_page.removeprefix("/learn/api/public/v1")
            params = {}  # params already embedded in nextPage URL
        return results

    def download_file(self, url: str, dest: Path) -> Path:
        """Stream-download a file to dest atomically.

        Bytes are written to a unique temporary file in the same directory as
        ``dest``.  The temporary file is closed and moved into place with
        ``os.replace`` only after the whole response has been received, so an
        interrupted or failed download never truncates an existing ``dest``.
        On any error (including KeyboardInterrupt) the temporary file is
        removed and the exception is re-raised.
        """
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".bbdownload-", suffix=".part", dir=str(dest.parent)
        )
        tmp_path = Path(tmp_name)
        try:
            try:
                with self._client.stream("GET", url) as r:
                    r.raise_for_status()
                    expected = r.headers.get("content-length")
                    content_encoding = r.headers.get("content-encoding", "identity")
                    written = 0
                    with os.fdopen(fd, "wb") as f:
                        fd = -1  # owned by the file object from here on
                        for chunk in r.iter_bytes(chunk_size=8192):
                            f.write(chunk)
                            written += len(chunk)
                    if (
                        expected is not None
                        and expected.isdigit()
                        and content_encoding.lower() in ("", "identity")
                        and int(expected) != written
                    ):
                        raise httpx.RemoteProtocolError(
                            f"incomplete download: received {written} of {expected} bytes"
                        )
            finally:
                if fd >= 0:
                    os.close(fd)
            os.replace(tmp_path, dest)
            return dest
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # -- internal --------------------------------------------------------------

    def _reauthenticate(self):
        """Re-authenticate once on 401."""
        from bb_cli.auth import ensure_authenticated
        cookies = ensure_authenticated()
        jar = httpx.Cookies()
        for c in cookies:
            jar.set(c["name"], c["value"], domain=c.get("domain", ""))
        self._client.cookies = jar
        self._raw_cookies = cookies
