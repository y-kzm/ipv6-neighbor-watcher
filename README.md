# IPv6 Neighbor Watcher

[日本語](README.ja.md)

See which IPv6 nodes are on your link, over HTTP.

This tool reads the Linux IPv6 neighbor cache (the IPv6 counterpart of the ARP
table) at a fixed interval and serves the latest snapshot as JSON. It also pings
the all-nodes address `ff02::1` so that quiet nodes show up in the cache.

It is a single Python file, keeps everything in memory, and stores no history.

## Requirements

- Linux
- Python 3.10+
- A `ping` command that your user is allowed to run

## Install

```bash
git clone https://github.com/y-kzm/ipv6-neighbor-watcher.git
cd ipv6-neighbor-watcher
python3 -m venv .venv
.venv/bin/pip install .
```

## Usage

```bash
.venv/bin/ipv6-neighbor-watcher --if eth0
```

| Option | Default | Description |
|---|---|---|
| `--if NAME` | all interfaces | Watch only this interface |
| `--interval` | `10` | Seconds between cache reads (min 2) |
| `--ping-interval` | `30` | Seconds between `ff02::1` pings (min 5) |
| `--ping-cmd` | `ping` | Ping executable |
| `--host` | `127.0.0.1` | Address to listen on |
| `--port` | `8000` | Port to listen on |
| `--log-level` | `info` | `debug`, `info`, `warning` or `error` |

> [!WARNING]
> The API has no authentication. With `--host 0.0.0.0` or `--host ::`, anyone who
> can reach the port can list the IP and MAC addresses on your network.

## API

| Endpoint | Returns |
|---|---|
| `GET /neighbors` | All neighbors. Filter with `?ifname=eth0` and `?state=reachable` |
| `GET /neighbors/{ip}` | Entries for one address, or 404 |
| `GET /stats` | Counts, time of the last successful read, and the current read error, if any |

Interactive docs are at `/docs`.

```console
$ curl http://localhost:8000/neighbors/fe80::1
[
  {
    "ip": "fe80::1",
    "lladdr": "02:00:00:00:00:01",
    "ifindex": 2,
    "ifname": "eth0",
    "state": "REACHABLE",
    "is_router": 1,
    "updated_at": "2025-01-01T00:00:00+00:00"
  }
]
```

`/neighbors/{ip}` returns a list because the same link-local address can exist on
more than one interface.

The kernel cache also holds multicast and loopback entries, shown with state `NOARP`.
Use `?state=` to narrow the list.

If a read fails, the API keeps serving the previous snapshot and retries on the
next cycle. Check `last_error` in `/stats` to detect this.

## Run with systemd

```bash
sudo python3 -m venv /opt/ipv6-neighbor-watcher
sudo /opt/ipv6-neighbor-watcher/bin/pip install .
sudo cp ipv6-neighbor-watcher.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ipv6-neighbor-watcher
```

To pass options, run `sudo systemctl edit ipv6-neighbor-watcher` and override
`ExecStart`:

```ini
[Service]
ExecStart=
ExecStart=/opt/ipv6-neighbor-watcher/bin/ipv6-neighbor-watcher --if eth0
```

Then restart it:

```bash
sudo systemctl restart ipv6-neighbor-watcher
```

## Development

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest
```

## License

[MIT](LICENSE)
