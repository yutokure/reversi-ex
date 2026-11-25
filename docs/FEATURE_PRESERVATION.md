# 原作の機能保護表

基準は `yutokure/yu-roguelike@465c38e74a9cd9450c31bc2f9a09e75082e7ff6f`。表の行は、原作での挙動と、独立版で確認する導線を対応づける。実施済みの検証は [実装状況](IMPLEMENTATION_STATUS.md) に記録する。追加機能と AI の定義は [設計](MASTER_PLAN.md) および [実装指示書](IMPLEMENTATION_INSTRUCTIONS.md) に従う。

| ID | 原作で保護する機能 | 独立版の入口と受入条件 | ゲート |
| --- | --- | --- | --- |
| F01 | 6モード、寸法、勝利条件 | 対局設定と盤面作成で下表の制約を適用。5×7などの奇数・長方形で配置と着手が成立 | RX02、RX04 |
| F02 | 担当色、既存5難易度、途中変更 | 黒白の設定、EXの既存5段階とMASTER、標準盤のEgaroucid全6段階。実際の応手と設定変更イベントで確認 | RX03、RX05、RX10 |
| F03 | 合法手、最終着手、手番、両色石数 | 盤面で着手を確認。目印・反転・石数・手番を同じ確定イベントから更新 | RX02、RX03 |
| F04 | 履歴の最初・前・次・最新 | 履歴の各ボタンで同じ棋譜を移動し、選択したイベントの盤面を表示 | RX02、RX03 |
| F05 | 通常対局の過去閲覧と最新からの再開 | 過去盤面を表示している間は対戦を停止。最新位置の正本から再開 | RX02、RX03、RX08 |
| F06 | サンドボックスの過去からの再試遊 | 過去の人間手番から明示操作で再試遊。新しい試遊IDと親の分岐点を保存 | RX06 |
| F07 | 黒・白・壁・消去、ドラッグ | 盤面作成で4道具を使用。連続したドラッグと一筆Undoを確認 | RX06 |
| F08 | 編集と試遊の切替 | 試遊前に両側の合法手を照合。片側パス、双方着手不能の拒否、未保存原稿復帰を確認 | RX02、RX06 |
| F09 | 表示中の試遊局面で編集を開始 | 過去の局面も編集でき、原稿への置換を一回のUndoで戻せる | RX06 |
| F10 | 左上基準のサイズ変更 | 拡張部分は空。縮小の対象を確認してから確定し、Undoで復元 | RX06 |
| F11 | 旧盤面の読込・書出・コピー | 旧形式パーサーとUIで別名、空白、LF／CRLF、矩形検証、現在のAI選択保持を確認 | RX02、RX06 |
| F12 | 試遊中の局面を書出 | 履歴の表示位置を変えて書出し、選択した盤面を再読込できる | RX06 |
| F13 | 初期設定へ復帰 | 明示操作で通常8×8、黒、多数勝利、EX＋Normalへ復帰 | RX03、RX04 |
| F14 | 中断・再開・終了 | AI探索と表示待ちを失効して再開。ウィンドウ終了後の子プロセスを確認 | RX01、RX03、RX08 |
| F15 | 日本語と英語 | 共通設定から切替。主要導線、文字入力、長いラベルを検証 | RX07、RX08 |
| F16 | 勝利・引分けのEXP | 面積・終局難易度・勝利条件による式と台帳の冪等性を人間対AIと試遊で確認 | RX03、RX06、RX08 |
| F17 | mixedダンジョンと開始配置 | 固定候補と重み、床縮約、寸法補正、初期配置を固定seedと代表寸法で照合。生成結果を対局へ接続 | RX00、RX01、RX04 |

原作の確認箇所は [モードと地形](https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L577-L805)、[履歴と試遊](https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L3004-L3369)、[旧形式](https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L3372-L3450)、[終局とEXP](https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L3919-L4003)、[リセットとライフサイクル](https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L4086-L4250)。

## モードごとの寸法・初期盤面

| 保存ID | 幅と高さ | 勝利条件 | 開始時の盤面 |
| --- | --- | --- | --- |
| `normal` | 各4〜32 | 多数／少数 | 中央4石 |
| `corner_walls` | 各6〜32 | 多数／少数 | 四隅の壁と中央4石 |
| `least` | 各6〜32 | 少数 | 中央4石 |
| `river64` | 64×32 | 多数 | 0始まりの y=12〜19 が通路で512マス。中央4石 |
| `sandbox` | 各4〜64 | 多数／少数 | 空盤面または編集済みの盤面 |
| `dungeon` | 各8〜40 | 多数／少数 | mixedの床を着手可能地形に変換し、配置を補修 |

中央4石は `(floor(幅/2)−1, floor(高さ/2)−1)` を左上とする。左上と右下が白、右上と左下が黒。通常対局は黒先手、互換試遊の既定はプレイヤー担当色が先手。

## 次世代UI・EXの回帰確認

比較基準は `357adda9761c682a9c930e4b254d8c5e294a0d00`。次の入口とテストを各バッチで確認する。個別の再確認結果は実装状況に記録する。

| 対象 | 製品の入口と確認箇所 |
| --- | --- |
| 全6モードとルール、パス、終局 | 新規対局、盤面作成、ダンジョン生成。F01、F03、F17と `test_domain_*` |
| AI対戦、対人、AI観戦、途中変更、全難易度 | 対局設定、対局中のAI設定、標準8×8の対戦・解析用エンジンの独立選択。 `test_ai_profiles`、`test_game_ui` |
| ズーム、移動、ミニマップ、キーボード | 対局・研究・盤面作成で8×8と64×64を操作。 `test_board_view`、`test_editor_ui` |
| 棋譜、現局面・全局解析、候補・PV・評価グラフ | 対局の履歴表示と研究。 `test_ex_analysis`、`test_analysis_study`、`test_study_research` |
| 分岐、注釈、改善候補 | 研究ツリーで分岐を作成・選択し、棋譜と評価を照合。 `test_study_document`、`test_study_research` |
| 対称配置、Undo・Redo、試遊、編集中原稿への復帰 | 盤面作成から試遊、編集へ復帰。F06〜F12と `test_editor_draft`、`test_rx09_match_ownership` |
| 保存、読込、自動復帰、旧データ、入出力 | ホーム、研究・盤面ライブラリ、棋譜・盤面の書出と読込。 `test_match_records`、`test_study_records`、`test_study_egaroucid`、`test_legacy_board` |
| EXP、報酬、所有権 | 終局、再開、研究や試遊への移動。F16と `test_rx09_match_ownership` |
| 日本語・英語、音量、演出、文字、キー設定 | 設定、最大文字の各画面、マウスとキーボード。 `test_home_ui`、`test_view_preferences` |
| Windows配布版 | 候補ビルド、同梱資産の照合、実際の起動と操作。 `test_runtime_windows` |

### EXRRで追加した照合

| 操作・条件 | 検証 |
| --- | --- |
| v6要求からPythonへ代替、ネイティブ復旧、WDL／石差切替 | `test_exrr_cache` は実際のPython探索を保存・再読込し、全候補証明の継続利用と推定値の再計算を確認する。旧形式の根証明に候補証明がなければ再解析する。 |
| 多数・少数終盤の対局と全候補、停止 | `test_ex_native_core`、`verify-exrr-endgame.py` が強制パス・引分を含む独立解とPVを照合する。 |
| 密な盤面と研究操作 | `test_board_view` が表示キャッシュのRGBを照合し、`test_responsive_ui` が小型画面での候補・PV操作を確認する。 |
| 削除した分岐・棋譜 | `test_study_research`、`test_match_records`、`test_home_ui` が親子・注釈・選択・保存データ・EXP台帳を照合する。 |

環境別の実行数、配布試験の状態、棋力の受入は[EXRR検証記録](EXRR_RESULTS.md)に記す。
