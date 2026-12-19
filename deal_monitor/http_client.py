"""共用的 HTTP 抓取工具（只用 Python 標準函式庫，免安裝任何套件）。"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import urllib.request
from urllib.parse import urlsplit

_MAX_BYTES = 4 * 1024 * 1024


def _validate_url(url: str) -> None:
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.port not in {None, 80 if parts.scheme == "http" else 443}):
        raise ValueError("不允許的來源網址")


def _public_connect(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    host, port = address
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise OSError("找不到來源位址")
    for _, _, _, _, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        # 只擋本機/內網/雲端 metadata 等真正危險的位址。
        # 不用 is_global：198.18.0.0/15 這類 fake-ip DNS（部分網路環境）
        # 會把公開網站解析成該範圍，用 is_global 會誤殺所有來源。
        if (ip.is_loopback or ip.is_private and ip.version == 4
                and str(ip).split(".")[0] in {"10", "172", "192"}
                or ip.is_link_local or ip.is_multicast or ip.is_unspecified):
            raise ValueError("拒絕連線至非公開位址")
    last_error = None
    for family, kind, proto, _, sockaddr in addresses:
        sock = socket.socket(family, kind, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            sock.close()
            last_error = exc
        except BaseException:
            sock.close()
            raise
    raise OSError("無法連線至來源") from last_error


class _PublicHTTP(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(_http_connection, request)


class _PublicHTTPS(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_https_connection, request, context=self._context)


def _http_connection(host, **kwargs):
    conn = http.client.HTTPConnection(host, **kwargs)
    conn._create_connection = _public_connect
    return conn


def _https_connection(host, **kwargs):
    conn = http.client.HTTPSConnection(host, **kwargs)
    conn._create_connection = _public_connect
    return conn


class _PublicRedirect(urllib.request.HTTPRedirectHandler):
    max_redirections = 4

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_url(newurl)
        if req.type == "https" and urlsplit(newurl).scheme != "https":
            raise ValueError("拒絕 HTTPS 降級轉址")
        result = super().redirect_request(req, fp, code, msg, headers, newurl)
        if result is not None and urlsplit(req.full_url).netloc != urlsplit(newurl).netloc:
            for name in ("Cookie", "Authorization"):
                result.remove_header(name)
        return result


# 不強制停用 proxy：部分網路環境（公司/校園）必須走環境變數的 proxy 才能連外，
# 停用會讓所有來源抓取失敗。GitHub Actions 無 proxy 設定，行為不變。
_OPENER = urllib.request.build_opener(
    _PublicHTTP(), _PublicHTTPS(), _PublicRedirect()
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


def fetch_text(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
) -> str:
    """抓取網頁 / RSS 內容並以文字回傳；失敗時拋出例外，由呼叫端處理。"""
    request_headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    }
    if headers:
        request_headers.update(headers)
    _validate_url(url)
    request = urllib.request.Request(url, headers=request_headers)
    with _OPENER.open(request, timeout=timeout) as response:
        raw = response.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("來源回應超過大小限制")
        charset = response.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")
