"""
Derived from pymemcache's AWS ElastiCache client

Copy from: https://github.com/pinterest/pymemcache/blob/master/pymemcache/client/ext/aws_ec_client.py
"""

import logging
import os
import random
import re
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any, Concatenate, ParamSpec, TypeVar

from django.utils.encoding import force_str
from pymemcache import MemcacheUnknownCommandError
from pymemcache.client import Client, PooledClient, RetryingClient
from pymemcache.client.hash import HashClient
from pymemcache.exceptions import MemcacheError, MemcacheIllegalInputError

logger = logging.getLogger(__name__)

# Accept either host:port or [IPv4]:port
_AWS_CONFIGURATION_ENDPOINT_PATTERN = re.compile(
    r"^(?:(?:[\w\d-]{0,61}[\w\d]\.)+[\w]{1,6}|\[(?:[\d]{1,3}\.){3}[\d]{1,3}\]):\d{1,5}$"
)


class _ConfigurationEndpointClient:
    """ElastiCache's configuration endpoint client."""

    client_class = Client

    #: default: prefer VPC IPs (index 1). FQDN==0, IP==1
    DEFAULT_VPC_ADDRESS_INDEX = 1

    def __init__(
        self,
        configuration_endpoint: str,
        default_kwargs: dict[str, Any] | None = None,
        use_pooling: bool = False,
        use_vpc_ip_address: bool = True,
    ) -> None:
        self.configuration_endpoint = configuration_endpoint
        host, port = self.configuration_endpoint.rsplit(":", 1)
        self._server = (host, int(port))

        self._default_kwargs = default_kwargs or {}
        self._use_pooling = bool(use_pooling)
        self._use_vpc_ip_address = use_vpc_ip_address

        self._lock = threading.Lock()
        self._client: PooledClient | None = None

    def _new_client(self) -> Client:
        client_class = PooledClient if self._use_pooling else self.client_class
        client = client_class(self._server, **self._default_kwargs)
        if self._use_pooling and isinstance(client, PooledClient):
            client.client_class = self.client_class
        return client

    def _get_client(self) -> Client | PooledClient:
        if not self._use_pooling:
            return self._new_client()

        with self._lock:
            if self._client is None:
                self._client = self._new_client()
            return self._client

    def _close_client(self, force: bool = False) -> None:
        if not force and self._use_pooling:
            return

        with self._lock:
            if self._client is not None:
                try:
                    self._client.close()
                except Exception:
                    logger.warning("ElastiCache discovery: failed to close client", exc_info=True)
                finally:
                    self._client = None

    close = _close_client

    def reset_after_fork(self) -> None:
        self._lock = threading.Lock()
        self._client = None

    def _raw_config_get_cluster(self, client: Client | PooledClient) -> bytes:
        return bytes(
            client.raw_command(
                b"config get cluster",
                end_tokens=b"\n\r\nEND\r\n",
            )
        )

    def _parse_config_get_cluster_response(self, response: bytes) -> list[tuple[str, int]]:
        lines = [force_str(line).strip() for line in response.splitlines() if force_str(line).strip()]
        if not lines:
            raise MemcacheError("ElastiCache discovery: empty response")
        elif len(lines) < 2:
            raise MemcacheError(f"ElastiCache discovery: unexpected response: {lines}")

        header, version, *body = lines
        if not header.lower().startswith("config cluster"):
            raise MemcacheError(f"ElastiCache discovery: invalid header: {header}")
        elif not version.isdigit():
            raise MemcacheError(f"ElastiCache discovery: invalid version line: {version}")
        elif not body:
            raise MemcacheError("ElastiCache discovery: empty body")

        membership_line = " ".join(body)
        nodes: list[tuple[str, int]] = []
        for token in membership_line.split(" "):
            try:
                host, ip, port = token.split("|")
            except ValueError:
                logger.warning("ElastiCache discovery: bad node format in token: %r", token)
                continue

            addr = self._use_vpc_ip_address and ip or host
            nodes.append((addr, int(port)))

        if not nodes:
            logger.warning(
                f"ElastiCache discovery: no nodes parsed from response: {body!r}",
            )
            raise MemcacheError("ElastiCache discovery: no nodes parsed")

        return nodes

    def config_get_cluster(self) -> list[tuple[str, int]]:
        client = self._get_client()
        try:
            response = self._raw_config_get_cluster(client)
        except Exception:
            logger.warning("ElastiCache discovery: config get cluster failed", exc_info=True)
            self._close_client(force=True)
            raise
        else:
            self._close_client()

        return self._parse_config_get_cluster_response(response)


_EMPTY_RING_DISCOVERY_DELAY = 1.0

P = ParamSpec("P")
R = TypeVar("R")


class _FailedClients(dict[Any, dict[str, Any]]):
    # HashClient._safely_run_func and _safely_run_set_many check an entry and then read or pop it without a lock,
    # so another thread may remove it in between.
    def __missing__(self, key: Any) -> dict[str, Any]:
        return {"failed_time": 0.0, "attempts": 0}

    def pop(self, key: Any, default: Any = None) -> Any:
        return super().pop(key, default)


def _retry_refresh_clients(
    method: Callable[Concatenate["AWSElastiCacheClient", P], R],
) -> Callable[Concatenate["AWSElastiCacheClient", P], R]:
    def wrapped(
        self: "AWSElastiCacheClient",
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> R:
        last_exception: Exception | None = None

        for _ in range(self.retry_attempts + 1):
            try:
                return method(self, *args, **kwargs)
            except MemcacheIllegalInputError:
                raise
            except (MemcacheError, OSError) as exc:
                last_exception = exc
                if getattr(self, "_discovery_retry_delay", 0.0) > 0.0:
                    time.sleep(self._discovery_retry_delay)
                try:
                    self._refresh_clients(force=True)
                except (MemcacheError, OSError) as e:
                    logger.debug("Discovery refresh failed during retry: %r", e)

        assert last_exception is not None
        raise last_exception

    return wrapped


_pooled_clients: "weakref.WeakSet[AWSElastiCacheClient]" = weakref.WeakSet()


def _reset_pooled_clients_after_fork() -> None:
    for client in list(_pooled_clients):
        client._reset_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_pooled_clients_after_fork)


class AWSElastiCacheClient(HashClient):  # type: ignore[misc]
    """ElastiCache-aware HashClient with"""

    def __init__(
        self,
        configuration_endpoint: str,
        # pymemcache.HashClient params
        use_pooling: bool = False,
        retry_attempts: int = 2,
        # Discovery & topology management
        use_vpc_ip_address: bool = True,
        discovery_interval: float = 0.0,
        discovery_retry_delay: float = 0.0,
        **kwargs: Any,
    ) -> None:
        if not _AWS_CONFIGURATION_ENDPOINT_PATTERN.fullmatch(configuration_endpoint):
            raise ValueError(
                f"Invalid configuration endpoint '{configuration_endpoint}' (expected 'host:port' or '[ip]:port')."
            )

        super().__init__(
            servers=[],  # Discovery after initialization
            use_pooling=use_pooling,
            retry_attempts=retry_attempts,
            **kwargs,
        )

        self._failed_clients = _FailedClients()
        self.configuration_endpoint: str = configuration_endpoint
        configuration_endpoint_client = _ConfigurationEndpointClient(
            configuration_endpoint,
            default_kwargs=self.default_kwargs,
            use_pooling=use_pooling,
            use_vpc_ip_address=use_vpc_ip_address,
        )

        self._configuration_endpoint_client = RetryingClient(
            configuration_endpoint_client,
            attempts=retry_attempts,
            retry_delay=discovery_retry_delay,
            do_not_retry_for=(MemcacheUnknownCommandError,),
        )

        self._use_auto_discovery = bool(discovery_interval)
        self._discovery_interval = (
            self._use_auto_discovery
            # Jitter discovery interval
            and float(discovery_interval) * random.uniform(0.8, 1.2)
            or float(discovery_interval)
        )
        self._discovery_retry_delay = float(discovery_retry_delay)
        self._last_discovery_time: float = 0.0
        self._discovery_lock = threading.Lock()
        self._topology_lock = threading.RLock()
        try:
            self._refresh_clients(force=True)
        except Exception:
            logger.exception("Initial discovery failed")

        if use_pooling:
            _pooled_clients.add(self)

    def _reset_after_fork(self) -> None:
        # The child must not share locks or sockets with the parent, and must not close the parent's sockets.
        self._discovery_lock = threading.Lock()
        self._topology_lock = threading.RLock()
        self._configuration_endpoint_client.reset_after_fork()
        self._failed_clients.clear()
        self._dead_clients.clear()
        for client_key in self.clients:
            host, port = client_key.split(":", 1)
            super().add_server((host, int(port)))

    def _discover_client_keys(self) -> set[str] | None:
        try:
            node = self._configuration_endpoint_client.config_get_cluster()
            return set(map(self._make_client_key, node))
        except MemcacheError:
            logger.warning("ElastiCache discovery: cluster discovery failed.")
            return None

    def _refresh_clients(self, force: bool = False, blocking: bool = True) -> None:
        if not force and not self._use_auto_discovery:
            return

        now = time.monotonic()
        if not force and (now - self._last_discovery_time) < self._discovery_interval:
            return

        old_clients: list[Client | PooledClient] = []

        if not self._discovery_lock.acquire(blocking=blocking):
            return

        try:
            if self._last_discovery_time > now:
                # Another thread started a discovery while this one was waiting for the lock.
                return

            self._last_discovery_time = time.monotonic()
            new_keys = self._discover_client_keys()
            if new_keys is None:
                return

            with self._topology_lock:
                current_keys = set(self.clients.keys())

                # remove
                for client_key in current_keys - new_keys:
                    old_client = self.clients.pop(client_key, None)
                    if old_client:
                        old_clients.append(old_client)

                    self.hasher.remove_node(client_key)

                    host, port = client_key.split(":", 1)
                    server = (host, int(port))
                    self._failed_clients.pop(server, None)
                    self._dead_clients.pop(server, None)

                # add
                for client_key in new_keys - current_keys:
                    host, port = client_key.split(":", 1)
                    super().add_server((host, int(port)))
        finally:
            self._discovery_lock.release()

        for old_client in old_clients:
            try:
                old_client.close()
            except Exception:
                logger.exception("Failed to close during topology refresh")

    def _refresh_empty_ring(self) -> None:
        delay = self._discovery_retry_delay or _EMPTY_RING_DISCOVERY_DELAY
        if time.monotonic() - self._last_discovery_time < delay:
            return

        try:
            self._refresh_clients(force=True, blocking=False)
        except (MemcacheError, OSError) as e:
            logger.debug("Discovery refresh failed for the empty ring: %r", e)

    @_retry_refresh_clients
    def _get_client(self, key: str) -> Client | PooledClient | None:
        if self.clients:
            self._refresh_clients()
        else:
            self._refresh_empty_ring()
        return self._run_with_topology_retry(None, super()._get_client, key)

    def _run_with_topology_retry(self, default: Any, method: Callable[..., R], *args: Any, **kwargs: Any) -> R:
        try:
            return method(*args, **kwargs)
        except KeyError:
            # Another thread removed the node; wait until it has finished updating the topology.
            with self._topology_lock:
                pass
        try:
            return method(*args, **kwargs)
        except KeyError as e:
            if self.ignore_exc:
                return default  # type: ignore[no-any-return]
            raise MemcacheError(f"ElastiCache discovery: node removed during lookup: {e}") from e

    def get_many(self, keys: Any, *args: Any, **kwargs: Any) -> dict[Any, Any]:
        return self._run_with_topology_retry({}, super().get_many, keys, *args, **kwargs)

    def set_many(self, values: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return self._run_with_topology_retry(list(values), super().set_many, values, *args, **kwargs)

    # HashClient binds these aliases to its own methods.
    get_multi = get_many
    set_multi = set_many

    def _retry_dead(self) -> None:
        with self._topology_lock:
            super()._retry_dead()

    def add_server(self, server: Any, port: Any = None) -> None:
        # HashClient._retry_dead replaces the client of a revived node without closing the old one.
        old_client = self.clients.get(self._make_client_key(server if port is None else (server, port)))
        super().add_server(server, port)
        if old_client is not None:
            try:
                old_client.close()
            except Exception:
                logger.exception("Failed to close the replaced client")

    def _mark_failed_server(self, server: Any) -> None:
        with self._topology_lock:
            if self._make_client_key(server) in self.clients:
                super()._mark_failed_server(server)

    def remove_server(self, server: Any, port: Any = None) -> None:
        if port is not None:
            server = (server, port)

        with self._topology_lock:
            # Skip nodes already removed by a refresh or marked dead by another thread.
            if self._make_client_key(server) in self.clients and server not in self._dead_clients:
                super().remove_server(server)

    def flush_all(self, *args: Any, **kwargs: Any) -> None:
        for client in list(self.clients.values()):
            self._safely_run_func(client, client.flush_all, False, *args, **kwargs)

    def quit(self) -> None:
        for client in list(self.clients.values()):
            self._safely_run_func(client, client.quit, False)

    def _close_clients(self) -> None:
        if self.use_pooling:
            return

        try:
            super().close()
        except Exception:
            logger.warning("Exception occurred while closing ElastiCache client", exc_info=True)

    def _close_configuration_endpoint_client(self) -> None:
        if not self._configuration_endpoint_client:
            return

        try:
            self._configuration_endpoint_client.close()
        except Exception:
            logger.warning(
                "Exception occurred while closing configuration endpoint client",
                exc_info=True,
            )

    def close(self) -> None:
        self._close_clients()
        self._close_configuration_endpoint_client()

    def disconnect_all(self) -> None:
        # Django calls this at the end of every request, which would empty the pool.
        if self.use_pooling:
            return

        # HashClient binds disconnect_all to its own close, so Django's cache close would skip the endpoint client.
        super().close()
        try:
            self._configuration_endpoint_client.close(force=True)
        except Exception:
            logger.warning("Exception occurred while closing configuration endpoint client", exc_info=True)
