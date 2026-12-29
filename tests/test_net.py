from __future__ import annotations

import email.message
import io
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest

from newsdigest import net
from newsdigest.net import FetchError, decode_body, detect_charset, http_get, http_post

HTTP = {"retries": 2, "backoff_s": 0, "timeout_s": 1, "user_agent": "test-agent"}


class FakeResp(io.BytesIO):
    def __init__(self, body: bytes, url: str = "https://final.example.com/a") -> None:
        super().__init__(body)
        self._url = url
        self.status = 200
        self.headers = email.message.Message()
        self.headers["Content-Type"] = "text/xml"

    def geturl(self) -> str:
        return self._url


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://a.example.com", code, "err", email.message.Message(), io.BytesIO(b"")
    )


def test_gbk_declared_xml_decodes() -> None:
    body = '<?xml version="1.0" encoding="gb2312"?><rss><t>新浪科技</t></rss>'.encode("gb2312")
    assert "新浪科技" in decode_body(body, "text/xml")


def test_header_charset_wins_over_xml_declaration() -> None:
    body = '<?xml version="1.0" encoding="gb2312"?><t>量子位</t>'.encode()
    assert detect_charset(body, "application/xml; charset=UTF-8") == "utf-8"
    assert "量子位" in decode_body(body, "application/xml; charset=UTF-8")


def test_html_meta_charset() -> None:
    body = '<html><head><meta charset="gbk"></head><body>华尔街见闻</body></html>'.encode("gbk")
    assert "华尔街见闻" in decode_body(body, "text/html")


# codecs.lookup 不认识 klingon，认识 base64 和 rot13，但后两者无法解码文本正文。
@pytest.mark.parametrize("charset", ["klingon", "base64", "rot13"])
def test_invalid_charset_falls_back_to_utf8(charset: str) -> None:
    assert detect_charset(b"x", f"text/plain; charset={charset}") == "utf-8"


def test_utf8_bom_is_stripped() -> None:
    assert decode_body("\ufeff标题".encode(), "") == "标题"


@pytest.fixture
def get_transport(monkeypatch: pytest.MonkeyPatch) -> Mock:
    transport = Mock()
    monkeypatch.setattr(urllib.request, "urlopen", transport)
    monkeypatch.setattr(net.time, "sleep", lambda s: None)
    return transport


def test_http_get_retries_429_then_succeeds(get_transport: Mock) -> None:
    get_transport.side_effect = [_http_error(429), FakeResp(b"<rss/>")]
    resp = http_get("https://a.example.com/feed", HTTP)
    assert resp.url == "https://final.example.com/a"
    assert resp.text == "<rss/>"
    agents = [c.args[0].get_header("User-agent") for c in get_transport.call_args_list]
    assert agents == [HTTP["user_agent"]] * 2


def test_http_get_does_not_retry_404(get_transport: Mock) -> None:
    get_transport.side_effect = _http_error(404)
    with pytest.raises(FetchError, match="HTTP 404"):
        http_get("https://a.example.com/feed", HTTP)
    get_transport.assert_called_once()


def test_http_get_reports_network_errors(get_transport: Mock) -> None:
    get_transport.side_effect = urllib.error.URLError(ConnectionRefusedError("refused"))
    with pytest.raises(FetchError, match="ConnectionRefusedError"):
        http_get("https://a.example.com/feed", HTTP)
    assert get_transport.call_count == HTTP["retries"] + 1


@pytest.mark.parametrize(
    "url, reason",
    [
        ("foo.example.com/x", "bad URL"),
        ("/relative", "bad URL"),
        ("file:///etc/hosts", "unsupported URL scheme"),
    ],
)
def test_http_get_rejects_url_before_request(get_transport: Mock, url: str, reason: str) -> None:
    with pytest.raises(FetchError, match=reason):
        http_get(url, HTTP)
    get_transport.assert_not_called()


@pytest.fixture
def post_transport(monkeypatch: pytest.MonkeyPatch) -> Mock:
    # 保留 urllib 的请求和响应处理过程，尤其是它对重定向的处理。
    monkeypatch.setattr(urllib.request, "getproxies", dict)
    transport = Mock()
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", transport)
    return transport


def test_http_post_omits_url_and_uses_http_settings(post_transport: Mock) -> None:
    url = "https://api.example.com/example-key"
    post_transport.return_value = FakeResp(b"ok", url)
    resp = http_post(url, b"message", "text/plain", HTTP)
    post_transport.assert_called_once()
    request = post_transport.call_args.args[0]
    assert request.get_method() == "POST"
    assert request.full_url == url
    assert request.data == b"message"
    assert request.get_header("Content-type") == "text/plain"
    assert request.get_header("User-agent") == HTTP["user_agent"]
    assert request.timeout == HTTP["timeout_s"]
    assert resp == net.Response("", 200, "text/xml", b"ok")


@pytest.mark.parametrize("url", ["http://api.example.com/path", "file:///example", "/example"])
def test_http_post_requires_https(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    send = Mock()
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", send)
    with pytest.raises(FetchError, match="^ValueError$"):
        http_post(url, b"message", "text/plain", HTTP)
    send.assert_not_called()


# 相对和跨站重定向都不能跟随。429/503 只验证不会重发，无需附带 Location。
@pytest.mark.parametrize(
    "code, location",
    [
        (301, "/other"),
        (302, "https://other.example.com/path"),
        (303, "/other"),
        (307, "https://other.example.com/path"),
        (308, "/other"),
        (429, ""),
        (503, ""),
    ],
)
def test_http_post_does_not_retry_or_redirect(
    post_transport: Mock, code: int, location: str
) -> None:
    reply = _http_error(code)
    if location:
        reply.headers["Location"] = location
    post_transport.return_value = reply
    with pytest.raises(FetchError, match=f"^HTTP {code}$"):
        http_post("https://api.example.com/example-key", b"message", "text/plain", HTTP)
    post_transport.assert_called_once()
    assert reply.closed


@pytest.mark.parametrize("stage", ["send", "read"])
def test_http_post_drops_exception_details(post_transport: Mock, stage: str) -> None:
    url = "https://api.example.com/example-key"
    error = OSError(f"{url} message")
    if stage == "send":
        post_transport.side_effect = error
    else:
        reply = FakeResp(b"")
        post_transport.return_value = reply
        post_transport.return_value.read = Mock(side_effect=error)
    with pytest.raises(FetchError, match="^OSError$") as caught:
        http_post(url, b"message", "text/plain", HTTP)
    assert caught.value.__context__ is None
    post_transport.assert_called_once()
