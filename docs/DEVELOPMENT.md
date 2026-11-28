# リバーシEXの開発

配布版の起動と操作は、利用者向けのマニュアルを参照してください。 [利用者マニュアル](USER_GUIDE.md)

## 開発版を起動する

Windows x64のCPython 3.13とPowerShellを使います。リポジトリのルートで実行してください。

```powershell
py -3.13 -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-windows.lock
$env:PYTHONPATH = 'src'
.venv/Scripts/python.exe -m reversi_ex
```

開発版でEgaroucidを使う場合は、固定版のソースからブリッジをビルドします。 [ブリッジのビルド手順](../native/egaroucid_bridge/README.md) · [Windows配布向けのビルド・検証手順](WINDOWS_DISTRIBUTION.md)

## 仕様と研究記録

- [設計](MASTER_PLAN.md) · [設計契約](DESIGN_CONTRACT.md) · [機能保護表](FEATURE_PRESERVATION.md)
- [実装状況](IMPLEMENTATION_STATUS.md) · [実装指示書](IMPLEMENTATION_INSTRUCTIONS.md)
- [EXの研究結果](EXRR_RESULTS.md) · [ダンジョン生成器の一覧](DUNGEON_GENERATORS.md)
- [利用者向け用語集](PRODUCT_TERMS.md) · [変更履歴](../CHANGELOG.md)
