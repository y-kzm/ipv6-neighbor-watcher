"""Watch the Linux IPv6 neighbor cache and expose it over a small REST API."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import logging
import socket
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from ipaddress import IPv6Address
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from pyroute2 import IPRoute  # type: ignore[import-untyped]

logger = logging.getLogger("ipv6_neighbor_watcher")

# Values from <linux/neighbour.h> and <linux/if.h>
NUD_STATES = {
    0x01: "INCOMPLETE",
    0x02: "REACHABLE",
    0x04: "STALE",
    0x08: "DELAY",
    0x10: "PROBE",
    0x20: "FAILED",
    0x40: "NOARP",
    0x80: "PERMANENT",
}
NTF_ROUTER = 0x80
IFF_LOOPBACK = 0x08

PING_TIMEOUT = 5  # seconds


@dataclass(frozen=True)
class Neighbor:
    ip: str
    lladdr: str | None
    ifindex: int
    ifname: str
    state: str
    is_router: int
    updated_at: str


@dataclass(frozen=True)
class Stats:
    total: int
    reachable: int
    stale: int
    last_collect: str | None
    last_error: str | None


def _get_links(ipr: IPRoute, iface: str | None) -> dict[int, Any]:
    """Return links by index, limited to `iface` when it is given."""
    links = {link["index"]: link for link in ipr.get_links()}
    if iface:
        links = {i: link for i, link in links.items() if link.get_attr("IFLA_IFNAME") == iface}
        if not links:
            raise ValueError(f"interface not found: {iface}")
    return links


def read_neighbors(iface: str | None = None) -> list[Neighbor]:
    """Read the kernel's IPv6 neighbor cache."""
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    neighbors = []
    with IPRoute() as ipr:
        links = _get_links(ipr, iface)
        for msg in ipr.get_neighbours(family=socket.AF_INET6):
            ip = msg.get_attr("NDA_DST")
            link = links.get(msg["ifindex"])
            if not ip or link is None:
                continue
            neighbors.append(
                Neighbor(
                    ip=ip,
                    lladdr=msg.get_attr("NDA_LLADDR"),
                    ifindex=msg["ifindex"],
                    ifname=link.get_attr("IFLA_IFNAME"),
                    state=NUD_STATES.get(msg["state"], "NONE"),
                    is_router=int(bool(msg["flags"] & NTF_ROUTER)),
                    updated_at=now,
                )
            )
    return sorted(neighbors, key=lambda n: (n.ifname, IPv6Address(n.ip)))


def find_ping_interfaces(iface: str | None = None) -> list[str]:
    """Return non-loopback interfaces that are up and have an IPv6 address."""
    with IPRoute() as ipr:
        links = _get_links(ipr, iface)
        with_ipv6 = {addr["index"] for addr in ipr.get_addr(family=socket.AF_INET6)}
    return [
        link.get_attr("IFLA_IFNAME")
        for index, link in links.items()
        if index in with_ipv6
        and not link["flags"] & IFF_LOOPBACK
        and link.get_attr("IFLA_OPERSTATE") in ("UP", "UNKNOWN")
    ]


async def ping_all_nodes(ifname: str, ping_cmd: str = "ping") -> None:
    """Ping ff02::1 once so that nodes on the link show up in the cache."""
    proc = await asyncio.create_subprocess_exec(
        ping_cmd, "-6", "-I", ifname, "-c", "1", "ff02::1",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    try:
        _, err = await asyncio.wait_for(proc.communicate(), PING_TIMEOUT)
    except asyncio.TimeoutError:
        logger.debug("ping on %s: no reply", ifname)
        return
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    message = err.decode(errors="replace").strip()
    if proc.returncode and message:
        logger.warning("ping on %s failed: %s", ifname, message)
    else:
        logger.debug("ping on %s: exit code %d", ifname, proc.returncode)


class Watcher:
    """Keep the latest neighbor snapshot in memory."""

    def __init__(self, iface: str | None = None, ping_cmd: str = "ping") -> None:
        self.iface = iface
        self.ping_cmd = ping_cmd
        self.neighbors: list[Neighbor] = []
        self.last_collect: str | None = None
        self.last_error: str | None = None

    async def collect(self) -> None:
        """Replace the snapshot. On failure, keep the old one and record the error."""
        try:
            self.neighbors = await asyncio.to_thread(read_neighbors, self.iface)
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            raise
        self.last_collect = dt.datetime.now(dt.timezone.utc).isoformat()
        self.last_error = None

    async def ping(self) -> None:
        """Ping ff02::1 on every eligible interface."""
        ifnames = await asyncio.to_thread(find_ping_interfaces, self.iface)
        await asyncio.gather(*(ping_all_nodes(name, self.ping_cmd) for name in ifnames))


async def run_every(interval: float, job: Callable[[], Awaitable[None]]) -> None:
    """Run `job` forever. A failed run is logged and retried on the next cycle."""
    while True:
        try:
            await job()
        except Exception as e:
            logger.error("%s failed: %s: %s", job.__name__, type(e).__name__, e)
            logger.debug("traceback", exc_info=True)
        await asyncio.sleep(interval)


def create_app(watcher: Watcher, interval: float = 10, ping_interval: float = 30) -> FastAPI:
    """Build the API. Collection and pings run for as long as the app does."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = [
            asyncio.create_task(run_every(interval, watcher.collect)),
            asyncio.create_task(run_every(ping_interval, watcher.ping)),
        ]
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(title="IPv6 Neighbor Watcher", lifespan=lifespan)

    @app.get("/neighbors")
    async def list_neighbors(ifname: str | None = None, state: str | None = None) -> list[Neighbor]:
        return [
            n
            for n in watcher.neighbors
            if (not ifname or n.ifname == ifname) and (not state or n.state == state.upper())
        ]

    @app.get("/neighbors/{ip}")
    async def get_neighbor(ip: IPv6Address) -> list[Neighbor]:
        """The same link-local address can exist on several interfaces, hence a list."""
        found = [n for n in watcher.neighbors if IPv6Address(n.ip) == ip]
        if not found:
            raise HTTPException(status_code=404, detail="Not found")
        return found

    @app.get("/stats")
    async def stats() -> Stats:
        states = [n.state for n in watcher.neighbors]
        return Stats(
            total=len(states),
            reachable=states.count("REACHABLE"),
            stale=states.count("STALE"),
            last_collect=watcher.last_collect,
            last_error=watcher.last_error,
        )

    return app


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ipv6-neighbor-watcher",
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--if", dest="iface", metavar="NAME", help="watch only this interface")
    parser.add_argument("--interval", type=int, default=10, help="seconds between reads (min 2)")
    parser.add_argument(
        "--ping-interval", type=int, default=30, help="seconds between ff02::1 pings (min 5)"
    )
    parser.add_argument("--ping-cmd", default="ping", help="ping executable")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on")
    parser.add_argument("--port", type=int, default=8000, help="port to listen on")
    parser.add_argument(
        "--log-level",
        type=str.lower,
        choices=["debug", "info", "warning", "error"],
        default="info",
        help="log verbosity",
    )
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    logging.basicConfig(format="%(levelname)s: %(name)s: %(message)s")
    logger.setLevel(args.log_level.upper())
    app = create_app(
        Watcher(args.iface, args.ping_cmd),
        interval=max(2, args.interval),
        ping_interval=max(5, args.ping_interval),
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)


if __name__ == "__main__":
    main()
