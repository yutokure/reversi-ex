# リバーシEX Windows x64 配布手順

Version 1.0.0の開発・配布担当者向けの手順です。遊び方と起動方法は [Windows配布版のREADME](WINDOWS_README.md) を参照してください。

通常版 `ReversiEX-v1.0.0-windows-x64.zip` は、CPUとOSの対応状況に合わせてEXとEgaroucidのGenericまたはAVX2を選択します。互換性を確認する際は、Generic単体版 `ReversiEX-v1.0.0-windows-x64-generic.zip` を使うか、通常版を起動するPowerShellで `REVERSI_EX_FORCE_GENERIC=1` を設定します。

## 依存ライブラリと資産

| 内容 | 出典と配布上の扱い |
| --- | --- |
| リバーシEX、合成の着手音・反転音 | アプリはMIT。音は `src/reversi_ex/presentation/audio.py` から実行時に生成する。 |
| Yu Roguelikeダンジョン生成 | 原作 `465c38e74a9cd9450c31bc2f9a09e75082e7ff6f` のMIT。ビルド時にNodeで生成パックと候補登録を照合し、実行時は内蔵V8がJavaScriptを処理する。 |
| Egaroucid | 固定版 `console_v7.8.2`、`0c1b84ef12829b68b6d178deb35e2630e7ab5a18`。upstreamのREADMEとライセンスに従い、ブリッジとエンジンはGPL-3.0-or-later。 |
| Egaroucidの標準資産 | 固定版のConsole配布に含まれる標準 `book.egbk3`、`eval.egev2`、`eval_move_ordering_end.egev`、`hash25.eghs`。固定版の配布設定と公式説明から、この4点を同版の公式配布物として扱う。個別の追加条件は固定版で見つからなかった。 |
| BIZ UDPGothic | Morisawaのv1.051、OFL-1.1。同梱するRegularとOFL本文はフォントの資産ロックで照合する。 |
| CPython、Pygame、V8 | CPython 3.13.7、pygame-ce 2.5.8とSDL、MiniRacer 0.14.1とV8 14.4.258.23およびICU。PyInstaller 6.22.3のブートローダーを使用。通知は `licenses/` に収録。Windows付属のUCRTを利用し、CPython配布に付属するVCランタイム2点を同梱する。 |

Egaroucid資産の相対パスとSHA-256は `_internal/native/egaroucid_bridge/asset-lock.json` にあります。同梱対象は固定の4点です。外部book、定石名表、XOT、公式GUI画像、参照Console exeは配布対象外です。EgaroucidのFAQ、固定リリース、Consoleの配布設定を確認しました。[固定版READMEとLICENSE](https://github.com/Nyanyan/Egaroucid/tree/0c1b84ef12829b68b6d178deb35e2630e7ab5a18) [固定リリース](https://github.com/Nyanyan/Egaroucid/releases/tag/console_v7.8.2) [固定版のConsole配布設定](https://github.com/Nyanyan/Egaroucid/blob/0c1b84ef12829b68b6d178deb35e2630e7ab5a18/src/tools/release_script/format_files/0_common_files/tasks.txt) [公式Consoleの構成](https://www.egaroucid.nyanyan.dev/ja/console/)

[Yu RoguelikeのMIT本文](https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/LICENCE) [BIZ UDPGothicのOFL本文](https://github.com/googlefonts/morisawa-biz-ud-gothic/blob/18934af56b9c003ca58c54bffbf226848cb11032/OFL.txt) [CPython 3.13.7](https://www.python.org/downloads/release/python-3137/) [pygame-ce 2.5.8](https://github.com/pygame-community/pygame-ce/releases/tag/2.5.8) [PyMiniRacer 0.14.1](https://github.com/bpcreech/PyMiniRacer/tree/v0.14.1) [PyInstaller 6.22.3](https://github.com/pyinstaller/pyinstaller/tree/v6.22.3)

Windows用CPythonに含まれるMicrosoft Distributable Codeを利用または再配布する場合は、同梱の `licenses/CPython.txt` にある「Additional Conditions for this Windows binary build」への同意が必要です。条件の適用範囲は同節に記載されたMicrosoftのコードです。ZIPを再配布する際も利用者への案内とライセンス本文を添付します。

## 対応ソース

同じZIPに `sources/reversi-ex.zip`（アプリをビルドしたGitコミット。開発時に使う日本語執筆Toolkitのディレクトリを除く）、`sources/egaroucid-upstream.zip`（固定版のエンジンとConsoleソース、README、GPL本文）、`sources/bridge/`（ビルドしたブリッジソースと適用後のヘッダー、ビルドレシピ、ビルドマニフェスト）、`sources/packaging/`（実行した配布レシピ）、`sources/pygame_ce-2.5.8.tar.gz`（LGPL対応ソース）を収録します。Egaroucidの変更点は制御スレッドで共有する `global_searching` のアトミック化と別プロセス用ブリッジです。評価と定石帳などの固定入力は配布の `_internal/native/egaroucid_bridge/build/resources` にあります。

配布物だけからブリッジを再コンパイルするには、`sources/egaroucid-upstream.zip` を `sources/upstream` に展開し、`sources/bridge` で下記を実行します。GCCの版、フラグ、対応するソースとバイナリのハッシュは `build-manifest.json` に記録されています。AVX2への再ビルドは `variants.avx2.flags` とAVX2用の出力名を使います。

```powershell
$build = Get-Content -Raw ./build-manifest.json | ConvertFrom-Json
$flags = $build.variants.generic.flags ?? $build.flags
$source = (Resolve-Path ../upstream/src).Path.Replace('\', '/')
$map = "-ffile-prefix-map=$source=$($build.upstream_source_prefix)"
$env:SOURCE_DATE_EPOCH = $build.source_date_epoch
g++ @flags $map -I build/upstream-src -I $source bridge.cpp -o build/egaroucid-bridge-generic.exe
```

`-ffile-prefix-map` は、`console/lib/json.hpp` のアサーションに含まれるパスを `egaroucid-upstream/src` で始まる表記に揃えます。旧候補の再現手順は、その候補に同梱したレシピを参照してください。

## 作成手順

ビルド用のWindows x64にPowerShell 7、CPython 3.13.7、Git、Node.js、MinGW-w64 GCCを用意します。作成済みの `.venv` に `requirements-windows.lock` を導入します。ビルド入力として、[PyPIのpygame-ce 2.5.8公式ソース](https://pypi.org/project/pygame-ce/2.5.8/#files) の `pygame_ce-2.5.8.tar.gz` を `build/dependencies/` に置きます。期待SHA-256は `3c8e69088ead310037972c391306ea58e74d7296b35d1890067749235fd554ba` です。

最初に、リポジトリのルートから固定版の参照ソースを取得します。取得済みの場合は各checkoutの `HEAD` が以下と一致することを確認してください。

```powershell
$refs = Join-Path (Get-Location).Path 'build/references'
$native = Join-Path $refs 'egaroucid'
$generation = Join-Path $refs 'yu-roguelike'
New-Item -ItemType Directory -Force -Path $refs | Out-Null
git clone https://github.com/Nyanyan/Egaroucid.git $native
git -C $native checkout --detach 0c1b84ef12829b68b6d178deb35e2630e7ab5a18
git clone https://github.com/yutokure/yu-roguelike.git $generation
git -C $generation checkout --detach 465c38e74a9cd9450c31bc2f9a09e75082e7ff6f
```

配布するコミットをクリーンな作業ツリーにチェックアウトし、ブリッジと2種類の配布物を作ります。正式配布では、マージ後の `main` のコミットを指定します。作り直す場合は `-OutputDirectory` に未作成のパスを指定します。

```powershell
$commit = git rev-parse HEAD
& ./native/egaroucid_bridge/build.ps1 -UpstreamRoot $native
& ./tools/build-windows.ps1 -UpstreamRoot $native -GenerationRoot $generation -SourceCommit $commit `
    -OutputDirectory 'dist/Windows-日本語-auto' -IncludeAvx2
& ./tools/build-windows.ps1 -UpstreamRoot $native -GenerationRoot $generation -SourceCommit $commit `
    -OutputDirectory 'dist/Windows-日本語-generic'
```

各出力先には `ReversiEX/`、その構成のZIPとローカル検証用の `SHA256SUMS.txt` ができます。`ReversiEX/package-manifest.json` には製品バージョン、アプリと上流のコミット、同梱したバイナリ、ZIP内の各ファイルのSHA-256を記録します。出力とビルド作業域はGitの追跡対象外です。

EXAI以降のソースでは、ビルド時に展開したソースと凍結したexeでEXの探索ワーカーを起動します。壁付き7×9の少数勝利局面を使い、対局の最善手と解析の全候補が黒視点の実石差−4を確定することを検査します。EXの版、全6プロファイルの指紋と探索結果が一致した場合に限り、配布マニフェストの `ex_verification` に結果を記録してZIPを作成します。

GitHub Actionsの `Windows candidate` は、対象ファイルを変更するPRのコミット、または手動実行で指定したコミットから候補を作ります。両構成のZIPと展開版がテストを通過すると、成果物 `ReversiEX-windows-x64-release-files` に2種類のZIPと公開用の `SHA256SUMS.txt` が揃います。手元で公開用ハッシュを作る場合も、2種類のZIPだけをファイル名付きで記録します。正式版は両ZIPの `app_commit` をタグが指す `main` のコミットと照合します。

## Windowsでの確認

日本語入りのフォルダーに置いた実行ファイルを指定します。テストは実行先のプロセスだけにWindows標準ディレクトリのPATHと一時 `LOCALAPPDATA` を設定します。Pythonのテストランナーはビルド用PC側のハーネスです。このsmokeをPython未導入PCでも行う場合は、ZIPを展開し通常対局、両エンジンの6難易度、研究解析の停止、旧盤面・標準棋譜の入出力、日本語入力、ダンジョン生成、子プロセス終了を実画面で確認します。

```powershell
$env:PYTHONPATH = 'src'
$env:REVERSI_EX_WINDOWS_COMMIT = git rev-parse HEAD
$env:REVERSI_EX_WINDOWS_PACKAGE = (Resolve-Path 'dist/Windows-日本語-auto').Path
$zip = Get-ChildItem -LiteralPath $env:REVERSI_EX_WINDOWS_PACKAGE -File -Filter '*.zip'
$extract = Join-Path $env:TEMP ('配布検証-' + [guid]::NewGuid())
Expand-Archive -LiteralPath $zip.FullName -DestinationPath $extract
$env:REVERSI_EX_SMOKE = Join-Path $extract 'ReversiEX/ReversiEX.exe'
$env:REVERSI_EX_SMOKE_GAME = '1'
$env:REVERSI_EX_SMOKE_GENERATION = '1'
& ./.venv/Scripts/python.exe -B -m unittest discover -s tests -p 'test_runtime_windows.py' -v
```

ソースのsmokeは `REVERSI_EX_SMOKE=source` で別に実行できます。Generic強制のsmokeでは `REVERSI_EX_FORCE_GENERIC=1` を設定し、終了後に削除します。

## RX09の配布候補

実機確認用の候補は `dist/RX09-10f4f09/ReversiEX-windows-x64.zip` です。アプリコミットは `10f4f0943e4fc1f4c865910fe2c4636760b0de37`、ZIPのSHA-256は `8001445cd2d6303d9074ab77f953f4174c6d73df98fc8ba85d81470b9bd3d894` です。

## EXAIの配布候補

Windows x64 Generic候補を `dedec04f0374ecc9058739772b4ce5bc63c851fe` から作成しました。Debian 13上で公式のWindows AMD64 CPython 3.13.7をWine 10で起動し、PyInstaller 6.22.3で凍結しました。Egaroucid GenericはMinGW-w64 GCC 14.2でクロスコンパイルし、固定資産を照合しました。PowerShell 7.5.4でZIPを作成し、フォルダーとZIPの全ファイルをマニフェストに照合しました。

| ファイル | SHA-256 |
| --- | --- |
| `dist/EXAI-dedec04-Wine-日本語/ReversiEX-windows-x64.zip`（94,382,958 bytes） | `14c921b19fc876dbd040503786556879defced5e8dd3091a06030fea9a4f03fb` |
| 同フォルダー内の `ReversiEX/ReversiEX.exe` | `1046945edc76df077d7bf7d170d9ae2dcacdb09b8d2d1268d5a21c502d955a62` |

Wine上のソース版と凍結版で、EX `ex-v3` のプロファイル版2、全6難易度の指紋、壁付き7×9の少数勝利局面の結果が一致しました。対局は合法3手から1手を、解析は合法3手すべてを返し、両方が黒視点の実石差−4を確定しました。日本語の配置先から起動し、通常対局ではEX Normalが黒のD3にC5と応手しました。ダンジョン生成と保存も確認しました。Egaroucid Genericブリッジ単体はWine上で資産読み込みと初期化を終えました。WineのEgaroucid対局では応手の観測が制限時間を超えました。Windows実機とAVX2版は未確認です。GitHub Actionsの候補ビルドはWindowsランナー割当て前に終了しました。[Actions実行結果](https://github.com/yutokure/reversi-ex/actions/runs/45179094048)

## RX08の実行記録

Windows 11 x64（ビルド26300）、AMD Ryzen Z1 Extreme、GCC 14.2.0で確認しました。下記の出力は作業中の候補です。最終統合コミットの作成後は、上記の手順で作り直してハッシュを採取します。

| アプリのコミット | 作成先 | 出力 | SHA-256 |
| --- | --- | --- | --- |
| `e92ee67b13784beecbfdc2a622ef8d3f531801ec` | `dist/RX08-日本語-generic` | `ReversiEX-windows-x64.zip`（93,880,161 bytes） | `e2a1b8d7b40fa0b9440fcee9ad86024d2dcbdd1e06de9f0f545439d42363cf8b` |
| 同上 | 同上 | `ReversiEX/ReversiEX.exe` | `6ab9faee1c30bd08ed0f88b6c89965d9c0943f39a8255ed389d294a095b611a8` |
| `efbe03f31c9ba4f3b92787763181e011316cca55` | `dist/RX08-日本語-dual` | `ReversiEX-windows-x64.zip`（94,817,556 bytes） | `eef801b6dc913f9e4cb475a7da4bc6e5e973171b17c25109b19a405bf5d89bdc` |
| 同上 | 同上 | `ReversiEX/ReversiEX.exe` | `96bde6a4558400f4dd9af5a935daf7a965441dabf9e42323c410cddfcf6a09e6` |
| 同上 | 同上 | `ReversiEX/package-manifest.json` | `acf8703d4e401e3107eb1242bf7a4216d094b736fbfe5deea6aabc17a4bc239c` |
| 同上 | 同上 | `egaroucid-bridge-generic.exe` | `da285906d4aba4544c8817db473abf342f9e4fe1592383f735675ba68f41218c` |
| 同上 | 同上 | `egaroucid-bridge-avx2.exe` | `c6d377f5e54b97b00c426866545f795c066a70a5e6c73a7196984b3dbd360d82` |

- **実機・凍結版**。日本語の配置先と作業先、Windows標準ディレクトリだけのPATHで、Generic単体と両版入りZIPからの展開の各7テストに成功しました。黒の `d3` にEX Normalは `c5`、Egaroucid Very Hardは `c3` と応手しました。両版入りではAVX2の起動を検出し、Generic強制ではGenericで同じ応手を確認しました。研究のMASTER解析を停止し、再開した別の子プロセスがウィンドウ終了時に消えることを確認しました。通常画面のダンジョン生成と、埋込みV8の固定6ケースを実行しました。固定ケース出力のJSON SHA-256は `0e109238ed32f6b8e42a1de49970e8faf861e0d797a7e266235b6b54a9beaa10` です。
- **実機・ソース起動**。同Windowsで6テストが成功し、配布ハッシュ照合の1件は対象外でした。ソース版の先行実行ではダンジョン作成後の保存が期限内に観測できない事象が1回あり、再実行で成功しました。原因は特定していません。
- **対応ソースと回帰**。両版入りから取り出したソースをGCC 14.2.0で再コンパイルし、上記のパス置換を使ってGenericとAVX2の両方が出荷候補のSHA-256と一致しました。ネイティブブリッジ12件、アダプター17件、演出・音7件、フォント4件が成功しました。
- **模擬**。非AVX2の選択・起動拒否はCPU判定を置換したテストで検証しました。音の発火時刻・ミュートはmixerを置換したテストで検証しました。
- **未確認**。Python未導入の別Windows、非AVX2実機、ネットワーク切断状態での実行、実機での音の聴取は未確認です。手元のWindowsはPython導入済みです。Windows Sandboxの実行ファイル、Hyper-Vの管理コマンドとサービス、VirtualBox・VMware・QEMUの実行コマンドを調べましたが、利用できる別Windowsは見つかりませんでした。OS設定、インストール済み環境、利用者データは変更していません。

## 次世代UI・EXの実機確認

Windows候補には汎用EX DLLと学習済み評価を同梱する。ビルドはソースと凍結版の両方で、壁付き7×9の少数勝利局面を常駐ワーカーから実行し、既定v3の合法手と確定石差、実験版の資産ID、対局用のネイティブと研究用のPythonバックエンドを照合する。配布マニフェストにDLLとソースのSHA-256を記録する。

Windows x64 Generic候補は `3467d74a696e59eb273335dde1005c8a7b36e77e` から作成した。Windows用CPython 3.13.7、PyInstaller 6.22.3、MinGW-w64、Wine 10を使用した。Linuxホストではパス変換とファイル名の大文字小文字の正規化を行い、配布用PowerShellスクリプトで最終ZIPを生成した。

| 成果物 | SHA-256 |
| --- | --- |
| `dist/次世代-日本語/ReversiEX-windows-x64.zip`（94,172,584 bytes） | `0bb68b0b402c47e88ed59a5de5a7e7e6649c782cb408ab13a0ce0fa472c073c5` |
| `ReversiEX/ReversiEX.exe` | `582f9c695370c432a698e8f7f504747c2fadf18a7fa3598f102bd8c04e84ab24` |
| `ReversiEX/package-manifest.json` | `23a5957d66fb2bc05b14c3c37e1b3d381a4ea78d0bf0ec7820e876cce1e09f29` |

ZIP、展開先、対応ソース、全258ファイルのマニフェストを照合した。Wine上の日本語パスで凍結版を起動し、EX NormalのD3へのC5応手と保存、ダンジョン生成・保存、MiniRacerのマウス操作、6生成ケースのダイジェスト、作業中の終了と再起動を確認した。Egaroucid Very Hardは一括試験で応手待ちが時間切れになった。個別再試行では設定のクリックに250ms間隔を置き、Lv18・定石帳有効・2,400msを保存した。黒D3への白C3の応手、棋譜保存、Generic子プロセス終了を確認した。初回着手の保存から白の応手確認まではWine上の準備を含め7.356秒だった。

1. ZIPを日本語名のフォルダーへ展開して `ReversiEX.exe` を起動する。ホームで「通常8×8を始める」を選び、黒で1手打って白の応手、保存、再起動後の復帰を確認する。
2. 新規対局でVery HardかMasterを選び「EX v5 実験版」を適用する。Masterの3・6・10秒切替、壁付き少数勝利またはリバーでの対局、標準8×8で独立して選べるEgaroucidと解析用EXを確認する。
3. 対局の棋譜を研究へ開き、候補順位、PVの前後操作、全局解析の停止、グラフでの局面選択を確認する。英語150%でも設定・盤面作成・ライブラリを操作し、最大64×64の試遊から原稿に戻る。
4. EXが思考中の状態で閉じ、子プロセスが終了することを確認する。

候補配布ジョブはステップ記録がない状態で失敗した。Windows実機の実行・操作結果は未検証。 [候補Actions](https://github.com/yutokure/reversi-ex/actions/runs/45410969845)

## EXR07 配布候補と実機確認

EX v6のGeneric単体・AVX2同梱の候補は、`265e554ffe394da68fbc49eb7b06acbef114757e` から、Windows x64用CPython 3.13.7とPyInstaller 6.22.3をWine 10で実行して作成した。MinGWでビルドしたGeneric DLLは両方に入り、対応OS・CPUでのみ同梱AVX2 DLLを選ぶ。配布の `package-manifest.json` にはコンパイルしたソース、各DLL、評価資産と実行照合を記録する。ビルドの自己点検はソース・凍結版から実際のワーカーを起動して、壁付き7×9の少数勝利で固定深さの最善手と全候補、確定石差を照合する。両構成でソースと凍結版の報告が一致し、GenericとAVX2の評価・候補も一致した。

| ローカルの候補ZIP | ファイル数 | サイズ | SHA-256 |
| --- | ---: | ---: | --- |
| `dist/EXR07-265e554-Generic-日本語/ReversiEX-windows-x64.zip` | 258 | 94,994,088 bytes | `31e924ef5cbd1720643edfab750961455d2a9490fe472058d3ef935b39827614` |
| `dist/EXR07-265e554-AVX2-日本語/ReversiEX-windows-x64.zip` | 260 | 96,945,743 bytes | `63ed38638ebd20b98f0951eef2b4d40ccedf1304481c79766bbaf81cfae2bff7` |

Wine上のWindows用Pythonで、同梱したGeneric／AVX2 DLLは各14件成功。AVX2同梱の凍結版は実画面8件に成功し、Very HardとMasterの着手記録で `ex-native-avx2-v2` を確認した。Generic単体ではEX Normal／Very Hard／Master、Egaroucid Very Hardの応手を確認し、Very HardとMasterの記録は `ex-native-generic-v2` だった。両版入りの画面でダンジョン生成、研究の準備中・探索中の停止と再開、終了時の子回収を確認した。停止後に深さ16の完了結果が残った。

Wineで旧版の初回Egaroucid対局を計測し、二つの遅延を観測した。既定の音量ではホストの音声初期化が着手保存前に約8秒を占め、同じ遅延はEX Normalにも出た。一時設定で音量0にすると黒の保存0.065秒、ブリッジ起動0.090秒、探索側の起動観測5.936秒、白の応手保存6.069秒だった。Egaroucidの初期化は着手後の探索と別に計測した。AVX2能力照会の子プロセスは別途0.49〜5.04秒かかり、対応CPUでも1秒の監視でGenericへ切り替わる場合があった。

最終の凍結版では既定音量で黒着手を8.167秒、Egaroucid Genericの応手を12.770秒で保存した。Generic単体の一時ミュート環境では0.242秒と4.926秒。直接起動では最終同梱のEgaroucid Generic・AVX2の双方が初期化し、Normal Lv6・Very Hardで応手した。Wineの実画面では一時ミュート環境で再試行してもEgaroucidはGenericへ切り替わり、AVX2自動選択のアサーションは失敗した。EXは同じ試行でAVX2を使ってVery Hard・Masterの着手を保存した。別にWindowsのCPU照会を非対応と模擬し、同じ配布のGeneric DLLだけがロードされ、AVX2指定がロード前に拒否されることを確認した。

GitHubのWindows候補ジョブは実行ステップが記録されず失敗した。Windows実機、AVX2非対応実機、OS実DPIは今回未検証。 [Windows候補ジョブ](https://github.com/yutokure/reversi-ex/actions/runs/45510664081)

1. ZIPを日本語を含むフォルダーへ展開する。AVX2対応PCでは両版入り、非対応PCでは両版入りで自動切替を確認する。Generic単体でも起動する。
2. 任意のPowerShellから `Start-Process -FilePath .\ReversiEX.exe -ArgumentList '--verify-ex ex-check.json' -Wait` で自己点検を行う。 `ex-check.json` の `native_midgame.backend` がAVX2対応なら `ex-native-avx2-v2`、Genericなら `ex-native-generic-v2` であることを確認する。両版入りのGeneric経路は `$env:REVERSI_EX_FORCE_GENERIC = '1'` でも確認し、確認後に `Remove-Item Env:REVERSI_EX_FORCE_GENERIC` を実行する。
3. Very Hard・Masterの対局で応手と保存・再開を確認する。Masterの3・6・10秒を切り替え、壁付き少数勝利も試す。研究では対局と独立にエンジンを切り替え、全候補、全局解析の停止・再開、PV、評価グラフを操作する。
4. Egaroucidで新規起動直後の応手と保存、準備中／探索中の停止、再試行を確認する。同じ条件で再要求し、初回と再要求の総応答を分けて記録する。ゲームを閉じて子プロセスの終了を確認する。
5. OS表示倍率100%と150%以上、800×500と広い画面で、日英の最大文字、キーボード、マウス、IMEを確認する。64×64の編集・試遊復帰、研究分岐と棋譜の削除確認、EXP台帳を操作する。

## EXRR10 での確認

候補ジョブはGeneric単体と両版入りを作成する。各ZIPを日本語パスに展開し、対局の白の応手、保存、終了時の子プロセス回収を検査する。EgaroucidについてはGenericブリッジでCPU・OSの利用可能な命令を照会し、白の着手記録の `search.backend` と照合する。AVX2が利用可能なランナーではテスト専用コピーのAVX2ブリッジとEX DLLを壊し、両エンジンの同じGUI経路でGenericの応手を確認する。Generic単体のコピーではEX DLL破損時にPython版の実バックエンド・版・資産IDを検査する。アプリの自己点検には壁付き少数勝利での明示WDLを追加した。対局は勝ちを証明した1候補、研究は勝ち1・引き分け2の全3候補を確認する。

Linux x86-64で `a574304` のネイティブソースをGenericと `-mavx2` の2通りでビルドし、各共有ライブラリを製品の `--verify-ex` からロードした。CPU種別を含むバックエンド表示を正規化するとJSONがバイト単位で一致した。追加の独立解照合は `tools/verify-exrr-endgame.py --boards 32 --seed 715493` で行い、両ビルドとも64局面の256要求、320候補PVが一致した。内訳に強制パス18局面、終局6局面、引き分け4局面、同率最善7局面を含む。Windows版の結果は候補ジョブ、実DPIとIMEは実機で確認する。

実機ではZIPのSHA-256、`package-manifest.json` の `app_commit`、CPU、Windows版、解像度と表示倍率を記録する。次の手順は1台につき新しい一時保存先で実行できる。PowerShellセッションで `$env:LOCALAPPDATA = Join-Path $env:TEMP ([guid]::NewGuid().ToString())` を設定し、展開したフォルダーから起動する。

1. 標準8×8で白をEgaroucidにし、黒を1手打つ。応手後に保存する。PowerShellで次を実行して白の実バックエンドを読む。対応機の両版入りは `egaroucid-avx2`、Generic単体・Generic強制は `egaroucid-generic` となる。EgaroucidのAVX2版はOSのAVX2対応に加えBMI・BMI2・POPCNTなどを必要とする。

   ```powershell
   $match = Get-Content -Raw -Encoding utf8 (Join-Path $env:LOCALAPPDATA 'ReversiEX/match.json') | ConvertFrom-Json
   $match.events | Where-Object { $_.type -eq 'move' -and $_.color -eq 'white' } | Select-Object -Last 1 -ExpandProperty search
   ```

2. Windowsの「ディスプレイ」で100%、125%、150%、200%を順に選ぶ。各倍率で起動し直し、盤面の角と中央をクリックして表示位置と入力位置を照合する。800×500、最大化、元のサイズへの復帰を試す。異なる倍率のモニターがあれば、起動中にウィンドウを移動してもう一度照合する。
3. 英語と日本語の最大文字で、設定、研究の候補選択・PV、注釈、IMEの変換確定、ダイアログを閉じた後のTab・Enterを試す。「分岐・注釈」の削除済み分岐を子孫ごと復元し、ライブラリの削除済み棋譜も復元する。研究を保存し直して注釈・解析を確認する。対局の再開時にEXPが1回分であることを確認する。
4. 各試行で初回／再要求の所要時間、実バックエンド、ウィンドウサイズと不一致箇所を記録する。終了後に一時保存先用のPowerShellを閉じ、表示倍率を戻す。Windowsホスト上のCI、Wine、Windows実機での表示・IME確認はそれぞれ別の結果として扱う。

### EXF 最終候補を手元のWindowsで確認する

1. ZIP全体を新しい日本語名のフォルダーに展開し、`package-manifest.json` の `app_commit` を控える。初回起動後、標準8×8でEX Very Hard、その後Masterの3・6・10秒で白の応手と棋譜を確認する。「準備中」と着手までの時間を分けて記録する。
2. 対局をEgaroucid Normal、研究をEXに設定する。保存して再起動し、対局を再開する。研究の全候補・PV・WDL・実石差を切り替え、全局解析を途中停止して完了分を確認する。棋譜の白の `search` には実行バックエンド、探索版、予備手だった場合は `preliminary` が残る。
3. 壁付き少数勝利と密64×64で着手・反転・スクロールを試す。設定を100%、125%、150%、200%に変え、ウィンドウのリサイズ、最大化、日英最大文字、クリック位置、IMEの変換・確定、ダイアログからのフォーカス復帰を確認する。
4. ダンジョンを生成し、盤面編集・試遊・元原稿への復帰を確認する。研究分岐を子孫ごと、棋譜をライブラリから削除・復元する。保存・再開後も注釈と解析結果を読め、EXPが重複加算されないことを確認する。
5. 一時保存先を使った試験対局でEX探索ワーカーのみをタスクマネージャーから終了する。エラーが出たら「EXで再試行」を押して合法手で進める。次の対局または明示的に現局面を再解析したときの実バックエンドを記録する。アプリ終了後に子プロセスが残っていないことを確認する。

Windowsの版・CPU・表示倍率、どのZIPを使ったか、問題が起きた局面と手順が実機受入の記録になる。
