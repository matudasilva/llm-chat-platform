"""Redis name resolution that cannot be stuck by a name server that never answers.

The production loop (uvloop) resolves names on a small thread pool that
PostgreSQL and the providers also use, and a caller that gives up does not free
the thread. Redis names are resolved instead by a short-lived child process
that is killed when its deadline passes, started from one thread of our own, so
nothing shared is ever occupied by a lookup that does not return. The socket is
then opened to the returned address; TLS still verifies the certificate against
the configured host name.
"""

import asyncio
import contextlib
import ipaddress
import os
import subprocess
import sys
import threading
import time

import redis.asyncio as redis

LOOKUP_DEADLINE_S = 3.0  # from the lookup's registration; below the 5 s connect deadline

# Fixed program; host, port, alarm and parent pid are arguments, never part of the code or of a shell
# command. On Linux the kernel kills the child when its parent thread ends (PR_SET_PDEATHSIG, 1, SIGKILL):
# that thread is the lookup thread, which lives until the child is collected, or the process, which
# takes it along. The parent pid check closes the window between fork and prctl. If the kernel refuses the
# call the lookup fails (so the startup ping shows it before traffic); the alarm is a backstop.
_CHILD_SETUP = (
    "import os, signal, socket, sys\n"
    "signal.alarm(int(sys.argv[3]))\n"
    "if sys.platform == 'linux':\n"
    "    import ctypes\n"
    "    if ctypes.CDLL(None).prctl(1, 9) != 0 or os.getppid() != int(sys.argv[4]):\n"
    "        sys.exit(3)  # no parent-death protection: the lookup fails\n"
)
_LOOKUP_BODY = (
    "try:\n"
    "    found = socket.getaddrinfo(sys.argv[1], int(sys.argv[2]), type=socket.SOCK_STREAM)\n"
    "except OSError:\n"
    "    sys.exit(2)\n"
    "for family, _, _, _, address in found:\n"
    "    if family != socket.AF_INET6 or not address[3]:  # scoped IPv6 is not supported\n"
    "        print(address[0])\n"
)

_lock = threading.Lock()
_inflight: dict[tuple[str, int], "_Lookup"] = {}


class _Lookup:
    """The one lookup of a host and port that is running, and the callers waiting for it.

    Its deadline counts from registration. Callers stop waiting at that deadline whatever the child
    is doing; the lookup stays registered until the child is collected, and a lookup past its
    deadline is not joined and delivers no address (the child is waited for only until then).
    """

    def __init__(self) -> None:
        self.expires = time.monotonic() + LOOKUP_DEADLINE_S
        self.waiters: set[asyncio.Future] = set()

    def run(self, host: str, port: int) -> None:
        addresses: list[str] = []
        error: OSError | None = None
        child = None
        try:
            child = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _CHILD_SETUP + _LOOKUP_BODY, host, str(port),
                 str(int(LOOKUP_DEADLINE_S) + 1), str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            output, _ = child.communicate(timeout=max(self.expires - time.monotonic(), 0.001))
            if child.returncode == 0:
                addresses = [str(ipaddress.ip_address(line)) for line in output.decode().split()]
            if not addresses:
                error = OSError("no usable address" if child.returncode == 0 else "name lookup failed")
        except subprocess.TimeoutExpired:
            error = OSError("name lookup timed out")
        except (OSError, ValueError):
            error = OSError("name lookup failed")
        finally:
            if child is not None and child.poll() is None:
                child.kill()
            if child is not None:
                child.wait()  # collected before the lookup is released
        with _lock:
            del _inflight[host, port]
            waiters, self.waiters = self.waiters, set()
        for waiter in waiters:
            with contextlib.suppress(RuntimeError):  # that loop is already closed
                waiter.get_loop().call_soon_threadsafe(_deliver, waiter, addresses, error)


def _deliver(waiter: asyncio.Future, addresses: list[str], error: OSError | None) -> None:
    if not waiter.done():
        if error is None:
            waiter.set_result(addresses)
        else:
            waiter.set_exception(error)


async def _resolve(host: str, port: int) -> list[str]:
    """Callers on any loop share the lookup running for the host; none is running after it is
    collected, so the next new connection resolves again and sees a changed address."""
    waiter = asyncio.get_running_loop().create_future()
    with _lock:
        lookup = _inflight.get((host, port))
        if lookup is None:
            lookup = _inflight[host, port] = _Lookup()
            try:
                threading.Thread(target=lookup.run, args=(host, port), name="redis-dns", daemon=True).start()
            except RuntimeError:
                del _inflight[host, port]
                raise OSError("name lookup could not start") from None
        lookup.waiters.add(waiter)
    try:
        # A fresh exception per caller: one shared would accumulate tracebacks.
        addresses = await asyncio.wait_for(waiter, max(lookup.expires - time.monotonic(), 0))
        if time.monotonic() >= lookup.expires:  # a busy loop may run the result before the overdue timer
            raise OSError("name lookup timed out")
        return list(addresses)
    except TimeoutError:
        raise OSError("name lookup timed out") from None
    except OSError as exc:
        raise OSError(*exc.args) from None
    finally:
        with _lock:
            lookup.waiters.discard(waiter)  # cancelling never affects the lookup or other callers


class _OwnResolution:
    """Mixin over the redis-py connection classes; relies on their `_connect`."""

    _address: str | None = None

    async def _connect(self) -> None:
        # One deadline for resolution, connect and TLS handshake together.
        async with asyncio.timeout(self.socket_connect_timeout):
            addresses = await _resolve(self.host, self.port)
            try:
                for position, address in enumerate(addresses, start=1):
                    self._address = address
                    try:
                        await super()._connect()
                        return
                    except OSError:
                        if position == len(addresses):
                            raise
            finally:
                self._address = None

    def _connection_arguments(self) -> dict:
        arguments = dict(super()._connection_arguments())
        if self._address is not None:
            if arguments.get("ssl"):
                arguments["server_hostname"] = arguments["host"]
            arguments["host"] = self._address
        return arguments


class Connection(_OwnResolution, redis.Connection):
    pass


class SSLConnection(_OwnResolution, redis.SSLConnection):
    pass


_CONNECTION_CLASSES = {redis.Connection: Connection, redis.SSLConnection: SSLConnection}


def create_redis_client(url: str, **kwargs) -> redis.Redis:
    client = redis.from_url(url, **kwargs)
    pool = client.connection_pool
    pool.connection_class = _CONNECTION_CLASSES[pool.connection_class]
    return client
