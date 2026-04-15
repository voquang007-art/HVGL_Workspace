# -*- coding: utf-8 -*-
from __future__ import annotations

import sqlite3
from pathlib import Path


DB_PATH = Path("qlcv.sqlite3")


def column_exists(conn: sqlite3.Connection, table_name: str, column_name: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return any(str(row[1]).strip().lower() == column_name.strip().lower() for row in rows)


def add_column_if_missing(conn: sqlite3.Connection, table_name: str, column_sql: str, column_name: str) -> None:
    if not column_exists(conn, table_name, column_name):
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_sql}")
        print(f"Đã thêm cột: {table_name}.{column_name}")
    else:
        print(f"Đã tồn tại cột: {table_name}.{column_name}")


def main() -> None:
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Không tìm thấy DB: {DB_PATH}")

    conn = sqlite3.connect(str(DB_PATH))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN")

        add_column_if_missing(conn, "chat_group_members", "is_new_group INTEGER NOT NULL DEFAULT 0", "is_new_group")
        add_column_if_missing(conn, "chat_group_members", "new_group_marked_at DATETIME NULL", "new_group_marked_at")

        add_column_if_missing(conn, "chat_messages", "is_pinned INTEGER NOT NULL DEFAULT 0", "is_pinned")
        add_column_if_missing(conn, "chat_messages", "pinned_at DATETIME NULL", "pinned_at")
        add_column_if_missing(conn, "chat_messages", "pinned_by_user_id TEXT NULL", "pinned_by_user_id")

        add_column_if_missing(conn, "chat_attachments", "is_pinned INTEGER NOT NULL DEFAULT 0", "is_pinned")
        add_column_if_missing(conn, "chat_attachments", "pinned_at DATETIME NULL", "pinned_at")
        add_column_if_missing(conn, "chat_attachments", "pinned_by_user_id TEXT NULL", "pinned_by_user_id")

        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_group_members_is_new_group ON chat_group_members(is_new_group)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_is_pinned ON chat_messages(is_pinned)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_pinned_by_user_id ON chat_messages(pinned_by_user_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_attachments_is_pinned ON chat_attachments(is_pinned)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_attachments_pinned_by_user_id ON chat_attachments(pinned_by_user_id)")

        conn.execute(
            "UPDATE chat_group_members SET is_new_group = COALESCE(is_new_group, 0)"
        )
        conn.execute(
            "UPDATE chat_messages SET is_pinned = COALESCE(is_pinned, 0)"
        )
        conn.execute(
            "UPDATE chat_attachments SET is_pinned = COALESCE(is_pinned, 0)"
        )

        conn.commit()
        print("Đã migrate xong ghim/bỏ ghim và badge nhóm mới.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()