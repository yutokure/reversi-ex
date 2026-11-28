# Japanese Writing Toolkit v1.0.0

元のプロジェクトは [yutokure/japanese-writing-toolkit](https://github.com/yutokure/japanese-writing-toolkit) です。[v1.0.0のタグ](https://github.com/yutokure/japanese-writing-toolkit/releases/tag/v1.0.0) が指すコミット `3a8e0c3dbcbbd4d0fabb7795548194dff139cb6b` から、配布プラグイン一式とライセンスを収録しました。ファイルの出典とライセンスは [ライセンス](LICENSE)、[第三者通知](THIRD_PARTY_NOTICES.md)、[upstream-lock.json](upstream-lock.json) に記載されています。

Codex CLIでプラグインを導入できる場合は、[公式利用手順](https://github.com/yutokure/japanese-writing-toolkit/blob/3a8e0c3dbcbbd4d0fabb7795548194dff139cb6b/docs/user-guide.md) に従い、同じコミットを指定します。

```sh
codex plugin marketplace add yutokure/japanese-writing-toolkit --ref 3a8e0c3dbcbbd4d0fabb7795548194dff139cb6b
codex plugin add japanese-writing-toolkit@yuto-lab
```

プラグインを追加できない環境では、以下の `SKILL.md` とそこから参照する資料を作業時に直接開いて使えます。

| 資料 | 用途 |
| --- | --- |
| [japanese-writing-workflow](skills/japanese-writing-workflow/SKILL.md) | 技術文書、ローカライズ、レビューの進め方 |
| [nihongo](skills/nihongo/SKILL.md) | 画面の短い文言と翻訳調の点検 |
| [yomiyasu](skills/yomiyasu/SKILL.md) | 原文の意味を保つ推敲と読みやすさの点検 |
| [natural-japanese](skills/natural-japanese/SKILL.md) | READMEやマニュアルの構成・段落の見直し |

必要に応じて、[検査の選び方](skills/japanese-writing-workflow/references/checks.md) に沿って同梱のPython検査を利用できます。結果に出た候補は原稿とソースコードに照らして判断します。
