# -*- coding: utf-8 -*-
import os
import sys
import sqlite3


def _ask_db_path() -> str:
    if len(sys.argv) >= 2 and str(sys.argv[1]).strip():
        return os.path.abspath(sys.argv[1].strip())

    print("Nhập đường dẫn file SQLite DB của ứng dụng.")
    print("Ví dụ: C:\\HVGL_Workspace\\instance\\qlcv.sqlite3")
    raw = input("DB path: ").strip().strip('"').strip("'")
    return os.path.abspath(raw)


def _table_exists(cur: sqlite3.Cursor, table_name: str) -> bool:
    row = cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def main() -> int:
    db_path = _ask_db_path()
    if not db_path:
        print("Lỗi: chưa nhập đường dẫn DB.")
        return 1

    if not os.path.exists(db_path):
        print(f"Lỗi: không tìm thấy DB: {db_path}")
        return 1

    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA foreign_keys = OFF")

        if not _table_exists(cur, "users"):
            print("Lỗi: DB này không có bảng users.")
            return 1
        if not _table_exists(cur, "units"):
            print("Lỗi: DB này không có bảng units.")
            return 1

        cur.execute("""
            CREATE TABLE IF NOT EXISTS visibility_user_grants (
                id TEXT PRIMARY KEY,
                grantee_user_id TEXT NOT NULL,
                target_unit_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                effective_from DATETIME NULL,
                effective_to DATETIME NULL,
                FOREIGN KEY(grantee_user_id) REFERENCES users(id),
                FOREIGN KEY(target_unit_id) REFERENCES units(id),
                UNIQUE(grantee_user_id, target_unit_id, mode, effective_from, effective_to)
            )
        """)

        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_visibility_user_grants_user
            ON visibility_user_grants(grantee_user_id)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_visibility_user_grants_unit
            ON visibility_user_grants(target_unit_id)
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS ix_visibility_user_grants_mode
            ON visibility_user_grants(mode)
        """)

        conn.commit()
        print("Đã tạo/cập nhật bảng visibility_user_grants thành công.")
        return 0

    except Exception as ex:
        conn.rollback()
        print(f"Lỗi khi cập nhật DB: {ex}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())