"""Redis TLS by configuration (ORQ-47 D12): URL, validation, time bounds, degradation.

Loopback only. Time tests use the client's real defaults, so each stall takes
about five seconds. They run on a plain asyncio loop so that name resolution
and connect can be stalled from Python.
"""

import asyncio
import contextlib
import datetime
import logging
import socket
import ssl
import threading
import time
import uuid

import pytest
import redis.asyncio as redis
from asgi_lifespan import LifespanManager
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import app.infra.redis_client as redis_module
import app.main as main_module
import app.services.chat_response_cache as cache_module
from app.core.domain.agent_runtime import AgentRunError, AgentStopReason
from app.core.domain.types import ChatMessage
from app.core.settings import Settings
from app.infra.agent.langchain_runtime import LangChainAgentRuntime
from app.infra.agent.quotas import RedisQuotaStore, SpendGuard
from tests.infra.agent.agent_support import PRICES, ScriptedModel, answer, run_input

# Reserved URL characters, including ones that would otherwise add query options.
PASSWORD = "p@ss:w/rd?ssl_cert_reqs=none#%41 +&"


def _settings(port: int, *, host: str = "localhost", ssl_on: bool = True) -> Settings:
    return Settings(redis_host=host, redis_port=port, redis_password=PASSWORD, redis_ssl=ssl_on)


def _run(coroutine_function, *args):
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(coroutine_function(*args))


# -- configuration -----------------------------------------------------------


def test_the_default_is_plaintext_and_redis_ssl_selects_tls(monkeypatch) -> None:
    assert Settings().redis_url == "redis://redis:6379/0"
    monkeypatch.setenv("REDIS_SSL", "true")
    assert Settings().redis_url == "rediss://redis:6379/0"


@pytest.mark.parametrize("ssl_on", [False, True])
def test_a_password_with_reserved_characters_reaches_the_client_unchanged(ssl_on) -> None:
    pool = redis.from_url(_settings(6380, ssl_on=ssl_on).redis_url).connection_pool
    connection = pool.make_connection()

    assert connection.password == PASSWORD
    assert (connection.host, connection.port, connection.db) == ("localhost", 6380, 0)
    assert isinstance(connection, redis.SSLConnection) is ssl_on
    assert (connection.socket_timeout, connection.socket_connect_timeout) == (5, 5)
    assert connection.retry.get_retries() == 0
    if ssl_on:
        assert connection.ssl_context.cert_reqs == ssl.CERT_REQUIRED
        assert connection.ssl_context.check_hostname is True


# -- certificates and a minimal server ---------------------------------------


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _certificate(subject, key, issuer, issuer_key, *extensions):
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), False
        )
    )
    for extension, critical in extensions:
        builder = builder.add_extension(extension, critical)
    return builder.sign(issuer_key, hashes.SHA256())


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    """A test CA and a server certificate valid for `localhost` only."""
    folder = tmp_path_factory.mktemp("tls")
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    usage = x509.KeyUsage(False, False, False, False, False, True, True, False, False)
    ca = _certificate(
        "test-ca", ca_key, "test-ca", ca_key,
        (x509.BasicConstraints(ca=True, path_length=None), True), (usage, True),
    )
    leaf = _certificate(
        "localhost", key, "test-ca", ca_key,
        (x509.SubjectAlternativeName([x509.DNSName("localhost")]), False),
    )
    pem = serialization.Encoding.PEM
    (folder / "ca.pem").write_bytes(ca.public_bytes(pem))
    (folder / "server.pem").write_bytes(leaf.public_bytes(pem))
    (folder / "server.key").write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return folder


def _server_context(folder) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "server.pem", folder / "server.key")
    return context


@contextlib.asynccontextmanager
async def _server(*, context=None, silent=False, silent_after_hello=False):
    """Speaks just enough RESP; yields (port, accepted connections, passwords)."""
    accepted: list[int] = []
    passwords: list[str] = []
    writers: list[asyncio.StreamWriter] = []

    async def handle(reader, writer):
        accepted.append(1)
        writers.append(writer)
        try:
            while not silent:
                header = await reader.readline()
                if not header.startswith(b"*"):
                    break
                words = []
                for _ in range(int(header[1:])):
                    size = int((await reader.readline())[1:])
                    words.append((await reader.readexactly(size + 2))[:-2])
                command = words[0].upper()
                if command == b"HELLO":
                    passwords.append(words[-1].decode())
                    writer.write(b"%1\r\n$5\r\nproto\r\n:3\r\n")
                elif silent_after_hello and command != b"CLIENT":
                    continue
                else:
                    writer.write(b"+PONG\r\n" if command == b"PING" else b"+OK\r\n")
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, ssl.SSLError):
            pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
    try:
        yield server.sockets[0].getsockname()[1], accepted, passwords
    finally:
        for writer in writers:
            writer.transport.abort()
        server.close()


# -- certificate validation through settings.redis_url -----------------------


async def _ping(url: str, **kwargs):
    client = redis.from_url(url, **kwargs)
    try:
        return await client.ping()
    finally:
        await client.aclose()


def test_tls_accepts_a_matching_host_name_from_a_trusted_issuer(tls_files) -> None:
    async def scenario():
        async with _server(context=_server_context(tls_files)) as (port, _, passwords):
            url = _settings(port).redis_url
            assert await _ping(url, ssl_ca_certs=str(tls_files / "ca.pem")) is True
            assert passwords == [PASSWORD]

    _run(scenario)


@pytest.mark.parametrize(
    "host, trusted, reason",
    [("localhost", False, "certificate"), ("127.0.0.1", True, "IP address mismatch")],
)
def test_tls_rejects_an_untrusted_issuer_and_a_wrong_host_name(
    tls_files, host, trusted, reason
) -> None:
    async def scenario():
        async with _server(context=_server_context(tls_files)) as (port, _, passwords):
            kwargs = {"ssl_ca_certs": str(tls_files / "ca.pem")} if trusted else {}
            with pytest.raises(redis.ConnectionError, match=reason):
                await _ping(_settings(port, host=host).redis_url, **kwargs)
            assert passwords == []  # the credential never left

    _run(scenario)


# -- time bounds with the client's defaults ----------------------------------


async def _fails_at_the_client_timeout(url: str, **kwargs) -> None:
    started = time.monotonic()
    with pytest.raises(redis.TimeoutError):
        await _ping(url, **kwargs)
    assert 4 <= time.monotonic() - started <= 6


def test_a_stalled_name_resolution_fails_within_the_connect_timeout(monkeypatch) -> None:
    release, lookups = threading.Event(), []
    real = socket.getaddrinfo

    def stalled(host, *args, **kwargs):
        if host != "stall.invalid":
            return real(host, *args, **kwargs)
        lookups.append(1)
        release.wait(30)
        raise socket.gaierror("stalled")

    monkeypatch.setattr(socket, "getaddrinfo", stalled)

    async def scenario():
        try:
            await _fails_at_the_client_timeout(_settings(6380, host="stall.invalid").redis_url)
        finally:
            release.set()  # or closing the loop would wait for the lookup thread
        assert len(lookups) == 1

    _run(scenario)


def test_a_stalled_connect_fails_within_the_connect_timeout(monkeypatch) -> None:
    attempts = []

    async def stalled(self, sock, address):
        attempts.append(address)
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio.SelectorEventLoop, "sock_connect", stalled)

    async def scenario():
        await _fails_at_the_client_timeout(_settings(6380, host="127.0.0.1").redis_url)
        assert len(attempts) == 1

    _run(scenario)


def test_a_stalled_tls_handshake_fails_within_the_connect_timeout() -> None:
    async def scenario():
        async with _server(silent=True) as (port, accepted, _):
            await _fails_at_the_client_timeout(_settings(port).redis_url)
            assert len(accepted) == 1

    _run(scenario)


def test_a_stalled_response_fails_within_the_read_timeout(tls_files) -> None:
    async def scenario():
        context = _server_context(tls_files)
        async with _server(context=context, silent_after_hello=True) as (port, accepted, _):
            await _fails_at_the_client_timeout(
                _settings(port).redis_url, ssl_ca_certs=str(tls_files / "ca.pem")
            )
            assert len(accepted) == 1

    _run(scenario)


# -- degradation: agent budgets fail closed, the cache stays best-effort ------


def test_an_unresponsive_redis_refuses_the_agent_run_without_a_provider_call() -> None:
    async def scenario():
        async with _server(silent=True) as (port, _, _):
            client = redis.from_url(_settings(port).redis_url)
            model = ScriptedModel(answer())
            runtime = LangChainAgentRuntime(
                model_builder=model.build, spend=SpendGuard(RedisQuotaStore(client), PRICES, 1.0)
            )
            started = time.monotonic()
            with pytest.raises(AgentRunError) as caught:
                await runtime.run(run_input())
            assert time.monotonic() - started <= 3
            assert caught.value.reason is AgentStopReason.quota_unavailable
            assert model.calls == []
            await client.aclose()

    _run(scenario)


def test_an_unresponsive_redis_is_a_cache_miss_and_never_fails_the_request(monkeypatch) -> None:
    async def scenario():
        async with _server(silent=True) as (port, _, _):
            client = redis.from_url(_settings(port).redis_url, decode_responses=True)
            monkeypatch.setattr(cache_module, "redis_client", client)
            cache = cache_module.get_chat_response_cache()
            found = await cache.get(
                request_id=uuid.uuid4(),
                messages=[ChatMessage(role="user", content="hi")],
                tenant_id="t",
            )
            assert found is None
            await client.aclose()

    _run(scenario)


# -- startup ping ------------------------------------------------------------


@pytest.mark.parametrize(
    "server_kwargs, event",
    [({}, "redis.tls.ready"), (None, "redis.tls.unavailable"),
     ({"silent": True}, "redis.tls.unavailable")],
    ids=["success", "refused", "stalled"],
)
def test_the_startup_ping_logs_one_event_and_leaks_nothing(
    monkeypatch, caplog, tls_files, server_kwargs, event
) -> None:
    assert redis_module.TLS_PING_TIMEOUT_S == 5.0
    monkeypatch.setattr(redis_module, "TLS_PING_TIMEOUT_S", 0.5)

    async def ping_at(port: int) -> None:
        client = redis.from_url(
            _settings(port).redis_url, ssl_ca_certs=str(tls_files / "ca.pem")
        )
        monkeypatch.setattr(redis_module, "redis_client", client)
        await redis_module.log_tls_readiness()
        await client.aclose()

    async def scenario():
        if server_kwargs is None:
            with socket.socket() as unused:
                unused.bind(("127.0.0.1", 0))
                await ping_at(unused.getsockname()[1])
        else:
            context = None if server_kwargs else _server_context(tls_files)
            async with _server(context=context, **server_kwargs) as (port, _, _):
                await ping_at(port)

    with caplog.at_level(logging.INFO, logger="app"):
        _run(scenario)

    records = [r for r in caplog.records if r.name == "app"]
    assert [(r.getMessage(), r.event, r.exc_info) for r in records] == [(event, event, None)]
    assert "localhost" not in caplog.text and PASSWORD not in caplog.text


@pytest.mark.parametrize("ssl_on", [False, True])
async def test_startup_pings_only_with_redis_ssl_on(monkeypatch, ssl_on) -> None:
    pings = []

    async def record() -> None:
        pings.append(1)

    monkeypatch.setattr(main_module, "log_tls_readiness", record)
    monkeypatch.setattr(main_module.settings, "redis_ssl", ssl_on)

    async with LifespanManager(main_module.app):
        pass

    assert len(pings) == int(ssl_on)
