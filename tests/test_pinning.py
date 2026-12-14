"""Exercise the pinned connector with in-memory streams and documentation addresses."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Iterable, Sequence
from typing import Any

import httpcore
import pytest

from mcp_server_fetch import pinning
from mcp_server_fetch.pinning import PinnedBackend


class FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, address: str) -> None:
        self.address = address
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


class FakeInner(httpcore.AsyncNetworkBackend):
    """Connects by script: an address fails, hangs, or yields a `FakeStream`."""

    def __init__(self, fail: Sequence[str] = (), hang: Sequence[str] = ()) -> None:
        self.fail = fail
        self.hang = hang
        self.calls: list[tuple[str, int, float | None]] = []
        self.streams: dict[str, FakeStream] = {}
        self.cancelled: list[str] = []
        self.slept: list[float] = []
        self.unix: list[str] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.calls.append((host, port, timeout))
        if host in self.fail:
            raise httpcore.ConnectError(f"cannot reach {host}")
        if host in self.hang:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled.append(host)
                raise
        self.streams[host] = FakeStream(host)
        return self.streams[host]

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.unix.append(path)
        return FakeStream(path)

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def backend_for(
    addresses: Sequence[str], inner: httpcore.AsyncNetworkBackend
) -> tuple[PinnedBackend, list[tuple[str, list[str]]]]:
    vetted: list[tuple[str, list[str]]] = []

    async def resolve(host: str) -> Sequence[str]:
        return addresses

    def vet(host: str, found: Sequence[str]) -> None:
        vetted.append((host, list(found)))

    return PinnedBackend(resolve, vet, inner), vetted


def address_of(stream: httpcore.AsyncNetworkStream) -> str:
    assert isinstance(stream, FakeStream)
    return stream.address


async def test_backend_vets_every_address_once_and_connects_by_address() -> None:
    inner = FakeInner()
    # getaddrinfo lists an address once per socket type.
    backend, vetted = backend_for(["192.0.2.1", "192.0.2.1", "192.0.2.2"], inner)

    stream = await backend.connect_tcp("name.test", 443)

    assert vetted == [("name.test", ["192.0.2.1", "192.0.2.2"])]
    assert address_of(stream) == "192.0.2.1"
    assert inner.calls == [("192.0.2.1", 443, None)]


async def test_backend_does_not_connect_when_the_vetter_refuses() -> None:
    inner = FakeInner()

    async def resolve(host: str) -> Sequence[str]:
        return ["192.0.2.1"]

    def vet(host: str, found: Sequence[str]) -> None:
        raise PermissionError(f"{host} refused")

    with pytest.raises(PermissionError, match="name.test refused"):
        await PinnedBackend(resolve, vet, inner).connect_tcp("name.test", 80)
    assert inner.calls == []


async def test_backend_reports_an_unresolvable_host_as_a_connect_error() -> None:
    async def resolve(host: str) -> Sequence[str]:
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    backend = PinnedBackend(resolve, lambda host, found: None, FakeInner())
    with pytest.raises(httpcore.ConnectError, match="Name or service not known"):
        await backend.connect_tcp("name.test", 80)


async def test_backend_bounds_the_lookup_by_the_connect_timeout() -> None:
    async def resolve(host: str) -> Sequence[str]:
        await asyncio.Event().wait()
        return []

    backend = PinnedBackend(resolve, lambda host, found: None, FakeInner())
    with pytest.raises(httpcore.ConnectTimeout, match="Timed out resolving name.test"):
        await backend.connect_tcp("name.test", 80, timeout=0.05)


async def test_backend_takes_the_lookup_out_of_the_time_left_to_connect() -> None:
    inner = FakeInner()

    async def resolve(host: str) -> Sequence[str]:
        await asyncio.sleep(0.1)
        return ["192.0.2.1"]

    backend = PinnedBackend(resolve, lambda host, found: None, inner)
    await backend.connect_tcp("name.test", 80, timeout=30)

    ((_, _, left),) = inner.calls
    assert left is not None and 0 < left < 30


async def test_backend_reports_a_host_with_no_addresses_as_a_connect_error() -> None:
    backend, _ = backend_for([], FakeInner())
    with pytest.raises(httpcore.ConnectError, match="name.test has no addresses"):
        await backend.connect_tcp("name.test", 80)


async def test_backend_falls_back_to_the_next_address_when_one_fails() -> None:
    inner = FakeInner(fail=["192.0.2.1"])
    backend, _ = backend_for(["192.0.2.1", "192.0.2.2"], inner)

    stream = await backend.connect_tcp("name.test", 80)

    assert address_of(stream) == "192.0.2.2"
    assert [host for host, _, _ in inner.calls] == ["192.0.2.1", "192.0.2.2"]


async def test_backend_raises_the_first_failure_when_every_address_fails() -> None:
    inner = FakeInner(fail=["192.0.2.1", "192.0.2.2"])
    backend, _ = backend_for(["192.0.2.1", "192.0.2.2"], inner)

    with pytest.raises(httpcore.ConnectError, match="cannot reach 192.0.2.1"):
        await backend.connect_tcp("name.test", 80)
    assert len(inner.calls) == 2


async def test_backend_tries_the_next_address_beside_one_that_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Several ticks of Windows' ~16 ms clock, so the second attempt is
    # measurably later than the first.
    monkeypatch.setattr(pinning, "CONNECTION_ATTEMPT_DELAY", 0.1)
    inner = FakeInner(hang=["192.0.2.1"])
    backend, _ = backend_for(["192.0.2.1", "192.0.2.2"], inner)

    stream = await backend.connect_tcp("name.test", 80, timeout=30)

    assert address_of(stream) == "192.0.2.2"
    # The attempt that lost the race is cancelled, not left running.
    assert inner.cancelled == ["192.0.2.1"]
    # Both attempts share the one connect timeout: the later one gets less.
    (_, _, first), (_, _, second) = inner.calls
    assert first is not None and second is not None
    assert 0 < second < first <= 30


async def test_backend_cancels_its_attempts_when_the_caller_gives_up() -> None:
    inner = FakeInner(hang=["192.0.2.1"])
    backend, _ = backend_for(["192.0.2.1"], inner)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(backend.connect_tcp("name.test", 80), 0.05)
    assert inner.cancelled == ["192.0.2.1"]


class SimultaneousInner(FakeInner):
    """The first address finishes only once the second has, in the same tick."""

    def __init__(self) -> None:
        super().__init__()
        self.second_started = asyncio.Event()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host == "192.0.2.1":
            await self.second_started.wait()
        else:
            self.second_started.set()
        return await super().connect_tcp(host, port, timeout)


async def test_backend_closes_a_connection_that_also_won(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pinning, "CONNECTION_ATTEMPT_DELAY", 0.01)
    inner = SimultaneousInner()
    backend, _ = backend_for(["192.0.2.1", "192.0.2.2"], inner)

    stream = await backend.connect_tcp("name.test", 80)

    assert set(inner.streams) == {"192.0.2.1", "192.0.2.2"}
    spare = [s for s in inner.streams.values() if s is not stream]
    assert [s.closed for s in spare] == [True]
    assert isinstance(stream, FakeStream) and not stream.closed


class StubbornInner(FakeInner):
    """The first address answers a cancellation by connecting anyway."""

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host == "192.0.2.1":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
        return await super().connect_tcp(host, port, timeout)


async def test_backend_closes_a_connection_that_completes_after_losing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pinning, "CONNECTION_ATTEMPT_DELAY", 0.01)
    inner = StubbornInner()
    backend, _ = backend_for(["192.0.2.1", "192.0.2.2"], inner)

    stream = await backend.connect_tcp("name.test", 80)

    assert address_of(stream) == "192.0.2.2"
    assert inner.streams["192.0.2.1"].closed is True


class SlowLoserInner(FakeInner):
    """The first address takes a while to wind down once it is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.winding_down = asyncio.Event()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if host == "192.0.2.1":
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.winding_down.set()
                await asyncio.sleep(30)
        return await super().connect_tcp(host, port, timeout)


async def test_backend_closes_the_winner_when_cancelled_while_cleaning_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection that was won but never handed over is not leaked."""
    monkeypatch.setattr(pinning, "CONNECTION_ATTEMPT_DELAY", 0.01)
    inner = SlowLoserInner()
    backend, _ = backend_for(["192.0.2.1", "192.0.2.2"], inner)

    connecting = asyncio.ensure_future(backend.connect_tcp("name.test", 80))
    # The second address has won; the first is still being torn down.
    await inner.winding_down.wait()
    assert not inner.streams["192.0.2.2"].closed
    connecting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await connecting
    assert inner.streams["192.0.2.2"].closed is True
    assert "192.0.2.1" not in inner.streams


async def test_backend_refuses_unix_sockets_and_passes_sleep_through() -> None:
    inner = FakeInner()
    backend, vetted = backend_for(["192.0.2.1"], inner)

    with pytest.raises(
        httpcore.ConnectError, match="outside the public-address policy"
    ):
        await backend.connect_unix_socket("/tmp/socket")
    await backend.sleep(0.5)

    assert inner.unix == []
    assert inner.slept == [0.5]
    assert vetted == []
