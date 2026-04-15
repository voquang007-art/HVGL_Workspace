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

        if not column_exists(conn, "chat_group_members", "last_read_at"):
            conn.execute(
                "ALTER TABLE chat_group_members ADD COLUMN last_read_at DATETIME NULL"
            )

        conn.commit()
        print("Đã migrate xong cột chat_group_members.last_read_at")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()