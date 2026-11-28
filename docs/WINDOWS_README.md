# リバーシEX 1.0.0 / Reversi EX 1.0.0

## Windows版の利用条件 / Windows distribution terms

このWindows版に含まれるMicrosoft Distributable Codeを使用または再配布する前に、同梱の `licenses/CPython.txt` にある「Additional Conditions for this Windows binary build」を読み、同意してください。再配布する場合は、配布先にも同意を求めてください。この条件の対象はMicrosoft Distributable Codeです。

Before using or redistributing the Microsoft Distributable Code in this Windows build, read and agree to “Additional Conditions for this Windows binary build” in `licenses/CPython.txt`. If you redistribute it, require recipients to agree to those conditions too. These conditions apply to the Microsoft Distributable Code.

## 起動する

Windows 10／11 x64向けです。Windowsの標準ランタイムを使います。Pythonなどの追加インストールや、起動後のネット接続は不要です。

1. ZIPを右クリックし、**すべて展開** を選びます。
2. 展開した `ReversiEX` フォルダーで `ReversiEX.exe` を開きます。exeの隣に `_internal` を置いたままにしてください。
3. ホームで **通常8×8を始める** を選び、目印のあるマスをクリックします。矢印キーと `Enter` でも着手できます。困ったときはホームの **ヘルプ** を開いてください。

通常版はCPUとOSに応じてGenericまたはAVX2のエンジンを使います。Generic版はGenericのみを使います。

## 保存と更新

対局中に **保存** を押すと、次回はホームの **つづきから** で再開できます。データの場所は `%LOCALAPPDATA%\ReversiEX` です。このパスをエクスプローラーのアドレス欄に入力すると開けます。

更新前にゲームを終了し、保存フォルダーを別の場所にコピーします。新しいZIPは別のフォルダーに展開し、新しい `ReversiEX.exe` を開いてください。

## 起動や対局が止まった場合

- 起動できない場合は、ZIP全体を展開したことと、exeの隣に `_internal` があることを確認します。公式ページから入手したZIPのハッシュは `SHA256SUMS.txt` と照合できます。
- この配布版のexeにはAuthenticode署名がありません。Windowsが警告を表示した場合は、入手先とハッシュを確認してください。不明な場合は実行を中止し、警告の内容を報告してください。
- AIの初回応答には準備時間がかかります。EXが停止して **EXで再試行** が出たら、その局面から再試行できます。Egaroucidで **EXへ変更して続ける** が出たら、停止理由を確認した上でEXに変更できます。

本体はMITライセンスです。Egaroucidなど同梱物のライセンスと通知は `licenses`、対応ソースとビルド手順は `sources` にあります。 [公式リポジトリ](https://github.com/yutokure/reversi-ex) · [利用者マニュアル](https://github.com/yutokure/reversi-ex/blob/v1.0.0/docs/USER_GUIDE.md) · [不具合を報告する](https://github.com/yutokure/reversi-ex/issues)

## Quick start in English

Extract the entire ZIP on a Windows 10 or 11 x64 PC. Open `ReversiEX.exe` and keep `_internal` in the same folder. To switch to English, select **設定** → **画面と音** → **English**. Choose **Quick play · standard 8×8** and click a marked square to play. Use **Save** and **Resume save** to continue later.

Before updating, close the app and back up `%LOCALAPPDATA%\ReversiEX`. Extract the new ZIP into a separate folder. The executable is unsigned. If Windows shows a warning, verify the official download and its SHA-256 before proceeding. If EX stops and offers **Retry EX**, choose it to retry from the current position. If Egaroucid cannot continue, check the error and use **Continue with EX** to switch engines. [English guide](https://github.com/yutokure/reversi-ex/blob/v1.0.0/docs/USER_GUIDE_EN.md)
