"""A Redis that cannot be reached is contained (ORQ-47 T10, AC15(a)).

Native async tests on uvloop, the production loop. The name lookup is replaced by fixed test
programs and the servers are local, so no network or real DNS is involved.
"""

import asyncio
import time
import uuid

import pytest
import redis.asyncio as redis

import app.api.routes.chat as chat_routes
import app.services.chat_response_cache as cache_module
from app.core.domain.types import ChatMessage
from app.infra import redis_resolution as rr
from app.infra.agent.quotas import RedisQuotaStore
from app.infra.redis_resolution import create_redis_client
from app.schemas.chat import ChatRequest
from app.services.chat_response_cache import ChatResponseCache
from tests.api.test_chat_response_cache import FakeAsyncSession, FakeChatService
from tests.infra.test_redis_tls import PASSWORD, _server, _server_context, _settings, tls_files  # noqa: F401

NAME = "redis.example"
MESSAGES = [ChatMessage(role="user", content="hi")]


def _answers(*addresses: str) -> str:
    return "".join(f"print({address!r})\n" for address in addresses)


def _stalled_until(flag, *addresses: str) -> str:
    return f"import os\nif not os.path.exists({str(flag)!r}):\n    time.sleep(60)\n" + _answers(*addresses)


async def _read(cache, tenant="t"):
    started = time.monotonic()
    found = await cache.get(request_id=uuid.uuid4(), messages=MESSAGES, tenant_id=tenant)
    return found, time.monotonic() - started


async def _write(cache):
    from tests.api.test_chat_response_cache import _chat_service_result

    started = time.monotonic()
    await cache.set(messages=MESSAGES, result=_chat_service_result(request_id=uuid.uuid4(), content="x"),
                    tenant_id="t")
    return time.monotonic() - started


def _no_connection_left(client) -> None:
    pool = client.connection_pool
    assert not pool._in_use_connections


async def test_a_stalled_lookup_is_contained_for_cache_quota_and_other_hosts(monkeypatch, tmp_path):
    flag = tmp_path / "up"
    monkeypatch.setattr(rr, "LOOKUP_DEADLINE_S", 3.0)
    monkeypatch.setattr(rr, "_LOOKUP_BODY", "import time\n" + _stalled_until(flag, "127.0.0.1"))
    async with _server() as (port, _, _):
        client = create_redis_client(f"redis://{NAME}:{port}/0", decode_responses=True)
        monkeypatch.setattr(cache_module, "redis_client", client)
        cache = ChatResponseCache()
        store = RedisQuotaStore(client)

        async def reserve():
            started = time.monotonic()
            with pytest.raises(Exception):
                await store.reserve("k", "d", 1, 10)
            return time.monotonic() - started

        async def other_host():
            return await asyncio.get_running_loop().getaddrinfo("localhost", 80)

        # Concurrent, then repeated: the later waves start while the stall goes on, past a lookup deadline.
        for _ in range(3):
            results = await asyncio.gather(
                *[_read(cache) for _ in range(60)], *[_write(cache) for _ in range(60)],
                *[reserve() for _ in range(60)], other_host(),
            )
            reads, writes, reserves = results[:60], results[60:120], results[120:180]
            assert all(found is None and took <= 1.5 for found, took in reads)  # a miss within 1 s
            assert all(took <= 1.5 for took in writes)
            assert all(took <= 2.5 for took in reserves)  # the agent refuses within 2 s, no provider call
            assert results[180]  # another host resolved through the loop meanwhile
            assert len(rr._inflight) <= 1  # one lookup (one thread, one child) for all operations
            _no_connection_left(client)

        flag.write_text("")  # the resolver answers
        deadline = time.monotonic() + 8
        while rr._inflight and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert await client.ping() is True  # a new operation succeeds, no restart
        await client.aclose()


@pytest.mark.parametrize("stall", ["connect", "tls", "response"])
async def test_a_stalled_connect_handshake_or_response_ends_each_cache_operation_within_one_second(
    monkeypatch, tls_files, stall  # noqa: F811
):
    if stall == "connect":
        async def never(*args, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio, "open_connection", never)
        server = _server(context=_server_context(tls_files))
    elif stall == "tls":
        server = _server(silent=True)  # accepts and never answers the handshake
    else:
        server = _server(context=_server_context(tls_files), silent_after_hello=True)
    async with server as (port, _, _), _server(context=_server_context(tls_files)) as (healthy, _, _):
        url = _settings(port).redis_url
        client = create_redis_client(url, decode_responses=True, ssl_ca_certs=str(tls_files / "ca.pem"))
        monkeypatch.setattr(cache_module, "redis_client", client)
        cache = ChatResponseCache()

        read_times = await asyncio.gather(*[_read(cache) for _ in range(100)])
        write_times = await asyncio.gather(*[_write(cache) for _ in range(100)])

        assert all(found is None and took <= 1.5 for found, took in read_times)
        assert all(took <= 1.5 for took in write_times)
        _no_connection_left(client)
        await client.aclose()
        monkeypatch.undo()
        follow_up = create_redis_client(_settings(healthy).redis_url, ssl_ca_certs=str(tls_files / "ca.pem"))
        assert await follow_up.ping() is True  # a following operation against a healthy server
        await follow_up.aclose()


@pytest.mark.parametrize("stall", ["connect", "tls", "response"])
async def test_a_non_streaming_plain_request_persists_exactly_one_pair_under_a_stall(
    monkeypatch, tls_files, stall  # noqa: F811
):
    if stall == "connect":
        async def never(*args, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio, "open_connection", never)
        server = _server(context=_server_context(tls_files))
    elif stall == "tls":
        server = _server(silent=True)
    else:
        server = _server(context=_server_context(tls_files), silent_after_hello=True)
    async with server as (port, _, _):
        client = create_redis_client(_settings(port).redis_url, decode_responses=True,
                                     ssl_ca_certs=str(tls_files / "ca.pem"))
        monkeypatch.setattr(cache_module, "redis_client", client)
        monkeypatch.setattr(chat_routes, "get_chat_response_cache", lambda: ChatResponseCache())
        database = FakeAsyncSession()
        service = FakeChatService(content="answer")

        started = time.monotonic()
        response = await chat_routes.chat(ChatRequest(message="hello"), db=database, chat_service=service)

        assert response.status == chat_routes.ChatStatus.success and response.assistant_content == "answer"
        assert [message.role for message in database.messages] == ["user", "assistant"]
        assert service.run_calls == 1
        assert time.monotonic() - started <= 2.5  # at most 1 s per cache operation
        await client.aclose()


async def test_a_later_address_is_used_when_an_earlier_one_refuses_and_a_changed_one_is_used_next(
    monkeypatch, tmp_path, tls_files  # noqa: F811
):
    answer = tmp_path / "answer"
    monkeypatch.setattr(rr, "_LOOKUP_BODY", "import time\n" + f"print(open({str(answer)!r}).read())\n")
    async with _server(context=_server_context(tls_files)) as (port, _, passwords):
        client = create_redis_client(_settings(port).redis_url, ssl_ca_certs=str(tls_files / "ca.pem"))
        answer.write_text("127.0.0.2\n127.0.0.1")  # nothing listens on the first: refused, the second serves
        assert await client.ping() is True
        await client.aclose()

        client = create_redis_client(_settings(port).redis_url, ssl_ca_certs=str(tls_files / "ca.pem"))
        answer.write_text("127.0.0.2")  # only a refusing address
        with pytest.raises(redis.ConnectionError):
            await client.ping()
        answer.write_text("127.0.0.1")  # the answer changes: the next new connection goes there
        assert await client.ping() is True
        await client.aclose()
        assert passwords == [PASSWORD, PASSWORD]  # the certificate was checked against the host name


async def test_tls_through_the_contained_client_checks_the_certificate_and_the_name(
    monkeypatch, tls_files  # noqa: F811
):
    monkeypatch.setattr(rr, "_LOOKUP_BODY", "import time\n" + _answers("127.0.0.1"))
    async with _server(context=_server_context(tls_files)) as (port, _, passwords):
        good = create_redis_client(_settings(port).redis_url, ssl_ca_certs=str(tls_files / "ca.pem"))
        assert await good.ping() is True  # the name `localhost` is verified, the socket goes to 127.0.0.1
        await good.aclose()
        assert passwords == [PASSWORD]
        wrong_name = create_redis_client(_settings(port, host=NAME).redis_url,
                                         ssl_ca_certs=str(tls_files / "ca.pem"))
        with pytest.raises(redis.ConnectionError, match="mismatch|hostname"):
            await wrong_name.ping()
        untrusted = create_redis_client(_settings(port).redis_url)
        with pytest.raises(redis.ConnectionError, match="certificate"):
            await untrusted.ping()
        assert passwords == [PASSWORD]  # neither failed attempt sent the credential
        await wrong_name.aclose()
        await untrusted.aclose()


async def test_plain_redis_url_is_unchanged_for_the_caller(monkeypatch):
    monkeypatch.setattr(rr, "_LOOKUP_BODY", "import time\n" + _answers("127.0.0.1"))
    async with _server() as (port, _, _):
        client = create_redis_client(f"redis://{NAME}:{port}/0")
        assert await client.ping() is True
        assert not isinstance(client.connection_pool.make_connection(), redis.SSLConnection)
        await client.aclose()
