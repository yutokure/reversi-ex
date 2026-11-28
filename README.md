# リバーシEX / Reversi EX

リバーシEX 1.0.0は、Windowsで遊べるリバーシです。いつもの8×8のほかに、四隅に壁のある盤面や石が少ない側が勝つルールを選べます。壁や石を自分で配置した盤面も試せます。

AIと対戦したり、1台のPCでふたりで打ったりできます。AI同士の対局も観戦でき、気になった一手は棋譜から研究画面で調べられます。

![リバーシEXの通常8×8対局。左の盤面に黒と白の石が並び、右側に石数と棋譜が表示されている。](docs/screenshots/standard-match.png)

## ダウンロードして遊ぶ

Windows 10／11のx64 PC向けです。展開後はオフラインで遊べます。Pythonなどの別途インストールは不要です。

Windows版に含まれるMicrosoft Distributable Codeを入手・使用するには、リリースページの配布条件への同意が必要です。

1. リリースページの **Assets** から `ReversiEX-v1.0.0-windows-x64.zip` をダウンロードします。AIの実行に互換性を優先する場合は、Generic版も選べます。 [Version 1.0.0](https://github.com/yutokure/reversi-ex/releases/tag/v1.0.0)
2. ZIP全体を展開し、`ReversiEX` フォルダーの `ReversiEX.exe` を開きます。同じフォルダーにある `_internal` も一緒に置いてください。
3. ホームで **通常8×8を始める** を選ぶと、黒を担当してEX Normalと対戦します。盤面の目印をクリックすると着手できます。

## 盤面を選ぶ

| モード | 遊び方 |
| --- | --- |
| 通常 | 壁のない盤面。8×8のほか、長方形や奇数の幅・高さでも遊べます。 |
| 四隅壁 | 四隅の4マスが壁になります。壁は着手や反転を遮ります。 |
| 少数勝利 | 終局時に石が少ない側が勝ちます。 |
| リバー | 64×32の固定盤面。中央の8行を使い、多数勝利で競います。 |
| サンドボックス | 石と壁を配置し、開始手番や勝利条件を決めて試遊できます。 |
| ダンジョン | 対局を始めるときに、壁で区切られた地形を生成します。 |

## AIと研究

対戦するAIと、研究で使う解析AIは別々に選べます。EXはすべてのモードに対応し、Egaroucidは壁のない8×8で多数勝利の局面に使えます。

研究では候補手と読み筋（PV）を確認し、気になる手順を分岐として保存できます。棋譜をたどって局面を開いたり、注釈を付けたり、表示中の盤面を編集に移したりできます。 [利用者マニュアル](docs/USER_GUIDE.md) · [English guide](docs/USER_GUIDE_EN.md)

![局面研究の画面。左に8×8盤面、右に候補手ごとの評価と読み筋が表示されている。](docs/screenshots/research.png)

## 既知の制限

対戦と観戦は同じPCで行います。AIの初回応答には準備時間がかかり、大盤面や負荷の高い環境では応答や描画が遅くなる場合があります。 [既知の制限と復旧方法](docs/USER_GUIDE.md#うまくいかないとき) · [変更履歴](CHANGELOG.md)

## ライセンスとクレジット

リバーシEX本体はMITライセンスです。EgaroucidはGPL-3.0-or-later、Yu Roguelike由来のダンジョン生成器はMIT、BIZ UDPGothicはSIL Open Font License 1.1です。Windows配布物の `licenses` に各ライセンスと通知、`sources` に対応ソースとビルド手順が入っています。 [本体のライセンス](LICENSE) · [Egaroucidの固定版ソース](https://github.com/Nyanyan/Egaroucid/tree/0c1b84ef12829b68b6d178deb35e2630e7ab5a18) · [生成器の出典](vendor/yu_roguelike_generation/README.md) · [フォントのライセンス](assets/fonts/OFL.txt)

[開発者向け資料](docs/DEVELOPMENT.md) · [不具合を報告する](https://github.com/yutokure/reversi-ex/issues)
