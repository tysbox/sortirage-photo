"""
tag_batch.py
SORTRIAGE — 複数写真へのタグ一括適用モジュール（1トランザクション高速処理 + Undo対応）

配置先: backend/tag_batch.py（プロジェクト直下に置いても動作します）
依存: Python標準ライブラリのみ（追加pipインストール不要）
"""

from __future__ import annotations

import datetime
from typing import Any, Iterable, Optional


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def compute_next_tags(
    old_tags: Iterable[str],
    incoming_tags: Iterable[str],
    mode: str = "merge",
    category_prefixes: Optional[Iterable[str]] = None,
    restore_tags: Optional[Iterable[str]] = None,
) -> list[str]:
    """
    1枚分の更新後タグ配列を計算する純粋関数。
    - mode="merge":   既存タグを残しつつ追加。ただし category_prefixes に含まれる
                      同一カテゴリーのプレフィックスが incoming_tags にある場合のみ、
                      そのカテゴリーの既存タグを置換する（スマートマージ）。
    - mode="replace": incoming_tags で完全上書き。
    - mode="restore": Undo 用に restore_tags の状態へ完全復元。
    """
    clean_old = sorted({t.strip() for t in old_tags if t and t.strip()})
    clean_in = sorted({t.strip() for t in incoming_tags if t and t.strip()})

    if mode == "restore":
        return sorted({t.strip() for t in (restore_tags or []) if t and t.strip()})

    if mode == "replace":
        return clean_in

    if mode != "merge":
        raise ValueError(f"未対応のモードです: {mode} (merge / replace / restore)")

    # prefix は長い順に判定して誤マッチを防ぐ（例: #場所/京都/ と #場所/ が共存する場合）
    prefixes = sorted(
        {p.strip() for p in (category_prefixes or []) if p and p.strip()},
        key=len,
        reverse=True,
    )
    incoming_prefixes = {
        pref for pref in prefixes if any(t.startswith(pref) for t in clean_in)
    }

    if incoming_prefixes:
        kept = [
            t for t in clean_old
            if not any(t.startswith(pref) for pref in incoming_prefixes)
        ]
    else:
        kept = list(clean_old)

    return sorted(set(kept) | set(clean_in))


def batch_update_tags(
    db: Any,
    photo_ids: list[int],
    tags: Optional[list[str]] = None,
    mode: str = "merge",
    category_prefixes: Optional[list[str]] = None,
    restore_map: Optional[dict[str, list[str]]] = None,
) -> dict[str, Any]:
    """
    VaultDB の photo_tags を1トランザクションで一括更新し、
    Undo用の変更前スナップショット（previous_tags）を返す。
    """
    if mode not in ("merge", "replace", "restore"):
        raise ValueError(f"未対応のモードです: {mode}")

    # 順序を保って重複除去
    unique_ids = list(dict.fromkeys(int(pid) for pid in photo_ids))
    if not unique_ids:
        return {"updated_count": 0, "missing_ids": [], "previous_tags": {}, "mode": mode}

    clean_tags = sorted({t.strip() for t in (tags or []) if t and t.strip()})
    if category_prefixes is None and hasattr(db, "get_taxonomy"):
        try:
            category_prefixes = [
                c.get("prefix", "") for c in db.get_taxonomy() if c.get("prefix")
            ]
        except Exception:
            category_prefixes = []

    ts = _now_iso()
    previous_tags: dict[str, list[str]] = {}
    missing_ids: list[int] = []
    updated_count = 0

    with db.connect() as conn:
        for pid in unique_ids:
            exists = conn.execute("SELECT 1 FROM photos WHERE id = ?", (pid,)).fetchone()
            if not exists:
                missing_ids.append(pid)
                continue

            rows = conn.execute(
                "SELECT tag FROM photo_tags WHERE photo_id = ?", (pid,)
            ).fetchall()
            old_tags = sorted(r["tag"] for r in rows)
            previous_tags[str(pid)] = old_tags

            restore_tags = None
            if mode == "restore":
                if restore_map is None:
                    raise ValueError("mode='restore' では restore_map が必要です")
                restore_tags = restore_map.get(str(pid), [])

            next_tags = compute_next_tags(
                old_tags=old_tags,
                incoming_tags=clean_tags,
                mode=mode,
                category_prefixes=category_prefixes,
                restore_tags=restore_tags,
            )

            conn.execute("DELETE FROM photo_tags WHERE photo_id = ?", (pid,))
            if next_tags:
                conn.executemany(
                    "INSERT OR IGNORE INTO photo_tags(photo_id, tag) VALUES (?, ?)",
                    [(pid, t) for t in next_tags],
                )
            conn.execute("UPDATE photos SET updated_at = ? WHERE id = ?", (ts, pid))
            updated_count += 1

    return {
        "updated_count": updated_count,
        "missing_ids": missing_ids,
        "previous_tags": previous_tags,
        "mode": mode,
    }
