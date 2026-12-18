# SORTRIAGE — Vault Root 3段階解像度（Tier A / B / C）& 移動時キャッシュ入替 統合ガイド

> このドキュメントと `tier_manager.py` は、**別セッションのAIエージェントへそのまま渡して安全に実装させるための確定仕様書**です。

## 0. アプリ概要（新規セッション向け前提）
- **技術構成**：Python FastAPI（`backend/main.py`）＋ SQLite WAL（`backend/database.py`）＋ ExifTool/sips/rawpy（`backend/scanner.py`）＋ Vanilla HTML/CSS/JS PWA（`frontend/`）＋ 起動スクリプト（`run.py`）。
- **配置**：同梱の `tier_manager.py` を `backend/tier_manager.py` に配置してインポートする（もしプロジェクト直下に置かれていた場合は `backend/` へ移動してから使用すること）。`tier_manager.py` 本体のロジック書き換えは不要。

### 絶対に壊してはならない既存機能（保護ルール）
1. PWA 設定（`manifest.json` / `sw.js`）
2. リモート / Android 閲覧専用保護（`readonly_guard_middleware`：書き込み系APIは自動 `403`）
3. Canon `.CR3` 3段フォールバック（`ExifTool` → macOS `sips` → `rawpy`）および本体 `Orientation` 補正
4. タグ一括コピー・ペースト機能（`backend/tag_batch.py`・`POST /api/photos/batch_tags`・Undo・複数選択バー）
5. 動的 WebP キャッシュ管理（`backend/cache_manager.py`：必ず `cache_mgr.get_cache_dir()` を使い、固定 `CACHE_DIR` を直接参照しないこと）
6. ブラウザ終了時の WebSocket 自動終了（`backend/lifecycle.py`・`/ws/lifecycle`・`POST /api/shutdown`）
7. ブラウニッシュチャコールグレー配色（`#24201d` ベース）と左右ペイン開閉・高さ調整スライダー

---

## 1. 運用コンセプトとティア仕様
複数ドライブ・複数デバイスにまたがるディレクトリを、**それぞれ独立した `Vault Root`** として登録し、ルートごとにカテゴリ（`A` / `B` / `C`）を割り当てる。

| カテゴリ | 用途 | 長辺 / WebP品質 | 登録例（複数行OK） |
| :--- | :--- | :--- | :--- |
| **`A`** | 予備保管（数万枚・将来削除予定） | **300px / q72** | `Drive1_A` / `Drive2_A` / `Drive3_A` |
| **`B`** | 作品化候補・待機中 | **1200px / q80** | `LocalMac_B` / `OtherDev_B` / `Drive_B` |
| **`C`** | 作品化済・原本 | **2400px / q86** | `Drive_C`（ON） / `Backup_C`（バックアップ専用・既定OFF） |

- **既存DBマイグレーション時**：既存 `vault_roots` の `tier` 既定値は **`'B'`**、既存 `photos` の `cached_edge` 初期値は **`1200`** にする（既存の1200pxキャッシュが意図せず300pxへ縮小される事故を防ぐ）。
- **UIの新規登録フォーム**：初期選択は **`A`**（予備保管・300px）とする。
- **`is_backup` ルールの固定**：新規登録または更新時に `is_backup=True` が指定されたルートは、**重複表示防止のため初期状態で `enabled=False`（横断検索OFF）** にする（ユーザーが明示的にチェックをONにすれば検索対象へ含められる）。

---

## 2. バックエンド変更仕様

### 2-1. `backend/config.py`
- `from .tier_manager import PREVIEW_TIERS` を再エクスポート（またはそのまま `tier_manager.PREVIEW_TIERS` を参照）して定義の二重管理を避ける。

### 2-2. `backend/database.py`
1. `init_schema()` で `PRAGMA table_info(...)` を確認し、**未存在の列のみ**安全に `ALTER TABLE` する：
   - `vault_roots`:
     - `tier TEXT NOT NULL DEFAULT 'B'`
     - `is_backup INTEGER NOT NULL DEFAULT 0`
   - `photos`:
     - `cached_edge INTEGER NOT NULL DEFAULT 0`
     - `file_sig TEXT NOT NULL DEFAULT ''`
     - **初回マイグレーション時のみ**（`cached_edge` 列が新規追加された瞬間だけ）既存行に `UPDATE photos SET cached_edge = 1200 WHERE cached_edge = 0` を実行。
   - インデックス追加：`CREATE INDEX IF NOT EXISTS idx_photos_file_sig ON photos(file_size, file_sig);`
2. `list_roots()` / `add_root()` / `update_root()`：
   - `tier`（`tier_manager.validate_tier()` で検証）と `is_backup`（`bool` 変換して返却）を扱う。
   - `add_root(path, name=None, tier="A", is_backup=False)` で **`is_backup=True` のときは `enabled=0` で登録**する。
3. `query_photos()` / `get_photo()`：
   - `vault_roots` を `JOIN`（`JOIN vault_roots r ON r.id = p.root_id`）し、返却 dict に `root_tier`（`r.tier`）、`root_name`（`r.name`）、`cached_edge`、`file_sig` を含める。
   - `query_photos()` に任意フィルタ `tiers: Optional[list[str]] = None`（`r.tier IN (...)`）を追加。
4. `get_facets()`：
   - 有効ルート（`enabled=1`）内のティア別枚数 `"tiers": [{"tier": "A", "count": ...}, {"tier": "B", "count": ...}, {"tier": "C", "count": ...}]` を返す。
5. `update_photo_moved(photo_id, new_path, new_folder, new_root_id, new_cache_key, new_cached_edge, new_file_sig, file_size=None, mtime_ns=None, width=None, height=None)` を追加：
   - **重要：絶対に `DELETE + INSERT` しない。`id` を維持したまま `UPDATE`** し、タグ（`photo_tags`）・レーティング・メモ・`Sortriage Stack` 紐付け（`stack_photos`）を100%保持する。

### 2-3. `backend/scanner.py`
1. `generate_single_webp_cache()` に `force: bool = False` を追加：
   - `force=True` のときは既存 `.webp` があってもスキップせず再生成し、`os.replace(tmp_path, out_path)` で原子的上書きする。
   - **`.CR3` 画質注意**：`Tier A`（300px）であっても `-ThumbnailImage`（160px等）を先に使わず、従来の `-PreviewImage` → `sips` → `rawpy` の順で取得してから `300px` へ縮小する。
2. `tier_manager.replace_cache_for_photo()` に渡せる薄いラッパーメソッドを `ScanManager` に追加（常に `self.cache_dir` と `self.exiftool_bin` を使用）。
3. `scan_sync()` の改修（**アプリ外移動のメタデータ保護**）：
   - 従来の「1ルートごとに即 `stale_ids` を `DELETE`」をやめ、**2フェーズ処理**へ変更する：
     - **Phase 1（探索・収集）**：対象ルート（`online` なルートのみ）を走査し、各ルートの `stale_records`（DBにあるがディスクから消えたレコード：`id, path, file_size, file_sig, cache_key, cached_edge`）と `new_records`（新規発見ファイル：`root_id, root_tier, path, file_size, mtime_ns, file_sig`）を集める。
       - ※ **オフライン保護**：`os.path.isdir(root["path"])` が `False` のルートは絶対に stale 判定・削除しない。
       - ※ 既存行で `file_sig == ''` のものがまだディスク上にあれば、`compute_file_sig()` で埋めておく。
     - **Phase 2（アプリ外移動の1対1照合）**：`tier_manager.match_external_moves(all_stale, all_new)` を実行する。
       - ※ 1ルート指定スキャン時でも、他ルートがオンラインで消えた既存レコードまで誤って照合しないよう、**対象が全有効ルートスキャン時（`root_id is None`）または同一ルート内移動で照合**し、別ドライブ間のアプリ外移動は「全スキャン」時に自動検知されるようにする（画面の案内にも一言添える）。
       - **マッチしたペア**：`DELETE + INSERT` せず、`replace_cache_for_photo()` で**移動先ルートの `tier` 解像度へ新 `.webp` 生成 → 成功時のみ旧 `.webp` 削除**を行い、`db.update_photo_moved()` で **`id` 維持 UPDATE** する。
     - **Phase 3（残りの未マッチ分）**：
       - `unmatched_stale` は通常どおり DB から `DELETE` し、旧 `.webp` も `delete_cache_webp(self.cache_dir, rec["cache_key"])` で掃除する。
       - `unmatched_new` は所属ルートの `tier`（`get_tier_spec(root["tier"])`）で新 `.webp` を生成し、`file_sig` と `cached_edge` を保存する。
       - 既存ファイルで **`ex["cached_edge"] != target_edge`**（またはファイルサイズ・更新日時変更・`.webp` 欠損）のものも `force=True` で上書き再生成し、`cached_edge` を更新する。

### 2-4. `backend/main.py`
1. **排他ガード（`409 Conflict`）**：
   - `POST /api/transfer/move` の先頭で、`scanner.get_status()["scanning"]` または `cache_mgr.is_migrating()` が `True` なら `HTTPException(status_code=409, ...)` を返す。
   - `POST /api/scan` / `POST /api/roots` にも既存の `cache_mgr.is_migrating()` ガードを維持する。
2. **`RootCreateReq` / `RootUpdateReq`**：
   - `tier: Optional[str] = "A"`（更新時は `None`）および `is_backup: Optional[bool] = False`（更新時は `None`）を追加。
3. **`api_photo_preview()`**：
   - クエリ `?w=` の上限を `le=2400` へ引き上げる（`w` 未指定時は `FileResponse` で生成済み解像度 300/1200/2400 のまま返す）。
   - 欠損時のオンデマンド再生成では **必ず `cache_mgr.get_cache_dir()` と所属ルートの `root_tier` の `edge` / `quality`** を使い、成功時は DB の `cached_edge` も更新する。
4. **`POST /api/transfer/move`（アプリ内移動）**：
   - `target_root = find_best_root_for_path(target_dir, db.list_roots())` で移動先ルートを厳密特定（見つからなければ `400`）。
   - `safe_move_file()` で実ファイルを移動（同一ドライブ＝リネーム、別ドライブ＝SHA-256検証付きコピー＆元削除）。
   - `new_cache_key = make_cache_key(new_path, fsize, mtime_ns)` を計算。
   - `replace_cache_for_photo()` を **必ず `cache_mgr.get_cache_dir()` を渡して** 呼び出し、移動先 `target_root["tier"]` の解像度で新 `.webp` 生成 → 成功時のみ旧 `.webp` 削除（失敗時は旧 `.webp` 保護＋`cached_edge=0`）。
   - `db.update_photo_moved()` で `id`・タグ・レーティング・メモ・スタック紐付けを維持したままパスと `cached_edge` を更新する。
5. **`GET /api/photos`**：
   - カンマ区切りクエリ `tiers`（例：`A,B`）を追加して `db.query_photos(tiers=...)` へ渡す。

---

## 3. フロントエンド変更仕様（`frontend/index.html`, `style.css`, `app.js`）
1. **左ペイン `Vault Roots` の登録フォーム（幅 290px に収まる2行レイアウト）**
   - 1行目：`パス入力欄` ＋ `選択...` ボタン
   - 2行目：`A:300` / `B:1200` / `C:2400` セレクト（初期値 `A`）＋ `バックアップ` チェックボックス ＋ `＋登録` ボタン
   - 既存ルート一覧の各行：
     - ティアバッジ（例：`A` / `B` / `C` 色分け表示、閲覧専用でも表示）
     - `is_backup` が真なら控えめな `BACKUP` バッジを表示
     - `.edit-only` のティア切替セレクト：変更したら `PATCH /api/roots/{id}` を呼び、「このフォルダのキャッシュを新解像度へ再生成しますか？」と `confirm()` で確認し、OKなら `POST /api/scan`（`{ root_id: r.id }`）を実行する。
2. **ティア別フィルタチップ**
   - 左ペイン `File Format / Extension` 付近に `Tier: A·300 / B·1200 / C·2400`（件数付き）チップを追加し、横断検索できるようにする。
3. **ブラウザキャッシュ回避（必須）**
   - `thumbUrl(photo)` と `previewUrl(photo)` に **`?v=${photo.cached_edge || 0}`**（モバイル縮小時は `?w=420&v=${photo.cached_edge || 0}`）を付け、移動・ティア変更直後にブラウザの古い300px画像が残らず即座に新解像度へ切り替わるようにする。
4. **Contact Sheet / 右ペイン / Lightbox**
   - カード左上バッジ付近および右ペインEXIF上部に、小さくティア＆実キャッシュ解像度（例：`A·300` / `B·1200` / `C·2400`）を表示する。
   - Lightbox で `p.root_tier === "A"` または `(p.cached_edge > 0 && p.cached_edge <= 300)` を開いた際、`🔍 100% 原寸確認` ボタンと `📂 Finderで表示` ボタンを目立つ表示にして、必要なときだけ原本高画質を確認しやすい導線にする。

---

## 4. 完了前の検証チェックリスト（必須）
1. プロジェクト仮想環境（`.venv`）で以下を実行し、構文エラーゼロを確認：
   ```bash
   python -m py_compile backend/tier_manager.py backend/config.py backend/database.py backend/scanner.py backend/main.py
   ```
2. 一時ディレクトリに `Root_A`（300px）/ `Root_B`（1200px）/ `Root_C`（2400px）/ `Root_C_Backup`（`is_backup=True`）と長辺 3000px 以上のテスト画像を置いて検証：
   - `Root_C_Backup` が登録直後に `enabled=False`（検索非表示）になること。
   - `Root_A → Root_B → Root_C → Root_A` のアプリ内移動で、`photo_id`・タグ・メモ・スタック紐付けが維持され、実際の `.webp` 長辺が `300 → 1200 → 2400 → 300` に切り替わり、旧 `.webp` が削除されること。
   - 新 `.webp` 生成に失敗した模擬ケースで旧 `.webp` が消えずに残ること。
   - `os.rename()` によるアプリ外移動後に全スキャンを走らせ、`file_sig` 照合でタグ・メモが失われず新ルートの解像度へ切り替わること。
   - スキャン中／`cache_mgr.is_migrating()` 中に `POST /api/transfer/move` が `409` で止まること。
   - 変更ファイル一覧・追加API・確認手順を日本語で簡潔に報告すること。
