"""SSRF-safe outbound GET (safe_http) — policy checks without network.

IP literals and localhost are decided without DNS; public hostnames either
resolve to public addresses or, when unresolvable, are still allowed through
to the mocked session (same policy as outbound_webhook).
"""

from __future__ import annotations

from unittest.mock import MagicMock

import safe_http


class _Resp:
    def __init__(self, status: int = 200, headers: dict | None = None, content: bytes = b"x"):
        self.status_code = status
        self.headers = headers or {}
        self._content = content

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError("http error")

    @property
    def content(self) -> bytes:
        return self._content

    def iter_content(self, chunk_size: int = 65536):
        yield self._content


def check_safe_http_rejects_private_urls() -> None:
    for url in (
        "http://127.0.0.1/x.jpg",
        "http://localhost/x.jpg",
        "http://10.0.0.5/x.jpg",
        "http://169.254.169.254/latest/meta-data",
        "ftp://cdn.example.com/x.jpg",
        "https://user:pw@cdn.example.com/x.jpg",
        "not-a-url",
    ):
        try:
            safe_http.safe_public_get(url, timeout=1)
        except safe_http.SafeFetchError:
            pass
        else:
            raise AssertionError(f"{url} must be rejected")


def check_safe_http_redirect_revalidation() -> None:
    # Public start, redirect into loopback: the second hop must be rejected.
    session = MagicMock()
    session.get.side_effect = [
        _Resp(302, {"location": "http://127.0.0.1/internal"}),
    ]
    try:
        safe_http.safe_public_get(
            "https://cdn.example.com/a.jpg", timeout=1, session=session
        )
    except safe_http.SafeFetchError:
        pass
    else:
        raise AssertionError("redirect to loopback must be rejected")
    assert session.get.call_count == 1

    # A redirect that stays on public hosts is followed.
    session = MagicMock()
    session.get.side_effect = [
        _Resp(302, {"location": "https://cdn.example.com/b.jpg?x=1"}),
        _Resp(200, content=b"img"),
    ]
    resp = safe_http.safe_public_get(
        "https://cdn.example.com/a.jpg", timeout=1, session=session
    )
    assert resp.status_code == 200 and resp.content == b"img"
    assert session.get.call_count == 2
    assert session.get.call_args_list[0].kwargs["allow_redirects"] is False

    # A relative redirect resolves against the current URL and stays validated:
    # /internal lands on the same public host, so it is fetched.
    session = MagicMock()
    session.get.side_effect = [
        _Resp(302, {"location": "/internal"}),
        _Resp(200, content=b"ok"),
    ]
    resp = safe_http.safe_public_get(
        "https://cdn.example.com/a.jpg", timeout=1, session=session
    )
    assert resp.status_code == 200
    assert session.get.call_count == 2
    assert session.get.call_args_list[1].args[0] == "https://cdn.example.com/internal"


def check_safe_http_size_cap() -> None:
    session = MagicMock()
    session.get.return_value = _Resp(200, {"content-length": "99999999"}, b"x")
    try:
        safe_http.safe_public_get_bytes(
            "https://cdn.example.com/big.jpg",
            timeout=1,
            max_bytes=1024,
            session=session,
        )
    except ValueError:
        pass
    else:
        raise AssertionError("oversized content-length must be rejected")

    session = MagicMock()
    session.get.return_value = _Resp(200, content=b"hello")
    assert (
        safe_http.safe_public_get_bytes(
            "https://cdn.example.com/ok.jpg",
            timeout=1,
            session=session,
        )
        == b"hello"
    )


def run() -> None:
    check_safe_http_rejects_private_urls()
    check_safe_http_redirect_revalidation()
    check_safe_http_size_cap()
