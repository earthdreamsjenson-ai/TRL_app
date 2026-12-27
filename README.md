# TRL日程管理アプリ

草野球リーグ「TRL」の日程管理アプリです。Streamlit + Googleスプレッドシートで動作します。

## 機能

- NG日登録
- グラウンド枠登録と、制約（月間最大2試合・同日重複禁止・NG日回避・遠方制限）を満たす日程の自動生成
- 試合結果入力（通常消化・雨天中止・不戦敗）
- 順位表（勝率 → 勝ち数 → 得失点差 → 直接対決）と総当たり表
- 残試合数確認、LINE配信用テキスト生成

日程自動生成ロジックの仕様は `schedule_logic.md` を参照してください。

## セットアップ

`.streamlit/secrets.toml` に以下を設定します（このファイルはGitにコミットしないでください）。

```toml
# 管理パスワード。設定するとアプリ全体に認証がかかります。
# init_pool.py（対戦プール初期化ツール）は未設定だと使用できません。
admin_password = "任意のパスワード"

[connections.gsheets]
spreadsheet = "https://docs.google.com/spreadsheets/d/xxxxx/edit"
# サービスアカウントの認証情報（private_key, client_email など）
```

スプレッドシートには以下のシートが必要です。

`match_pool` / `schedule` / `results` / `teams` / `grounds` / `unavailable_days` / `available_slots`

## 起動

```bash
pip install -r requirements.txt
streamlit run app.py
```

対戦プールの初期化（リーグ内総当たり2回＋リーグ外総当たり1回、計40試合）は `init_pool.py` を実行してください。`match_pool` シートを上書きします。

## 画像から登録（AI）

グラウンド枠登録の「画像から登録（AI）」を使う場合は、Google AI StudioでGemini APIキーを発行し、secretsに `gemini_api_key = "..."` を追加してください。モデルを変更する場合は `gemini_model` も指定できます（既定: gemini-3.8-flash）。
