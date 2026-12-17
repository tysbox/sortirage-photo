"""
cache_manager.py
SORTRIAGE — ビューワー用 WebP キャッシュフォルダの確認・指定・安全移動マネージャー

配置先: backend/cache_manager.py（プロジェクト直下に置いても動作します）
依存: Python標準ライブラリのみ（追加pipインストール不要）
"""

from __future__ import annotations

import os
import shutil
import threading
from pathlib import Path
from typing import Any, Iterable, Optional

DEFAULT_IGNORED_DIR_NAMES = {
    ".git", ".svn", ".hg", "__pycache__", "node_modules",
    ".Spotlight-V100", ".Trashes", ".fseventsd", ".TemporaryItems",
    "$RECYCLE.BIN", "System Volume Information", "@eaDir",
    ".sortriage_data", ".photovault",
}


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _test_writable(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    probe = target / ".sortriage_write_test"
    probe.write_bytes(b"ok")
    probe.unlink(missing_ok=True)


def scan_cache_usage(cache_dir: Path) -> tuple[int, int]:
    """(.webp ファイル数, 合計バイト数) を高速に集計する。"""
    if not cache_dir.is_dir():
        return 0, 0
    count = 0
    total_bytes = 0
    stack = [str(cache_dir)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif (
                            entry.is_file(follow_symlinks=False)
                            and entry.name.lower().endswith(".webp")
                        ):
                            count += 1
                            total_bytes += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return count, total_bytes


def get_free_bytes(target: Path) -> int:
    probe = target.resolve()
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return shutil.disk_usage(str(probe)).free
    except OSError:
        return 0


def _read_setting(db: Any, key: str) -> Optional[str]:
    if hasattr(db, "get_cache_dir_setting") and key == "cache_dir":
        return db.get_cache_dir_setting()
    with db.connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row and row["value"] and str(row["value"]).strip():
            return str(row["value"]).strip()
    return None


def _write_setting(db: Any, key: str, value: Optional[str]) -> None:
    if hasattr(db, "set_cache_dir_setting") and key == "cache_dir":
        db.set_cache_dir_setting(value)
        return
    with db.connect() as conn:
        if value is None or not value.strip():
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
        else:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value.strip()),
            )


class CacheManager:
    def __init__(
        self,
        db: Any,
        default_cache_dir: Path,
        scanner: Any,
        ignored_dir_names: Optional[Iterable[str]] = None,
    ):
        self.db = db
        self.default_cache_dir = Path(default_cache_dir).expanduser().resolve()
        self.scanner = scanner
        self.ignored_dir_names = set(ignored_dir_names or DEFAULT_IGNORED_DIR_NAMES)
        self._lock = threading.Lock()

        saved = _read_setting(db, "cache_dir")
        if saved:
            self._active_dir = Path(saved).expanduser().resolve()
            self._source = "ui"
        elif os.environ.get("SORTRIAGE_DATA_DIR"):
            self._active_dir = self.default_cache_dir
            self._source = "cli_env"
        else:
            self._active_dir = self.default_cache_dir
            self._source = "default"

        self._apply_to_scanner(self._active_dir)

        self._state: dict[str, Any] = {
            "migrating": False,
            "mode": "",
            "total_files": 0,
            "processed_files": 0,
            "total_bytes": 0,
            "copied_bytes": 0,
            "errors": 0,
            "last_message": "待機中",
        }

    def _apply_to_scanner(self, new_dir: Path) -> None:
        if hasattr(self.scanner, "set_cache_dir"):
            self.scanner.set_cache_dir(new_dir)
        else:
            # フォールバック：set_cache_dir 未実装でも安全に同期
            new_dir.mkdir(parents=True, exist_ok=True)
            if hasattr(self.scanner, "_lock"):
                with self.scanner._lock:
                    self.scanner.cache_dir = new_dir
            else:
                self.scanner.cache_dir = new_dir

    def get_cache_dir(self) -> Path:
        with self._lock:
            return self._active_dir

    def get_source(self) -> str:
        with self._lock:
            return self._source

    def is_migrating(self) -> bool:
        with self._lock:
            return bool(self._state["migrating"])

    def get_summary(self) -> dict[str, Any]:
        """/api/status 用の軽量サマリー（全ファイル再走査を行わない）。"""
        active = self.get_cache_dir()
        return {
            "path": str(active),
            "source": self.get_source(),
            "online": active.is_dir(),
            "migrating": self.is_migrating(),
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            out = dict(self._state)
            out["active_path"] = str(self._active_dir)
            out["source"] = self._source
            return out

    def get_info(self) -> dict[str, Any]:
        """/api/cache/info 用の詳細情報（枚数・使用容量・空き容量を含む）。"""
        active = self.get_cache_dir()
        online = active.is_dir()
        file_count, total_bytes = scan_cache_usage(active) if online else (0, 0)
        return {
            "path": str(active),
            "default_path": str(self.default_cache_dir),
            "source": self.get_source(),
            "online": online,
            "file_count": file_count,
            "total_bytes": total_bytes,
            "free_bytes": get_free_bytes(active),
            "migration": self.get_status(),
        }

    def _validate_target(self, target_dir: Path, mode: str) -> None:
        if mode in ("move", "copy", "switch_only"):
            for r in self.db.list_roots():
                rp = Path(r["path"]).resolve()
                # Vault Root 自身または内側への配置は WebP 再スキャン事故を防ぐため禁止
                if target_dir == rp or _is_relative_to(target_dir, rp):
                    if target_dir.name not in self.ignored_dir_names:
                        raise ValueError(
                            f"監視対象フォルダ（Vault Root: {r['name']}）の内側は "
                            "WebPの再スキャン防止のため指定できません。別の専用フォルダを指定してください。"
                        )
                # 逆に Vault Root を内包する親フォルダ（ドライブ直下等）も安全のため禁止
                if _is_relative_to(rp, target_dir):
                    raise ValueError(
                        f"監視対象フォルダ（Vault Root: {r['name']}）の親フォルダは "
                        "キャッシュ保存先として指定できません。専用の独立フォルダを指定してください。"
                    )
        _test_writable(target_dir)

    def _switch_active(self, new_dir: Path, source: str) -> None:
        self._apply_to_scanner(new_dir)
        _write_setting(self.db, "cache_dir", str(new_dir) if source == "ui" else None)
        with self._lock:
            self._active_dir = new_dir
            self._source = source

    def apply_change(self, target_path: str, mode: str) -> dict[str, Any]:
        if mode not in ("move", "copy", "switch_only", "reset_default"):
            raise ValueError(f"未対応のモードです: {mode}")
        if self.scanner.get_status().get("scanning"):
            raise RuntimeError("スキャン実行中のためキャッシュフォルダを変更できません。")
        if self.is_migrating():
            raise RuntimeError("別のキャッシュ移行処理が実行中です。")

        if mode == "reset_default":
            _test_writable(self.default_cache_dir)
            default_src = "cli_env" if os.environ.get("SORTRIAGE_DATA_DIR") else "default"
            self._switch_active(self.default_cache_dir, default_src)
            return {"started_async": False, "info": self.get_info()}

        if not target_path or not target_path.strip():
            raise ValueError("フォルダパスを入力してください。")

        src_dir = self.get_cache_dir().resolve()
        dst_dir = Path(target_path).expanduser().resolve()

        if dst_dir == src_dir:
            raise ValueError("現在使用中のキャッシュフォルダと同じ場所が指定されています。")
        if _is_relative_to(dst_dir, src_dir) or _is_relative_to(src_dir, dst_dir):
            raise ValueError("現在のキャッシュフォルダと親子関係にあるパスは指定できません。")

        self._validate_target(dst_dir, mode)

        if mode == "switch_only":
            self._switch_active(dst_dir, "ui")
            return {"started_async": False, "info": self.get_info()}

        # move / copy: 事前容量チェック後にバックグラウンド実行
        if not src_dir.is_dir():
            raise ValueError("現在のキャッシュフォルダがオフラインのため移動・コピーできません。")

        webp_files: list[tuple[Path, Path, int]] = []
        total_bytes = 0
        for fp in src_dir.rglob("*.webp"):
            if fp.is_file() and not fp.name.endswith(".tmp.webp"):
                rel = fp.relative_to(src_dir)
                sz = fp.stat().st_size
                webp_files.append((fp, rel, sz))
                total_bytes += sz

        free_bytes = get_free_bytes(dst_dir)
        margin = 50 * 1024 * 1024
        if free_bytes < total_bytes + margin:
            raise ValueError(
                f"移動先の空き容量が不足しています "
                f"(必要: {total_bytes // (1024 * 1024)}MB + 余裕50MB / 空き: {free_bytes // (1024 * 1024)}MB)"
            )

        with self._lock:
            self._state.update(
                {
                    "migrating": True,
                    "mode": mode,
                    "total_files": len(webp_files),
                    "processed_files": 0,
                    "total_bytes": total_bytes,
                    "copied_bytes": 0,
                    "errors": 0,
                    "last_message": f"{len(webp_files)}件を{'移動' if mode == 'move' else 'コピー'}中...",
                }
            )

        t = threading.Thread(
            target=self._run_migration,
            args=(src_dir, dst_dir, webp_files, mode),
            daemon=True,
        )
        t.start()
        return {"started_async": True, "status": self.get_status()}

    def _run_migration(
        self,
        src_dir: Path,
        dst_dir: Path,
        webp_files: list[tuple[Path, Path, int]],
        mode: str,
    ) -> None:
        copied_sources: list[Path] = []
        errors = 0
        try:
            for src_file, rel, sz in webp_files:
                dst_file = dst_dir / rel
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                tmp_file = dst_file.with_suffix(".tmp.webp")
                try:
                    shutil.copy2(src_file, tmp_file)
                    if tmp_file.stat().st_size != sz:
                        raise IOError("コピー後のファイルサイズが一致しません")
                    os.replace(tmp_file, dst_file)
                    copied_sources.append(src_file)
                except Exception as e:
                    tmp_file.unlink(missing_ok=True)
                    errors += 1
                    print(f"[SORTRIAGE CACHE ERROR] {rel}: {e}")
                with self._lock:
                    self._state["processed_files"] += 1
                    self._state["copied_bytes"] += sz
                    self._state["errors"] = errors
                    self._state["last_message"] = (
                        f"{self._state['processed_files']}/{self._state['total_files']} 処理中 "
                        f"(エラー: {errors})"
                    )

            if errors > 0:
                with self._lock:
                    self._state["last_message"] = (
                        f"エラー {errors}件のため切替と元データ削除を中止しました"
                        "（元キャッシュは保護されています）。"
                    )
                return

            # 1. 先にアクティブ参照先を新フォルダへ原子的に切替
            self._switch_active(dst_dir, "ui")

            # 2. move の場合のみ旧ファイルを削除し、空の2文字サブフォルダを掃除
            if mode == "move":
                for sf in copied_sources:
                    try:
                        sf.unlink(missing_ok=True)
                    except OSError:
                        pass
                for dp, _, _ in os.walk(str(src_dir), topdown=False):
                    p = Path(dp)
                    if p == src_dir:
                        continue
                    try:
                        if not any(p.iterdir()):
                            p.rmdir()
                    except OSError:
                        pass

            with self._lock:
                act = "移動" if mode == "move" else "コピー"
                self._state["last_message"] = f"キャッシュを{act}し、保存先を切り替えました: {dst_dir}"
        finally:
            with self._lock:
                self._state["migrating"] = False
