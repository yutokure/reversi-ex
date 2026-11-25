# EXRR10 Windows ABIとWine GUIの検証

2026-11-25にLinux x86-64、Wine 10.0、Windows用CPython 3.13.7 x64、pygame-ce 2.5.8で検証した。MinGW-w64 GCC 14.2.0 POSIXを使い、配布レシピの最適化・静的リンク設定でPE32+のEX Generic・AVX2 DLLと両Egaroucidブリッジを生成した。EXのネイティブソースは `a574304de64a9eaeb782c378c0ba7f6ad6aee361`。Egaroucidのコードと4資産はプロジェクトの固定版 `0c1b84ef12829b68b6d178deb35e2630e7ab5a18` を使用した。コンパイラ、Wine prefix、評価用のファイルは作業用ディレクトリに展開した。

## EX

Windowsの `IsProcessorFeaturePresent(40)` が真の環境で、Windows版Pythonから両DLLをロードし、製品の `search_ex` を呼んだ。各DLLで2,058要求を完了した。独立小盤面seed 43312917の256配置・両ルールでWDLと実石差のbest/allを合わせて2,048件、通常8×8・四隅壁7×9の両ルールとリバー64の多数勝利で固定深度3のbest/allを合わせて10件である。候補の座標・順位、根と各候補の点数、全PV、深度、パスと合法手数はGeneric・AVX2の全件で一致した。

正常な両版配置ではAVX2、Generic強制ではGeneric、プライベートコピーのAVX2 DLLを不正なファイルに交換するとGenericへ戻った。標準初期盤面の深さ3は3経路とも−26点で、結果のバックエンド識別子も一致した。

| この実験でロードしたDLL | SHA-256 |
| --- | --- |
| Generic | `8f627e868904cb7361044b913f69e94e73fdd1d2f82ebb273f4eaf77788cf0b9` |
| AVX2 | `adbe11648f8d4637ca59573beb1783fe344df570babf510acb329c1b9a6404fc` |

## EgaroucidのGUI自動選択

Wine上のWindows用ソース版GUIをXvfbで表示した。Win32メッセージでホーム、通常対局設定、白Egaroucid Very Hard、開始、黒の第一合法手、保存を操作し、棋譜の白着手の `search.backend` と資産IDを確認した。Genericブリッジによる `--supports-avx2` の実際の応答は終了値0・`egaroucid-avx2-supported` だった。

| 配置または指定 | 白の応手 | 保存済みバックエンド | 黒の着手操作から白の応手を保存するまでの観測例 |
| --- | --- | --- | ---: |
| 正常な両版、自動 | d3 → c3 | egaroucid-avx2 | 5.379秒 |
| 正常な両版、Generic強制 | d3 → c3 | egaroucid-generic | 4.963秒 |
| AVX2実行ファイルを破損させた試験用コピー、自動 | d3 → c3 | egaroucid-generic | 5.480秒 |

各経路の資産IDは `sha256:63ae41b31ae50f1eace20584454687ae35c8508737552739c212e28d14dfc579`。表の時間には初回のプロセス準備・資産照合・UI操作・保存が含まれる。

旧Win32自動試験の終了直後チェックで残ったPIDを調査した。初回にWineがゲームの子として立ち上げたデスクトップの `explorer.exe` が継続し、`conhost.exe` は1秒後に終了していた。ゲーム、Pythonワーカー、Genericのプローブ、AVX2・Genericの対局ブリッジは終了した。更新した試験ではWineのデスクトップを識別し、アプリの子プロセスの回収を共有3秒の期限で確認する。 Generic強制、破損AVX2からの自動代替、通常自動選択の3経路で、更新後のソースGUI試験は終了処理まで合格した。通常自動選択の最後の無計装実行は白の応手保存まで5.089秒だった。

通常自動選択のソースGUI反復のうち1回は、他のビルド・対局が同時に動く環境で15秒以内に応手を保存できなかった。この試行の内部状態は特定できていない。同じ期限のまま計時点を入れて再実行すると、GenericのCPUプローブ3.948秒、AVX2ブリッジの初期化1.821秒、book準備を含む総準備6.367秒、準備済みブリッジの検索要求0.013秒、白の着手保存まで6.617秒で完了した。この局面ではCPUプローブが準備の最大の内訳だった。

この節の結果はWindows用ソースをWine上で動かした範囲である。配布ZIPの結果、Windows実機でのDPI・IME・表示、非対応CPUでの実行については[配布ガイド](WINDOWS_DISTRIBUTION.md)を参照。

## 先行候補の配布用ZIP（7ee698a）

製品ソースを `7ee698a42ff8cce38191a7aa0ea30d0416c9dccc` に固定し、公式Windows x64 CPython 3.13.7とPyInstaller 6.22.3をWine 10から実行した。固定コミットの `build-windows.ps1` と `package-windows.ps1` をLinux版PowerShell 7.5.4で実行し、ホスト側でWineのパス表現とファイル名の大文字・小文字を合わせた。PSレシピはMinGW-w64 GCC 14.2.0でEXコアおよびEgaroucidの両版をコンパイルする。Gitの対応ソース、固定pygame-ceの配布ソース、ライセンス、ダンジョン生成パック、フォント、4つのEgaroucid資産、静的リンクされたブリッジを照合した。

AVX2同梱ZIPでは、Generic強制と自動選択AVX2で凍結版から常駐ワーカーを起動した。ソース版・凍結版の自己点検JSONのSHA-256が各構成で一致した。壁付き少数勝利のWDLは最善手1候補で +1、研究の全3候補で +1、0、0。Generic・AVX2間でもバックエンド名を正規化した全出力が一致した。

| 先行候補ZIP | ファイル数 | バイト数 | SHA-256 |
| --- | ---: | ---: | --- |
| `EXRR10-generic-日本語/ReversiEX-windows-x64.zip` | 259 | 95,448,308 | `393059d4051cd2db9d4d6f3c3a98e8f6188ff2f0ab3f1b74feaec9d85a797080` |
| `EXRR10-dual-日本語/ReversiEX-windows-x64.zip` | 261 | 97,263,656 | `c20dc118288940671d6ef10659b386344ae15e77a9ddbeaeed0d89a110e9a035` |

両ZIPで、全ファイルのハッシュ、マニフェスト、対応ソースのコミット、Generic・AVX2 DLLの情報、同梱ライセンスを照合した。両版入りを実際に別フォルダーへ展開してWin32メッセージで操作するデスクトップ7試験は73.821秒で全件成功した。Egaroucid Very HardはD3にC3で応じ、白の着手記録に `egaroucid-avx2` が残った。入力から最初の保存まで0.077秒、白の保存まで6.656秒だった。この時間には起動、着手表示、保存処理も含む。独立したテスト用コピーでは、破損AVX2ブリッジからGenericへ戻り6.502秒で応手を保存した。EXではVery Hard・MasterのAVX2、破損AVX2 DLLからGenericへの切り替えを着手記録で検証した。ほかにダンジョン生成、MiniRacer、起動準備・探索中の解析停止、再起動、子プロセス終了を確認し、解析停止で深さ17の結果を保存した。

Generic単体ZIPも別フォルダーへ展開し、デスクトップ7試験を63.879秒で全件通過した。EX Very HardとMasterはGeneric DLLを使い、Egaroucid Very HardはGenericでD3にC3の応手を5.853秒で保存した。Generic DLLを壊したテスト用コピーでは、Very Hardの保存された白番記録が `ex-python-fallback`、`ex-v3`、`ex-v3-geometry-1` と一致した。解析停止で深さ17の結果を保存した。両セットともWin32によるアプリ終了時に検証対象のワーカー・ブリッジを回収した。Windows物理機での表示倍率、IME、非AVX2 CPUの受入は未検証。

## キャッシュ・停止理由修正後の配布候補（9a3dbfe）

`9a3dbfea10a85554c9f23857f39098213134e1ce` のクリーンなチェックアウトから、上記と同じWindows用ツールチェーン・依存版で2構成を再ビルドした。各ZIPの `package-manifest.json` と同梱 `sources/reversi-ex.zip` のGitコミットがこのSHAと一致した。先行候補から変更された製品コード9ファイルを同梱ソースから読み、DLLのファイル属性によるキャッシュ判定、停止理由の伝搬、保存・表示・CSV出力の変更がGitの各ファイルとバイト単位で一致することも確認した。

| `dist/` 内のZIP | ファイル数 | バイト数 | SHA-256 |
| --- | ---: | ---: | --- |
| `EXRR10-generic-日本語/ReversiEX-windows-x64.zip` | 259 | 95,491,091 | `45f206f2612103875ad5e2ba717f18fc9bd8dea8eb68311631d09bfa6acb293a` |
| `EXRR10-dual-日本語/ReversiEX-windows-x64.zip` | 261 | 97,306,204 | `67e07fbae835088fbca0f2f3c6910c005b027bec99e27bbd05112283c4c5e74a` |

各ZIPを日本語を含む新しいパスに展開し、WineのWin32メッセージで操作した。配布マニフェスト整合1件と、展開したGUIの操作7件は、両版入りで8/8（50.152秒）、Generic単体で8/8（63.022秒）。Egaroucid Very Hardは両版入りで `egaroucid-avx2`、Generic単体で `egaroucid-generic` を棋譜に保存し、黒D3に白C3で応じた。入力から応手保存まで各1.537秒、6.788秒。両版入りの破損テストではEgaroucidとEXがそれぞれGenericへ移り、Generic単体のEX DLL破損時は `ex-python-fallback`、`ex-v3`、`ex-v3-geometry-1` を記録した。ダンジョン、MiniRacer、解析準備中・探索中の停止、再起動と子プロセス回収も通過し、両構成で解析停止後に深さ17を保存した。

追加試験ではWindows版CPythonから各 `ReversiEX.exe` のPyInstallerアーカイブを開き、研究・保存・探索を含む41個の製品モジュールのバイトコードを直接ロードした。同梱Generic DLLを用い、厳密値の再利用、実際のDLL破損からの復旧、推定値の失効、停止直前の深い反復の保持、終局PVとの整合、未証明WDLの停止理由の保存・表示・CSVを確認した。両版入りで6/6（8.384秒）。Generic単体の初回は破損DLL要求の結果が空で1エラー（5/6、3.502秒）。同条件の無計装再実行は6/6（8.258秒）だった。

Genericの破損・復旧を計時して同じ設定で5回繰り返した。ワーカーの準備は2.113～2.888秒（製品の起動期限3秒）、破損時のPython探索は2.4秒の予算で深さ4の完成反復を返し、復旧後はNative Genericで深さ2を5回とも完了した。初回に空の結果が返った要求の終了ステータスは記録されておらず、起動期限やホストの同時負荷との因果関係は未確定である。物理Windowsの実DPI・IME、非AVX2 CPU上での起動は未検証。[実機確認手順](WINDOWS_DISTRIBUTION.md#exrr10-での確認)
