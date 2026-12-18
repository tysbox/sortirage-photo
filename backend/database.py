"""
backend/database.py
SQLite (WALモード + 複合インデックス) 永続化層
数万枚規模の横断検索・拡張子フィルタ・Vault Roots・Sortriage Tree・Stacking Groupsを管理
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

from .config import DB_PATH, ensure_data_dirs
from .tier_manager import validate_tier

DEFAULT_TAXONOMY = [
    {
        "id": "cat_season",
        "group": "季節 (Season)",
        "prefix": "#季節/",
        "items": ["#季節/春", "#季節/夏", "#季節/秋", "#季節/冬"],
    },
    {
        "id": "cat_light",
        "group": "光線・気象 (Light)",
        "prefix": "#光線・気象/",
        "items": [
            "#光線・気象/斜光・木漏れ日",
            "#光線・気象/朝霧・霞",
            "#光線・気象/雨天・湿潤",
            "#光線・気象/薄暮・陰翳",
        ],
    },
    {
        "id": "cat_location",
        "group": "場所・エリア (Location)",
        "prefix": "#場所/京都/",
        "items": [
            "#場所/京都/嵐山・嵯峨野",
            "#場所/京都/東山・南禅寺",
            "#場所/京都/東山・祇園",
            "#場所/京都/洛北・貴船",
            "#場所/京都/洛北・大原",
            "#場所/京都/洛北・一乗寺",
            "#場所/京都/洛北・紫野",
            "#場所/京都/洛西・衣笠",
            "#場所/京都/桂・洛西",
            "#場所/京都/洛南・東寺",
            "#場所/京都/洛南・宇治",
            "#場所/京都/洛南・伏見",
        ],
    },
    {
        "id": "cat_space",
        "group": "空間構造 (Spatial Axis)",
        "prefix": "#空間構造/",
        "items": [
            "#空間構造/石畳・参道",
            "#空間構造/室内から望む庭",
            "#空間構造/枯山水・砂紋",
            "#空間構造/水鏡・池泉",
        ],
    },
    {
        "id": "cat_technique",
        "group": "アート技法系統 (Tri-System)",
        "prefix": "#技法系統/",
        "items": [
            "#技法系統/Ⅰ_写実純化",
            "#技法系統/Ⅱ_心象再編_OpZ",
            "#技法系統/Ⅲ_物質化_カーボン調",
            "#技法系統/連作候補",
        ],
    },
]


def now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


class VaultDB:
    def __init__(self, db_path: Optional[Path] = None):
        if db_path is None:
            resolved_db, _ = ensure_data_dirs()
            self.db_path = resolved_db
        else:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self.db_path = db_path
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-32000;")
        return conn

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS vault_roots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    path TEXT NOT NULL UNIQUE,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_scanned_at TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS photos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    root_id INTEGER NOT NULL REFERENCES vault_roots(id) ON DELETE CASCADE,
                    path TEXT NOT NULL UNIQUE,
                    folder_path TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    title TEXT NOT NULL,
                    ext TEXT NOT NULL,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    mtime_ns INTEGER NOT NULL DEFAULT 0,
                    cache_key TEXT NOT NULL,
                    taken_at TEXT NOT NULL DEFAULT '',
                    camera TEXT NOT NULL DEFAULT '',
                    lens TEXT NOT NULL DEFAULT '',
                    focal REAL NOT NULL DEFAULT 0,
                    aperture TEXT NOT NULL DEFAULT '',
                    shutter TEXT NOT NULL DEFAULT '',
                    iso INTEGER NOT NULL DEFAULT 0,
                    ev TEXT NOT NULL DEFAULT '',
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    rating INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'unstarted',
                    memo TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS photo_tags (
                    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                    tag TEXT NOT NULL,
                    PRIMARY KEY (photo_id, tag)
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stacks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    collapsed INTEGER NOT NULL DEFAULT 0,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS stack_photos (
                    stack_id INTEGER NOT NULL REFERENCES stacks(id) ON DELETE CASCADE,
                    photo_id INTEGER NOT NULL REFERENCES photos(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (stack_id, photo_id)
                );

                CREATE TABLE IF NOT EXISTS stack_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    stack_id INTEGER NOT NULL REFERENCES stacks(id) ON DELETE CASCADE,
                    title TEXT NOT NULL DEFAULT '思考メモ',
                    body TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_photos_root ON photos(root_id);
                CREATE INDEX IF NOT EXISTS idx_photos_ext ON photos(ext);
                CREATE INDEX IF NOT EXISTS idx_photos_taken ON photos(taken_at DESC);
                CREATE INDEX IF NOT EXISTS idx_photos_camera ON photos(camera);
                CREATE INDEX IF NOT EXISTS idx_photos_rating ON photos(rating DESC);
                CREATE INDEX IF NOT EXISTS idx_photos_status ON photos(status);
                CREATE INDEX IF NOT EXISTS idx_photos_folder ON photos(folder_path);
                CREATE INDEX IF NOT EXISTS idx_photo_tags_tag ON photo_tags(tag, photo_id);
                """
            )
            # 初期タクソノミー（Sortriage Tree）が存在しなければ登録
            row = conn.execute("SELECT value FROM settings WHERE key='taxonomy'").fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES ('taxonomy', ?)",
                    (json.dumps(DEFAULT_TAXONOMY, ensure_ascii=False),),
                )
            # 初期スタックが0件なら1つサンプルを作成
            scnt = conn.execute("SELECT COUNT(*) AS c FROM stacks").fetchone()["c"]
            if scnt == 0:
                ts = now_iso()
                cur = conn.execute(
                    "INSERT INTO stacks(name, collapsed, sort_order, created_at) VALUES (?, 0, 0, ?)",
                    ("セレクト・スタック #1", ts),
                )
                stk_id = cur.lastrowid
                conn.execute(
                    "INSERT INTO stack_notes(stack_id, title, body, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (stk_id, "構成・コンセプトメモ", "ここに組写真の並び意図や共通仕上げ方針を記録できます。", ts, ts),
                )

            # ---- Tier A/B/C マイグレーション（未存在の列のみ安全に ALTER TABLE）----
            root_cols = {r["name"] for r in conn.execute("PRAGMA table_info(vault_roots)").fetchall()}
            if "tier" not in root_cols:
                conn.execute("ALTER TABLE vault_roots ADD COLUMN tier TEXT NOT NULL DEFAULT 'B'")
            if "is_backup" not in root_cols:
                conn.execute("ALTER TABLE vault_roots ADD COLUMN is_backup INTEGER NOT NULL DEFAULT 0")

            photo_cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
            if "cached_edge" not in photo_cols:
                conn.execute("ALTER TABLE photos ADD COLUMN cached_edge INTEGER NOT NULL DEFAULT 0")
                # 初回マイグレーション時のみ: 既存の1200pxキャッシュを誤って縮小しないためのバックフィル
                conn.execute("UPDATE photos SET cached_edge = 1200 WHERE cached_edge = 0")
            if "file_sig" not in photo_cols:
                conn.execute("ALTER TABLE photos ADD COLUMN file_sig TEXT NOT NULL DEFAULT ''")
            if "migrated_from" not in photo_cols:
                conn.execute("ALTER TABLE photos ADD COLUMN migrated_from TEXT NOT NULL DEFAULT ''")

            conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_file_sig ON photos(file_size, file_sig);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_photos_migrated_from ON photos(migrated_from);")

    # ---------------------------------------------------------
    # VAULT ROOTS
    # ---------------------------------------------------------
    def list_roots(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT r.*,
                       (SELECT COUNT(*) FROM photos p WHERE p.root_id = r.id) AS photo_count
                FROM vault_roots r
                ORDER BY r.id ASC
                """
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["enabled"] = bool(d["enabled"])
                d["is_backup"] = bool(d.get("is_backup", 0))
                d["online"] = os.path.isdir(d["path"])
                out.append(d)
            return out

    def add_root(self, path: str, name: Optional[str] = None, tier: str = "A", is_backup: bool = False) -> dict[str, Any]:
        norm_path = str(Path(path).expanduser().resolve())
        if not os.path.isdir(norm_path):
            raise ValueError(f"ディレクトリが見つかりません: {norm_path}")
        safe_tier = validate_tier(tier)
        disp_name = (name or Path(norm_path).name or norm_path).strip()
        ts = now_iso()
        with self.connect() as conn:
            existing = conn.execute("SELECT * FROM vault_roots WHERE path = ?", (norm_path,)).fetchone()
            if existing:
                # 再登録時は既存の tier / is_backup / enabled を保持する（誤ティア変更事故の防止）。
                # 既存が is_backup=1 の場合も enabled=1 への強制変更はしない。
                conn.execute("UPDATE vault_roots SET name = ? WHERE id = ?", (disp_name, existing["id"]))
                rid = existing["id"]
            else:
                # is_backup=True は重複表示防止のため初期状態で enabled=0（横断検索OFF）で登録
                enabled = 0 if is_backup else 1
                cur = conn.execute(
                    "INSERT INTO vault_roots(name, path, enabled, tier, is_backup, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (disp_name, norm_path, enabled, safe_tier, int(bool(is_backup)), ts),
                )
                rid = cur.lastrowid
        roots = [r for r in self.list_roots() if r["id"] == rid]
        return roots[0]

    def update_root(
        self,
        root_id: int,
        enabled: Optional[bool] = None,
        name: Optional[str] = None,
        tier: Optional[str] = None,
        is_backup: Optional[bool] = None,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM vault_roots WHERE id = ?", (root_id,)).fetchone()
            if not row:
                raise KeyError(f"Vault Root ID {root_id} not found")
            new_enabled = int(enabled) if enabled is not None else row["enabled"]
            new_name = name.strip() if (name is not None and name.strip()) else row["name"]
            new_tier = validate_tier(tier) if tier is not None else row["tier"]
            new_is_backup = int(bool(is_backup)) if is_backup is not None else row["is_backup"]
            conn.execute(
                "UPDATE vault_roots SET enabled = ?, name = ?, tier = ?, is_backup = ? WHERE id = ?",
                (new_enabled, new_name, new_tier, new_is_backup, root_id),
            )
        return [r for r in self.list_roots() if r["id"] == root_id][0]

    def delete_root(self, root_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM vault_roots WHERE id = ?", (root_id,))

    def mark_root_scanned(self, root_id: int) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE vault_roots SET last_scanned_at = ? WHERE id = ?", (now_iso(), root_id))

    # ---------------------------------------------------------
    # TAXONOMY (SORTRIAGE TREE)
    # ---------------------------------------------------------
    def get_taxonomy(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key='taxonomy'").fetchone()
            if not row:
                return DEFAULT_TAXONOMY
            return json.loads(row["value"])

    def save_taxonomy(self, taxonomy: list[dict[str, Any]]) -> list[dict[str, Any]]:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES ('taxonomy', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(taxonomy, ensure_ascii=False),),
            )
        return taxonomy

    def rename_tag_globally(self, old_tag: str, new_tag: str) -> int:
        if not old_tag or not new_tag or old_tag == new_tag:
            return 0
        with self.connect() as conn:
            # 既に new_tag を持つ写真の重複を回避してからリネーム
            conn.execute(
                """
                DELETE FROM photo_tags
                WHERE tag = ?
                  AND photo_id IN (SELECT photo_id FROM photo_tags WHERE tag = ?)
                """,
                (old_tag, new_tag),
            )
            cur = conn.execute("UPDATE photo_tags SET tag = ? WHERE tag = ?", (new_tag, old_tag))
            return cur.rowcount

    # ---------------------------------------------------------
    # PHOTOS QUERY & FACETS (OPTIMIZED FOR 50,000+ ITEMS)
    # ---------------------------------------------------------
    def _build_enabled_roots_clause(self, conn: sqlite3.Connection, root_ids: Optional[list[int]] = None) -> tuple[str, list[Any]]:
        if root_ids is not None:
            if len(root_ids) == 0:
                return "1=0", []
            placeholders = ",".join("?" for _ in root_ids)
            return f"p.root_id IN ({placeholders})", list(root_ids)
        rows = conn.execute("SELECT id FROM vault_roots WHERE enabled = 1").fetchall()
        enabled_ids = [r["id"] for r in rows]
        if not enabled_ids:
            return "1=0", []
        placeholders = ",".join("?" for _ in enabled_ids)
        return f"p.root_id IN ({placeholders})", enabled_ids

    def query_photos(
        self,
        q: str = "",
        status: str = "all",
        camera: str = "",
        exts: Optional[list[str]] = None,
        tags: Optional[list[str]] = None,
        tag_logic: str = "AND",
        folder_path: str = "",
        root_ids: Optional[list[int]] = None,
        tiers: Optional[list[str]] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        migrated_from: Optional[str] = None,
        untagged_a: bool = False,
        a_place: str = "",
        a_theme: str = "",
        a_subject: str = "",
        a_other: str = "",
        sort: str = "date_desc",
        limit: int = 120,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            where = []
            params: list[Any] = []

            root_clause, root_params = self._build_enabled_roots_clause(conn, root_ids)
            where.append(root_clause)
            params.extend(root_params)

            if status == "unlabeled":
                where.append("NOT EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id)")
            elif status == "wip":
                where.append("p.status = 'wip'")
            elif status == "done":
                where.append("p.status = 'done'")
            elif status == "star4":
                where.append("p.rating >= 4")

            if camera:
                where.append("p.camera = ?")
                params.append(camera)

            if exts:
                norm_exts = [e.strip().upper() for e in exts if e.strip()]
                if norm_exts:
                    ph = ",".join("?" for _ in norm_exts)
                    where.append(f"p.ext IN ({ph})")
                    params.extend(norm_exts)

            if folder_path:
                where.append("p.folder_path = ?")
                params.append(folder_path)

            if tiers:
                clean_tiers = [validate_tier(t) for t in tiers if str(t).strip()]
                if clean_tiers:
                    ph = ",".join("?" for _ in clean_tiers)
                    where.append(f"r.tier IN ({ph})")
                    params.extend(clean_tiers)

            # taken_at の区切り文字差（YYYY:MM:DD / YYYY-MM-DD）を吸収した日付絞り込み。
            # 空文字の写真は日付指定時に除外される（REPLACE結果が '' になるため比較で偽になる）。
            if date_from:
                where.append("REPLACE(SUBSTR(p.taken_at, 1, 10), ':', '-') >= ?")
                params.append(str(date_from).strip())
            if date_to:
                where.append("REPLACE(SUBSTR(p.taken_at, 1, 10), ':', '-') <= ?")
                params.append(str(date_to).strip())

            if migrated_from is not None:
                where.append("p.migrated_from = ?")
                params.append(str(migrated_from))

            if untagged_a:
                where.append(
                    "NOT EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id AND pt.tag LIKE '#A/%')"
                )

            # #A/ 自由入力 4 項目の部分一致絞り込み（LIKE ワイルドカードはエスケープする）
            for col, val in (("a_place", a_place), ("a_theme", a_theme), ("a_subject", a_subject), ("a_other", a_other)):
                v = str(val or "").strip()
                if not v:
                    continue
                prefix = {"a_place": "#A/場所/", "a_theme": "#A/テーマ/", "a_subject": "#A/被写体/", "a_other": "#A/その他/"}[col]
                esc_v = v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                where.append(
                    "EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id "
                    f"AND pt.tag LIKE ? ESCAPE '\\')"
                )
                params.append(f"{prefix}%{esc_v}%")

            if tags:
                clean_tags = [t.strip() for t in tags if t.strip()]
                if clean_tags:
                    if tag_logic.upper() == "OR":
                        ph = ",".join("?" for _ in clean_tags)
                        where.append(
                            f"EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id AND pt.tag IN ({ph}))"
                        )
                        params.extend(clean_tags)
                    else:
                        for t in clean_tags:
                            where.append(
                                "EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id AND pt.tag = ?)"
                            )
                            params.append(t)

            if q.strip():
                like = f"%{q.strip()}%"
                where.append(
                    """(
                        p.title LIKE ? OR p.filename LIKE ? OR p.camera LIKE ?
                        OR p.lens LIKE ? OR p.memo LIKE ? OR p.path LIKE ?
                        OR EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id AND pt.tag LIKE ?)
                    )"""
                )
                params.extend([like] * 7)

            where_sql = " AND ".join(where) if where else "1=1"

            # #A/ 4項目ソート: 未設定を末尾へ送り、値昇順 → 撮影日時降順
            a_sort_expr = {
                "a_place_asc": "#A/場所/",
                "a_theme_asc": "#A/テーマ/",
                "a_subject_asc": "#A/被写体/",
                "a_other_asc": "#A/その他/",
            }
            order_map = {
                "date_desc": "p.taken_at DESC, p.id DESC",
                "date_asc": "p.taken_at ASC, p.id ASC",
                "rating_desc": "p.rating DESC, p.taken_at DESC",
                "focal_desc": "p.focal DESC, p.taken_at DESC",
                "name_asc": "p.filename ASC",
                "ext_asc": "p.ext ASC, p.taken_at DESC, p.id DESC",
                "root_asc": "r.name ASC, p.taken_at DESC, p.id DESC",
            }
            if sort in a_sort_expr:
                pref = a_sort_expr[sort]
                order_map[sort] = (
                    f"(CASE WHEN EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id "
                    f"AND pt.tag LIKE '{pref}%') THEN 1 ELSE 0 END) ASC, "
                    f"(SELECT MIN(REPLACE(SUBSTR(pt.tag, {len(pref) + 1}), CHAR(9), '')) FROM photo_tags pt "
                    f"WHERE pt.photo_id = p.id AND pt.tag LIKE '{pref}%') ASC, "
                    "p.taken_at DESC, p.id DESC"
                )
            order_sql = order_map.get(sort, order_map["date_desc"])

            total = conn.execute(
                f"SELECT COUNT(*) AS c FROM photos p JOIN vault_roots r ON r.id = p.root_id WHERE {where_sql}",
                params,
            ).fetchone()["c"]

            rows = conn.execute(
                f"""
                SELECT p.*, r.tier AS root_tier, r.name AS root_name,
                       (SELECT GROUP_CONCAT(pt.tag, '||') FROM photo_tags pt WHERE pt.photo_id = p.id) AS tag_concat
                FROM photos p
                JOIN vault_roots r ON r.id = p.root_id
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """,
                params + [limit, offset],
            ).fetchall()

            items = []
            for r in rows:
                d = dict(r)
                tc = d.pop("tag_concat", None)
                d["tags"] = sorted(tc.split("||")) if tc else []
                items.append(d)

            return {"total": total, "limit": limit, "offset": offset, "items": items}

    def get_facets(self, tiers: Optional[list[str]] = None) -> dict[str, Any]:
        """
        有効(enabled=1)なVault Roots全体の統計・カメラ別・拡張子別・タグ別集計を返す。
        tiers 指定時はそのティアのみを集計対象にする（メイン画面では ["B", "C"] を渡して A を完全除外）。
        タグ集計からは #A/ プレフィックス（A画面専用の旧タグ名前空間）を除外する。
        """
        with self.connect() as conn:
            root_clause, root_params = self._build_enabled_roots_clause(conn, None)
            tier_clause = ""
            if tiers:
                clean_tiers = [validate_tier(t) for t in tiers if str(t).strip()]
                if clean_tiers:
                    ph = ",".join("?" for _ in clean_tiers)
                    tier_clause = f" AND r.tier IN ({ph})"
                    root_params = list(root_params) + clean_tiers
            total = conn.execute(
                f"SELECT COUNT(*) AS c FROM photos p JOIN vault_roots r ON r.id = p.root_id WHERE {root_clause}{tier_clause}",
                root_params,
            ).fetchone()["c"]
            unlabeled = conn.execute(
                f"""
                SELECT COUNT(*) AS c FROM photos p
                JOIN vault_roots r ON r.id = p.root_id
                WHERE {root_clause}{tier_clause}
                  AND NOT EXISTS (SELECT 1 FROM photo_tags pt WHERE pt.photo_id = p.id)
                """,
                root_params,
            ).fetchone()["c"]

            cams = [
                {"camera": r["camera"] or "Unknown", "count": r["c"]}
                for r in conn.execute(
                    f"""
                    SELECT p.camera, COUNT(*) AS c FROM photos p
                    JOIN vault_roots r ON r.id = p.root_id
                    WHERE {root_clause}{tier_clause}
                    GROUP BY p.camera
                    ORDER BY c DESC
                    """,
                    root_params,
                ).fetchall()
            ]

            exts = [
                {"ext": r["ext"], "count": r["c"]}
                for r in conn.execute(
                    f"""
                    SELECT p.ext, COUNT(*) AS c FROM photos p
                    JOIN vault_roots r ON r.id = p.root_id
                    WHERE {root_clause}{tier_clause}
                    GROUP BY p.ext
                    ORDER BY c DESC
                    """,
                    root_params,
                ).fetchall()
            ]

            tag_rows = conn.execute(
                f"""
                SELECT pt.tag, COUNT(*) AS c
                FROM photo_tags pt
                JOIN photos p ON p.id = pt.photo_id
                JOIN vault_roots r ON r.id = p.root_id
                WHERE {root_clause}{tier_clause}
                  AND pt.tag NOT LIKE '#A/%'
                GROUP BY pt.tag
                ORDER BY c DESC
                """,
                root_params,
            ).fetchall()
            tags = {r["tag"]: r["c"] for r in tag_rows}

            tier_rows = conn.execute(
                f"""
                SELECT r.tier AS tier, COUNT(*) AS c
                FROM photos p
                JOIN vault_roots r ON r.id = p.root_id
                WHERE {root_clause}{tier_clause}
                GROUP BY r.tier
                ORDER BY r.tier ASC
                """,
                root_params,
            ).fetchall()
            tier_counts = {r["tier"]: r["c"] for r in tier_rows}
            tiers_out = [
                {"tier": t, "count": tier_counts.get(t, 0)}
                for t in ("A", "B", "C")
            ]

            migrated_from_a_count = conn.execute(
                f"""
                SELECT COUNT(*) AS c FROM photos p
                JOIN vault_roots r ON r.id = p.root_id
                WHERE {root_clause}{tier_clause} AND p.migrated_from = 'A'
                """,
                root_params,
            ).fetchone()["c"]

            return {
                "total": total,
                "unlabeled": unlabeled,
                "cameras": cams,
                "extensions": exts,
                "tiers": tiers_out,
                "migrated_from_a_count": migrated_from_a_count,
                "tags": tags,
            }

    def get_photo(self, photo_id: int) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            r = conn.execute(
                """
                SELECT p.*, r.tier AS root_tier, r.name AS root_name,
                       (SELECT GROUP_CONCAT(pt.tag, '||') FROM photo_tags pt WHERE pt.photo_id = p.id) AS tag_concat
                FROM photos p
                JOIN vault_roots r ON r.id = p.root_id
                WHERE p.id = ?
                """,
                (photo_id,),
            ).fetchone()
            if not r:
                return None
            d = dict(r)
            tc = d.pop("tag_concat", None)
            d["tags"] = sorted(tc.split("||")) if tc else []
            return d

    def update_photo(
        self,
        photo_id: int,
        rating: Optional[int] = None,
        status: Optional[str] = None,
        memo: Optional[str] = None,
        title: Optional[str] = None,
        tags: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            cur_row = conn.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
            if not cur_row:
                raise KeyError(f"Photo {photo_id} not found")

            new_rating = max(0, min(5, int(rating))) if rating is not None else cur_row["rating"]
            new_status = status if status in ("unstarted", "wip", "done") else cur_row["status"]
            new_memo = memo if memo is not None else cur_row["memo"]
            new_title = title.strip() if (title is not None and title.strip()) else cur_row["title"]

            conn.execute(
                """
                UPDATE photos
                SET rating = ?, status = ?, memo = ?, title = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_rating, new_status, new_memo, new_title, now_iso(), photo_id),
            )

            if tags is not None:
                clean = sorted({t.strip() for t in tags if t.strip()})
                conn.execute("DELETE FROM photo_tags WHERE photo_id = ?", (photo_id,))
                for t in clean:
                    conn.execute("INSERT OR IGNORE INTO photo_tags(photo_id, tag) VALUES (?, ?)", (photo_id, t))

        return self.get_photo(photo_id)  # type: ignore

    # ---------------------------------------------------------
    # FOLDERS (ACROSS ENABLED ROOTS)
    # ---------------------------------------------------------
    def list_folders(self) -> list[dict[str, Any]]:
        """有効なVault Roots配下のサブフォルダ一覧（写真枚数付き＋空ディレクトリも含む）を返す。"""
        with self.connect() as conn:
            roots = conn.execute("SELECT * FROM vault_roots WHERE enabled = 1 ORDER BY id ASC").fetchall()
            counts_by_folder: dict[str, int] = {}
            root_by_folder: dict[str, int] = {}

            for row in conn.execute(
                """
                SELECT folder_path, root_id, COUNT(*) AS c
                FROM photos
                WHERE root_id IN (SELECT id FROM vault_roots WHERE enabled = 1)
                GROUP BY folder_path
                """
            ).fetchall():
                counts_by_folder[row["folder_path"]] = row["c"]
                root_by_folder[row["folder_path"]] = row["root_id"]

            folders_map: dict[str, dict[str, Any]] = {}
            for r in roots:
                rpath = r["path"]
                rname = r["name"]
                rid = r["id"]
                online = os.path.isdir(rpath)

                # ルート自身を追加
                folders_map[rpath] = {
                    "path": rpath,
                    "name": f"{rname} (Root)",
                    "root_id": rid,
                    "root_name": rname,
                    "count": counts_by_folder.get(rpath, 0),
                    "online": online,
                }
                # DBに登録済みのサブフォルダを追加
                for fp, cnt in counts_by_folder.items():
                    if root_by_folder.get(fp) == rid and fp not in folders_map:
                        rel = os.path.relpath(fp, rpath)
                        folders_map[fp] = {
                            "path": fp,
                            "name": f"{rname} / {rel}",
                            "root_id": rid,
                            "root_name": rname,
                            "count": cnt,
                            "online": os.path.isdir(fp),
                        }
                # オンラインなら直下の空サブフォルダも移動先として拾う（最大2階層）
                if online:
                    try:
                        for entry in sorted(os.scandir(rpath), key=lambda e: e.name):
                            if entry.is_dir(follow_symlinks=False) and not entry.name.startswith("."):
                                if entry.path not in folders_map:
                                    folders_map[entry.path] = {
                                        "path": entry.path,
                                        "name": f"{rname} / {entry.name}",
                                        "root_id": rid,
                                        "root_name": rname,
                                        "count": counts_by_folder.get(entry.path, 0),
                                        "online": True,
                                    }
                    except OSError:
                        pass

            return sorted(folders_map.values(), key=lambda x: (x["root_id"], x["path"]))

    def update_photo_location(self, photo_id: int, new_path: str, new_folder: str, new_root_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE photos
                SET path = ?, folder_path = ?, root_id = ?, filename = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_path, new_folder, new_root_id, os.path.basename(new_path), now_iso(), photo_id),
            )

    def update_photo_moved(
        self,
        photo_id: int,
        new_path: str,
        new_folder: str,
        new_root_id: int,
        new_cache_key: str,
        new_cached_edge: int,
        new_file_sig: str,
        file_size: Optional[int] = None,
        mtime_ns: Optional[int] = None,
        width: Optional[int] = None,
        height: Optional[int] = None,
        migrated_from: Optional[str] = None,
    ) -> None:
        """
        写真移動・ティア変更時に id を維持したまま UPDATE する。
        絶対に DELETE + INSERT しない（タグ・レーティング・メモ・stack_photos 紐付けを100%保持）。
        width / height は None 指定時は既存値を保持する（sips 等の縮小済みデコード結果で上書きしない）。
        migrated_from は None 指定時は既存値を維持し、"" または "A" のときだけ上書きする。
        """
        with self.connect() as conn:
            row = conn.execute("SELECT width, height FROM photos WHERE id = ?", (photo_id,)).fetchone()
            if not row:
                raise KeyError(f"Photo {photo_id} not found")
            new_width = int(width) if width is not None else row["width"]
            new_height = int(height) if height is not None else row["height"]
            conn.execute(
                """
                UPDATE photos
                SET path = ?, folder_path = ?, root_id = ?, filename = ?,
                    cache_key = ?, cached_edge = ?, file_sig = ?,
                    file_size = COALESCE(?, file_size),
                    mtime_ns = COALESCE(?, mtime_ns),
                    width = ?, height = ?,
                    migrated_from = COALESCE(?, migrated_from),
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_path, new_folder, new_root_id, os.path.basename(new_path),
                    new_cache_key, int(new_cached_edge), new_file_sig,
                    file_size, mtime_ns,
                    new_width, new_height,
                    migrated_from, now_iso(), photo_id,
                ),
            )

    def clear_migrated_flag(self, photo_ids: list[int], remove_a_tags: bool = False) -> dict[str, Any]:
        """
        A→B 移行組の migrated_from フラグを '' へ戻す（整理完了）。
        remove_a_tags=True のときは #A/ プレフィックスの旧タグだけを安全に削除し、正規タグは保持する。
        """
        unique_ids = list(dict.fromkeys(int(pid) for pid in photo_ids))
        if not unique_ids:
            return {"updated_count": 0, "removed_tag_count": 0}
        placeholders = ",".join("?" for _ in unique_ids)
        removed_tag_count = 0
        with self.connect() as conn:
            cur = conn.execute(
                f"UPDATE photos SET migrated_from = '', updated_at = ? WHERE id IN ({placeholders}) AND migrated_from = 'A'",
                [now_iso()] + unique_ids,
            )
            updated_count = cur.rowcount
            if remove_a_tags:
                cur2 = conn.execute(
                    f"DELETE FROM photo_tags WHERE photo_id IN ({placeholders}) AND tag LIKE '#A/%'",
                    unique_ids,
                )
                removed_tag_count = cur2.rowcount
        return {"updated_count": updated_count, "removed_tag_count": removed_tag_count}

    # ---------------------------------------------------------
    # STACKING GROUPS & MULTIPLE THINKING NOTES
    # ---------------------------------------------------------
    def list_stacks(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            s_rows = conn.execute("SELECT * FROM stacks ORDER BY sort_order ASC, id DESC").fetchall()
            out = []
            for s in s_rows:
                sid = s["id"]
                p_rows = conn.execute(
                    """
                    SELECT p.id, p.title, p.filename, p.ext, p.focal, p.aperture, p.rating, p.status,
                           p.cached_edge, r.tier AS root_tier
                    FROM stack_photos sp
                    JOIN photos p ON p.id = sp.photo_id
                    JOIN vault_roots r ON r.id = p.root_id
                    WHERE sp.stack_id = ?
                    ORDER BY sp.position ASC, sp.photo_id ASC
                    """,
                    (sid,),
                ).fetchall()
                n_rows = conn.execute(
                    "SELECT * FROM stack_notes WHERE stack_id = ? ORDER BY id ASC",
                    (sid,),
                ).fetchall()
                out.append(
                    {
                        "id": sid,
                        "name": s["name"],
                        "collapsed": bool(s["collapsed"]),
                        "photos": [dict(pr) for pr in p_rows],
                        "notes": [dict(nr) for nr in n_rows],
                    }
                )
            return out

    def create_stack(self, name: str, initial_photo_id: Optional[int] = None) -> dict[str, Any]:
        ts = now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO stacks(name, collapsed, sort_order, created_at) VALUES (?, 0, 0, ?)",
                (name.strip() or "新規スタック", ts),
            )
            sid = cur.lastrowid
            if initial_photo_id is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO stack_photos(stack_id, photo_id, position) VALUES (?, ?, 0)",
                    (sid, initial_photo_id),
                )
            conn.execute(
                "INSERT INTO stack_notes(stack_id, title, body, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (sid, "構成・コンセプトメモ", "", ts, ts),
            )
        return [s for s in self.list_stacks() if s["id"] == sid][0]

    def update_stack(self, stack_id: int, name: Optional[str] = None, collapsed: Optional[bool] = None) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM stacks WHERE id = ?", (stack_id,)).fetchone()
            if not row:
                raise KeyError(f"Stack {stack_id} not found")
            new_name = name.strip() if (name is not None and name.strip()) else row["name"]
            new_col = int(collapsed) if collapsed is not None else row["collapsed"]
            conn.execute("UPDATE stacks SET name = ?, collapsed = ? WHERE id = ?", (new_name, new_col, stack_id))
        return [s for s in self.list_stacks() if s["id"] == stack_id][0]

    def delete_stack(self, stack_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM stacks WHERE id = ?", (stack_id,))

    def add_photo_to_stack(self, stack_id: int, photo_id: int) -> None:
        with self.connect() as conn:
            mx = conn.execute(
                "SELECT COALESCE(MAX(position), -1) AS m FROM stack_photos WHERE stack_id = ?",
                (stack_id,),
            ).fetchone()["m"]
            conn.execute(
                "INSERT OR IGNORE INTO stack_photos(stack_id, photo_id, position) VALUES (?, ?, ?)",
                (stack_id, photo_id, mx + 1),
            )

    def remove_photo_from_stack(self, stack_id: int, photo_id: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM stack_photos WHERE stack_id = ? AND photo_id = ?",
                (stack_id, photo_id),
            )

    def add_stack_note(self, stack_id: int, title: str = "思考メモ", body: str = "") -> dict[str, Any]:
        ts = now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO stack_notes(stack_id, title, body, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (stack_id, title, body, ts, ts),
            )
            nid = cur.lastrowid
            row = conn.execute("SELECT * FROM stack_notes WHERE id = ?", (nid,)).fetchone()
            return dict(row)

    def update_stack_note(self, note_id: int, title: Optional[str] = None, body: Optional[str] = None) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM stack_notes WHERE id = ?", (note_id,)).fetchone()
            if not row:
                raise KeyError(f"Note {note_id} not found")
            new_title = title if title is not None else row["title"]
            new_body = body if body is not None else row["body"]
            conn.execute(
                "UPDATE stack_notes SET title = ?, body = ?, updated_at = ? WHERE id = ?",
                (new_title, new_body, now_iso(), note_id),
            )
            return dict(conn.execute("SELECT * FROM stack_notes WHERE id = ?", (note_id,)).fetchone())

    def delete_stack_note(self, note_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM stack_notes WHERE id = ?", (note_id,))
