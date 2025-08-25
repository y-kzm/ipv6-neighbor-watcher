# IPv6 Neighbor Watcher

IPv6 ネイバーキャッシュを監視・収集し、FastAPI で REST API として公開するツールです。  
さらに ff02::1 へのマルチキャスト ping を投げて近隣ノードを活性化させることもできます。

## Features

- ネイバーキャッシュを SQLite に定期収集
- FastAPI による REST API 提供
  - `/neighbors` : ネイバー一覧
  - `/neighbors/{ip}` : 特定ノード情報
  - `/stats` : 統計（件数・最後の収集時刻など）
- マルチキャスト ping (`ff02::1`) によるノード探索
- インタフェース単位のフィルタリング対応

## Requirements

- Linux 環境（`pyroute2` で netlink を利用）
- Python 3.9+  
- `ping` コマンドに `CAP_NET_RAW` 権限が必要
  ```bash
  sudo setcap cap_net_raw+ep $(which ping)
  ```

## Installation

```
git clone https://github.com/<yourname>/ipv6-neigh-watcher.git
cd ipv6-neigh-watcher

python3 -m venv venv
source venv/bin/activate

pip install -r requirements.txt
```

## Usage

```
python3 app.py \
  --db ./neighbors.sqlite \
  --interval 10 \
  --ping-interval 30 \
  --host 0.0.0.0 \
  --port 8000 \
  --if br0 \
  --log-level INFO
```

## API Examples

```
# ネイバー一覧
curl http://localhost:8000/neighbors

# 特定ノード
curl http://localhost:8000/neighbors/fe80::1

# 統計
curl http://localhost:8000/stats
```
