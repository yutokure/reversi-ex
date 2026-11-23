# ダンジョン生成器の登録棚卸し（RX00）

対象は `yutokure/yu-roguelike` の `465c38e74a9cd9450c31bc2f9a09e75082e7ff6f` における `normalMixed`。拡張オセロの `dungeon` は幅・高さをそれぞれ 8〜40 に制限し、ホストに `generateStage({ type: 'mixed', tilesX: width, tilesY: height, tileSize: 18 })` を依頼する。原作ホストが BlockDim の場合は指定された `typePool` が優先され、空なら `blockDimMixed` が使われる。独立版の既定は `normalMixed`。 [拡張オセロの呼び出し][ex-mode] · [ホストの mixed 抽選][mixed]

## 候補と抽選順

- 標準13候補、アドオン443候補の計456件。manifest の62ファイルから受理したアドオン定義447件のうち、4件が既存アドオン ID を上書きした。標準との ID 衝突は0件。 [manifest][manifest] · [逐次ロードと登録 API][loader]
- 標準は各1口で、順に `field`、`cave`、`maze`、`rooms`、`single-room`、`circle`、`circle-rooms`、`narrow-maze`、`wide-maze`、`imperfect-maze`、`snake`、`grid`、`open-space`。続いて登録 `Map` の挿入順で、最終定義の `mixin.normalMixed` が正の ID を `max(1, floor(w * 10))` 口ずつ連続して並べる。重みには上限をかけない。例えば `cyber_glitch` は `0.15` で1口、`abs_prism_spiral` は `8` で80口。合計4,309口のうちアドオンは4,296口で、抽選位置は `floor(Math.random() * 4309)`。 [抽選本体][mixed] · [SF 拡張][sf] · [抽象スペクトラム][abstract]
- 同じ ID への `Map.set` は最終定義に差し替え、最初の挿入位置を保つ。重み・出典・アルゴリズム・固定階層情報は最終定義に従う。後の定義に有効な固定階層がなければ、その ID の固定マップ登録を削除する。 [上書き処理][registry]

候補ごとの ID・抽選口数・出典は [dungeon-generators.json](dungeon-generators.json) の `candidates` に抽選順で収録した。配列順に各 `id` を `tickets` 回展開すると、抽選に使う4,309口を復元できる。`sourcePath` は固定コミット内のパス、アドオンの `addonId` は登録 API に渡されたパック ID、`normalMixed` は最終定義の重み。`manifestEntries` は読込順とファイルごとの定義数、`duplicates` は同一 ID の全登録を記録し、`registrationOrder` は全アドオンを通算した1始まりの登録順を表す。

| ID | 抽選候補順（1始まり） | 初回の登録元と重み | 最終登録元と重み | 実効口数 |
| - | -: | - | - | -: |
| `celestial-observatory` | 246 | `celestial_dynasty.js` 0.44 | `classic_jrpg_legends_pack.js` 0.55 | 5 |
| `jade-terraces` | 247 | `celestial_dynasty.js` 0.38 | `nature_expansion.js` 0.45 | 4 |
| `lantern-festival` | 248 | `celestial_dynasty.js` 0.46 | `traditional_japan_expansion.js` 0.5 | 5 |
| `whispering-bamboo` | 340 | `nature_expansion.js` 0.45 | `enchanted_forest_pack.js` 0.65 | 6 |

## 床変換と開始配置

1. ホストが返した `tiles[y][x]` を要求寸法の範囲で左上から読み、床を空マス、残りを壁にする。余分な行・列は切り取り、欠けた行・列や `null` のタイルは壁。ホストでは固定マップ適用時に内部寸法が変わることがあり、スナップショットの外周を壁にした後、床が10未満なら中央付近を掘る処理が入る。中央を一度掘る処理なので、結果の床数が10に達するとは限らない。 [固定マップ適用][fixed] · [ホストの後処理][stage] · [中央の掘削][minimum] · [要求寸法への変換][ex-mode]
2. 床判定は数値の `0`、前後の空白と大小文字を正規化した `floor`・`room`・`path`・`corridor`・`hall`・`hallway`、または空文字以外で JavaScript の `Number` が `0` になる文字列を受け付ける。オブジェクトは非 null・非 undefined の `walkable` → `passable` → `solid` → `type` → `id` → `value` の最初の項目で判定する。前二つは真偽値化、`solid` はその反転、後三つは再帰判定。`wall`・`solid`・`void`・`blocked`、真偽値そのもの、未知の値は壁になる。 [床判定][ex-floor]
3. 変換後に床が0なら全面を空にする。その後、左上座標が行優先順の全セル空き 2×2 候補を Fisher–Yates でシャッフルし、先頭を選ぶ。候補が `n` 個なら乱数消費は `max(0, n - 1)` 回。2×2 の左上・右下が白、右上・左下が黒で、開始手番は黒。2×2 候補が0なら、左上を `(floor(width / 2) - 1, floor(height / 2) - 1)` とする中央4マスへ壁も上書きして標準配置する。この補修だけでは合法手の存在を保証しない。 [空床の補修][ex-mode] · [配置とシャッフル][ex-opening] · [開始手番][ex-start]
4. 乱数系列を再現する場合は、生成器選択と地形生成に加え、ホストが地形生成後にステージ ID 用の `Math.random()` を1回消費する点も考慮する。拡張オセロが初期配置をシャッフルするのは `generateStage` の完了後。 [ステージ ID][stage] · [初期配置][ex-mode]

生成器が投げた例外を `generateMixedType` が捕捉すると標準 `field` を実行するが、そこで `lastGeneratedGenType` を書き換えない。ホストが結果の `type` に選択 ID を返すことがあるため、`type` だけで選択した生成器が地形を作ったとは判断できない。ホストの生成処理全体が例外になった場合は外周壁・内側床の `field` を返す別経路がある。拡張オセロ側の `floor(width * height * 0.12)` 個のランダム壁はホストの生成 API 自体が使えない場合の経路。 [mixed の実行][mixed] · [ホストの例外処理][stage] · [API 不在時][ex-mode]

## 再現と後続ゲートへの引き継ぎ

棚卸しツールは参照 checkout の HEAD を照合し、固定コミットの Git blob を読み取る。Node VM で manifest と62ファイル、および `main.js` の登録・固定階層の正規化・mixed 抽選口生成を実行する。`candidates` の各行を口数分展開し、原作が構成した抽選配列全体と比較する。検証コマンドは次のとおり。

```powershell
$referenceCheckout = 'C:/path/to/yu-roguelike'
node tools/inventory-dungeon-generators.cjs $referenceCheckout --check
```

`--check` を省くと再生成した JSON を標準出力へ出す。登録棚卸しの実行範囲は抽選口の構成まで。RX01・RX04 では代表寸法、奇数・長方形、上下限で描画前の床マスクと初期配置を照合し、固定マップ・構造物・接続処理・生成中に参照する床メタ情報を含めて実行経路を確認する。双方着手不能時に同じ生成器の別 seed を試す独立版の品質改善は、原作互換の床変換と初期配置を検証した上で適用する。

[manifest]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/dungeontypes/manifest.json.js
[loader]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/main.js#L22817-L22849
[registry]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/main.js#L22651-L22683
[mixed]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/main.js#L15169-L15250
[sf]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/dungeontypes/sf_expansion.js
[abstract]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/dungeontypes/abstract_spectrum_pack.js
[fixed]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/main.js#L13984-L14030
[stage]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/main.js#L21596-L21668
[minimum]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/main.js#L13803-L13826
[ex-floor]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L627-L666
[ex-mode]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L756-L805
[ex-opening]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L1264-L1345
[ex-start]: https://github.com/yutokure/yu-roguelike/blob/465c38e74a9cd9450c31bc2f9a09e75082e7ff6f/games/exothello.js#L4023-L4035
