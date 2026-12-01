# IOPaint Bridge ― GIMP 3 用 IOPaint 連携プラグイン

GIMP の選択範囲を、ローカルで動く **IOPaint サーバ（LaMa など）** に送って消し、結果を**新規レイヤー**で受け取るプラグインです。Deep Erase 風の使い勝手ですが、推論は IOPaint 側の venv で行うため、プラグイン自体は GIMP 付属 Python の標準ライブラリだけで書かれています（torch / SciPy 等の依存地雷とは無縁）。

```
GIMP ──(選択範囲→マスク, 画像をPNG化)──▶ プラグイン(薄いクライアント)
                                            │ HTTP POST /api/v1/inpaint
                                            ▼
                              IOPaint サーバ (自分の venv で常駐)
                                            │ 結果PNG
                                            ▼
                              GIMP に新規レイヤー「IOPaint Bridge Result」
```

サーバが起動していない場合は、**設定ダイアログに入れた起動コマンド**で自動起動します。

## 動作条件

- GIMP **3.0 以降**
- IOPaint 1.6（起動済み、または起動コマンドで起動できること）
- 対象画像は RGB（グレースケールは Image > Mode > RGB に変換してください）

## インストール（macOS）

1. GIMP を終了する
2. このフォルダの中の `iopaint_bridge` フォルダごと、GIMP の plug-ins フォルダへコピー
   - 場所は GIMP の **設定 > フォルダー > プラグイン** で確認（通常は `~/Library/Application Support/GIMP/3.0/plug-ins/`）
   - または `./install.sh` を実行（自動検出します）
3. 実行権限を付ける: `chmod +x ".../plug-ins/iopaint_bridge/iopaint_bridge.py"`
   - ※ フォルダ名とファイル名が一致していないと GIMP 3 は無言で無視します
4. GIMP を起動し直すと、**フィルター > 強調 > IOPaint Bridge Erase...** が現れます

## 初回設定

初回実行時のダイアログで以下を設定します（値は GIMP が記憶します）。

| 項目 | 設定例 |
|---|---|
| Server URL | `http://127.0.0.1:9090` |
| Start command | `/path/to/iopaint_venv/bin/iopaint start --model=lama --device=mps --port=9090` |
| Auto-start server | ON（サーバ未起動なら上記コマンドで起動） |
| Stop server after run | OFF 推奨（ON にすると毎回サーバを落とすので遅い） |
| HD strategy | `Crop`（Original / Resize / Crop から選択） |
| Crop margin (px) | `128`（Crop 時にマスクの周囲をどれだけ含めて切り出すか） |
| Crop trigger size (px) | `800`（画像の長辺がこれを超えたら Crop が発動） |
| Resize limit (px) | `1280`（Resize 戦略時の長辺の上限） |
| Result layer opacity (%) | `100`（100未満だと結果レイヤーが薄くなり、元の画像と混ざります＝薄く消す） |
| Result mask feather (px) | `0`（結果レイヤーのマスクにかけるガウスぼかし。空のような滑らかなグラデーションで、埋めた部分の境界の段差＝縞を目立たなくします） |
| Finish blur (px) | `0`（結果レイヤー自体をぼかし、レイヤーマスクを同量だけ拡大します。平らな埋めと本物の周囲が、帯の縁だけでなく帯全体で混ざります） |
| Finish grain | `0`（結果レイヤーにモノクロの RGB ノイズを加え、ツルツルの埋めに写真の粒を合わせます。ノイズの標準偏差は「値の半分 × チャンネルの全幅」。昼間のきれいな空なら 0.01 前後） |
| Finish tone (px) | `0`（トーン補正：消す前の画像のコピーをこの量だけぼかして周囲の色を帯全体に拡散させ、「IOPaint Bridge Tone」レイヤーとして LCh Color モードで結果の上に重ね、帯のマスクで制限します。色相と彩度だけを移植するので、埋めの平らで薄いトーン（空での実測：彩度 −3.5、色相 +5〜8°）が周囲の色に置き換わり、明度は埋めのまま残ります。帯の幅以上の値が目安） |
| Keep mask as channel | オフ（オンにすると選択範囲を「IOPaint Bridge Mask (時刻)」という名前のチャンネルとして残し、実行後に選択も復元します。同じ範囲の再実行や調整ができます） |
| Keep debug files | オフ（オンにすると IOPaint へ送った PNG と返ってきた PNG（`input.png`、`mask.png`、`result.png`）と、カラープロファイル処理の記録 `debug.txt` を、プラグイン設定フォルダの `debug` サブフォルダに時刻付きで残します。トラブルシューティング用） |

結果レイヤーには常に、消去マスクから作ったレイヤーマスクが付きます。IOPaint の結果が使われるのは消去範囲だけで、それ以外の画素は元の画像そのままです。さらに、書き出した画像の ICC プロファイルを、読み戻す前に結果 PNG へ移植します。IOPaint が返す PNG はプロファイル無しで、画素値は元の画像の値空間（Display P3 など）のままです。プロファイルが無いと GIMP は sRGB とみなして読み込み時に色変換してしまい（空の消去での実測：埋めの中で赤 +17 レベル、彩度 −0.05）、移植することで値がそのまま往復します。書き出し PNG にプロファイルが無い場合は、画像を開いた元のファイル（カメラの JPEG など）のプロファイルを使い、どこにも無ければ無言で終わらず警告を出します。

**広色域の写真（Display P3、Adobe RGB）について：** sRGB に変換した複製の上で作業してください（開く時に「変換」を選ぶか、GIMP で複製を変換）。IOPaint の往復は最初から最後まで sRGB 前提で、P3 の作業空間のままでは実測で埋めの色がずれました（空の消去で赤 +13 レベル、彩度 −0.05）。sRGB に変換すると、Web UI と同等の埋めになります（赤 +0、彩度 +0.01）。画像のプロファイルが sRGB でない場合、プラグインは警告を出します（GIMP のエラーコンソールに表示されます）。

サーバを止めたいときは **フィルター > 強調 > IOPaint Bridge: Stop Server**（このプラグインが起動したサーバだけを、pid ファイル経由で安全に止めます。コマンドラインに iopaint を含まないプロセスは止めません）。

また、このプラグインが自動起動したサーバは **GIMP を終了すると自動で止まります**。小さな監視プロセス（watchdog.py、標準ライブラリのみ）が GIMP のプロセスを見張り、GIMP が終わったらサーバを終了させるので、IOPaint が残りっぱなしにはなりません。自分で起動したサーバには触りません。

## 使い方

1. 消したい物の周りを、少し余裕を持って選択する
2. **フィルター > 強調 > IOPaint Bridge Erase...** を実行
3. 結果が新規レイヤーで返る。気に入らなければレイヤーを消すだけ（元画像は無傷）

境界が窮屈なときは、先に **選択 > 選択範囲の拡大** で数 px 広げると馴染みます。

## 仕様メモ

- エクスポートは「表示中の合成画像」（見た目通り）です。マスクは一時レイヤーで生成し、処理後に自動で片付けます
- 通信は IOPaint 1.6 の `POST /api/v1/inpaint`（image / mask を base64 JSON）に準拠。サーバ確認は `GET /api/v1/model`
- サーバのログと pid ファイルは GIMP 設定フォルダ直下（`iopaint-bridge-server.log` / `iopaint-bridge-server.json`）
- プラグインのソースは意図的に **ASCII のみ**（非 ASCII が混じると GIMP がプラグインを無言で落とす事例が Deep Erase で報告されているため）

## テスト

GIMP 本体なしでクライアント側ロジック（自動起動 → inpaint 往復 → 停止）をモックサーバで検証できます。

```bash
python3 tests/test_client.py   # 12項目、全PASSが期待値
```

## 既知の制限

- GIMP 側の動作（メニュー表示・ダイアログ）は実機 GIMP 3 が必要です。メニューに現れない場合は、ターミナルから GIMP を起動すると Python のエラーがコンソールに出ます
- IOPaint が diffusion 系モデル（SD inpaint 等）の場合も同じ経路で送れますが、プロンプト入力欄は付けていません（消し専用）
