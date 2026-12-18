# SORTRIAGE — Step 2 統合仕様書：A専用ダッシュボード（`/archive`）& A→B 移行管理

> このドキュメントと参考モック `sortriage_a_archive_mock_final.html` は、**Step 1（`backend/tier_manager.py`＋`VAULT_TIERS_INTEGRATION_GUIDE.md`）完了後に、別セッションの AI エージェントへそのまま渡して最小差分で実装させる確定仕様書**です。

## 0. 前提と保護ルール（厳守）
- **技術構成**：Python FastAPI（`backend/main.py`）＋ SQLite WAL（`backend/database.py`）＋ ExifTool/sips/rawpy（`backend/scanner.py`）＋ Vanilla HTML/CSS/JS PWA（`frontend/`）＋ 起動スクリプト（`run.py`）。
- **絶対に壊してはならない既存機能**：
  1. PWA 設定（`manifest.json` / `sw.js`）
  2. リモート / Android 閲覧専用保護（`readonly_guard_middleware`：書き込み系APIは自動 `403`）
  3. Canon `.CR3` 3段フォールバック（`ExifTool` → `sips` → `rawpy`）と `Orientation` 補正
  4. タグ一括コピペ（`backend/tag_batch.py`・`POST /api/photos/batch_tags`）
  5. 動的 WebP キャッシュ管理（`backend/cache_manager.py`：必ず `cache_mgr.get_cache_dir()` を使う）
  6. Vault Root 3段階解像度 & 安全移動（`backend/tier_manager.py`：`PREVIEW_TIERS`, `replace_cache_for_photo`, `match_external_moves`, `find_best_root_for_path`）
  7. ブラウザ終了時の WebSocket 自動終了（`backend/lifecycle.py`・`/ws/lifecycle`・`POST /api/shutdown`）
  8. ブラウニッシュチャコールグレー配色（`#24201d` ベース）・左右ペイン開閉・プレビュー高さスライダー

---

## 1. 確定した画面スコープ・運用ルール（絶対に誤解しないこと）

| 項目 | 確定仕様 |
| :--- | :--- |
| **A専用ページ（`/archive`）の「表示一覧」** | **A のみ表示**（`tier='A'` の複数ドライブ横断）。**B や C の写真一覧・閲覧切替タブ・件数集計は一切出さない** |
| **A専用ページ（`/archive`）の「移動先」** | **① 他の A ドライブ**（300px維持）と **② 昇格送信専用の B ドライブ（`tier='B'` のオンライン `Vault Roots`）のみ** を **常時表示**する（上部 D&D ドロップ専用ゾーン・下部ドックの直押しボタン・ライトボックスの 3 箇所）。**B ボタンをクリックしても B 一覧へ画面切替せず、選択中の写真をその B ルートへ昇格送信するだけ**にする。**C の移動先は一切出さない** |
| **メインページ（`/`）の「表示一覧」** | **B・C のみ表示**（`tiers=B,C` 固定）。写真一覧・件数・カメラ/フォーマット/タグ集計から **A を完全除外**する。ただし **左ペインの `Vault Roots` 管理欄のみ A/B/C すべて表示**（Aドライブの登録・再スキャン・ON/OFF操作のため） |
| **C → B 移行** | **存在しない・不要**（`migrated_from='C'` や `FROM C` バッジは作らない） |
| **B → A 差し戻しボタン** | **不要**（差し戻す場合はローカルでフォルダ移動＋全スキャンすれば `file_sig` 照合により自動復帰＆300px再生成） |
| **`#A/` 名前空間での旧タグ隔離** | 同じ `photo_tags` テーブルを共有し、A画面の自由入力 4 項目は **`#A/場所/`・`#A/テーマ/`・`#A/被写体/`・`#A/その他/`** として格納。メイン画面（`/`）の `Sortriage Tree` / `Category Tag Assignment` / タグ集計には混ぜず、**「旧タグ（A引継）」欄** に別色チップで表示（キーワード検索ではヒットさせる） |
| **A → B 移行組の識別・解除** | `photos` に `migrated_from TEXT NOT NULL DEFAULT ''`（値は `''` または `'A'` のみ）を追加。`A → B` 移動時のみ `'A'` を記録し、メイン画面（`/`）で **アンバー左ボーダー＋微細ティント＋`FROM A` バッジ** の色違いカードで表示。`A→B移行組` フィルタチップ・一括選択ボタン・**「整理完了（通常色に戻す）」ボタン**（`#A/` 旧タグ一括削除チェック付き）を備える |

---

## 2. バックエンド変更仕様

### 2-1. `backend/database.py`
1. `init_schema()` で `PRAGMA table_info(photos)` を確認し、未存在時のみ安全に追加：
   - `ALTER TABLE photos ADD COLUMN migrated_from TEXT NOT NULL DEFAULT ''`
   - `CREATE INDEX IF NOT EXISTS idx_photos_migrated_from ON photos(migrated_from);`
2. 移動時の更新（`update_photo_moved()`）：
   - 任意引数 `migrated_from: Optional[str] = None` を追加（`None` のときは既存値を維持、`""` または `"A"` のときだけ上書き）。
   - **重要**：引き続き `DELETE + INSERT` はせず **`id` 維持 UPDATE** で全タグ（`#A/...` を含む）・メモ・レーティング・スタック紐付けを保持する。
3. `query_photos()` 拡張（すべて任意引数・後方互換）：
   - `date_from: Optional[str] = None`（`taken_at >= date_from` 相当、`YYYY-MM-DD` なら日付部分で比較）
   - `date_to: Optional[str] = None`（`YYYY-MM-DD` なら `23:59:59` 相当まで包含）
   - `migrated_from: Optional[str] = None`（`"A"` 指定で A→B 移行組のみ抽出）
   - `untagged_a: bool = False`（`#A/` プレフィックスのタグを1つも持たない写真のみ抽出）
   - `sort` 拡張：
     - `ext_asc`（拡張子順 → 撮影日時降順）
     - `a_place_asc` / `a_theme_asc` / `a_subject_asc` / `a_other_asc`（該当 `#A/.../` タグ値昇順、未設定は末尾 → 撮影日時降順）
     - `root_asc`（所属ルート名順 → 撮影日時降順）
   - 自由入力 4 項目の絞り込み引数 `a_place`, `a_theme`, `a_subject`, `a_other`（いずれも `#A/<項目>/` で始まるタグへの部分一致 `LIKE '%...%'`）。
   - 返却 dict に `migrated_from` を含める。
4. `get_facets(tiers: Optional[list[str]] = None)`：
   - **`tiers` 引数を追加**し、メイン画面（`/`）からは `tiers=["B", "C"]` を渡して件数・カメラ・フォーマット・タグ集計から **A を完全除外**する。
   - 返却に `migrated_from_a_count`（`tiers` 内の `migrated_from='A'` 件数）を追加。
   - **タグ集計（`Sortriage Tree` / `tags`）から `#A/` プレフィックスを除外**する（キーワード検索の `q` は `#A/` を含めたままヒットさせること）。
5. `clear_migrated_flag(photo_ids: list[int], remove_a_tags: bool = False) -> dict`：
   - 1トランザクションで対象 `photo_ids` の `migrated_from` を `''` に更新。
   - `remove_a_tags=True` のときは `DELETE FROM photo_tags WHERE photo_id IN (...) AND tag LIKE '#A/%'` も同時実行し、正規タグは残したまま `#A/` 旧タグだけ安全に削除する。

### 2-2. `backend/scanner.py`
- アプリ外移動（`match_external_moves` で検出したペア）で、`old_root["tier"] == "A"` かつ `new_root["tier"] == "B"` の場合のみ `db.update_photo_moved(..., migrated_from="A")` を渡す。
- それ以外（`A ↔ A`、`B ↔ B`、`B → C`）では `migrated_from=None`（既存値維持）とする。
- ※ `B → A` がアプリ外移動＋全スキャンで戻された場合は `migrated_from=""` へリセットしてよい。

### 2-3. `backend/main.py`
1. **別ページルート追加**：
   - `GET /archive` → `FileResponse(FRONTEND_DIR / "archive.html")`
   - `sw.js` がある場合、`/archive`・`/static/archive.css`・`/static/archive.js` が正常に返ること（不要なキャッシュ固定で更新が反映されない事故を防ぐこと）。
2. **`GET /api/photos` / `GET /api/facets`**：
   - 上記 `date_from`, `date_to`, `migrated_from`, `untagged_a`, `a_place`, `a_theme`, `a_subject`, `a_other`, `sort` を接続。
   - `GET /api/facets` にもカンマ区切り `tiers` クエリを追加。
3. **`POST /api/transfer/move`（既存拡張）**：
   - 移動元ルート `src_root` と移動先ルート `target_root` を確認し、**`src_root["tier"] == "A"` かつ `target_root["tier"] == "B"` のときだけ `migrated_from="A"`** を `update_photo_moved()` へ渡す。
   - `A ↔ A`、`B ↔ B`、`B → C` では既存 `migrated_from` を維持する（`B → A` の特別処理は不要）。
   - `cache_mgr.is_migrating()` 中およびスキャン中は従来どおり `409`。必ず `cache_mgr.get_cache_dir()` と `tier_manager.replace_cache_for_photo()` を使用すること。
4. **`POST /api/archive/batch_tags`（自由入力 4 項目の安全一括更新＋Undo）**：
   - リクエスト：
     ```json
     {
       "photo_ids": [1, 2, 3],
       "mode": "merge",
       "fields": { "place": "龍安寺", "theme": "陰翳", "subject": null, "other": "" },
       "restore_map": null
     }
     ```
     - **`fields` の契約（重要）**：
       - `null`（またはキー未指定）：既存値をそのまま維持
       - `""`（空文字・UIで「消」ボタン押下時）：該当 `#A/<項目>/` タグのみ削除
       - 非空文字列：該当 `#A/<項目>/` タグのみ置換（他の `#A/` 項目や正規タグは絶対に消さない）
       - `mode="replace"` の場合は `#A/` 名前空間の 4 項目だけを完全置換（非 `#A/` の正規タグは保持）
       - `mode="restore"` の場合は `restore_map` で対象写真の変更前 `#A/` タグ配列へ完全復元（Undo用）
   - 既存 `tag_batch.compute_next_tags()` は「空文字で1カテゴリだけ削除」にそのまま対応しないため、`batch_tags` ハンドラまたは小さなヘルパー内で `#A/` 4 プレフィックスの増減だけ原子的に行い、`previous_tags`（変更前 `#A/` タグのみ）を返すこと。
   - 既存 `readonly_guard_middleware` により、リモート閲覧専用時は自動で `403` に遮断されること。
5. **`POST /api/photos/clear_migrated`（整理完了）**：
   - リクエスト：`{ "photo_ids": list[int], "remove_a_tags": bool = False }`
   - `readonly_guard_middleware` によりリモート閲覧専用時は自動 `403`。
   - `db.clear_migrated_flag()` を呼び、更新件数を返す。

---

## 3. フロントエンド：A専用ダッシュボード（`frontend/archive.html`, `archive.css`, `archive.js`）

`sortriage_a_archive_mock_final.html` をそのままデザイン・UXの基準として実装する。

### 絶対に外してはならない UI / 機能要件
1. **フルワイド・ブラウニッシュチャコールグレー（`#24201d`）**、左右パネルなし。
2. **上部 3 段ツールバー**：
   - 1 段目：`← メイン(B/C)` リンク（`/` へ遷移・A→B 送信済バッジ任意）、`A-ARCHIVE` 表示、件数、全項目検索（`/`）、フォーマット（`CR3/DNG/CR2/TIFF/PNG/JPG/WEBP`）、撮影日レンジ（`date_from`〜`date_to`）、ソート（日時新旧・形式・場所・テーマ・被写体・その他・Aドライブ・ファイル名）、閲覧専用表示。
   - 2 段目：`場所 / テーマ / 被写体 / その他` の **4 項目自由入力フィルタ（プリセット `<select>` は使わない）**、`未タグのみ`、`表示全選択`、`条件クリア`。
   - 3 段目（デスクトップでは `flex-wrap: wrap` で全ボタンを常に折り返し表示）：
     - **左ゾーン（`A一覧 / A内D&D移動`）**：`A全ドライブ` および `tier='A'` の登録 `Vault Roots` タブ（クリックで絞り込み、カード D&D で A 内移動・300px維持）。
     - **右ゾーン（`Bへ昇格（D&D または 選択してクリック）`・点線シアン枠）**：**`tier='B'` のオンライン `Vault Roots` を直押し＆D&Dボタンとして常時表示**（クリックしても B 一覧には切り替えず、`POST /api/transfer/move` で即昇格送信！**C ルートは絶対に表示しない**）。
     - ※ 閲覧専用（`viewer-only`）時は右ゾーンおよび下部編集ドックを非表示。
3. **カード設計（高密度・S サイズ固定統一）**：
   - **M / L / XL 切替なし**。デスクトップは `minmax(148px, 1fr)` 統一、モバイル（`<=768px`）はさらに小さい **4 列**（`<=360px` は 3 列）。
   - **文字属性が上**（`[□]`・形式・`未`フラグ・日時 ＋ 固定4行の `場 / テ / 被 / 他`）、**画像（300px WebP）が下**。
   - デスクトップのみ**マウスホバーで 4 倍面積（幅 300〜390px・L 相当）の拡大ポップオーバー**を即表示（Exif＋4タグ付き、画面端自動反転、ドラッグ/スクロール時は即非表示）。
   - ダブルクリック / `Space` でライトボックス（`100% 原寸確認`＋`Finderで表示`＋`Bへ昇格 ↗`）。
4. **常時表示の下部ワークスペースドック（隠しスライドバーにしない）**：
   - 1 段目：選択枚数、`選択解除`、`← 現タグ読込`、**4 項目自由入力欄（`場 / テ / 被 / 他`＋各欄の `消` ボタン）**、`✓ タグ生成 / 一括適用`。
   - 2 段目：`コピー [C]` / `追記 [V]` / `上書き [⇧V]` / `戻す [⌘Z]` / コピー中表示 / `A内移動`（`tier='A'` ルート選択＋移動） / **`Bへ昇格` 直押しボタン群（`tier='B'` オンラインルートをボタンで並べる）**。
   - モバイル幅のみ「タグ欄 ▾」の折りたたみ可。ただし **`Bへ昇格` ボタン群は常に押しやすく残すこと**。
5. **ページング**：数万枚対応として、1 ページ 150〜200 枚（`もっと読む` / 無限スクロール）で取得する。
6. **WebSocket `/ws/lifecycle` 接続**：`archive.js` でも `viewerOnly` 以外なら必ず 1 本接続し、`/` を閉じて `/archive` だけ開いている間にサーバーが誤終了しないようにする。
7. **`readonly_guard_middleware` 対応**：リモートアクセス時は `/api/status` で閲覧専用判定し、`body.viewer-only` を付与してタグ編集・コピペ・A内移動・B昇格 UI を隠す。

---

## 4. フロントエンド：メイン画面（`/`）への最小差分変更
1. 上部ヘッダーに **`A保管庫 ↗`**（`/archive` へのリンクボタン）を追加。
2. 写真一覧（`GET /api/photos`）と集計（`GET /api/facets`）には **常に `tiers=B,C`** を付与（A の写真・件数・カメラ/フォーマット統計・タグ統計は非表示）。
   - 左ペイン **`Vault Roots`** の管理リストだけは A/B/C すべて表示し、A ドライブの追加・スキャン・ON/OFF を維持する。
3. **`Sortriage Tree` / `Category Tag Assignment`** には `#A/` プレフィックスのタグを混ぜない。
4. **A→B 移行組の色違いカード & 旧タグ表示 & 整理完了**：
   - `p.migrated_from === "A"` のカードに `.migrated-from-a` クラスを付与（アンバー左ボーダー 3.5px＋微細ウォーム背景＋`FROM A` バッジ）。
   - 右インスペクター（およびカード内またはツールチップ）に **`#A/` 旧タグ** を別枠 **「旧タグ（A引継）」** のアンバー系チップで表示。
   - 絞り込みバー（または左ペイン）に **`A→B移行組`（件数付き）** フィルタチップを追加（`GET /api/photos?tiers=B,C&migrated_from=A`）。
   - 移行組表示中／選択中に使える **`移行組を一括選択`** ボタンと、**`✓ 整理完了（通常色に戻す）`** ボタン（確認ダイアログまたはチェックで「不要な `#A/` 旧タグも一括削除」）を追加し、`POST /api/photos/clear_migrated` を呼んで再描画する。
5. `C → B` 専用の UI や `B → A` 差し戻しボタンは一切追加しない。

---

## 5. 完了前の検証チェックリスト（必須）
1. 仮想環境で `python -m py_compile backend/tier_manager.py backend/tag_batch.py backend/database.py backend/scanner.py backend/main.py` を通し、エラーゼロを確認する。
2. 一時ディレクトリに `Drive1_A` / `Drive2_A` / `LocalMac_B` / `Drive_B` / `Master_C` と長辺 3000px 以上のテスト画像を置いて結合テストを実行する：
   - `/archive`（`tiers=A`）の応答に B・C が含まれないこと、UI の表示タブに B・C がないこと、**B 移動先ボタンが上部 D&D ゾーン・下部ドック・ライトボックスにすべて表示されること**、C の UI/移動先が一切ないこと。
   - `/`（`tiers=B,C`）の応答・`facets` に A が含まれず、`Sortriage Tree` に `#A/` タグが混入しないこと。
   - `/archive` で `#A/場所/龍安寺`・`#A/テーマ/陰翳`・`#A/被写体/砂紋`・`#A/その他/朝光` を付与し、`theme` だけ `""`（消）で削除した際に他 3 項目（および正規タグがある場合はそれ）が壊れないこと。Undo（`restore`）も確認。
   - `A → B` アプリ内移動で `migrated_from='A'` が立ち、`#A/` タグが維持され、1200px `.webp` 生成＋旧 300px `.webp` 削除が起きること。また `B → C` や `A ↔ A` では `migrated_from` が勝手に立たないこと。
   - `POST /api/photos/clear_migrated`（`remove_a_tags=False` / `True` 両方）でフラグ解除と選択的な `#A/` タグ削除が正規タグを壊さず動くこと。
   - `/archive` だけ開いた状態で `/ws/lifecycle` がサーバーの自動終了を抑止すること。
   - リモート閲覧専用（`readonly_guard_middleware`）で `/api/archive/batch_tags`・`/api/photos/clear_migrated`・`/api/transfer/move` が `403` 遮断されること。
3. 変更ファイル一覧・追加API・テスト結果・起動確認手順を日本語で簡潔に報告すること。
