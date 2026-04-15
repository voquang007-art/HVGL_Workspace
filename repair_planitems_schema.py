# -*- coding: utf-8 -*-
import os
import sys
import sqlite3
from typing import List, Tuple


REQUIRED_COLUMNS: List[Tuple[str, str]] = [
    ("work_key", "TEXT"),
    ("source_item_id", "TEXT"),
    ("carried_forward_count", "INTEGER NOT NULL DEFAULT 0"),
    ("was_ever_carried_forward", "INTEGER NOT NULL DEFAULT 0"),
]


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


def _get_existing_columns(cur: sqlite3.Cursor, table_name: str) -> List[str]:
    rows = cur.execute(f"PRAGMA table_info({table_name})").fetchall()
    return [str(r[1]) for r in rows]


def _create_plan_items_table(cur: sqlite3.Cursor) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS plan_items (
            id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            content TEXT NOT NULL,
            due_date DATETIME NULL,

            work_key TEXT NULL,
            source_item_id TEXT NULL,
            carried_forward_count INTEGER NOT NULL DEFAULT 0,
            was_ever_carried_forward INTEGER NOT NULL DEFAULT 0,

            assignee_unit_id TEXT NULL,
            assignee_user_id TEXT NULL,
            progress_pct INTEGER DEFAULT 0,
            note TEXT NULL,
            created_at DATETIME NULL,
            updated_at DATETIME NULL,

            FOREIGN KEY(plan_id) REFERENCES plans(id),
            FOREIGN KEY(source_item_id) REFERENCES plan_items(id),
            FOREIGN KEY(assignee_unit_id) REFERENCES units(id),
            FOREIGN KEY(assignee_user_id) REFERENCES users(id)
        )
        """
    )


def _ensure_columns(cur: sqlite3.Cursor, table_name: str) -> None:
    existing = set(_get_existing_columns(cur, table_name))
    for col_name, col_sql in REQUIRED_COLUMNS:
        if col_name not in existing:
            sql = f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_sql}"
            print(f"[ADD COLUMN] {sql}")
            cur.execute(sql)


def _ensure_indexes(cur: sqlite3.Cursor) -> None:
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_plan_items_work_key ON plan_items(work_key)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS ix_plan_items_source_item_id ON plan_items(source_item_id)"
    )


def _backfill_data(cur: sqlite3.Cursor) -> None:
    print("[BACKFILL] Gán work_key = id cho các dòng cũ chưa có work_key...")
    cur.execute(
        """
        UPDATE plan_items
        SET work_key = id
        WHERE work_key IS NULL OR TRIM(work_key) = ''
        """
    )

    print("[BACKFILL] Chuẩn hóa carried_forward_count NULL -> 0 ...")
    cur.execute(
        """
        UPDATE plan_items
        SET carried_forward_count = 0
        WHERE carried_forward_count IS NULL
        """
    )

    print("[BACKFILL] Chuẩn hóa was_ever_carried_forward NULL -> 0 ...")
    cur.execute(
        """
        UPDATE plan_items
        SET was_ever_carried_forward = 0
        WHERE was_ever_carried_forward IS NULL
        """
    )


def main() -> int:
    db_path = _ask_db_path()
    if not db_path:
        print("Lỗi: chưa nhập đường dẫn DB.")
        return 1

    if not os.path.exists(db_path):
        print(f"Lỗi: không tìm thấy DB: {db_path}")
        return 1

    print(f"Đang cập nhật DB: {db_path}")

    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA foreign_keys = OFF")

        if not _table_exists(cur, "plans"):
            print("Lỗi: DB này không có bảng 'plans'. Không đúng DB của ứng dụng.")
            return 1

        if not _table_exists(cur, "plan_items"):
            print("[CREATE] Bảng plan_items chưa tồn tại. Tiến hành tạo mới...")
            _create_plan_items_table(cur)
        else:
            print("[CHECK] Bảng plan_items đã tồn tại. Tiến hành bổ sung cột còn thiếu...")

        _ensure_columns(cur, "plan_items")
        _ensure_indexes(cur)
        _backfill_data(cur)

        conn.commit()
        print("Hoàn tất cập nhật schema plan_items.")
        print("Anh tắt ứng dụng nếu đang chạy, chạy script này, rồi mở lại ứng dụng.")
        return 0

    except Exception as ex:
        conn.rollback()
        print(f"Lỗi khi cập nhật DB: {ex}")
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())