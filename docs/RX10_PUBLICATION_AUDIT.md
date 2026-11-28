# Version 1.0.0 公開前監査

対象は `yutokure/reversi-ex`。RX10 着手時の `main` は `9516028b260bc2bd2e9f78534066fa20b309b612`。以下はその時点の GitHub と履歴、および RX10 の配布レシピの独立監査記録。最終配布物と公開後の確認は末尾に示す。

## 履歴と GitHub

| 確認対象 | 結果 |
| --- | --- |
| Git の全参照 | ブランチ4本、PRのhead参照3本、タグ0本。重複を除く167コミットと820 blobを調べた。 |
| 認証情報 | Gitleaks 8.24.3 の182件は、固定版の公開 Yu Roguelike から取り込んだ JavaScript の識別子とすべて照合できた。追加の検索でも Git 内に秘密鍵ファイル、URLに埋め込まれた認証情報、非公開ネットワーク上の参照先は見つからなかった。 |
| メールアドレスとローカルパス | Git の著者・コミッター名とアドレスの組み合わせ4件は、いずれも同じオーナーが管理する公開リポジトリの履歴にも存在した。古い Windows ビルド例には端末のアカウント名を含むパスが1種類残っていた。アカウント名は公開済みのコミット情報に含まれるものと照合できた。現行の手順はリポジトリを起点とする例に差し替えた。 |
| Issue と PR | Issue #4〜#14、PR #1〜#3の本文を確認した。コメント、レビュー提出、レビューのスレッドは0件。本文に認証情報、個人用メールアドレス、非公開添付、利用者のローカルパスは見つからなかった。 |
| GitHub Actions | 既存の21実行はすべて失敗で、ジョブの実行ステップと成果物は0件。実行単位のログは空で、ジョブ単位のログは取得先が存在しなかった。 |
| 設定と公開状態 | Private。既存リリース、ホームページURL、トピックはなく、Wiki、Pages、Discussions は無効。Projects が有効であることは確認できた。連携先では Projects の内容、詳細な保護規則と管理設定の取得が制限されていた。 |

照合に使った公開履歴。[Japanese Writing Toolkit v1.0.0](https://github.com/yutokure/japanese-writing-toolkit/tree/v1.0.0)・[Yu Roguelike](https://github.com/yutokure/yu-roguelike)・[Gitleaks 8.24.3](https://github.com/gitleaks/gitleaks/releases/tag/v8.24.3)

## 配布物の出典と許諾

| 同梱物 | 根拠と配布時の確認 |
| --- | --- |
| リバーシEX本体と EX コア | ルートの MIT ライセンスを同梱する。着手音・反転音はアプリが生成する。 |
| Egaroucid | 公式 `console_v7.8.2`（`0c1b84ef12829b68b6d178deb35e2630e7ab5a18`）は GPL-3.0-or-later。別プロセスで実行するブリッジ、実際に適用した変更、エンジンと Console のソース、ビルドレシピ、GPL 本文を配布物に収録する。ブリッジのソースが参照する上流ヘッダーは収録範囲に含まれる。公式 Console の標準評価、定石帳、ハッシュの4資産は、固定版と資産ロックの SHA-256 が一致した。[固定版の配布設定](https://github.com/Nyanyan/Egaroucid/blob/0c1b84ef12829b68b6d178deb35e2630e7ab5a18/src/tools/release_script/format_files/0_common_files/tasks.txt) |
| Yu Roguelike | 固定版 `465c38e74a9cd9450c31bc2f9a09e75082e7ff6f` の MIT 本文と収録分が一致した。`tools/build-generation-pack.cjs --check` で生成パックを固定版に照合した。[固定版の許諾文](https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/LICENCE) |
| BIZ UDPGothic | v1.051 の Regular と OFL 本文の SHA-256 を資産ロックと照合した。[固定版の許諾文](https://github.com/googlefonts/morisawa-biz-ud-gothic/blob/18934af56b9c003ca58c54bffbf226848cb11032/OFL.txt) |
| CPython 3.13.7 と Microsoft ランタイム | 公式 Windows 版の `tools/LICENSE.txt` を同梱する。`Additional Conditions for this Windows binary build` は、Microsoft の通知の保持、商標・プラットフォーム・用途の制限、および利用者と再配布者の同意を定める。`vcruntime140.dll` と `vcruntime140_1.dll` は同じ CPython 配布元のファイルを無改変で使い、配布ページと同梱 README に Microsoft コードに限った条件を示す。[CPython Windows 版の許諾文](https://www.nuget.org/packages/python/3.13.7/License)・[Microsoft の配布資料](https://learn.microsoft.com/en-us/cpp/windows/redistributing-visual-cpp-files?view=msvc-170#redistributable-files-and-licensing) |
| pygame-ce 2.5.8 | LGPL 本文と同版のソースを収録する。Windows wheel に含まれる SDL、FreeType、画像・音声ライブラリ、PortMidi はランタイム通知で照合した。[公式ソース](https://pypi.org/project/pygame-ce/2.5.8/#files)・[ランタイム通知](WINDOWS_RUNTIME_NOTICES.txt) |
| MiniRacer 0.14.1 | Windows wheel の `mini_racer.dll` と `icudtl.dat` が同梱対象。MiniRacer の許諾と著者表示、V8・ICU と関連ライブラリの通知を収録する。ICU の連絡先表記は上流で公開されている。[MiniRacer 固定版](https://github.com/bpcreech/PyMiniRacer/tree/v0.14.1)・[ICU の許諾文](https://github.com/unicode-org/icu/blob/main/LICENSE) |
| PyInstaller 6.22.3 | 公式 wheel のブートローダーを通常のビルドオプションで使用する。同梱する `COPYING.txt` に、結合した実行ファイルの配布を認めるブートローダー例外と Apache-2.0 の実行時フックの規定がある。[公式のライセンス説明](https://pyinstaller.org/en/v6.22.3/license.html) |
| Japanese Writing Toolkit v1.0.0 | タグは `3a8e0c3dbcbbd4d0fabb7795548194dff139cb6b`。スキル、MIT 本文、第三者通知、上流ロックを固定版と比較した。yomiyasu の Unicode License V3、取り込んだ資料の著作権表示も保持した。Windows の実行ファイルと同梱するアプリソース ZIP の対象外に設定した。[導入記録](../tools/japanese-writing-toolkit/README.md) |

`pip-audit` が返した固定依存8件に該当する既知の脆弱性は0件。これは PyPI パッケージの照合結果であり、CPython、SDL、V8 などの組み込み C/C++ バイナリやビルド用 setuptools はこの件数に含まれない。

## 最終配布前の確認

Generic と AVX2 の候補ブリッジに収録された上流ソースパスは、いずれも再ビルド用に定めた `egaroucid-upstream/src` だった。候補の実行ファイルから過去のビルド端末のパスは見つからなかった。

G08 の最終判定には、正式な `main` から作った通常版と Generic 版を展開する。上記の許諾文・対応ソース・Microsoft の通知・実行ファイルの有無を確認し、元のコミット、ZIP と同梱ファイルの SHA-256 をマニフェストと照合する。実行確認と公開後の取得は G11 と G14 で判定する。
