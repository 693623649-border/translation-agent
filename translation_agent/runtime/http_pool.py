from __future__ import annotations

import http.client
import json
import queue
import ssl
import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

class PooledHttpClient:
    def __init__(self, *, max_idle: int = 8, timeout: float = 30.0) -> None:
        self.max_idle = max(1, int(max_idle))
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._pools: dict[tuple[str, str, int], queue.LifoQueue[http.client.HTTPConnection]] = {}
        self._ssl_ctx = ssl.create_default_context()

    def _pool_for(self, key: tuple[str, str, int]) -> queue.LifoQueue[http.client.HTTPConnection]:
        with self._lock:
            pool = self._pools.get(key)
            if pool is None:
                pool = queue.LifoQueue(maxsize=self.max_idle)
                self._pools[key] = pool
            return pool

    def _make_conn(self, scheme: str, host: str, port: int, timeout: float) -> http.client.HTTPConnection:
        if scheme == "https": return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ssl_ctx)
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _acquire(self, key: tuple[str, str, int], timeout: float) -> http.client.HTTPConnection:
        pool = self._pool_for(key)
        try:
            conn = pool.get_nowait()
            conn.timeout = timeout
            if conn.sock is not None: conn.sock.settimeout(timeout)
            return conn
        except queue.Empty:
            return self._make_conn(key[0], key[1], key[2], timeout)

    def _release(self, key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        pool = self._pool_for(key)
        try:
            pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except OSError:
                pass

    def request_raw(self, method: str, url: str, *, body: bytes | None = None,
        headers: Mapping[str, str] | None = None, timeout: float | None = None,) -> tuple[int, bytes]:
        parsed = urlsplit(url)
        scheme = (parsed.scheme or "http").lower()
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "https" else 80)
        target = parsed.path or "/"
        if parsed.query: target = f"{target}?{parsed.query}"
        req_headers = {"Connection": "keep-alive", **(dict(headers) if headers else {})}
        if body is not None and "Content-Length" not in req_headers:
            req_headers["Content-Length"] = str(len(body))
        key = (scheme, host, port)
        eff_timeout = self.timeout if timeout is None else float(timeout)
        last_exc: Exception | None = None
        for attempt in range(2):
            conn = self._acquire(key, eff_timeout) if attempt == 0 else self._make_conn(scheme, host, port, eff_timeout)
            try:
                conn.request(method.upper(), target, body=body, headers=req_headers)
                resp = conn.getresponse()
                data = resp.read()
                status = resp.status
                close_hdr = (resp.getheader("Connection") or "").lower()
                if close_hdr == "close" or resp.will_close: conn.close()
                else:
                    self._release(key, conn)
                return status, data
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError, OSError) as exc:
                last_exc = exc
                try:
                    conn.close()
                except OSError:
                    pass
                if attempt == 1: raise
        raise RuntimeError(f"HTTP request failed: {last_exc}")

    def request_json(self, method: str, url: str, *, payload: Any = None,
        headers: Mapping[str, str] | None = None, timeout: float | None = None,) -> tuple[int, Any]:
        req_headers = {"Accept": "application/json", **(dict(headers) if headers else {})}
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        status, data = self.request_raw(method, url, body=body, headers=req_headers, timeout=timeout)
        parsed = json.loads(data.decode("utf-8")) if data else {}
        return status, parsed

    def close(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
            self._pools.clear()
        for pool in pools:
            while True:
                try:
                    conn = pool.get_nowait()
                except queue.Empty:
                    break
                try:
                    conn.close()
                except OSError:
                    pass
