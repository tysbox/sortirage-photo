#!/usr/bin/env python3
"""
run.py — SORTRIAGE 起動ランチャー (Mac / Linux 両対応)
"""

import argparse
import os
import threading
import time
import webbrowser


def main() -> None:
    parser = argparse.ArgumentParser(description="SORTRIAGE — Darkroom Telemetry & Curation Vault")
    parser.add_argument("--host", default="127.0.0.1", help="バインド先 (Android等からLAN閲覧する場合は 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8780, help="ポート番号 (既定: 8780)")
    parser.add_argument("--data-dir", default="", help="DBと1200px WebPキャッシュの保存先（外付けSSD等も指定可）")
    parser.add_argument("--allow-lan-edit", action="store_true", help="LAN経由でも編集を許可する場合のみ指定")
    parser.add_argument("--no-browser", action="store_true", help="起動時にブラウザを自動で開かない")
    parser.add_argument("--no-auto-shutdown", action="store_true", help="ブラウザ切断時のサーバー自動終了を無効化")
    args = parser.parse_args()

    if args.data_dir:
        os.environ["SORTRIAGE_DATA_DIR"] = args.data_dir
    if args.allow_lan_edit:
        os.environ["SORTRIAGE_ALLOW_LAN_EDIT"] = "1"

    # LAN公開時は自動終了を無効にする。ローカル専用起動では既定で有効。
    local_hosts = {"127.0.0.1", "localhost", "::1"}
    auto_shutdown = (
        args.host in local_hosts
        and not args.no_auto_shutdown
    )
    os.environ["SORTRIAGE_AUTO_SHUTDOWN"] = "1" if auto_shutdown else "0"

    import uvicorn

    url = f"http://127.0.0.1:{args.port}/"
    print("=" * 64)
    print(f"  SORTRIAGE Vault Server Starting -> {url}")
    if args.host == "0.0.0.0":
        print(f"  LAN / Tailscale (Android Read-Only) Enabled on port {args.port}")
    print("=" * 64)

    if not args.no_browser:
        def _open():
            time.sleep(1.1)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run("backend.main:app", host=args.host, port=args.port, reload=False, log_level="info")


if __name__ == "__main__":
    main()
