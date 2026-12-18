# SORTRIAGE — Darkroom Telemetry & Curation Vault

アート作品化前の大量ストック写真（数万枚規模の RAW / TIFF / PNG / JPEG / WebP）を、**複数フォルダ・複数SSD横断**で高速に整理・ラベリング・組写真設計するためのローカルファースト写真庫アプリです（Mac / Linux / PWA / Android閲覧専用対応）。

---

## 主な機能

1. **ブラウニッシュチャコールグレー・ダークルームUI**
   - 目への負担と反射を抑えた暖色チャコールグレー基調（`#24201d`）。
   - 左右ペインの表示 ON / OFF（`[` / `]` キーまたはヘッダーボタン）、右ペイン上部の選択イメージ常時固定＋高さ調整スライダーを搭載。
2. **VAULT ROOTS（複数フォルダ・複数SSD登録＆ON/OFF切替）**
   - 内蔵SSD・複数外付けSSDの任意フォルダを何個でも登録し、チェックボックスで横断閲覧の対象を即座にON/OFFできます。
   - 未接続（OFFLINE）のSSDでもDBとキャッシュから閲覧・検索・タグ編集が可能で、再接続時に差分のみ高速スキャンします。
3. **対応拡張子とフォーマット別フィルタリング**
   - **RAW**：`.CR3`, `.CR2`, `.CRW`, `.DNG`, `.ARW`, `.NEF`, `.NRW`, `.RAF`, `.ORF`, `.RW2`, `.PEF`, `.SRW`, `.IIQ`, `.3FR`
   - **マスター・画像**：`.TIF` / `.TIFF`, `.PNG`, `.JPG` / `.JPEG`, `.WEBP`
   - 左ペインの `File Format / Extension` チップから複数拡張子を組み合わせて絞り込み可能。
4. **3段階プレビューキャッシュ（A:300 / B:1200 / C:2400）＋ オンデマンド100%原寸確認**
   - Vault Root ごとにティア（A: 予備保管300px / B: 作品化候補1200px / C: 作品化済2400px）を割り当て、長辺に応じた WebP（1枚あたり約30〜500KB）だけを保存して容量を節約。
   - Lightbox上の `🔍 100% 原寸確認` ボタンを押したときだけ元ファイルからフル解像度をオンデマンド展開します。
5. **編集可能な Sortriage Tree ＋ カテゴリー別プルダウン付与**
   - 季節・光線・場所・空間構造・技法系統を統合したツリーを自分で追加・名称変更・削除可能。
   - 右ペインではカテゴリー別に「空欄 / 登録選択肢 / その他（自由入力）」のプルダウンで素早くラベリングできます。
6. **2分割 Sortriage Board**
   - **左ウィンドウ**：実フォルダ間のドラッグ＆ドロップ／一括ファイル移動（異なるSSD間はSHA-256検証付き安全移動＋DBパス自動追従）。
   - **右ウィンドウ**：ネーミング付きスタッキング・グループ（重ね表示／展開表示）＋ 複数の思考メモ（Thinking Notes）紐付け。
7. **PWA化 ＆ Android 閲覧専用（Read-Only）保護**
   - `--host 0.0.0.0` で起動すると、LAN / Tailscale 経由のAndroid端末は自動的に書き込み禁止（`403`ガード＋編集UI非表示）の閲覧専用モードになります。

---

## 設計ドキュメント（docs/）

実装済み機能の確定仕様書・デザインモックを `docs/` に保管しています（コードからは参照不要）。

| ファイル | 内容 |
| :--- | :--- |
| [docs/vault-tiers-guide.md](docs/vault-tiers-guide.md) | Vault Root 3段階解像度（Tier A/B/C）＆移動時キャッシュ入替の統合仕様 |
| [docs/archive-dashboard-guide.md](docs/archive-dashboard-guide.md) | A専用ダッシュボード（`/archive`）＆ A→B 移行管理の統合仕様 |
| [docs/archive-mock.html](docs/archive-mock.html) | `/archive` のデザイン・UX 基準モック（ブラウザで直接開いて確認できます） |

## セットアップ手順（Mac / Linux）

### 1. ExifTool のインストール（RAWの高速EXIF・埋め込みJPEG抽出に強く推奨）
- **macOS (Homebrew)**:
  ```bash
  brew install exiftool
  ```
- **Linux (Ubuntu / Debian)**:
  ```bash
  sudo apt update && sudo apt install -y libimage-exiftool-perl
  ```

### 2. Python 仮想環境と依存パッケージの導入
```bash
cd sortriage_app
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```
※ 16-bit/32-bit特殊TIFFや埋め込みJPEGのないRAWも開きたい場合は、任意で `pip install rawpy tifffile` も追加してください。

---

## 起動方法

### ワンクリック起動（/Applications の SORTRIAGE.app）
`/Applications/SORTRIAGE.app` にフィルムカット風アイコンのアプリバンドルを配置済みです。
- **Finder / Launchpad からダブルクリック**するだけでサーバーが起動します（`--no-browser` 指定のため自動でブラウザは開きません。`http://127.0.0.1:8780/` に手動アクセスしてください）。
- バンドル内のランチャーは `/Users/tysbox/Project/sortriage_app/.venv/bin/python run.py --no-browser` を実行します。プロジェクトを移動した場合はバンドルを再作成してください。
- アイコンのソースは `frontend/icon.svg`（フィルムストリップ＋3コマ）で、`frontend/icon.icns` に変換したものを `Contents/Resources/AppIcon.icns` として同梱しています。
- Dock に古いアイコンがキャッシュ表示される場合は、一度ログアウト/ログインするか、Finder でアプリを移動し直すと更新されます。

### 通常のローカル起動（Mac / Linux 単体・編集モード）
```bash
source .venv/bin/activate
python run.py
```
ブラウザで `http://127.0.0.1:8780/` が自動で開きます。

### 外付けSSD上にDBとキャッシュを保存して2台のMacで共有する場合
```bash
python run.py --data-dir "/Volumes/Kyoto_SSD/.sortriage_data"
```

### Android 端末から閲覧専用（Read-Only）でアクセスする場合
```bash
python run.py --host 0.0.0.0 --port 8780
```
同一Wi-Fi（または Tailscale）上の Android Chrome から `http://<Mac/LinuxのIP>:8780/` を開き、「ホーム画面に追加」を選ぶと PWA アプリとして閲覧できます。
