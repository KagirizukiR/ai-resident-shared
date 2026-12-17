# ai-resident-shared

AI住人システムの境界仕様。署名の正規化表現と署名・検証（Ed25519）、配線契約（`shared/wire.py`）、SQLite基盤（移行・バックアップ・復元）、設定読み込み、合成シナリオ評価ハーネスと自動観測の汎用部品を持つ。

- 公開設定: public（署名正規化表現と契約スキーマは秘密ではなく、EdgeとCoreの互換性を公開CIで固定するために分ける）
- 含むもの: `shared/`、`eval/`（合成シナリオ評価、盲検比較、原価実測、凍結評価の汎用部品）、`checks/`（外部送信検査とCI入口）
- 含まないもの: 人格パラメータの実値、生成契約の実体、モデル割当・価格表・原価目標（評価ハーネスの既定値は中立プレースホルダで、実値はprivate側から注入する）、顧客別評価データ、実会話由来のシナリオ、秘密情報
- 署名の公開面: `shared/__init__.py` から再輸出するのは公開鍵による検証だけであり、署名関数と秘密鍵処理は再輸出しない。署名はCore側が `shared.signing` を直接使って行う
- 依存: なし（leaf）。edgeもcoreもimportしない
- 版管理: プロトコル版としてsemverで管理し、署名正規化表現のversion字段と一致させる

## テスト

```bash
python3 -m checks.run_all
```

個別実行:

```bash
python3 -c "import shared.signing, shared.storage, shared.config, shared.wire"
(cd eval && python3 -m unittest discover -s tests)
(cd eval && python3 demo.py)
```

署名の本番経路はPyNaCl（libsodium、`requirements.txt`）。未導入時は純Python実装へ落ちるが本番では導入必須。

合成シナリオは合成データのみ。実モデル評価はAPI費用がかかるためCIではモックのみ。

## ライセンス

オープンソースライセンスは付けていない。著作権は限月あ〜るに残る（`COPYRIGHT.md` 参照）。
