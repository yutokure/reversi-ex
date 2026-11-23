# リバーシEX

Windows向けのリバーシ対局・研究アプリ。標準8×8では、対戦と解析でEXとEgaroucidを個別に選べる。実装済みの難易度と各モードの状態は [実装状況](docs/IMPLEMENTATION_STATUS.md) を参照。

## Windows配布版を起動する

`ReversiEX-windows-x64.zip` 全体を展開し、`ReversiEX/ReversiEX.exe` を開く。配布の内容、CPU別ブリッジ、配布ZIPの作成とテスト手順を記載している。[Windows配布手順](docs/WINDOWS_DISTRIBUTION.md)

## 開発版を起動する

Windows x64のCPython 3.13とPowerShellを使用する。

```powershell
py -3.13 -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-windows.lock
$env:PYTHONPATH = 'src'
.venv/Scripts/python.exe -m reversi_ex
```

開発版でEgaroucidを使う場合は、固定版のソースからブリッジをビルドする。[ブリッジのビルド手順](native/egaroucid_bridge/README.md)

設計と受入条件は [実装計画](docs/MASTER_PLAN.md) と [機能保護表](docs/FEATURE_PRESERVATION.md) に記載している。
