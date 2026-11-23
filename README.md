# リバーシEX

Windows向けのリバーシ対局・研究アプリ。標準8×8では、対戦と解析でEXとEgaroucidを個別に選べる。実装済みの難易度と各モードの状態は [実装状況](docs/IMPLEMENTATION_STATUS.md) を参照。

## 開発版を起動する

Windows x64のCPython 3.13とPowerShellを使用する。

```powershell
py -3.13 -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-windows.lock
$env:PYTHONPATH = 'src'
.venv/Scripts/python.exe -m reversi_ex
```

Egaroucidを使うには、先に [固定版ブリッジのビルド](native/egaroucid_bridge/README.md) を行う。フォルダー型のWindows試験版は `pwsh -NoProfile -File tools/build-windows.ps1` で作成し、`dist/ReversiEX/ReversiEX.exe` を開く。

設計と受入条件は [実装計画](docs/MASTER_PLAN.md) と [機能保護表](docs/FEATURE_PRESERVATION.md) に記載している。
