# RX01 Egaroucid接続検証

固定版 `console_v7.8.2` (`0c1b84ef12829b68b6d178deb35e2630e7ab5a18`) の評価・book・探索を、Windows x64 Genericの子プロセスから利用する。製品側の接続点は `egaroucid-bridge-generic.exe`。独立照合用の `egaroucid-console-generic.exe` はGTPと通常Consoleのコマンドを使う。照合用のアダプターはWindowsの日本語パスで資産を開けるよう、公式Consoleのモジュールパス取得だけを作業ディレクトリ基準にしている。

## ビルドと検証

リポジトリルートでPowerShellを開く。`git` とWindows x64向けのMinGW-w64 `g++` がPATHに必要。GCC 14.2.0で確認した。

```powershell
$upstream = 'C:/Users/youmi/AppData/Local/Temp/reversi-ex-reference-5886fd0/egaroucid'
& ./native/egaroucid_bridge/build.ps1 -UpstreamRoot $upstream
$env:REVERSI_EX_NATIVE_BRIDGE_TEST = '1'
& ./.venv/Scripts/python.exe -B -m unittest discover -s tests -p 'test_native_bridge.py' -v
```

ビルドは参照先のコミット、`src/` の差分、[資産ハッシュ](asset-lock.json)を検査し、生成物を `native/egaroucid_bridge/build/` に置く。生成された `build-manifest.json` にコンパイラ、CPUターゲット、ブリッジと照合アダプターのソースSHA-256、資産と両EXEのSHA-256が入る。このディレクトリはGitの対象外。両EXEとも `build/` を作業ディレクトリにして起動する。Egaroucidのソースと結合するC++コードのライセンスはGPL-3.0-or-later。再配布では対応ソースとライセンス通知を揃え、評価・book資産の条件を確定する。 [固定版ソース](https://github.com/Nyanyan/Egaroucid/tree/0c1b84ef12829b68b6d178deb35e2630e7ab5a18)

## JSON Lines v1

stdin/stdoutはUTF-8で、1行につき1個のJSONオブジェクト。stdoutの各通知は即時flushし、エンジンの診断はstderrへ出す。起動時に固定eval・終盤用評価・book・hash25を読み込み、成功すると `ready` に `protocol`、`engine_id`、`engine_version`、`cpu_target`、`levels`、`book_loaded` が入る。初期化に失敗すると `error` と非ゼロ終了コードを返す。

盤面は左上a1から右下h8へ行優先で並べた64文字の `.`、`B`、`W`。手番は `B` または `W`。この境界が受け取るのは標準8×8の多数勝利とEgaroucid採点を確認済みの局面。対局・文書・ノード・設定版などの照合情報は親が `job_id` に結び付けて保持する。

| 要求 | 通知 |
| --- | --- |
| `{"op":"inspect","job_id":"J","board":"…","turn":"B"}` | `position` と `legal_moves`。座標は `d3` の形式。 |
| `{"op":"analyze","job_id":"J","board":"…","turn":"B","level":3}` | `started` → `completed` → `done`。Lv1・3はbookオフ。Lv18は同一ジョブでbookオフのLv1を完了通知してから、book精度0のLv18へ進む。 |
| `{"op":"shutdown"}` | アイドル時に `bye` と終了コード0。stdinのEOFでもアイドル時は終了する。 |

`job_id` は1〜128バイトの文字列で、`inspect` と `analyze` の全通知に返る。局面・要求が不正なら `error` と `code` を返す。着手不能時は `pass_required` または `terminal_position`、着手可能で4枚未満なら `outside_eval_domain`。パスと対局結果の確定は親の共通ルールが担当する。

`completed` はその段階の探索呼出が戻り、合法な結果を得たときに発行する。実効 `profile`、着手 `move`、反転後の `after_board`、交代直後の `after_turn`、深さ `depth`、探索選択性 `mpc_percent`、`score` を含む。`after_turn` の強制パスは親で判定する。`score` は元の手番視点のEgaroucid方式の石差評価で、探索またはbookの出典を持つ。境界は `unreported`。book値が選ばれた場合の深さは、book外比較をしたときはその探索の深さで、bookだけで決まれば `null`。MPCの100%は勝率を表さない。親が要求した段階まで完了したときだけ別の `done` が届く。

## 停止の検証とRX10への引継ぎ

同時に送る探索は1件。各探索段階前にTTを `transposition_table.init()` で消去し、エンジンは単一スレッド設定で実行する。Lv1・3は固定版の `get_level()` と `tree_search_legal(..., TIME_LIMIT_INF, ...)` を使い、book参照を通らない。Lv18は固定版の `ai()` を使う。親の試験ハーネスは送信前から単調時計で期限を測り、そのジョブで期限前に到着した `completed` を保持する。取消時は同じジョブの結果を失効させる。探索中の停止は親が子をkillし、waitで回収する。次の子が `ready` を返したら、新しいジョブIDと盤面・手番の全体を送る。起動・資産ロードの待機はハーネスで別に上限を設ける。

RX10では協調停止の実装前に、`ai.hpp` の `ai_common` 内のbook外再探索2経路、`tree_search_legal` の `first_clog_search`、および中盤・終盤・MPCの再帰へ停止状態と共通の残り予算を伝える経路を監査する。時間版反復深化はLv上限経路と分ける。候補比較とPVには完了単位、境界、出典、採点視点と合法性の検証を追加する。残る難易度、下位の対局専用seed付き候補選択、アプリ側のジョブ照合と監視、配布用CPU・資産検証もRX10の対象。
