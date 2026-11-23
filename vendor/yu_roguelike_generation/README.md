# RX01 生成互換プローブ

`reversi_ex.generation.probe.run_probe()` は新しい MiniRacer コンテキストで `upstream.js` と `probe.js` を読み込む。返値は JSON 化できる辞書で、生成器と版、seed、配置前の床・壁、初期盤面、2×2 の左上座標、上書きした壁数を含む。各ケースは `normalMixed` の全4,309口に対する最初の乱数を使い、地形生成、ステージID用の1回、初期配置のシャッフルまで同じ Mulberry32 系列を使う。

| 生成器 | seed | 要求寸法 | 検証する経路 | 2×2 の左上 |
| --- | ---: | --- | --- | --- |
| `field` | 5602 | 8×8 | 標準の散在壁と接続 | (5, 4) |
| `rooms` | 7640 | 25×17 | 部屋生成、A* での通路掘削と接続 | (2, 11) |
| `grid` | 843 | 11×9 | 細い通路と中央補修、壁を1マス上書き | (4, 3) |
| `structure-mosaic` | 774 | 23×17 | 構造物一覧、回転と配置、接続 | (2, 9) |
| `geo-fixed-labyrinth` | 5805 | 11×9 | 13×7の検証用固定マップを適用し、列を切り取り、行を壁埋め | (1, 2) |
| `axis-gallery` | 2897 | 17×13 | 床タイプと色を設定し、交差点でメタ情報を読み取って更新 | (6, 5) |

プローブの範囲は6候補・各1寸法。残り450候補、BlockDimの選択、原作の固定マップデータと複数階、生成失敗時の `field` 代替、対局への接続は製品統合時に検証する。`geo-fixed-labyrinth` はこのプローブ用の合成レイアウトを使う。範囲外の抽選口と読み込み・実行エラーは呼び出し元へ返す。

## 来歴と再現

ソースは `yutokure/yu-roguelike` の `465c38e74a9cd9450c31bc2f9a09e75082e7ff6f`。原作 `LICENCE` の MIT ライセンスを `LICENSE` に同梱する。`upstream.js` には `main.js`、`games/exothello.js`、`dungeontypes/geometric_structures.js`、`dungeontypes/axis_gallery.js` の該当範囲と行番号を記載した。`tools/build-generation-pack.cjs` が Git blob から抽出し、描画通知を取り除き、同期ホストへの呼び出しと配置直前の観測を加える。乱数・限定ディスパッチ・合成固定マップは `probe.js` にある。抽選口は RX00 の `docs/dungeon-generators.json` から生成する。

```powershell
$reference = 'C:/path/to/pinned/yu-roguelike'
node tools/build-generation-pack.cjs $reference --check
$env:REVERSI_GENERATION_REFERENCE = $reference
$env:PYTHONPATH = 'src'
.venv/Scripts/python.exe -B -m unittest discover -s tests -p 'test_generation*.py' -v
```

`--check` はパックとライセンスの再現を確認する。`REVERSI_GENERATION_REFERENCE` を設定すると、Node VM が固定版manifestの全登録と原作 `generateMixedType`・ステージ生成部分を実行し、同じseedでMiniRacerの返値全体と比較する。比較にはテスト用固定マップを両実行環境へ渡す。参照 checkout は読み取り専用で使う。

PyInstaller では `--collect-binaries py_mini_racer` と `--collect-data py_mini_racer` に加え、`--add-data "vendor/yu_roguelike_generation:vendor/yu_roguelike_generation"` で JavaScript とライセンスを配布物に含める。プローブは凍結環境で `sys._MEIPASS` を基準に読み込む。

今回の Windows 検証では、MiniRacer 0.14.1 が日本語を含むインストールパスで V8 初期化時に `WinError 0xe06d7363` を返した。同じ `.venv` の Python から、ASCII パスに一時配置した同版 MiniRacer を `PYTHONPATH` の先頭に置き、ローカルソケットを使える環境で6テストを実行した。配布物からの起動と日本語パスでの V8 起動は統合側の残件。
