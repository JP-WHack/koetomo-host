# koetomo-host

> 声ともルームの運営を、ターミナル一枚で完結させるホストツール。

`Python`&nbsp;&nbsp;`CLI`&nbsp;&nbsp;`MIT`

───────────────

## Overview

声とものルーム運営をターミナルから行うためのツール。ルームの作成から入室監視、歓迎コメント、スピーカーへの自動昇格、キックや役割変更までを 1 本のスクリプトでまかなう。標準ライブラリのみで動き、追加のインストールは不要。

## Features

- ルームの作成（SFU / P2P）
- 入室監視と歓迎コメントの自動送信
- 入室者のスピーカー自動昇格（警告数・ペナルティで除外可能）
- 要注意ユーザーの警告・自動キック
- 監視欄とコマンド欄を分けたルームモード画面
- お知らせ・新着の確認と定期チェック
- 入退室の履歴と常連ランキング
- API の取得間隔・書き込み間隔を制限して負荷を抑える

## Requirements

- Python 3.10 以上
- 声とものアカウント（uid と auth_token）

## Setup

```bash
cp config.example.json config.json
```

`config.json` の `uid` と `auth_token` を埋める。`session_id` は空でも動く。

環境変数 `KOETOMO_UID` / `KOETOMO_TOKEN` / `KOETOMO_SESSION_ID` を設定した場合はそちらが優先される。

## Usage

```bash
python3 koetomo.py
```

引数なしで起動するとメニュー形式になる。コマンドを直接指定することもできる。

```bash
python3 koetomo.py create 雑談部屋
python3 koetomo.py bot <ルームID>
python3 koetomo.py room <ルームID>
python3 koetomo.py say <ルームID> こんにちは
python3 koetomo.py history -n 30
```

ルームIDの代わりにルームの URL を渡しても動く。その他のコマンドは `python3 koetomo.py -h` で確認できる。

ルームモード中は `s` `l` `k` `c` `w` などの短いコマンドで操作できる。一覧は `h` で表示される。

## Notice

非公開 API を利用しているため、仕様変更で動かなくなる可能性がある。サービスの利用規約を守り、自己責任で使用すること。認証情報が入った `config.json` は絶対に公開しないこと。

## License

MIT License — 誰でも自由に利用・改変・再配布できる。詳細は [LICENSE](LICENSE) を参照。

───────────────

<sub>MIT License · JP-WHack</sub>
