# hermes-grokbot-bridge

**Grok Bot からセルフホストの [Hermes](https://github.com/NousResearch/hermes-agent) エージェントを操作する**ための、小さな MCP サーバーです。プライベートなトンネル越しに接続します。

Grok Bot は MCP コネクタ（streamable HTTP）としてブリッジに接続し、Hermes に自己完結した指示を渡して、あとで結果を受け取れます。ブリッジは Hermes が動くマシン上で動作し、localhost のみで待ち受け、固定形式の4つのツールだけを公開します。汎用のシェルツールはありません。

## ツール

| ツール | 役割 |
|---|---|
| `hermes_dispatch(prompt, session, wait_seconds)` | Hermes に指示を渡す。`wait_seconds=0` なら即座に `job_id` を返す |
| `hermes_result(job_id, tail_chars)` | ジョブの状態と出力の末尾を取得する |
| `hermes_jobs(limit)` | ブリッジ起動後に開始した直近のジョブ一覧 |
| `hermes_status()` | ブリッジ・Hermes ゲートウェイ・実行中ジョブ・ディスク空きの状態 |

## 制限とセキュリティ

- 1ジョブ 900 秒、同時 3 ジョブ、1分 30 回、プロンプト 8000 文字まで（環境変数で変更可）
- 全リクエストに Bearer トークンが必要（`/health` を除く）。ヘッダを設定できない UI 向けに `?token=` も使えます
- `127.0.0.1` バインド。外部公開は Tailscale Funnel や cloudflared などのトンネルで行います
- アクセスログではトークンを伏せ字にし、監査ログ（`audit.jsonl`）にはプロンプト本文を残しません
- **ブリッジは Hermes をサンドボックス化しません。** トークンを持つ人は、Hermes の権限で許される操作を実行できます。トークンは SSH 鍵と同じ扱いにしてください

## セットアップ

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env      # BRIDGE_TOKEN に `openssl rand -hex 32` の値を設定
chmod 600 .env
./run.sh
./scripts/check.sh
```

launchd 用のテンプレートは `deploy/` にあります。`/path/to/...` を自分の環境に合わせて置き換えてください。トンネルを `http://127.0.0.1:8765` に向け、Grok Bot のカスタム MCP コネクタに `https://<トンネルのホスト>/mcp` と Bearer トークンを設定します。

詳細（アーキテクチャ図、使用例、制限事項）は英語の [README.md](README.md) を参照してください。

## ライセンス

MIT
