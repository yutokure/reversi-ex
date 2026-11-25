# リバーシEX

Windows向けのリバーシ対局・研究アプリ。標準8×8では、対戦と解析でEXとEgaroucidを個別に選べる。実装済みの難易度と各モードの状態は [実装状況](docs/IMPLEMENTATION_STATUS.md) を参照。

## Windows配布版を起動する

`ReversiEX-windows-x64.zip` 全体を展開し、`ReversiEX/ReversiEX.exe` を開く。配布の内容、CPU別ブリッジ、配布ZIPの作成とテスト手順を記載している。[Windows配布手順](docs/WINDOWS_DISTRIBUTION.md)

## AIの準備と対局の再開

EXは人間の手番中に起動を始める。初回の「準備中」はエンジンを読み込んでいる時間で、「思考中」から着手を探索する。Very Hardの設定は2.4秒、Masterは3秒・6秒・10秒から選べる。混雑や画面の更新によって応手の表示が遅れることがある。

EXの異常終了で対局が止まった場合は「EXで再試行」を選ぶ。その局面から続きを指せる。研究では現局面を再解析できる。実際に使ったバックエンドと探索版は棋譜・研究の出典で確認できる。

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
