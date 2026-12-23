# IPv6 Neighbor Watcher

[English](README.md)

同じリンク上にいる IPv6 ノードを HTTP で確認するためのツールです。

Linux の IPv6 ネイバーキャッシュ (IPv4 の ARP テーブルに相当) を一定間隔で読み取り、最新の内容を JSON で返します。
通信の少ないノードもキャッシュに載るよう、全ノード宛アドレス `ff02::1` への ping も定期的に送ります。

Python ファイル1つで動き、データはメモリ上にだけ持ちます。履歴は保存しません。

## 必要なもの

- Linux
- Python 3.10 以上
- 実行ユーザーが使える `ping` コマンド

## インストール

```bash
git clone https://github.com/y-kzm/ipv6-neighbor-watcher.git
cd ipv6-neighbor-watcher
python3 -m venv .venv
.venv/bin/pip install .
```

## 使い方

```bash
.venv/bin/ipv6-neighbor-watcher --if eth0
```

| オプション | 既定値 | 説明 |
|---|---|---|
| `--if NAME` | 全インタフェース | 対象を1つのインタフェースに限定 |
| `--interval` | `10` | キャッシュを読み取る間隔 (秒、最小 2) |
| `--ping-interval` | `30` | `ff02::1` へ ping を送る間隔 (秒、最小 5) |
| `--ping-cmd` | `ping` | ping の実行ファイル |
| `--host` | `127.0.0.1` | 待ち受けアドレス |
| `--port` | `8000` | 待ち受けポート |
| `--log-level` | `info` | `debug`、`info`、`warning`、`error` のいずれか |

> [!WARNING]
> API に認証はありません。`--host 0.0.0.0` や `--host ::` を指定すると、ポートに到達できる人は誰でもネットワーク上の IP アドレスと MAC アドレスの一覧を取得できます。

## API

| エンドポイント | 内容 |
|---|---|
| `GET /neighbors` | ネイバー一覧。`?ifname=eth0` と `?state=reachable` で絞り込み可能 |
| `GET /neighbors/{ip}` | 指定アドレスのエントリ。なければ 404 |
| `GET /stats` | 件数、最後に読み取りに成功した時刻、発生中の読み取りエラー |

対話的なドキュメントは `/docs` で確認できます。応答の例は [英語版 README](README.md#api) にあります。

同じリンクローカルアドレスが複数のインタフェースに存在しうるため、`/neighbors/{ip}` は配列を返します。

カーネルのキャッシュにはマルチキャストやループバックのエントリも含まれ、状態は `NOARP` と表示されます。
必要に応じて `?state=` で絞り込んでください。

読み取りに失敗した場合は、前回の内容を返しながら次の周期で再試行します。
失敗しているかどうかは `/stats` の `last_error` で確認できます。

## systemd で動かす

```bash
sudo python3 -m venv /opt/ipv6-neighbor-watcher
sudo /opt/ipv6-neighbor-watcher/bin/pip install .
sudo cp ipv6-neighbor-watcher.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ipv6-neighbor-watcher
```

オプションを渡すには、`sudo systemctl edit ipv6-neighbor-watcher` で `ExecStart` を上書きします。

```ini
[Service]
ExecStart=
ExecStart=/opt/ipv6-neighbor-watcher/bin/ipv6-neighbor-watcher --if eth0
```

その後、再起動して反映します。

```bash
sudo systemctl restart ipv6-neighbor-watcher
```

## 開発

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest
```

## ライセンス

[MIT](LICENSE)
