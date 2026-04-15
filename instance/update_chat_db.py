# -*- coding: utf-8 -*-
import sqlite3
from pathlib import Path

DB_PATH = Path(r"C:\HVGL_Workspace\instance\qlcv.sqlite3")

def column_exists(conn, table_name, column_name):
    cur = conn.execute(f"PRAGMA table_info({table_name})")
    cols = [row[1] for row in cur.fetchall()]
    return column_name in cols

def main():
    if not DB_PATH.exists():
        raise FileNotFoundError(f"Không tìm thấy DB: {DB_PATH}")

    conn = sqlite3.connect(str(DB_PATH))
    try:
        conn.execute("BEGIN")

        if not column_exists(conn, "chat_messages", "reply_to_message_id"):
            conn.execute(
                "ALTER TABLE chat_messages ADD COLUMN reply_to_message_id TEXT"
            )
            print("Đã thêm cột: chat_messages.reply_to_message_id")
        else:
            print("Đã tồn tại cột: chat_messages.reply_to_message_id")

        if not column_exists(conn, "chat_message_likes", "reaction_type"):
            conn.execute(
                "ALTER TABLE chat_message_likes ADD COLUMN reaction_type TEXT DEFAULT 'like'"
            )
            print("Đã thêm cột: chat_message_likes.reaction_type")
        else:
            print("Đã tồn tại cột: chat_message_likes.reaction_type")

        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chat_messages_reply_to_message_id "
            "ON chat_messages(reply_to_message_id)"
        )
        print("Đã đảm bảo index: idx_chat_messages_reply_to_message_id")

        conn.commit()
        print("Cập nhật DB hoàn tất.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

if __name__ == "__main__":
    main()