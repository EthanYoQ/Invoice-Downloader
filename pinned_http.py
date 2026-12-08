import ipaddress
import json
import socket
import threading
from concurrent.futures import Future, wait
from dataclasses import dataclass, replace
from urllib.parse import urlsplit, urlunsplit

import requests
import urllib3
from requests.cookies import extract_cookies_to_jar
from requests.structures import CaseInsensitiveDict

from url_security import ValidatedPublicUrl


def _is_public_unicast(value: str) -> bool:
    address = ipaddress.ip_address(value)
    mapped = getattr(address, "ipv4_mapped", None)
    return not (
        not address.is_global
        or address.is_multicast
        or address.is_unspecified
        or address.is_reserved
        or address.is_loopback
        or address.is_link_local
        or address.is_private
        or (mapped is not None and not mapped.is_global)
    )


def _ip_authority(address: str, port: int, include_port: bool) -> str:
    host = f"[{address}]" if ":" in address else address
    return f"{host}:{port}" if include_port else host


@dataclass(frozen=True)
class PinnedRequestPlan:
    original_url: str
    transport_url: str
    selected_ip: str
    host_header: str
    server_hostname: str
    assert_hostname: str
    proxy_url: str | None
    proxy_connect_authority: str | None


@dataclass(frozen=True)
class PinnedHttpResponse:
    url: str
    content: bytes
    headers: CaseInsensitiveDict
    status_code: int
    request: requests.PreparedRequest
    set_cookie_headers: tuple[str, ...] = ()

    @property
    def text(self):
        encoding = requests.utils.get_encoding_from_headers(self.headers) or "utf-8"
        return self.content.decode(encoding, errors="replace")

    def json(self):
        return json.loads(self.text)

    def close(self):
        return None


class PinnedHttpError(RuntimeError):
    pass


class PinnedHttpConnectionError(PinnedHttpError):
    def __init__(self):
        super().__init__("pinned transport connection failed")


class PinnedResponseTooLargeError(PinnedHttpError):
    def __init__(self):
        super().__init__("response exceeds configured size limit")


class PinnedDeadlineExceededError(PinnedHttpError):
    def __init__(self):
        super().__init__("request deadline exceeded")


class PinnedHttpTransport:
    DEFAULT_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
    # 与浏览器子资源并发取回的线程数一致，并发请求复用长连接，不必每次重新握手。
    MAX_CONNECTIONS_PER_HOST = 6
    READ_CHUNK_BYTES = 64 * 1024
    HEADER_DEADLINE_POLL_SECONDS = 0.05
    RETRYABLE_TRANSPORT_ERRORS = (
        urllib3.exceptions.HTTPError,
        OSError,
        TimeoutError,
    )

    def __init__(
        self,
        pool_manager_factory=None,
        proxy_manager_factory=None,
        source_address_resolver=None,
    ):
        self._pool_manager_factory = pool_manager_factory or urllib3.PoolManager
        self._proxy_manager_factory = proxy_manager_factory or urllib3.ProxyManager
        self._source_address_resolver = (
            source_address_resolver or self._default_source_addresses
        )
        self._managers = {}
        self._lock = threading.Lock()

    @staticmethod
    def _default_source_addresses():
        try:
            values = {
                item[4][0]
                for item in socket.getaddrinfo(
                    socket.gethostname(),
                    None,
                    family=socket.AF_INET,
                    type=socket.SOCK_STREAM,
                )
            }
        except OSError:
            return ()
        return tuple(values)

    def _eligible_direct_sources(self):
        benchmark = ipaddress.ip_network("198.18.0.0/15")
        candidates = []
        for value in self._source_address_resolver() or ():
            try:
                address = ipaddress.ip_address(str(value))
            except ValueError:
                continue
            if (
                address.version != 4
                or not address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_unspecified
                or address in benchmark
            ):
                continue
            candidates.append(address.compressed)

        def priority(value):
            address = ipaddress.ip_address(value)
            if address in ipaddress.ip_network("192.168.0.0/16"):
                return 0, value
            if address in ipaddress.ip_network("10.0.0.0/8"):
                return 1, value
            return 2, value

        return tuple(sorted(dict.fromkeys(candidates), key=priority))

    @staticmethod
    def build_plan(
        target: ValidatedPublicUrl,
        selected_ip: str | None = None,
        original_url: str | None = None,
    ) -> PinnedRequestPlan:
        address = ipaddress.ip_address(
            selected_ip or (target.public_addresses[0] if target.public_addresses else "")
        ).compressed
        if address not in target.public_addresses or not _is_public_unicast(address):
            raise ValueError("selected transport address is not publicly attested")

        original = str(original_url or target.url)
        parsed = urlsplit(original)
        default_port = {"http": 80, "https": 443}[parsed.scheme.lower()]
        transport_authority = _ip_authority(
            address,
            target.port,
            target.port != default_port,
        )
        transport_url = urlunsplit(
            (
                parsed.scheme.lower(),
                transport_authority,
                parsed.path or "/",
                parsed.query,
                "",
            )
        )
        original_host = f"[{target.host}]" if ":" in target.host else target.host
        host_header = (
            f"{original_host}:{target.port}"
            if parsed.port is not None
            else original_host
        )

        proxy_url = None
        proxy_connect_authority = None
        if target.proxy_endpoint is not None:
            proxy_address = target.proxy_endpoint.addresses[0]
            proxy_authority = _ip_authority(
                proxy_address,
                target.proxy_endpoint.port,
                True,
            )
            proxy_url = f"{target.proxy_endpoint.scheme}://{proxy_authority}"
            proxy_connect_authority = _ip_authority(address, target.port, True)

        return PinnedRequestPlan(
            original_url=original,
            transport_url=transport_url,
            selected_ip=address,
            host_header=host_header,
            server_hostname=target.host,
            assert_hostname=target.host,
            proxy_url=proxy_url,
            proxy_connect_authority=proxy_connect_authority,
        )

    def _manager_for(self, target, plan, source_address=None):
        key = (
            urlsplit(plan.original_url).scheme.lower(),
            target.host,
            target.port,
            plan.selected_ip,
            plan.proxy_url,
            source_address,
        )
        with self._lock:
            manager = self._managers.get(key)
            if manager is not None:
                return manager

            kwargs = {"num_pools": 4, "maxsize": self.MAX_CONNECTIONS_PER_HOST}
            if source_address:
                kwargs["source_address"] = (source_address, 0)
            if urlsplit(plan.original_url).scheme.lower() == "https":
                kwargs.update(
                    {
                        "cert_reqs": "CERT_REQUIRED",
                        "ca_certs": requests.certs.where(),
                        "assert_hostname": plan.assert_hostname,
                        "server_hostname": plan.server_hostname,
                    }
                )
            if plan.proxy_url is None:
                manager = self._pool_manager_factory(**kwargs)
            else:
                proxy = target.proxy_endpoint
                if proxy.scheme == "https":
                    kwargs["proxy_assert_hostname"] = proxy.host
                manager = self._proxy_manager_factory(
                    plan.proxy_url,
                    use_forwarding_for_https=False,
                    **kwargs,
                )
            self._managers[key] = manager
            return manager

    @staticmethod
    def _prepare_request(
        session,
        method,
        target,
        headers=None,
        body=None,
        data=None,
        json_body=None,
        files=None,
        params=None,
    ):
        request_data = body if body is not None else data
        request = requests.Request(
            method=str(method or "GET").upper(),
            url=target.url,
            headers=dict(headers or {}),
            data=request_data,
            json=json_body,
            files=files,
            params=params,
        )
        return session.prepare_request(request)

    @classmethod
    def _open_response(cls, manager, expired, *args, **kwargs):
        """读超时只限单次收包，逐字节慢发的响应头能拖过截止时间。"""
        if expired is None:
            return manager.request(*args, **kwargs)
        future = Future()

        def run():
            try:
                future.set_result(manager.request(*args, **kwargs))
            except BaseException as exc:
                future.set_exception(exc)

        threading.Thread(target=run, name="pinned-http-headers", daemon=True).start()
        while not future.done():
            if expired():
                future.add_done_callback(cls._close_abandoned_response)
                raise PinnedDeadlineExceededError()
            wait((future,), timeout=cls.HEADER_DEADLINE_POLL_SECONDS)
        return future.result()

    @staticmethod
    def _close_abandoned_response(future):
        if future.exception() is None:
            future.result().close()

    @classmethod
    def _buffer_response(cls, raw, max_response_bytes, decode_content, expired=None):
        try:
            limit = int(max_response_bytes)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_response_bytes must be a positive integer") from exc
        if limit <= 0:
            raise ValueError("max_response_bytes must be a positive integer")

        content_length = raw.headers.get("Content-Length")
        if content_length not in (None, ""):
            try:
                declared_size = int(str(content_length).strip())
            except (TypeError, ValueError):
                declared_size = None
            if declared_size is not None and declared_size > limit:
                raise PinnedResponseTooLargeError()

        buffer = bytearray()
        total = 0
        # read() 要凑满整块才返回，慢速滴灌时截止时间检查不到；有截止时间就改用 read1。
        read = raw.read if expired is None else raw.read1
        while True:
            read_size = min(cls.READ_CHUNK_BYTES, limit - total + 1)
            chunk = read(read_size, decode_content=decode_content)
            if not chunk:
                break
            if expired is not None and expired():
                raise PinnedDeadlineExceededError()
            total += len(chunk)
            if total > limit:
                raise PinnedResponseTooLargeError()
            buffer.extend(chunk)
        return bytes(buffer)

    @staticmethod
    def _dispose_raw_response(raw, reusable):
        if raw is None:
            return
        if not reusable:
            raw.close()
            return
        try:
            raw.release_conn()
        finally:
            raw.close()

    def request(
        self,
        session,
        method,
        target,
        headers=None,
        body=None,
        data=None,
        json=None,
        files=None,
        params=None,
        timeout=20,
        suppress_auth=False,
        decode_content=True,
        max_response_bytes=DEFAULT_MAX_RESPONSE_BYTES,
        read_body=True,
        allow_direct_source_fallback=False,
        expired=None,
        _source_address=None,
    ):
        prepared = self._prepare_request(
            session,
            method,
            target,
            headers=headers,
            body=body,
            data=data,
            json_body=json,
            files=files,
            params=params,
        )
        if suppress_auth:
            prepared.headers.pop("Authorization", None)
        method_name = str(prepared.method or method or "GET").upper()
        addresses = tuple(dict.fromkeys(target.public_addresses))
        if method_name not in {"GET", "HEAD"}:
            addresses = addresses[:1]

        for selected_ip in addresses:
            if expired is not None and expired():
                raise PinnedDeadlineExceededError()
            raw = None
            body_consumed = False
            try:
                plan = self.build_plan(
                    target,
                    selected_ip=selected_ip,
                    original_url=prepared.url,
                )
                manager = self._manager_for(
                    target, plan, source_address=_source_address
                )
                wire_headers = CaseInsensitiveDict(prepared.headers)
                wire_headers["Host"] = plan.host_header
                raw = self._open_response(
                    manager,
                    expired,
                    prepared.method,
                    plan.transport_url,
                    body=prepared.body,
                    headers=dict(wire_headers),
                    redirect=False,
                    retries=False,
                    preload_content=False,
                    decode_content=decode_content,
                    timeout=timeout,
                )
                response_headers = CaseInsensitiveDict(raw.headers.items())
                set_cookie_headers = tuple(raw.headers.getlist("Set-Cookie"))
                status = int(raw.status)
                if read_body:
                    content = self._buffer_response(
                        raw,
                        max_response_bytes=max_response_bytes,
                        decode_content=decode_content,
                        expired=expired,
                    )
                    body_consumed = True
                else:
                    content = b""
                if read_body and decode_content and "Content-Encoding" in response_headers:
                    response_headers.pop("Content-Encoding", None)
                    response_headers.pop("Content-Length", None)

                extract_cookies_to_jar(session.cookies, prepared, raw)

                return PinnedHttpResponse(
                    url=target.url,
                    content=content,
                    headers=response_headers,
                    status_code=status,
                    request=prepared,
                    set_cookie_headers=set_cookie_headers,
                )
            except PinnedHttpError:
                raise
            except self.RETRYABLE_TRANSPORT_ERRORS:
                if selected_ip != addresses[-1]:
                    continue
                break
            finally:
                self._dispose_raw_response(raw, reusable=body_consumed)

        if (
            allow_direct_source_fallback
            and target.proxy_endpoint is not None
            and method_name in {"GET", "HEAD"}
        ):
            direct_target = replace(target, proxy_endpoint=None)
            for source_address in self._eligible_direct_sources():
                try:
                    return self.request(
                        session,
                        method,
                        direct_target,
                        headers=headers,
                        body=body,
                        data=data,
                        json=json,
                        files=files,
                        params=params,
                        timeout=timeout,
                        suppress_auth=suppress_auth,
                        decode_content=decode_content,
                        max_response_bytes=max_response_bytes,
                        read_body=read_body,
                        allow_direct_source_fallback=False,
                        expired=expired,
                        _source_address=source_address,
                    )
                except PinnedHttpConnectionError:
                    continue
        raise PinnedHttpConnectionError()
