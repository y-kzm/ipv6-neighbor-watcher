import asyncio
import os
import sys

import pytest
from fastapi.testclient import TestClient

import ipv6_neighbor_watcher as inw


class Msg(dict):
    """Minimal stand-in for a pyroute2 netlink message."""

    def get_attr(self, name):
        return self.get(name)


def link(index, name, state="UP", flags=0):
    return Msg(index=index, flags=flags, IFLA_IFNAME=name, IFLA_OPERSTATE=state)


def neigh(ip, ifindex, state=0x02, flags=0, mac="02:00:00:00:00:01"):
    return Msg(ifindex=ifindex, state=state, flags=flags, NDA_DST=ip, NDA_LLADDR=mac)


class FakeIPRoute:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def get_links(self):
        return [
            link(1, "lo", "UNKNOWN", flags=inw.IFF_LOOPBACK),
            link(2, "eth0"),
            link(3, "eth1"),
            link(4, "eth2", "DOWN"),
            link(5, "eth3"),
        ]

    def get_addr(self, family):
        return [Msg(index=i) for i in (1, 2, 3, 4)]

    def get_neighbours(self, family):
        return [
            neigh("fe80::1", 3, state=0x04, flags=0x10),
            neigh("fe80::1", 2, flags=inw.NTF_ROUTER),
            neigh("fe80::2", 2, state=0x20, mac=None),
        ]


@pytest.fixture
def fake_netlink(monkeypatch):
    monkeypatch.setattr(inw, "IPRoute", FakeIPRoute)


@pytest.fixture
def client(fake_netlink):
    watcher = inw.Watcher()
    asyncio.run(watcher.collect())
    # Without a `with` block the lifespan, and so the background jobs, do not run.
    return TestClient(inw.create_app(watcher))


def test_read_neighbors(fake_netlink):
    result = [(n.ifname, n.ip, n.state, n.is_router, n.lladdr) for n in inw.read_neighbors()]
    assert result == [
        ("eth0", "fe80::1", "REACHABLE", 1, "02:00:00:00:00:01"),
        ("eth0", "fe80::2", "FAILED", 0, None),
        ("eth1", "fe80::1", "STALE", 0, "02:00:00:00:00:01"),
    ]


def test_interface_filter(fake_netlink):
    assert [n.ifname for n in inw.read_neighbors("eth1")] == ["eth1"]
    with pytest.raises(ValueError, match="nope"):
        inw.read_neighbors("nope")


def test_find_ping_interfaces(fake_netlink):
    assert inw.find_ping_interfaces() == ["eth0", "eth1"]
    assert inw.find_ping_interfaces("eth1") == ["eth1"]


def test_list_neighbors(client):
    assert len(client.get("/neighbors").json()) == 3
    assert len(client.get("/neighbors", params={"ifname": "eth0"}).json()) == 2
    assert len(client.get("/neighbors", params={"state": "stale"}).json()) == 1


def test_get_neighbor(client):
    found = client.get("/neighbors/FE80:0::1").json()
    assert [n["ifname"] for n in found] == ["eth0", "eth1"]
    assert client.get("/neighbors/fe80::99").status_code == 404
    assert client.get("/neighbors/not-an-ip").status_code == 422


def test_stats(client):
    stats = client.get("/stats").json()
    assert (stats["total"], stats["reachable"], stats["stale"]) == (3, 1, 1)
    assert stats["last_collect"] and stats["last_error"] is None


def test_collection_recovers_after_failure(monkeypatch):
    results = iter([["old"], OSError("boom"), ["new"]])
    seen = []

    def read(iface):
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(inw, "read_neighbors", read)
    watcher = inw.Watcher()

    async def collect():
        try:
            await watcher.collect()
        finally:
            seen.append((watcher.neighbors, watcher.last_error))
            if len(seen) == 3:
                raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inw.run_every(0, collect))
    assert seen == [(["old"], None), (["old"], "OSError: boom"), (["new"], None)]


def test_ping_logs_error_output(tmp_path, caplog):
    ping = tmp_path / "ping"
    ping.write_text("#!/bin/sh\necho 'no permission' >&2\nexit 2\n")
    ping.chmod(0o755)
    asyncio.run(inw.ping_all_nodes("eth0", str(ping)))
    assert "no permission" in caplog.text


def test_ping_is_killed_on_timeout(tmp_path, monkeypatch):
    ping = tmp_path / "ping"
    ping.write_text('#!/bin/sh\necho $$ > "$0.pid"\nexec sleep 30\n')
    ping.chmod(0o755)
    monkeypatch.setattr(inw, "PING_TIMEOUT", 1)

    async def check():
        await inw.ping_all_nodes("eth0", str(ping))
        # Check inside the loop: closing it could kill the child and hide a leak.
        with pytest.raises(ProcessLookupError):
            os.kill(int((tmp_path / "ping.pid").read_text()), 0)

    asyncio.run(asyncio.wait_for(check(), 10))


def test_log_level_is_case_insensitive():
    assert inw.parse_args(["--log-level", "INFO"]).log_level == "info"


@pytest.mark.skipif(sys.platform != "linux", reason="needs netlink")
def test_real_netlink():
    inw.read_neighbors()
    assert "lo" not in inw.find_ping_interfaces()
