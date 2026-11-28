リバーシEXの初回正式版です。Windowsで、いつもの8×8のほか、四隅に壁がある盤面や石が少ない側が勝つルールを選べます。リバーでは固定の64×32盤面の中央8行を使い、ダンジョンでは対局開始時に地形を生成します。

AIとの対戦、1台のPCでの2人対戦、AI同士の観戦から選んで遊べます。サンドボックスでは石や壁を置いた盤面を試遊できます。棋譜で気になる一手を見つけたら、研究で候補手と読み筋（PV）を調べてみてください。別の手順は分岐として保存できます。

## ダウンロードと起動

Windows版に含まれるMicrosoft Distributable Codeをダウンロード、使用、再配布する方は、CPython 3.13.7 Windows版の `LICENSE.txt` にある「Additional Conditions for this Windows binary build」に同意してください。配布ZIPには同じ本文を `licenses/CPython.txt` として収録しています。この条件の対象はMicrosoft Distributable Codeです。 [CPython 3.13.7 Windows版のライセンス](https://www.nuget.org/packages/python/3.13.7/License)

Downloading, using, or redistributing the Microsoft Distributable Code in the Windows ZIPs requires agreement to “Additional Conditions for this Windows binary build” in CPython 3.13.7's Windows license. The ZIP includes the text in `licenses/CPython.txt`. These conditions apply to the Microsoft Distributable Code. [CPython 3.13.7 Windows license](https://www.nuget.org/packages/python/3.13.7/License)

下の **Assets** からZIPを選びます。Windows 10／11のx64 PC向けで、Pythonなどの追加インストールは不要です。

| ファイル | 用途 |
| --- | --- |
| `ReversiEX-v1.0.0-windows-x64.zip` | 通常はこちら。CPUとOSに応じてGenericまたはAVX2のエンジンを選びます。 |
| `ReversiEX-v1.0.0-windows-x64-generic.zip` | Genericのみの構成。互換性を優先するときに選びます。 |
| `SHA256SUMS.txt` | ダウンロードしたZIPのSHA-256を照合できます。 |

ZIP全体を展開し、`ReversiEX` フォルダーにある `ReversiEX.exe` を開きます。隣にある `_internal` もそのまま置いてください。ホームで **通常8×8を始める** を選ぶと、黒を担当してEX Normalと対戦できます。

## 既知の制限

対局と観戦はローカルで行います。Egaroucidを選べるのは壁のない8×8で多数勝利のルールを使う局面です。AIの初回応答には準備時間がかかります。大盤面や負荷の高い環境では、応答や描画が遅くなる場合があります。 [詳しい制限と復旧手順](https://github.com/yutokure/reversi-ex/blob/v1.0.0/docs/USER_GUIDE.md#うまくいかないとき)

リバーシEX本体はMITです。同梱のEgaroucidはGPL-3.0-or-laterです。ライセンスと通知はZIP内の `licenses`、対応ソースとビルド手順は `sources` に収録しています。 [本体のライセンス](https://github.com/yutokure/reversi-ex/blob/v1.0.0/LICENSE)

[利用者マニュアル](https://github.com/yutokure/reversi-ex/blob/v1.0.0/docs/USER_GUIDE.md) · [English guide](https://github.com/yutokure/reversi-ex/blob/v1.0.0/docs/USER_GUIDE_EN.md) · [変更履歴](https://github.com/yutokure/reversi-ex/blob/v1.0.0/CHANGELOG.md) · [不具合を報告する](https://github.com/yutokure/reversi-ex/issues)
