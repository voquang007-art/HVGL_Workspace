# -*- coding: utf-8 -*-
from __future__ import annotations

import sqlite3
from pathlib import Path


DB_PATH = Path("qlcv.sqlite3")


def column_exists(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return any(str(row[1]).strip().lower() == column_name.strip().lower() for row in rows)


def main() -> None:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Không tìm thấy DB: {DB_PATH}")

    conn = sqlite3.connect(str(DB_PATH))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN")

        if not column_exists(conn, "chat_attachments", "recalled"):
            conn.execute(
                "ALTER TABLE chat_attachments ADD COLUMN recalled INTEGER NOT NULL DEFAULT 0"
            )

        if not column_exists(conn, "chat_attachments", "deleted_by_owner"):
            conn.execute(
                "ALTER TABLE chat_attachments ADD COLUMN deleted_by_owner INTEGER NOT NULL DEFAULT 0"
            )

        if not column_exists(conn, "chat_attachments", "updated_at"):
            conn.execute(
                "ALTER TABLE chat_attachments ADD COLUMN updated_at DATETIME NULL"
            )

        conn.execute(
            """
            UPDATE chat_attachments
            SET recalled = COALESCE(recalled, 0),
                deleted_by_owner = COALESCE(deleted_by_owner, 0)
            """
        )

        conn.commit()
        print("Đã migrate xong bảng chat_attachments.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()