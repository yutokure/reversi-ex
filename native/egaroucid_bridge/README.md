# RX10 Egaroucid ブリッジ

固定版 `console_v7.8.2` (`0c1b84ef12829b68b6d178deb35e2630e7ab5a18`) の評価、book、探索を Windows x64 Generic の子プロセスから使う。照合用の Console は固定版のヘッダーから別にビルドする。Console のアダプターは Windows の日本語パスで資産を開けるよう、モジュールのパス取得を作業ディレクトリ基準にしている。

## ビルドと実機テスト

リポジトリルートの PowerShell で実行する。MinGW-w64 GCC 14.2.0 と Git を使用した。

```powershell
$upstream = 'C:/Users/youmi/AppData/Local/Temp/reversi-ex-reference-5886fd0/egaroucid'
& ./native/egaroucid_bridge/build.ps1 -UpstreamRoot $upstream
$env:PYTHONPATH = 'src'
$env:REVERSI_EX_NATIVE_BRIDGE_TEST = '1'
& ./.venv/Scripts/python.exe -B -m unittest discover -s tests -p 'test_native_bridge.py' -v
& ./.venv/Scripts/python.exe -B -m unittest discover -s tests -p 'test_egaroucid_adapter.py' -v
```

ビルドは参照先コミットと `src/` の差分を確認し、評価、終盤手順評価、book、hash25 の SHA-256 を [資産ロック](asset-lock.json) と照合する。書込先は Git 対象外の `build/`。二つの EXE、参照元から複製したエンジンヘッダー、約73 MBの資産、`build-manifest.json` が入る。生成した manifest はコンパイラ、CPU ターゲット、ビルド手順とソース、適用後のヘッダー、資産と EXE の SHA-256 を記録する。両 EXE の作業ディレクトリは `build/`。エンジンとブリッジのソースは GPL-3.0-or-later。配布時には対応ソースと通知を揃え、評価・book 資産の再配布条件を確認する。 [固定版ソース](https://github.com/Nyanyan/Egaroucid/tree/0c1b84ef12829b68b6d178deb35e2630e7ab5a18)

Windows の凍結版はブリッジ、資産、`asset-lock.json` を同梱する。ブリッジをビルドした後に `& ./tools/build-windows.ps1` でパッケージを作り直す。統合時に `protocol_error` が出たら、ローカルビルドと `dist/ReversiEX/_internal/native/egaroucid_bridge/build/egaroucid-bridge-generic.exe` の `Get-FileHash` を比較する。現行の Python アダプターは資産照合の起動ハンドシェイクを要求する。

## JSON Lines v2

stdin と stdout は UTF-8。1 行ごとに 1 JSON オブジェクトを送り、通知は即時 flush する。診断は stderr。起動時に eval と hash25 を読み込み、固定 SHA、Generic、レベル一覧と時間探索の対応を `ready` で通知する。book は `prepare` を要求したジョブだけが読み込む。初期化と book のエラーには個別の `code` がある。

Python は `--verify-assets` を渡して起動し、`verify_assets` を受けてから eval、終盤手順評価、hash25 を資産ロックと照合する。`initialize` から `ready` まで Windows 上で読み込み中のファイルの書き込みと置換を防ぐ。book 有効時は `prepare` から `prepared` まで同様に照合し、探索の残予算を使う。ハッシュ照合はプロセス内でファイル識別子・サイズ・時刻が一致する間再利用する。探索結果の `asset_id` は照合・読込済みの相対パスと SHA-256 の辞書をキー順のコンパクト JSON にし、その SHA-256 に `sha256:` を付けた値。book 有効時だけ book が辞書に入る。資産照合の失敗は hash・eval・book ごとの初期化エラーを返す。引数なしの直接ブリッジ起動は従来どおり `ready` から始まる。

盤面は左上 a1 から右下 h8 へ行優先で並べた64文字の `.`、`B`、`W`。手番は `B` または `W`。親は共通ルールで対応条件を確認し、パスの正規化と終局判定を行う。子の `job_id` は1〜128バイトの文字列。対局や研究の照合情報は親が要求に保持する。

| 要求 | 通知 |
| --- | --- |
| `{"op":"inspect","job_id":"J","board":"…","turn":"B"}` | `position` と `legal_moves` |
| `{"op":"prepare","job_id":"J","book":true}` | `prepared` または `error` |
| `{"op":"analyze","job_id":"J","board":"…","turn":"B","method":"level_capped","level":3,"budget_ms":199}` | `started`、完成した比較ごとの `completed`、状態付きの `done` |
| `{"op":"analyze","job_id":"J","board":"…","turn":"B","method":"time_iterative","level":null,"budget_ms":2500}` | 同上。先に book を準備する |
| `{"op":"cancel","job_id":"J"}` | 実行中の同一ジョブに停止を要求。探索を抜けてから `done` |
| `{"op":"shutdown"}` | 実行中の探索を停止・待機してから `bye`。EOF でも終了する |

`completed` は実効 `profile`、第1候補の `move` と反転後の盤面、深さ、MPC 選択性、採点法・視点・出典・境界付きの石差を含む。`all_candidates` は合法手全体の比較が終わったときに真。`preliminary` が真なら Lv18 の浅い比較を示す。探索候補は同じ深さ・選択性で比較する。book の候補は深さと MPC を null にし、book の出典を付ける。book 精度0は、固定版と同じ採用条件で book 最善値を用い、未知の合法手を探索する。book と探索が同値なら book を優先する。完全な終盤探索を証明できる場合は境界を `exact` とする。Egaroucid の石差は勝者に残空きを加える採点法で、MPC の値は探索選択性を示す。

読み筋は最大12着手。先頭の出典は元の `search` または `book` で、続きは `tt` または `book`。置換表と book の継続が切れた時点で打ち切る。Python 側は候補と読み筋を共通ルールで再生し、候補の重複、合法手の網羅、反転、パス、出典と比較条件を検証してから返す。

## 探索と停止

Lv1／3／6／10／18 は固定版の `get_level()` と `tree_search_legal(..., TIME_LIMIT_INF, ...)` を使う。Lv18 と MASTER の book は精度0。book を使わない上限探索は、固定版 Console と同じ全合法手の一括探索結果を先に通知できる。全候補の比較はその後、各候補を同じ設定の全窓で探索する。一括探索と候補別探索では、固定版の反復間の値の平滑化により推定値が異なることがある。

MASTER は固定版の `first_nega_scout_legal` で各候補を探索し、時間版の深さ・選択性の進め方を用いる。全候補の同条件の反復を完了するたびに通知する。固定版の時間版ラッパーは別スレッドから探索の raw `bool` を書き換えるため、ブリッジでは同期呼び出しと独立した締切監視を使う。固定版の複製で `global_searching` の宣言だけを atomic に変え、中盤・終盤・MPC・clog 探索の既存チェックに伝える。追加のエンジンスレッドは起動しない。ブリッジが渡す raw `bool` は探索スレッド内に閉じる。

Python は起動に別の watchdog を設け、局面の前処理、book 読込、探索と読み筋で一つのジョブ予算を共有する。C++ は受信した残予算で単調時計の締切を使い、同一ジョブだけを停止する。ネイティブの初期化、book 読込や TT 消去の途中など停止を観測できない範囲は親プロセスの停止猶予を超えたら kill し、wait で回収する。期限切れは到着済みの完成単位を保持し、取消はそのジョブの結果を破棄する。Python はジョブごとに新しいプロセスへ盤面と手番を送る。同じブリッジへ続けて要求した場合、先行探索終了後に `transposition_table.init()` を完了してから新しい探索を始める。

GUI の対応判定は `native_capability(position, profile, *, scoring_id="egaroucid_discs", bridge_path=None)` を使う。互換性の理由コードまたは `None` を返す。CPU と資産の失敗は実行時に通知する。対局専用の下位難易度の候補抽選は、アプリ共通の seed 付き選択器が担当する。
