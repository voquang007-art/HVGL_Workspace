from __future__ import annotations

import os
import re
from datetime import datetime, date
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    PlanItems,
    Plans,
    RoleCode,
    Roles,
    TaskStatus,
    Tasks,
    UnitStatus,
    Units,
    UserRoles,
    Users,
    UserStatus,
    UserUnitMemberships,
)
from ..security.deps import get_db, login_required, user_has_any_role
from ..security.scope import is_all_units_access

router = APIRouter(tags=["evaluation"])


from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory="app/templates")

# ===== helpers quyền / đơn vị =====
def _role_codes(db: Session, user_id: str) -> set[str]:
    rows = (
        db.query(Roles.code)
        .join(UserRoles, UserRoles.role_id == Roles.id)
        .filter(UserRoles.user_id == user_id)
        .all()
    )
    out: set[str] = set()
    for (code,) in rows:
        out.add(str(getattr(code, "value", code)).upper())
    return out


def _is_board(db: Session, user: Users) -> bool:
    return is_all_units_access(db, user)


def _is_mgr_phong(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_TRUONG_PHONG, RoleCode.ROLE_PHO_PHONG])


def _is_mgr_to(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_TO_TRUONG, RoleCode.ROLE_PHO_TO])


def _can_access_evaluation(db: Session, user: Users) -> bool:
    return _is_board(db, user) or _is_mgr_phong(db, user) or _is_mgr_to(db, user)


def _user_memberships(db: Session, user_id: str) -> List[UserUnitMemberships]:
    return db.query(UserUnitMemberships).filter(UserUnitMemberships.user_id == user_id).all()


def _user_primary_units(db: Session, user_id: str) -> List[Units]:
    mems = _user_memberships(db, user_id)
    prims = [m for m in mems if getattr(m, "is_primary", True)]
    ids = [m.unit_id for m in (prims or mems) if getattr(m, "unit_id", None)]
    if not ids:
        return []
    return db.query(Units).filter(Units.id.in_(ids)).all()


def _unit_children(db: Session, parent_ids: Sequence[str]) -> List[Units]:
    if not parent_ids:
        return []
    return (
        db.query(Units)
        .filter(Units.parent_id.in_(list(parent_ids)), Units.trang_thai == UnitStatus.ACTIVE)
        .order_by(Units.cap_do.asc(), Units.order_index.asc(), Units.ten_don_vi.asc())
        .all()
    )


def _unit_member_user_ids(db: Session, unit_ids: Sequence[str]) -> List[str]:
    if not unit_ids:
        return []
    rows = (
        db.query(UserUnitMemberships.user_id)
        .filter(UserUnitMemberships.unit_id.in_(list(unit_ids)))
        .distinct()
        .all()
    )
    return [r[0] for r in rows if r and r[0]]


def _active_users_map(db: Session, user_ids: Sequence[str]) -> Dict[str, Users]:
    if not user_ids:
        return {}
    rows = (
        db.query(Users)
        .filter(Users.id.in_(list(user_ids)), Users.status == UserStatus.ACTIVE)
        .all()
    )
    return {u.id: u for u in rows}


def _user_display_name(u: Optional[Users]) -> str:
    if not u:
        return ""
    return (getattr(u, "full_name", None) or getattr(u, "username", None) or "").strip()


def _pick_managed_department_ids(db: Session, user: Users) -> List[str]:
    phong_ids: List[str] = []
    for unit in _user_primary_units(db, user.id):
        cap = getattr(unit, "cap_do", None)
        if cap == 2:
            phong_ids.append(unit.id)
        elif cap == 3 and getattr(unit, "parent_id", None):
            phong_ids.append(unit.parent_id)
    return sorted({x for x in phong_ids if x})


def _pick_managed_team_ids(db: Session, user: Users) -> List[str]:
    team_ids: List[str] = []
    for unit in _user_primary_units(db, user.id):
        cap = getattr(unit, "cap_do", None)
        if cap == 3:
            team_ids.append(unit.id)
    return sorted({x for x in team_ids if x})


def _user_primary_unit_name_map(db: Session, user_ids: Sequence[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not user_ids:
        return out
    mems = (
        db.query(UserUnitMemberships)
        .filter(UserUnitMemberships.user_id.in_(list(user_ids)))
        .all()
    )
    by_user: Dict[str, List[UserUnitMemberships]] = {}
    for m in mems:
        by_user.setdefault(m.user_id, []).append(m)
    unit_ids = [m.unit_id for m in mems if getattr(m, "unit_id", None)]
    units = {}
    if unit_ids:
        units = {u.id: u for u in db.query(Units).filter(Units.id.in_(list(set(unit_ids)))).all()}
    for uid in user_ids:
        rows = by_user.get(uid, [])
        row = next((x for x in rows if getattr(x, "is_primary", True)), rows[0] if rows else None)
        if row and row.unit_id in units:
            out[uid] = getattr(units[row.unit_id], "ten_don_vi", "") or ""
    return out


def _users_for_team_manager(db: Session, user: Users) -> List[Dict[str, str]]:
    team_ids = _pick_managed_team_ids(db, user)
    member_ids = [uid for uid in _unit_member_user_ids(db, team_ids) if uid != user.id]
    users_map = _active_users_map(db, member_ids)
    unit_name_map = _user_primary_unit_name_map(db, list(users_map.keys()))
    items: List[Dict[str, str]] = []
    for uid, target in users_map.items():
        codes = _role_codes(db, uid)
        if "ROLE_NHAN_VIEN" not in codes:
            continue
        items.append(
            {
                "id": uid,
                "name": _user_display_name(target),
                "unit_name": unit_name_map.get(uid, ""),
            }
        )
    items.sort(key=lambda x: (x["unit_name"], x["name"]))
    return items


def _users_for_department_manager(db: Session, user: Users) -> List[Dict[str, str]]:
    phong_ids = _pick_managed_department_ids(db, user)
    team_units = _unit_children(db, phong_ids)
    team_ids = [u.id for u in team_units if getattr(u, "cap_do", None) == 3]
    all_unit_ids = list(dict.fromkeys(phong_ids + team_ids))
    member_ids = [uid for uid in _unit_member_user_ids(db, all_unit_ids) if uid != user.id]
    users_map = _active_users_map(db, member_ids)
    unit_name_map = _user_primary_unit_name_map(db, list(users_map.keys()))
    items: List[Dict[str, str]] = []
    for uid, target in users_map.items():
        codes = _role_codes(db, uid)
        if "ROLE_TRUONG_PHONG" in codes or "ROLE_PHO_PHONG" in codes:
            continue
        if not ({"ROLE_TO_TRUONG", "ROLE_PHO_TO", "ROLE_NHAN_VIEN"} & codes):
            continue
        items.append(
            {
                "id": uid,
                "name": _user_display_name(target),
                "unit_name": unit_name_map.get(uid, ""),
            }
        )
    items.sort(key=lambda x: (x["unit_name"], x["name"]))
    return items


def _users_for_board(db: Session) -> List[Dict[str, str]]:
    rows = (
        db.query(Users)
        .filter(Users.status == UserStatus.ACTIVE)
        .order_by(Users.full_name.asc(), Users.username.asc())
        .all()
    )
    unit_name_map = _user_primary_unit_name_map(db, [u.id for u in rows])
    items: List[Dict[str, str]] = []
    for target in rows:
        codes = _role_codes(db, target.id)
        if not ({"ROLE_TRUONG_PHONG", "ROLE_PHO_PHONG"} & codes):
            continue
        items.append(
            {
                "id": target.id,
                "name": _user_display_name(target),
                "unit_name": unit_name_map.get(target.id, ""),
            }
        )
    items.sort(key=lambda x: (x["unit_name"], x["name"]))
    return items


def _team_units_for_department_manager(db: Session, user: Users) -> List[Dict[str, str]]:
    phong_ids = _pick_managed_department_ids(db, user)
    items = []
    for unit in _unit_children(db, phong_ids):
        if getattr(unit, "cap_do", None) != 3:
            continue
        parent = db.get(Units, getattr(unit, "parent_id", None)) if getattr(unit, "parent_id", None) else None
        items.append(
            {
                "id": unit.id,
                "name": getattr(unit, "ten_don_vi", "") or "",
                "parent_name": getattr(parent, "ten_don_vi", "") if parent else "",
            }
        )
    items.sort(key=lambda x: (x["parent_name"], x["name"]))
    return items


def _department_units_for_board(db: Session) -> List[Dict[str, str]]:
    rows = (
        db.query(Units)
        .filter(Units.cap_do == 2, Units.trang_thai == UnitStatus.ACTIVE)
        .order_by(Units.ten_don_vi.asc())
        .all()
    )
    return [{"id": u.id, "name": getattr(u, "ten_don_vi", "") or ""} for u in rows]


# ===== helpers thời gian =====
def _coerce_int(value: Optional[str], default: int) -> int:
    try:
        return int(str(value or "").strip())
    except Exception:
        return default


def _build_period(period_type: str, year: int, month: int, quarter: int) -> Dict[str, Any]:
    ptype = (period_type or "month").strip().lower()
    if ptype not in {"month", "quarter", "year"}:
        ptype = "month"

    if ptype == "month":
        months = [max(1, min(month, 12))]
        label = f"Tháng {months[0]:02d}/{year}"
        return {"type": ptype, "year": year, "months": months, "label": label}

    if ptype == "quarter":
        q = max(1, min(quarter, 4))
        months = [(q - 1) * 3 + 1, (q - 1) * 3 + 2, (q - 1) * 3 + 3]
        label = f"Quý {q} năm {year}"
        return {"type": ptype, "year": year, "quarter": q, "months": months, "label": label}

    months = list(range(1, 13))
    label = f"Năm {year}"
    return {"type": ptype, "year": year, "months": months, "label": label}


def _task_marker_date(task: Tasks) -> date:
    dt = getattr(task, "due_date", None) or getattr(task, "created_at", None) or datetime.utcnow()
    return dt.date() if isinstance(dt, datetime) else datetime.utcnow().date()


def _plan_matches_period(plan: Plans, period: Dict[str, Any]) -> bool:
    return int(getattr(plan, "year", 0) or 0) == int(period["year"]) and int(getattr(plan, "month", 0) or 0) in set(period["months"])


def _task_matches_period(task: Tasks, period: Dict[str, Any]) -> bool:
    d = _task_marker_date(task)
    return d.year == int(period["year"]) and d.month in set(period["months"])


def _is_board_role_codes(codes: set[str]) -> bool:
    return bool({"ROLE_ADMIN", "ROLE_LANH_DAO", "ROLE_HOI_DONG_THANH_VIEN"} & codes)


def _is_department_manager_codes(codes: set[str]) -> bool:
    return bool({"ROLE_TRUONG_PHONG", "ROLE_PHO_PHONG"} & codes)


def _is_team_manager_codes(codes: set[str]) -> bool:
    return bool({"ROLE_TO_TRUONG", "ROLE_PHO_TO"} & codes)


def _is_staff_codes(codes: set[str]) -> bool:
    return "ROLE_NHAN_VIEN" in codes


def _first_primary_unit(db: Session, user_id: str) -> Optional[Units]:
    units = _user_primary_units(db, user_id)
    return units[0] if units else None


def _managed_department_ids_for_user(db: Session, user: Users) -> set[str]:
    return set(_pick_managed_department_ids(db, user))


def _managed_team_ids_for_user(db: Session, user: Users) -> set[str]:
    return set(_pick_managed_team_ids(db, user))


def _task_assignee_user_id(task: Tasks) -> Optional[str]:
    return getattr(task, "assigned_to_user_id", None) or getattr(task, "assignee_id", None) or getattr(task, "assigned_user_id", None)


def _task_creator_user_id(task: Tasks) -> Optional[str]:
    return getattr(task, "created_by", None) or getattr(task, "creator_user_id", None) or getattr(task, "owner_user_id", None)


def _empty_task_stats() -> Dict[str, int]:
    return {
        "total": 0,
        "done": 0,
        "overdue": 0,
    }


def _accumulate_task_stats(stats: Dict[str, int], task: Tasks) -> None:
    stats["total"] += 1
    if _is_task_closed(getattr(task, "status", None)):
        stats["done"] += 1
    due_date = getattr(task, "due_date", None)
    if isinstance(due_date, datetime) and due_date.date() < datetime.utcnow().date() and not _is_task_closed(getattr(task, "status", None)):
        stats["overdue"] += 1


def _task_eval_bucket(db: Session, task: Tasks) -> Optional[Dict[str, Any]]:
    assignee_id = _task_assignee_user_id(task)
    creator_id = _task_creator_user_id(task)
    if not assignee_id or not creator_id:
        return None

    assignee = db.get(Users, assignee_id)
    creator = db.get(Users, creator_id)
    if not assignee or not creator:
        return None

    assignee_codes = _role_codes(db, assignee.id)
    creator_codes = _role_codes(db, creator.id)

    assignee_unit = _first_primary_unit(db, assignee.id)
    if not assignee_unit:
        return None

    assignee_cap = getattr(assignee_unit, "cap_do", None)
    assignee_unit_id = getattr(assignee_unit, "id", None)
    assignee_parent_id = getattr(assignee_unit, "parent_id", None)

    # ===== Nhóm 1: Nhân viên -> chỉ tính cá nhân =====
    if _is_staff_codes(assignee_codes):
        # Nhân viên thuộc Tổ: chỉ nhận giao việc hợp lệ từ Tổ trưởng / Tổ phó cùng Tổ
        if assignee_cap == 3 and assignee_unit_id:
            creator_team_ids = _managed_team_ids_for_user(db, creator)
            if _is_team_manager_codes(creator_codes) and assignee_unit_id in creator_team_ids:
                return {
                    "individual_user_id": assignee.id,
                    "unit_kind": None,
                    "unit_id": None,
                }

        # Nhân viên thuộc Phòng, không thuộc Tổ: chỉ nhận giao việc hợp lệ từ Trưởng / Phó phòng cùng Phòng
        if assignee_cap == 2 and assignee_unit_id:
            creator_dept_ids = _managed_department_ids_for_user(db, creator)
            if _is_department_manager_codes(creator_codes) and assignee_unit_id in creator_dept_ids:
                return {
                    "individual_user_id": assignee.id,
                    "unit_kind": None,
                    "unit_id": None,
                }

        return None

    # ===== Nhóm 2: Tổ trưởng / Tổ phó -> tính cá nhân + tính Tổ =====
    if _is_team_manager_codes(assignee_codes):
        team_id = assignee_unit_id if assignee_cap == 3 else None
        dept_id = assignee_parent_id if assignee_cap == 3 else assignee_unit_id
        if not team_id or not dept_id:
            return None

        creator_dept_ids = _managed_department_ids_for_user(db, creator)
        if _is_department_manager_codes(creator_codes) and dept_id in creator_dept_ids:
            return {
                "individual_user_id": assignee.id,
                "unit_kind": "TO",
                "unit_id": team_id,
            }
        return None

    # ===== Nhóm 3: Trưởng phòng / Phó phòng -> tính cá nhân + tính Phòng =====
    if _is_department_manager_codes(assignee_codes):
        dept_id = assignee_unit_id if assignee_cap == 2 else assignee_parent_id
        if not dept_id:
            return None

        if _is_board_role_codes(creator_codes):
            return {
                "individual_user_id": assignee.id,
                "unit_kind": "PHONG",
                "unit_id": dept_id,
            }
        return None

    return None


def _collect_task_rows_for_period(db: Session, period: Dict[str, Any]) -> List[Tasks]:
    rows = db.query(Tasks).all()
    return [t for t in rows if _task_matches_period(t, period)]


def _task_stats_for_user(db: Session, user_id: str, period: Dict[str, Any]) -> Dict[str, int]:
    stats = _empty_task_stats()
    for task in _collect_task_rows_for_period(db, period):
        bucket = _task_eval_bucket(db, task)
        if not bucket:
            continue
        if str(bucket.get("individual_user_id") or "") != str(user_id):
            continue
        _accumulate_task_stats(stats, task)
    return stats


def _task_stats_for_unit(db: Session, unit_id: str, plan_kind: str, period: Dict[str, Any]) -> Dict[str, int]:
    stats = _empty_task_stats()
    wanted_kind = (plan_kind or "").strip().upper()

    for task in _collect_task_rows_for_period(db, period):
        bucket = _task_eval_bucket(db, task)
        if not bucket:
            continue

        if str(bucket.get("unit_kind") or "") != wanted_kind:
            continue
        if str(bucket.get("unit_id") or "") != str(unit_id):
            continue

        _accumulate_task_stats(stats, task)

    return stats    
    
_STATUS_LABELS = [
    "Chưa thực hiện",
    "Mới triển khai bước đầu",
    "Đang thực hiện",
    "Đã hoàn thành",
    "Chuyển kỳ sau",
]


def _normalize_plan_status(value: Optional[str]) -> str:
    val = (value or "").strip()
    if not val:
        return "Chưa thực hiện"
    if val == "Chưa hoàn thành":
        return "Mới triển khai bước đầu"
    if val not in _STATUS_LABELS:
        return "Chưa thực hiện"
    return val


def _extract_status_label(content: Optional[str]) -> str:
    m = re.search(r"\[\[STATUS=([^\]]+)\]\]", content or "")
    val = (m.group(1).strip() if m else "").strip()
    return _normalize_plan_status(val)


def _empty_plan_stats() -> Dict[str, int]:
    return {
        "Chưa thực hiện": 0,
        "Mới triển khai bước đầu": 0,
        "Đang thực hiện": 0,
        "Đã hoàn thành": 0,
        "Chuyển kỳ sau": 0,
    }


def _empty_plan_admin_stats() -> Dict[str, int]:
    return {
        "ever_carried_forward": 0,   # số công việc từng bị chuyển kỳ sau
        "carry_forward_times": 0,    # tổng số lần chuyển kỳ sau
    }


def _is_task_closed(status_value: Any) -> bool:
    key = str(getattr(status_value, "value", status_value) or "").upper()
    return key in {
        TaskStatus.DONE.value,
        TaskStatus.CLOSED.value,
        TaskStatus.CANCELLED.value,
        TaskStatus.REJECTED.value,
    }


def _plan_sort_key(plan: Plans, item: PlanItems) -> Tuple[int, int, datetime, str]:
    y = int(getattr(plan, "year", 0) or 0)
    m = int(getattr(plan, "month", 0) or 0)
    updated = getattr(item, "updated_at", None) or getattr(item, "created_at", None) or datetime.min
    iid = str(getattr(item, "id", "") or "")
    return (y, m, updated, iid)


def _collect_plan_items_for_scope(
    db: Session,
    *,
    created_by: Optional[str] = None,
    unit_id: Optional[str] = None,
    plan_kind: Optional[str] = None,
    period: Dict[str, Any],
) -> List[Tuple[Plans, PlanItems]]:
    q = db.query(Plans)
    if created_by:
        q = q.filter(Plans.created_by == created_by)
    if unit_id:
        q = q.filter(Plans.unit_id == unit_id)
    if plan_kind:
        q = q.filter(Plans.plan_kind == plan_kind)

    plans = q.all()
    target_plans = [p for p in plans if _plan_matches_period(p, period)]
    if not target_plans:
        return []

    plan_ids = [p.id for p in target_plans]
    items = db.query(PlanItems).filter(PlanItems.plan_id.in_(plan_ids)).all()
    plan_map = {p.id: p for p in target_plans}

    out: List[Tuple[Plans, PlanItems]] = []
    for item in items:
        p = plan_map.get(getattr(item, "plan_id", None))
        if p is None:
            continue
        out.append((p, item))
    return out


def _summarize_plan_items(rows: List[Tuple[Plans, PlanItems]]) -> Tuple[Dict[str, int], Dict[str, int]]:
    stats = _empty_plan_stats()
    admin_stats = _empty_plan_admin_stats()

    by_work_key: Dict[str, List[Tuple[Plans, PlanItems]]] = {}

    for plan, item in rows:
        work_key = (getattr(item, "work_key", None) or getattr(item, "id", None) or "").strip()
        if not work_key:
            continue
        by_work_key.setdefault(work_key, []).append((plan, item))

    for work_key, chain_rows in by_work_key.items():
        ordered = sorted(chain_rows, key=lambda x: _plan_sort_key(x[0], x[1]))
        final_plan, final_item = ordered[-1]

        final_status = _extract_status_label(getattr(final_item, "content", ""))
        stats[final_status] += 1

        ever_cf = bool(getattr(final_item, "was_ever_carried_forward", False))
        cf_count = int(getattr(final_item, "carried_forward_count", 0) or 0)

        if ever_cf:
            admin_stats["ever_carried_forward"] += 1
        if cf_count > 0:
            admin_stats["carry_forward_times"] += cf_count

    return stats, admin_stats


def _plan_stats_for_user(db: Session, user_id: str, period: Dict[str, Any]) -> Tuple[Dict[str, int], Dict[str, int]]:
    rows = _collect_plan_items_for_scope(
        db,
        created_by=user_id,
        plan_kind="NHANVIEN",
        period=period,
    )
    return _summarize_plan_items(rows)


def _plan_stats_for_unit(db: Session, unit_id: str, plan_kind: str, period: Dict[str, Any]) -> Tuple[Dict[str, int], Dict[str, int]]:
    rows = _collect_plan_items_for_scope(
        db,
        unit_id=unit_id,
        plan_kind=plan_kind,
        period=period,
    )
    return _summarize_plan_items(rows)


def _sum_plan_stats(stats: Dict[str, int]) -> int:
    return sum(int(v or 0) for v in stats.values())


def _build_individual_result(db: Session, user_id: str, period: Dict[str, Any]) -> Dict[str, Any]:
    target = db.get(Users, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Không tìm thấy đối tượng đánh giá.")
    plan_stats, plan_admin_stats = _plan_stats_for_user(db, user_id, period)
    task_stats = _task_stats_for_user(db, user_id, period)
    unit_name = _user_primary_unit_name_map(db, [user_id]).get(user_id, "")
    return {
        "mode": "individual",
        "subject_id": user_id,
        "subject_name": _user_display_name(target),
        "unit_name": unit_name,
        "period_label": period["label"],
        "plan_stats": plan_stats,
        "plan_admin_stats": plan_admin_stats,
        "plan_total": _sum_plan_stats(plan_stats),
        "task_stats": task_stats,
    }

def _build_unit_result(db: Session, unit_id: str, plan_kind: str, period: Dict[str, Any]) -> Dict[str, Any]:
    unit = db.get(Units, unit_id)
    if not unit:
        raise HTTPException(status_code=404, detail="Không tìm thấy đơn vị đánh giá.")
    plan_stats, plan_admin_stats = _plan_stats_for_unit(db, unit_id, plan_kind, period)
    task_stats = _task_stats_for_unit(db, unit_id, plan_kind, period)
    parent = db.get(Units, getattr(unit, "parent_id", None)) if getattr(unit, "parent_id", None) else None
    return {
        "mode": "unit",
        "subject_id": unit_id,
        "subject_name": getattr(unit, "ten_don_vi", "") or "",
        "unit_name": getattr(parent, "ten_don_vi", "") if parent else "",
        "period_label": period["label"],
        "plan_stats": plan_stats,
        "plan_admin_stats": plan_admin_stats,
        "plan_total": _sum_plan_stats(plan_stats),
        "task_stats": task_stats,
    }


def _scope_options(db: Session, user: Users) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], str]:
    if _is_board(db, user):
        return _users_for_board(db), _department_units_for_board(db), "PHONG"
    if _is_mgr_phong(db, user):
        return _users_for_department_manager(db, user), _team_units_for_department_manager(db, user), "TO"
    return _users_for_team_manager(db, user), [], ""


def _default_selection(individuals: List[Dict[str, str]], units: List[Dict[str, str]]) -> Tuple[str, str]:
    if individuals:
        return "individual", individuals[0]["id"]
    if units:
        return "unit", units[0]["id"]
    return "individual", ""


def _export_text(result: Dict[str, Any]) -> str:
    plan_admin = result.get("plan_admin_stats") or {}
    lines = [
        "ĐÁNH GIÁ HOÀN THÀNH CÔNG VIỆC",
        "",
        f"Loại đánh giá: {'Cá nhân' if result['mode'] == 'individual' else 'Đơn vị'}",
        f"Đối tượng: {result.get('subject_name', '')}",
    ]
    if result.get("unit_name"):
        lines.append(f"Đơn vị: {result.get('unit_name', '')}")
    lines.extend(
        [
            f"Kỳ đánh giá: {result.get('period_label', '')}",
            "",
            "I. Kế hoạch",
            f"- Chưa thực hiện: {result['plan_stats'].get('Chưa thực hiện', 0)}",
            f"- Mới triển khai bước đầu: {result['plan_stats'].get('Mới triển khai bước đầu', 0)}",
            f"- Đang thực hiện: {result['plan_stats'].get('Đang thực hiện', 0)}",
            f"- Đã hoàn thành: {result['plan_stats'].get('Đã hoàn thành', 0)}",
            f"- Chuyển kỳ sau: {result['plan_stats'].get('Chuyển kỳ sau', 0)}",
            "",
            "II. Chỉ số quản trị kế hoạch",
            f"- Công việc từng bị chuyển kỳ sau: {plan_admin.get('ever_carried_forward', 0)}",
            f"- Tổng số lần chuyển kỳ sau: {plan_admin.get('carry_forward_times', 0)}",
        ]
    )
    if result.get("task_stats") is not None:
        task_stats = result["task_stats"]
        lines.extend(
            [
                "",
                "III. Giao việc",
                f"- Số lượng công việc giao: {task_stats.get('total', 0)}",
                f"- Số lượng kết thúc: {task_stats.get('done', 0)}",
                f"- Số lượng quá hạn: {task_stats.get('overdue', 0)}",
            ]
        )
    return "\n".join(lines).strip() + "\n"


@router.get("", response_class=HTMLResponse)
def evaluation_home(request: Request, db: Session = Depends(get_db)):
    user = login_required(request, db)
    if not _can_access_evaluation(db, user):
        raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập tab đánh giá.")

    today = datetime.utcnow()
    period_type = (request.query_params.get("period_type") or "month").strip().lower()
    year = _coerce_int(request.query_params.get("year"), today.year)
    month = _coerce_int(request.query_params.get("month"), today.month)
    quarter = _coerce_int(request.query_params.get("quarter"), ((today.month - 1) // 3) + 1)
    period = _build_period(period_type, year, month, quarter)

    individual_options, unit_options, unit_plan_kind = _scope_options(db, user)
    selected_type = (request.query_params.get("target_type") or "").strip().lower()
    selected_id = (request.query_params.get("target_id") or "").strip()

    valid_individual_ids = {x["id"] for x in individual_options}
    valid_unit_ids = {x["id"] for x in unit_options}

    if selected_type == "individual" and selected_id not in valid_individual_ids:
        selected_type = ""
        selected_id = ""
    if selected_type == "unit" and selected_id not in valid_unit_ids:
        selected_type = ""
        selected_id = ""

    if not selected_type or not selected_id:
        selected_type, selected_id = _default_selection(individual_options, unit_options)

    result = None
    if selected_type == "individual" and selected_id:
        result = _build_individual_result(db, selected_id, period)
    elif selected_type == "unit" and selected_id and unit_plan_kind:
        result = _build_unit_result(db, selected_id, unit_plan_kind, period)

    return templates.TemplateResponse(
        "evaluation/evaluation.html",
        {
            "request": request,
            "user": user,
            "app_name": getattr(settings, "APP_NAME", "QLCV_App"),
            "company_name": getattr(settings, "COMPANY_NAME", ""),
            "period_type": period_type,
            "selected_year": year,
            "selected_month": month,
            "selected_quarter": quarter,
            "individual_options": individual_options,
            "unit_options": unit_options,
            "selected_type": selected_type,
            "selected_id": selected_id,
            "result": result,
        },
    )


@router.get("/export", response_class=PlainTextResponse)
def export_evaluation_txt(request: Request, db: Session = Depends(get_db)):
    user = login_required(request, db)
    if not _can_access_evaluation(db, user):
        raise HTTPException(status_code=403, detail="Bạn không có quyền xuất đánh giá.")

    today = datetime.utcnow()
    period_type = (request.query_params.get("period_type") or "month").strip().lower()
    year = _coerce_int(request.query_params.get("year"), today.year)
    month = _coerce_int(request.query_params.get("month"), today.month)
    quarter = _coerce_int(request.query_params.get("quarter"), ((today.month - 1) // 3) + 1)
    period = _build_period(period_type, year, month, quarter)

    individual_options, unit_options, unit_plan_kind = _scope_options(db, user)
    selected_type = (request.query_params.get("target_type") or "").strip().lower()
    selected_id = (request.query_params.get("target_id") or "").strip()

    valid_individual_ids = {x["id"] for x in individual_options}
    valid_unit_ids = {x["id"] for x in unit_options}

    if selected_type == "individual":
        if selected_id not in valid_individual_ids:
            raise HTTPException(status_code=403, detail="Đối tượng cá nhân không thuộc phạm vi đánh giá.")
        result = _build_individual_result(db, selected_id, period)
    elif selected_type == "unit":
        if not unit_plan_kind:
            raise HTTPException(status_code=400, detail="Vai trò hiện tại không có danh sách đánh giá đơn vị.")
        if selected_id not in valid_unit_ids:
            raise HTTPException(status_code=403, detail="Đơn vị không thuộc phạm vi đánh giá.")
        result = _build_unit_result(db, selected_id, unit_plan_kind, period)
    else:
        raise HTTPException(status_code=400, detail="Thiếu loại đối tượng đánh giá.")

    filename = f"danh_gia_{result['mode']}_{result['subject_id']}.txt"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return PlainTextResponse(_export_text(result), headers=headers)