"""极简 HTTP 客户端（仅用标准库），供后端与测试调用柜服务。"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional


class HttpError(Exception):
    def __init__(self, status: int, message: str, body: bytes = b""):
        super().__init__("HTTP %s: %s" % (status, message))
        self.status = status
        self.body = body


def _request(method, url, params=None, data: Optional[bytes] = None,
             headers=None, timeout=5):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url=url, data=data, method=method)
    req.add_header("Content-Type", "application/octet-stream")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), dict(exc.headers or {})


def http_get(url, params=None, timeout=5) -> bytes:
    status, body, _ = _request("GET", url, params=params, timeout=timeout)
    if status >= 400:
        raise HttpError(status, body.decode("utf-8", "replace"), body)
    return body


def http_get_json(url, params=None, timeout=5):
    return json.loads(http_get(url, params, timeout).decode("utf-8"))


def http_post(url, params=None, data: bytes = b"", timeout=5):
    return _request("POST", url, params=params, data=data or b"", timeout=timeout)


def http_post_json(url, payload: dict, timeout=5):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    status, raw, _ = _request(
        "POST", url, data=body,
        headers={"Content-Type": "application/json; charset=utf-8"}, timeout=timeout,
    )
    return status, (json.loads(raw.decode("utf-8")) if raw else {})
