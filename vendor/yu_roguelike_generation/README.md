# ダンジョン生成互換パック

`reversi_ex.generation.generate_dungeon(width, height, seed=seed, victory=victory)` は、専用の MiniRacer 子から黒先手の `Position`、元の seed と選択生成器を返す。画面からは同じ引数を `DungeonWorker` に渡して `poll()` で受け取り、完了や取消時に `close()` で回収する。結果には生成器版、乱数版、石を置く前の床マスク、補修した壁と各試行の診断がある。原作が `field` へ代替した場合も、選択IDと実際の生成器を追跡できる。

`normalMixed` は標準13種とアドオン443種の全4,309口を使用する。選択、地形、ステージID用の1回、初期配置のシャッフルまで同じ Mulberry32 系列を使う。乱数seedは入力の下位32ビットを使う。最初に双方が着手不能なら、最初の選択を保持してseedを1ずつ進める。初回を含む8回で打ち切り、着手可能な盤面が得られない場合は `DungeonGenerationError` に試行履歴を付けて返す。

## RX01 の凍結版プローブ

`--probe generation` は固定seedの従来の6ケースを実行する。`geo-fixed-labyrinth` のみプローブ用の合成レイアウトを使用する。通常生成では原作の固定マップを適用する。

| 生成器 | seed | 要求寸法 | 検証する経路 | 2×2 の左上 |
| --- | ---: | --- | --- | --- |
| `field` | 5602 | 8×8 | 標準の散在壁と接続 | (5, 4) |
| `rooms` | 7640 | 25×17 | 部屋生成、A* での通路掘削と接続 | (2, 11) |
| `grid` | 843 | 11×9 | 細い通路と中央補修、壁を1マス上書き | (4, 3) |
| `structure-mosaic` | 774 | 23×17 | 構造物一覧、回転と配置、接続 | (2, 9) |
| `geo-fixed-labyrinth` | 5805 | 11×9 | 13×7の検証用固定マップを適用し、列を切り取り、行を壁埋め | (1, 2) |
| `axis-gallery` | 2897 | 17×13 | 床タイプと色を設定し、交差点でメタ情報を読み取って更新 | (6, 5) |

## 来歴と再現

ソースは `yutokure/yu-roguelike` の `465c38e74a9cd9450c31bc2f9a09e75082e7ff6f`。原作 `LICENCE` の MIT ライセンスを `LICENSE` に同梱する。`dungeontypes/` には固定版のmanifestと指定62ファイルを収録する。`tools/build-generation-pack.cjs` は `main.js` と `games/exothello.js` の生成・配置に関わる範囲を Git blob から抽出し、`upstream.js` に原作の行番号を記載する。描画通知を外し、同期実行と試行の記録に必要な変更を加える。初期配置、接続、構造、固定マップ、床メタの処理は原作ソースを使う。

```powershell
$reference = 'C:/path/to/pinned/yu-roguelike'
node tools/build-generation-pack.cjs $reference --check
$env:REVERSI_GENERATION_REFERENCE = $reference
$env:PYTHONPATH = 'src'
.venv/Scripts/python.exe -B -m unittest discover -s tests -p 'test_generation*.py' -v
```

`--check` はパックとライセンスの再現、RX00の登録一覧と抽選口順を確認する。`REVERSI_GENERATION_REFERENCE` を設定すると、固定版の Node VM と MiniRacer で456候補をそれぞれ16×16の同じseedで実行し、床・壁、床メタ、初期配置、乱数の消費数を比較する。RX01の6ケースも同条件で比較する。参照 checkout は読み取り専用で使う。

PyInstaller では `--collect-binaries py_mini_racer` と `--collect-data py_mini_racer` に加え、`--add-data "vendor/yu_roguelike_generation:vendor/yu_roguelike_generation"` で JavaScript とライセンスを配布物に含める。プローブは凍結環境で `sys._MEIPASS` を基準に読み込む。

Windows の日本語パスでは、専用子が V8 を相対 ICU パスで初期化してから、作業ディレクトリを復元する。ソース版と凍結版は同じ生成パックを読む。
