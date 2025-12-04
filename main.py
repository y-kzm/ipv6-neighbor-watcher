#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
IPv6 Neighbor Watcher (with optional --if interface filter, lifespan events)
"""

from __future__ import annotations
import argparse
import asyncio
import datetime as dt
import ipaddress
import socket
from dataclasses import dataclass
from typing import Dict, List, Optional

import aiosqlite
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pyroute2 import IPRoute
from contextlib import asynccontextmanager

JST = dt.timezone(dt.timedelta(hours=9))

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS neighbors (
    ip TEXT PRIMARY KEY,
    lladdr TEXT,
    ifindex INTEGER,
    ifname TEXT,
    state TEXT,
    is_router INTEGER DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_neighbors_ifname ON neighbors(ifname);
CREATE INDEX IF NOT EXISTS idx_neighbors_state ON neighbors(state);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

@dataclass
class Neighbor:
    ip: str
    lladdr: Optional[str]
    ifindex: int
    ifname: str
    state: str
    is_router: int
    updated_at: str

def _nud_to_text(state_flags: int) -> str:
    for bit, name in (
        (0x02, 'REACHABLE'),
        (0x04, 'STALE'),
        (0x10, 'PROBE'),
        (0x08, 'DELAY'),
        (0x01, 'INCOMPLETE'),
        (0x20, 'FAILED'),
        (0x80, 'PERMANENT'),
        (0x40, 'NOARP'),
    ):
        if state_flags & bit:
            return name
    return 'NONE'

class NeighborCollector:
    def __init__(self, db_path: str, interval: int = 10):
        self.db_path = db_path
        self.interval = max(2, interval)
        self._stop = asyncio.Event()

    async def init_db(self):
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript(SCHEMA_SQL)
            await db.commit()

    async def run(self):
        await self.init_db()
        while not self._stop.is_set():
            await self.collect_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def stop(self):
        self._stop.set()
    
    async def collect_once(self):
        now = dt.datetime.now(JST).isoformat()
        marker = now
        rows = await asyncio.to_thread(self._dump_neighbors_sync)
        
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA foreign_keys=ON")
            try:
                await db.execute("BEGIN")

                # 初回収集
                cur = await db.execute(
                    "SELECT value FROM meta WHERE key='last_collect' LIMIT 1"
                )
                prev = await cur.fetchone()
                first_run = (prev is None)

                # updated_atを更新
                upsert_sql = """
                    INSERT INTO neighbors (ip, lladdr, ifindex, ifname, state, is_router, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(ip) DO UPDATE SET
                        lladdr=excluded.lladdr,
                        ifindex=excluded.ifindex,
                        ifname=excluded.ifname,
                        state=excluded.state,
                        is_router=excluded.is_router,
                        updated_at=excluded.updated_at
                """
                if rows:
                    await db.executemany(
                        upsert_sql,
                        [(n.ip, n.lladdr, n.ifindex, n.ifname, n.state, n.is_router, marker) for n in rows],
                    )

                # 2回目以降の収集の場合には差分を削除
                if (not first_run) and rows:
                    # updated_at が今回の marker でない場合にそのエントリは存在しない
                    await db.execute(
                        "DELETE FROM neighbors WHERE updated_at IS NULL OR updated_at <> ?",
                        (marker,),
                    )

                # メタ更新
                await db.execute(
                    """
                    INSERT INTO meta(key, value) VALUES('last_collect', ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    """,
                    (marker,),
                )

                await db.commit()
            except Exception:
                await db.execute("ROLLBACK")
                raise
        
        #async with aiosqlite.connect(self.db_path) as db:
        #    await db.execute("BEGIN")
        #    for n in rows:
        #        await db.execute(
        #            """
        #            INSERT INTO neighbors (ip, lladdr, ifindex, ifname, state, is_router, updated_at)
        #            VALUES (?, ?, ?, ?, ?, ?, ?)
        #            ON CONFLICT(ip) DO UPDATE SET
        #                lladdr=excluded.lladdr,
        #                ifindex=excluded.ifindex,
        #                ifname=excluded.ifname,
        #                state=excluded.state,
        #                is_router=excluded.is_router,
        #                updated_at=excluded.updated_at
        #            """,
        #            (n.ip, n.lladdr, n.ifindex, n.ifname, n.state, n.is_router, now),
        #        )
        #    await db.execute(
        #        "INSERT INTO meta(key, value) VALUES('last_collect', ?)\n"
        #        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        #        (now,),
        #    )
        #    await db.commit()

    def _dump_neighbors_sync(self) -> List[Neighbor]:
        rows: List[Neighbor] = []
        with IPRoute() as ipr:
            ifmap = {link.get('index'): link.get('attrs', [{}]) for link in ipr.get_links()}
            ifnames: Dict[int, str] = {}
            for idx, attrs in ifmap.items():
                name = next((v for k, v in attrs if k == 'IFLA_IFNAME'), f'if{idx}')
                ifnames[idx] = name
            for msg in ipr.get_neighbours(family=socket.AF_INET6):
                attrs = dict(msg.get('attrs', []))
                ip = attrs.get('NDA_DST')
                if not ip:
                    continue
                try:
                    ipaddress.IPv6Address(ip)
                except Exception:
                    continue
                lladdr = attrs.get('NDA_LLADDR')
                ifindex = msg.get('ifindex')
                ifname = ifnames.get(ifindex, f'if{ifindex}')
                state_flags = msg.get('state', 0)
                state = _nud_to_text(state_flags)
                is_router = 1 if attrs.get('NDA_CACHEINFO', None) and msg.get('flags', 0) else 0
                rows.append(
                    Neighbor(
                        ip=ip,
                        lladdr=lladdr,
                        ifindex=ifindex,
                        ifname=ifname,
                        state=state,
                        is_router=is_router,
                        updated_at=dt.datetime.now(JST).isoformat(),
                    )
                )
        return rows

class MulticastPinger:
    def __init__(self, interval: int = 30, ping_cmd: str = 'ping', if_filter: Optional[str] = None):
        self.interval = max(5, interval)
        self.ping_cmd = ping_cmd
        self.if_filter = if_filter
        self._stop = asyncio.Event()

    async def run(self):
        while not self._stop.is_set():
            await self.ping_all_nodes_all_ifaces()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except asyncio.TimeoutError:
                pass

    async def stop(self):
        self._stop.set()

    async def ping_all_nodes_all_ifaces(self):
        targets = await asyncio.to_thread(self._discover_ifaces_for_link_local_sync)
        await asyncio.gather(*(self._ping_ff02_1(ifname) for ifname in targets))

    def _discover_ifaces_for_link_local_sync(self) -> List[str]:
        ifnames: List[str] = []
        with IPRoute() as ipr:
            for link in ipr.get_links():
                attrs = dict(link.get('attrs', []))
                ifname = attrs.get('IFLA_IFNAME')
                operstate = attrs.get('IFLA_OPERSTATE', 'UNKNOWN')
                if not ifname or operstate not in ('UP', 'UNKNOWN'):
                    print(f"[discover] skip if={ifname} operstate={operstate}", flush=True)
                    continue
                if self.if_filter and ifname != self.if_filter:
                    print(f"[discover] skip by filter if={ifname} (need {self.if_filter})", flush=True)
                    continue
                addrs = ipr.get_addr(label=ifname, family=socket.AF_INET6)
                ifindex = link.get('index')
                addrs = ipr.get_addr(index=ifindex, family=socket.AF_INET6)
                if not addrs:
                    print(f"[discover] skip if={ifname} no IPv6 addr", flush=True)
                    continue
                print(f"[discover] OK if={ifname}", flush=True)
                ifnames.append(ifname)
        return ifnames

    async def _ping_ff02_1(self, ifname: str):
        cmd = [self.ping_cmd, "-6", "-I", ifname, "-c", "1", "ff02::1"]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=7)
            _, err = await asyncio.wait_for(proc.communicate(), timeout=7)
            if proc.returncode == 0:
                print(f"[pinger] OK if={ifname}", flush=True)
            else:
                msg = err.decode(errors="ignore").strip()
                print(f"[pinger] NG if={ifname} rc={proc.returncode} {msg}", flush=True)
            #print(
            #    f"[pinger] rc={proc.returncode} cmd={' '.join(cmd)} "
            #    f"stdout={out.decode(errors='ignore').strip()} "
            #    f"stderr={err.decode(errors='ignore').strip()}",
            #    flush=True,
            #)
        except Exception as e:
            print(f"[pinger] EXC if={ifname} cmd={' '.join(cmd)} err={e}", flush=True)

class NeighborOut(BaseModel):
    ip: str
    lladdr: Optional[str]
    ifindex: int
    ifname: str
    state: str
    is_router: int
    updated_at: str

@asynccontextmanager
async def lifespan(app: FastAPI):
    tasks: List[asyncio.Task] = []
    if getattr(app.state, "collector", None):
        #print("[lifespan] starting collector", flush=True)
        tasks.append(asyncio.create_task(app.state.collector.run()))
    if getattr(app.state, "pinger", None):
        #print("[lifespan] starting pinger", flush=True)
        tasks.append(asyncio.create_task(app.state.pinger.run()))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if getattr(app.state, "collector", None):
            await app.state.collector.stop()
        if getattr(app.state, "pinger", None):
            await app.state.pinger.stop()

def create_app(db_path: str, collector: Optional[NeighborCollector] = None, pinger: Optional[MulticastPinger] = None) -> FastAPI:
    app = FastAPI(title="IPv6 Neighbor Watcher", version="1.0.0", lifespan=lifespan)
    app.state.collector = collector
    app.state.pinger = pinger

    @app.get("/neighbors", response_model=List[NeighborOut])
    async def list_neighbors(
        ifname: Optional[str] = Query(None),
        state: Optional[str] = Query(None),
    ):
        sql = "SELECT ip, lladdr, ifindex, ifname, state, is_router, updated_at FROM neighbors"
        conds: List[str] = []
        params: List[object] = []
        if ifname:
            conds.append("ifname = ?")
            params.append(ifname)
        if state:
            conds.append("state = ?")
            params.append(state.upper())
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY ifname, ip"
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(sql, params)
            rows = await cur.fetchall()
            return [NeighborOut(**dict(r)) for r in rows]

    @app.get("/neighbors/{ip}", response_model=NeighborOut)
    async def get_neighbor(ip: str):
        async with aiosqlite.connect(db_path) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT ip, lladdr, ifindex, ifname, state, is_router, updated_at FROM neighbors WHERE ip = ?",
                (ip,),
            )
            row = await cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Not found")
            return NeighborOut(**dict(row))

    @app.get("/stats")
    async def stats():
      async with aiosqlite.connect(db_path) as db:
          db.row_factory = aiosqlite.Row

          cur = await db.execute("SELECT COUNT(*) FROM neighbors")
          row = await cur.fetchone()
          total = row[0] if row else 0

          cur = await db.execute("SELECT COUNT(*) FROM neighbors WHERE state='REACHABLE'")
          row = await cur.fetchone()
          reachable = row[0] if row else 0

          cur = await db.execute("SELECT COUNT(*) FROM neighbors WHERE state='STALE'")
          row = await cur.fetchone()
          stale = row[0] if row else 0

          cur = await db.execute("SELECT value FROM meta WHERE key='last_collect'")
          row = await cur.fetchone()
          last_collect = row[0] if row else None

          return JSONResponse(
              {
                  "total": total,
                  "reachable": reachable,
                  "stale": stale,
                  "last_collect": last_collect,
              }
          )

    return app

async def main_async(args):
    collector = NeighborCollector(db_path=args.db, interval=args.interval)
    pinger = MulticastPinger(interval=args.ping_interval, ping_cmd=args.ping_cmd, if_filter=args.iface)
    import uvicorn
    app = create_app(args.db, collector=collector, pinger=pinger)
    config = uvicorn.Config(app=app, host=args.host, port=args.port, loop="asyncio", log_level=args.log_level)
    server = uvicorn.Server(config)
    await server.serve()

def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="./neighbors.sqlite")
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--ping-interval", type=int, default=30)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--log-level", default="info")
    parser.add_argument("--ping-cmd", default="ping")
    parser.add_argument("--if", dest="iface", help="特定のインタフェース名を指定 (例: eth0)")
    return parser.parse_args()

def main():
    args = parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
