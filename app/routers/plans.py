from fastapi import APIRouter, Request, Depends, Form, HTTPException, status
from starlette.responses import RedirectResponse
from starlette.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import func
from typing import List, Optional, Dict
import os
import uuid
from datetime import datetime

# GIỮ NGUYÊN import & cấu trúc
from ..security.deps import get_db, login_required, user_has_any_role
from ..security.secret_lock import require_secret_lock
from ..security.policy import ActionCode
from ..security.scope import accessible_units, accessible_unit_ids, is_all_units_access
from ..models import (
    Users, Units, UserUnitMemberships,
    Plans, PlanItems, PlanStatus,
    Roles, RoleCode, UnitStatus,
    VisibilityGrants
)
from ..config import settings

router = APIRouter(tags=["plans"])
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))
templates.env.globals["now"] = lambda: datetime.utcnow()

# TẮT secret lock cho Plans (không đổi cấu trúc)
_ENABLE_SECRET_LOCK_PLANS = False
def _skip_secret_lock():
    return None

# ===== Helpers =====
def _user_primary_units(db: Session, user: Users) -> List[Units]:
    mems = db.query(UserUnitMemberships).filter(UserUnitMemberships.user_id == user.id).all()
    prims = [m for m in mems if getattr(m, "is_primary", True)]
    ids = [m.unit_id for m in (prims or mems)]
    if not ids: return []
    return db.query(Units).filter(Units.id.in_(ids)).all()

def _parent_unit(db: Session, unit_id: str) -> Optional[Units]:
    u = db.get(Units, unit_id)
    if not u or not u.parent_id: return None
    return db.get(Units, u.parent_id)

def _unit_children(db: Session, parent_ids: List[str]) -> List[Units]:
    if not parent_ids: return []
    return db.query(Units).filter(Units.parent_id.in_(parent_ids), Units.trang_thai == UnitStatus.ACTIVE).all()

def _unit_members_user_ids(db: Session, unit_ids: List[str]) -> List[str]:
    if not unit_ids: return []
    rows = db.query(UserUnitMemberships.user_id).filter(UserUnitMemberships.unit_id.in_(unit_ids)).distinct().all()
    return [r[0] for r in rows]

def _user_name_map(db: Session, user_ids: List[str]) -> Dict[str, str]:
    if not user_ids: return {}
    rows = db.query(Users.id, func.coalesce(Users.full_name, Users.username, "")).filter(Users.id.in_(user_ids)).all()
    return {r[0]: r[1] for r in rows}

def _is_mgr_phong(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_TRUONG_PHONG, RoleCode.ROLE_PHO_PHONG])

def _is_mgr_to(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_TO_TRUONG, RoleCode.ROLE_PHO_TO])

def _is_nv(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_NHAN_VIEN])

def _is_truong_phong(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_TRUONG_PHONG])

def _is_pho_phong(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_PHO_PHONG])

def _is_to_truong(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_TO_TRUONG])

def _is_pho_to(db: Session, user: Users) -> bool:
    return user_has_any_role(user, db, [RoleCode.ROLE_PHO_TO])

def _dedup_ids(values: List[str]) -> List[str]:
    out = []
    seen = set()
    for v in values or []:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out

def _filter_personal_plan_user_ids_for_manager(db: Session, manager: Users, user_ids: List[str]) -> List[str]:
    user_ids = _dedup_ids(user_ids)

    # Trưởng phòng / Tổ trưởng: được xem kế hoạch cá nhân của toàn bộ phạm vi thuộc quyền
    if _is_truong_phong(db, manager) or _is_to_truong(db, manager):
        return user_ids

    filtered = []
    for uid in user_ids:
        target = db.get(Users, uid)
        if not target:
            continue

        # Phó phòng không được xem kế hoạch cá nhân của Trưởng phòng
        if _is_pho_phong(db, manager) and _is_truong_phong(db, target):
            continue

        # Tổ phó không được xem kế hoạch cá nhân của Tổ trưởng
        if _is_pho_to(db, manager) and _is_to_truong(db, target):
            continue

        filtered.append(uid)

    return filtered
    
def _user_membership_unit_ids(db: Session, user: Users) -> List[str]:
    rows = (
        db.query(UserUnitMemberships.unit_id)
        .filter(UserUnitMemberships.user_id == user.id)
        .distinct()
        .all()
    )
    return [r[0] for r in rows if r and r[0]]


def _active_visibility_modes(db: Session, user: Users) -> set[str]:
    unit_ids = _user_membership_unit_ids(db, user)
    if not unit_ids:
        return set()

    now = datetime.utcnow()
    grants = (
        db.query(VisibilityGrants)
        .filter(VisibilityGrants.grantee_unit_id.in_(unit_ids))
        .all()
    )

    modes = set()
    for g in grants:
        if g.effective_from and g.effective_from > now:
            continue
        if g.effective_to and g.effective_to < now:
            continue
        mode_val = getattr(g.mode, "value", g.mode)
        if mode_val:
            modes.add(str(mode_val).upper())
    return modes


def _has_plan_visibility_grant(db: Session, user: Users) -> bool:
    modes = _active_visibility_modes(db, user)
    return ("VIEW_ALL" in modes) or ("PLANS_ONLY" in modes)   

def _pad2(n: Optional[str]) -> Optional[str]:
    if not n: return None
    s = str(n).strip()
    if not s.isdigit(): return None
    return s if len(s) == 2 else ("0"+s)[-2:]

def _compose_date(y: Optional[str], m: Optional[str], d: Optional[str]) -> Optional[str]:
    y = (y or "").strip()
    m = _pad2(m); d = _pad2(d)
    if not (y and m and d): return None
    try:
        datetime.strptime(f"{y}-{m}-{d}", "%Y-%m-%d")
        return f"{y}-{m}-{d}"
    except Exception:
        return None

_PLAN_ITEM_STATUS_LABELS = [
    "Chưa thực hiện",
    "Mới triển khai bước đầu",
    "Đang thực hiện",
    "Đã hoàn thành",
    "Chuyển kỳ sau",
]

def _normalize_item_status(status_txt: Optional[str]) -> str:
    val = (status_txt or "").strip()
    if not val:
        return "Chưa thực hiện"
    if val == "Chưa hoàn thành":
        return "Mới triển khai bước đầu"
    if val not in _PLAN_ITEM_STATUS_LABELS:
        return "Chưa thực hiện"
    return val

def _inject_item_tags(content: str, start: Optional[str], end: Optional[str], status_txt: Optional[str]) -> str:
    st_norm = _normalize_item_status(status_txt)
    parts = []
    if start:
        parts.append(f"[[START={start}]]")
    if end:
        parts.append(f"[[END={end}]]")
    parts.append(f"[[STATUS={st_norm}]]")
    return ("".join(parts) + " " + (content or "").strip()).strip()

def _extract_period_and_status_from_content(content: str, fallback_due: Optional[datetime]) -> (str, str):
    start, end, st = None, None, ""
    try:
        import re
        m = re.search(r"\[\[START=([0-9]{4}-[0-9]{2}-[0-9]{2})\]\]", content or "")
        start = m.group(1) if m else None

        m = re.search(r"\[\[END=([0-9]{4}-[0-9]{2}-[0-9]{2})\]\]", content or "")
        end = m.group(1) if m else None

        m = re.search(r"\[\[STATUS=([^\]]+)\]\]", content or "")
        st = m.group(1).strip() if m else ""
    except Exception:
        pass

    def _fmt(d):
        try:
            return datetime.strptime(d, "%Y-%m-%d").strftime("%d-%m-%Y")
        except Exception:
            return None

    if start or end:
        s = _fmt(start) if start else "?"
        e = _fmt(end) if end else "?"
        period = f"Từ {s or '-'} đến {e or '-'}"
    else:
        period = fallback_due.strftime("%d-%m-%Y") if fallback_due else "-"

    return period, _normalize_item_status(st)

def _strip_tags_for_display(content: str) -> str:
    try:
        import re
        return re.sub(r"\[\[(START|END|STATUS)=[^\]]+\]\]\s*", "", content or "").strip()
    except Exception:
        return (content or "").strip()

def _next_year_month(year: int, month: int) -> (int, int):
    y = int(year)
    m = int(month)
    if m >= 12:
        return y + 1, 1
    return y, m + 1

def _ensure_next_period_plan(db: Session, p: Plans) -> Plans:
    next_year, next_month = _next_year_month(int(p.year), int(p.month))

    existed = (
        db.query(Plans)
        .filter(
            Plans.unit_id == p.unit_id,
            Plans.year == next_year,
            Plans.month == next_month,
            Plans.created_by == p.created_by,
            Plans.plan_kind == p.plan_kind,
            Plans.title == p.title,
        )
        .first()
    )
    if existed:
        return existed

    new_plan = Plans(
        unit_id=p.unit_id,
        year=next_year,
        month=next_month,
        title=p.title,
        description=p.description,
        plan_kind=p.plan_kind,
        status=PlanStatus.DRAFT,
        created_by=p.created_by,
        approved_by=None,
        created_at=datetime.utcnow(),
        updated_at=datetime.utcnow(),
    )
    db.add(new_plan)
    db.flush()
    return new_plan

def _remove_auto_carried_forward_item(db: Session, current_plan: Plans, work_key: Optional[str], source_item_id: Optional[str]) -> None:
    if not work_key or not source_item_id:
        return

    next_year, next_month = _next_year_month(int(current_plan.year), int(current_plan.month))
    next_plan = (
        db.query(Plans)
        .filter(
            Plans.unit_id == current_plan.unit_id,
            Plans.year == next_year,
            Plans.month == next_month,
            Plans.created_by == current_plan.created_by,
            Plans.plan_kind == current_plan.plan_kind,
            Plans.title == current_plan.title,
        )
        .first()
    )
    if not next_plan:
        return

    row = (
        db.query(PlanItems)
        .filter(
            PlanItems.plan_id == next_plan.id,
            PlanItems.work_key == work_key,
            PlanItems.source_item_id == source_item_id,
        )
        .first()
    )
    if not row:
        return

    _, st = _extract_period_and_status_from_content(row.content or "", getattr(row, "due_date", None))
    if _normalize_item_status(st) == "Chưa thực hiện":
        db.delete(row)

def _build_plan_item(
    plan_id: str,
    content: str,
    start: Optional[str],
    end: Optional[str],
    status_txt: Optional[str],
    work_key: Optional[str] = None,
    source_item_id: Optional[str] = None,
    carried_forward_count: int = 0,
    was_ever_carried_forward: bool = False,
) -> PlanItems:
    st_norm = _normalize_item_status(status_txt)
    return PlanItems(
        plan_id=plan_id,
        content=_inject_item_tags(content, start, end, st_norm),
        due_date=datetime.strptime(end, "%Y-%m-%d") if end else None,
        work_key=(work_key or str(uuid.uuid4())),
        source_item_id=source_item_id,
        carried_forward_count=int(carried_forward_count or 0),
        was_ever_carried_forward=bool(was_ever_carried_forward),
    )

def _auto_create_next_period_item(db: Session, current_plan: Plans, current_item: PlanItems) -> None:
    _, st = _extract_period_and_status_from_content(current_item.content or "", getattr(current_item, "due_date", None))
    if _normalize_item_status(st) != "Chuyển kỳ sau":
        return

    next_plan = _ensure_next_period_plan(db, current_plan)

    existed = (
        db.query(PlanItems)
        .filter(
            PlanItems.plan_id == next_plan.id,
            PlanItems.work_key == current_item.work_key,
        )
        .first()
    )
    if existed:
        existed.source_item_id = current_item.id
        existed.carried_forward_count = int(current_item.carried_forward_count or 0)
        existed.was_ever_carried_forward = True
        db.add(existed)
        return

    new_item = _build_plan_item(
        plan_id=next_plan.id,
        content=_strip_tags_for_display(current_item.content or ""),
        start=None,
        end=None,
        status_txt="Chưa thực hiện",
        work_key=current_item.work_key,
        source_item_id=current_item.id,
        carried_forward_count=int(current_item.carried_forward_count or 0),
        was_ever_carried_forward=True,
    )
    db.add(new_item)

# ===== Routes =====
@router.get("")
def plans_home(request: Request, db: Session = Depends(get_db)):
    user = login_required(request, db)
    now = datetime.utcnow()

    filter_type = request.query_params.get("filter_type") or ""
    filter_id   = request.query_params.get("filter_id") or ""
    selected_plan_id = request.query_params.get("plan_id") or ""
    selected_kind    = request.query_params.get("kind") or ""

    q_year = (request.query_params.get("year") or "").strip()
    q_month = (request.query_params.get("month") or "").strip()

    y = None
    m = None

    if q_year:
        try:
            y = int(q_year)
        except Exception:
            y = None

    if q_month:
        try:
            m = int(q_month)
        except Exception:
            m = None

    if selected_plan_id and (y is None or m is None):
        try:
            selected_plan = db.get(Plans, selected_plan_id)
            if selected_plan:
                if y is None:
                    y = int(selected_plan.year)
                if m is None:
                    m = int(selected_plan.month)
        except Exception:
            pass

    display_year = y if y is not None else now.year
    display_month = m if m is not None else now.month

    native_all_access = is_all_units_access(db, user)
    grant_all_plan_access = _has_plan_visibility_grant(db, user)

    # Chỉ dùng cho BÀI TOÁN XEM KẾ HOẠCH
    can_view_all_plans = native_all_access or grant_all_plan_access

    scope_ids = list(accessible_unit_ids(db, user))
    is_mgr_phong = _is_mgr_phong(db, user)
    is_mgr_to = _is_mgr_to(db, user)

    # Phân loại quyền gốc cho UI/thao tác, KHÔNG để grant biến user thành HĐTV/manager
    is_staff = (not native_all_access) and (not is_mgr_phong) and (not is_mgr_to)

    prims = _user_primary_units(db, user)

    createable_units: List[Units] = []
    visible_units: List[Units] = []

    if native_all_access:
        visible_units = (
            db.query(Units)
            .filter(Units.id.in_(scope_ids))
            .order_by(Units.cap_do, Units.order_index)
            .all()
        )
        createable_units = visible_units

    else:
        if is_mgr_phong:
            phong_ids = []
            for u in prims:
                if getattr(u, "cap_do", None) == 2:
                    phong_ids.append(u.id)
                elif getattr(u, "cap_do", None) == 3 and getattr(u, "parent_id", None):
                    phong_ids.append(u.parent_id)

            phong_ids = _dedup_ids(phong_ids)
            phong_list = db.query(Units).filter(Units.id.in_(phong_ids)).all()
            to_list = _unit_children(db, phong_ids)

            visible_units = sorted((phong_list + to_list), key=lambda u: (u.cap_do, u.order_index))
            createable_units = visible_units

        elif is_mgr_to:
            to_ids = []
            phong_ids = []

            for u in prims:
                if getattr(u, "cap_do", None) == 3:
                    to_ids.append(u.id)
                    if getattr(u, "parent_id", None):
                        phong_ids.append(u.parent_id)

            to_ids = _dedup_ids(to_ids)
            phong_ids = _dedup_ids(phong_ids)

            phong_list = db.query(Units).filter(Units.id.in_(phong_ids)).all() if phong_ids else []
            to_list = db.query(Units).filter(Units.id.in_(to_ids)).all() if to_ids else []

            # Bộ lọc được xem cả phòng mẹ + tổ mình
            visible_units = sorted((phong_list + to_list), key=lambda u: (u.cap_do, u.order_index))

            # Modal tạo kế hoạch chỉ được chọn đúng tổ của mình
            createable_units = sorted(to_list, key=lambda u: (u.cap_do, u.order_index))

        else:
            ids = []
            create_ids = []

            for u in prims:
                create_ids.append(u.id)
                ids.append(u.id)

                p = _parent_unit(db, u.id)
                if p:
                    ids.append(p.id)

            ids = _dedup_ids(ids)
            create_ids = _dedup_ids(create_ids)

            if ids:
                visible_units = (
                    db.query(Units)
                    .filter(Units.id.in_(ids), Units.cap_do != 1)
                    .order_by(Units.cap_do, Units.order_index)
                    .all()
                )

            if create_ids:
                createable_units = (
                    db.query(Units)
                    .filter(Units.id.in_(create_ids), Units.cap_do != 1)
                    .order_by(Units.cap_do, Units.order_index)
                    .all()
                )

    # Nhân sự khả kiến cho bộ lọc thao tác theo phạm vi gốc
    filter_users: List[Dict] = []
    if not native_all_access:
        if is_mgr_phong:
            unit_ids = [u.id for u in visible_units]
            uids = [uid for uid in _unit_members_user_ids(db, unit_ids) if uid != user.id]
            uids = _filter_personal_plan_user_ids_for_manager(db, user, uids)
            name_map = _user_name_map(db, uids)
            filter_users = [{"id": uid, "full_name": name_map.get(uid, "")} for uid in sorted(uids)]

        elif is_mgr_to:
            to_ids = [u.id for u in prims if getattr(u, "cap_do", None) == 3]
            uids = [uid for uid in _unit_members_user_ids(db, to_ids) if uid != user.id]
            uids = _filter_personal_plan_user_ids_for_manager(db, user, uids)
            name_map = _user_name_map(db, uids)
            filter_users = [{"id": uid, "full_name": name_map.get(uid, "")} for uid in sorted(uids)]
    else:
        filter_users = []

    # Lấy kế hoạch
    q = db.query(Plans)
    if y is not None:
        q = q.filter(Plans.year == y)
    if m is not None:
        q = q.filter(Plans.month == m)

    if not can_view_all_plans:
        if is_staff:
            phong_ids = []
            to_ids = []

            for u in prims:
                if getattr(u, "cap_do", None) == 3:
                    to_ids.append(u.id)
                    if getattr(u, "parent_id", None):
                        phong_ids.append(u.parent_id)
                elif getattr(u, "cap_do", None) == 2:
                    phong_ids.append(u.id)

            phong_ids = _dedup_ids(phong_ids)
            to_ids = _dedup_ids(to_ids)

            q = q.filter(
                ((Plans.plan_kind == "PHONG") & (Plans.unit_id.in_(phong_ids))) |
                ((Plans.plan_kind == "TO") & (Plans.unit_id.in_(to_ids))) |
                ((Plans.plan_kind == "NHANVIEN") & (Plans.created_by == user.id))
            )

        elif is_mgr_to:
            to_ids = []
            phong_ids = []

            for u in prims:
                if getattr(u, "cap_do", None) == 3:
                    to_ids.append(u.id)
                    if getattr(u, "parent_id", None):
                        phong_ids.append(u.parent_id)

            to_ids = _dedup_ids(to_ids)
            phong_ids = _dedup_ids(phong_ids)

            member_ids = _unit_members_user_ids(db, to_ids)
            member_ids = _filter_personal_plan_user_ids_for_manager(db, user, member_ids)

            q = q.filter(
                ((Plans.plan_kind == "PHONG") & (Plans.unit_id.in_(phong_ids))) |
                ((Plans.plan_kind == "TO") & (Plans.unit_id.in_(to_ids))) |
                ((Plans.plan_kind == "NHANVIEN") & (Plans.created_by.in_(member_ids)))
            )

        elif is_mgr_phong:
            phong_ids = []
            for u in prims:
                if getattr(u, "cap_do", None) == 2:
                    phong_ids.append(u.id)
                elif getattr(u, "cap_do", None) == 3 and getattr(u, "parent_id", None):
                    phong_ids.append(u.parent_id)

            phong_ids = _dedup_ids(phong_ids)
            to_list = _unit_children(db, phong_ids)
            to_ids = _dedup_ids([t.id for t in to_list])

            all_unit_ids = _dedup_ids(phong_ids + to_ids)
            member_ids = _unit_members_user_ids(db, all_unit_ids)
            member_ids = _filter_personal_plan_user_ids_for_manager(db, user, member_ids)

            q = q.filter(
                ((Plans.plan_kind == "PHONG") & (Plans.unit_id.in_(phong_ids))) |
                ((Plans.plan_kind == "TO") & (Plans.unit_id.in_(to_ids))) |
                ((Plans.plan_kind == "NHANVIEN") & (Plans.created_by.in_(member_ids)))
            )

        else:
            q = q.filter((Plans.plan_kind == "NHANVIEN") & (Plans.created_by == user.id))

    if filter_type == "unit" and filter_id:
        q = q.filter(Plans.unit_id == filter_id)
    elif filter_type == "user" and filter_id:
        q = q.filter(Plans.created_by == filter_id)

    if filter_type == "unit" and filter_id:
        uids = _unit_members_user_ids(db, [filter_id])
        q = q.filter((Plans.unit_id == filter_id) | (Plans.created_by.in_(uids)))
    elif filter_type == "user" and filter_id:
        q = q.filter(Plans.created_by == filter_id)

    if selected_kind == "phong":
        q = q.filter(Plans.plan_kind == "PHONG")
    elif selected_kind == "to":
        q = q.filter(Plans.plan_kind == "TO")
    elif selected_kind == "nhanvien":
        q = q.filter(Plans.plan_kind == "NHANVIEN")

    plans = q.order_by(Plans.created_at.desc()).all()

    # Gắn items để hiển thị chi tiết
    creator_ids = list({p.created_by for p in plans if p.created_by})
    name_map = _user_name_map(db, creator_ids)
    for p in plans:
        p._creator_name = name_map.get(p.created_by, "")
        items = db.query(PlanItems).filter(PlanItems.plan_id == p.id).all()
        for it in items:
            vis = _strip_tags_for_display(it.content or "")
            it._content_visible = vis if vis else (it.content or "").strip()
            period, st = _extract_period_and_status_from_content(it.content or "", getattr(it, "due_date", None))
            it._period_label = period
            it._status_label = st
        setattr(p, "items", items)

    filterable_entities = {
        "units": [{"id": u.id, "ten_don_vi": u.ten_don_vi} for u in visible_units],
        "users": filter_users
    }

    return templates.TemplateResponse("plans.html", {
        "request": request,
        "app_name": settings.APP_NAME,
        "company_name": settings.COMPANY_NAME,
        "year": display_year,
        "month": display_month,
        "plans": plans,
        "user": user,
        "_is_hdtv": native_all_access,
        "_can_view_all_plans": can_view_all_plans,
        "_is_manager": bool(is_mgr_phong or is_mgr_to),
        "_is_manager_phong": is_mgr_phong,
        "_is_manager_to": is_mgr_to,
        "_is_staff": is_staff,
        "_edit_mode": (request.query_params.get("mode") or "") == "edit",
        "filterable_entities": filterable_entities,
        "createable_units": [{"id": u.id, "ten_don_vi": u.ten_don_vi} for u in createable_units],        
        "selected_filter_type": filter_type,
        "selected_filter_id": filter_id,
        "selected_plan_id": request.query_params.get("plan_id") or "",
        "selected_kind": selected_kind,
    })

@router.get("/details/{plan_id}", name="plan_details")
def plan_details(request: Request, plan_id: str, db: Session = Depends(get_db)):
    user = login_required(request, db)
    p = db.get(Plans, plan_id)
    if not p:
        raise HTTPException(status_code=404, detail="Không tìm thấy kế hoạch.")

    mgr_phong = _is_mgr_phong(db, user)
    mgr_to = _is_mgr_to(db, user)
    native_all_access = is_all_units_access(db, user)
    grant_all_plan_access = _has_plan_visibility_grant(db, user)

    allowed = False
    if native_all_access or grant_all_plan_access:
        allowed = True
    elif p.created_by == user.id:
        allowed = True
    else:
        prims = _user_primary_units(db, user)

        if mgr_phong:
            phong_ids = []
            for u in prims:
                if getattr(u, "cap_do", None) == 2:
                    phong_ids.append(u.id)
                elif getattr(u, "cap_do", None) == 3 and getattr(u, "parent_id", None):
                    phong_ids.append(u.parent_id)

            phong_ids = _dedup_ids(phong_ids)
            to_list = _unit_children(db, phong_ids)
            to_ids = _dedup_ids([t.id for t in to_list])

            all_unit_ids = _dedup_ids(phong_ids + to_ids)
            member_ids = _unit_members_user_ids(db, all_unit_ids)
            member_ids = _filter_personal_plan_user_ids_for_manager(db, user, member_ids)

            if p.plan_kind == "PHONG" and p.unit_id in phong_ids:
                allowed = True
            elif p.plan_kind == "TO" and p.unit_id in to_ids:
                allowed = True
            elif p.plan_kind == "NHANVIEN" and p.created_by in member_ids:
                allowed = True

        elif mgr_to:
            to_ids = []
            phong_ids = []

            for u in prims:
                if getattr(u, "cap_do", None) == 3:
                    to_ids.append(u.id)
                    if getattr(u, "parent_id", None):
                        phong_ids.append(u.parent_id)

            to_ids = _dedup_ids(to_ids)
            phong_ids = _dedup_ids(phong_ids)

            member_ids = _unit_members_user_ids(db, to_ids)
            member_ids = _filter_personal_plan_user_ids_for_manager(db, user, member_ids)

            if p.plan_kind == "PHONG" and p.unit_id in phong_ids:
                allowed = True
            elif p.plan_kind == "TO" and p.unit_id in to_ids:
                allowed = True
            elif p.plan_kind == "NHANVIEN" and p.created_by in member_ids:
                allowed = True

        else:
            phong_ids = []
            to_ids = []

            for u in prims:
                if getattr(u, "cap_do", None) == 3:
                    to_ids.append(u.id)
                    if getattr(u, "parent_id", None):
                        phong_ids.append(u.parent_id)
                elif getattr(u, "cap_do", None) == 2:
                    phong_ids.append(u.id)

            phong_ids = _dedup_ids(phong_ids)
            to_ids = _dedup_ids(to_ids)

            if p.plan_kind == "PHONG" and p.unit_id in phong_ids:
                allowed = True
            elif p.plan_kind == "TO" and p.unit_id in to_ids:
                allowed = True
                
    if not allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bạn không có quyền xem kế hoạch này.")

    items = db.query(PlanItems).filter(PlanItems.plan_id == plan_id).all()
    for it in items:
        vis = _strip_tags_for_display(it.content or "")
        it._content_visible = vis if vis else (it.content or "").strip()
        period, st = _extract_period_and_status_from_content(it.content or "", getattr(it, "due_date", None))
        it._period_label = period
        it._status_label = st
    p.items = items

    p._creator_name = db.query(func.coalesce(Users.full_name, Users.username, "")).filter(Users.id == p.created_by).scalar() or ""

    return templates.TemplateResponse("plans.html", {
        "request": request,
        "year": p.year,
        "month": p.month,
        "plans": [p],
        "user": user,
        "_is_hdtv": native_all_access,
        "_can_view_all_plans": (native_all_access or grant_all_plan_access),
        "_is_manager": bool(mgr_phong or mgr_to),
        "_is_manager_phong": mgr_phong,
        "_is_manager_to": mgr_to,
        "_is_staff": (not native_all_access) and (not mgr_phong) and (not mgr_to),
        "_edit_mode": (request.query_params.get("mode") or "") == "edit",
        "filterable_entities": {"units": [], "users": []},
        "createable_units": [],        
        "selected_filter_type": "",
        "selected_filter_id": "",
        "selected_plan_id": plan_id,
        "selected_kind": "",
    })

@router.post("/create", name="add_plan")
def create_plan(
    request: Request,
    title: str = Form(...),
    year: int = Form(...),
    month: int = Form(...),
    description: str = Form(""),
    unit_id: str = Form(...),

    # NHẬN CẢ HAI KIỂU TÊN TRƯỜNG: có [] và không có []
    item_contents: Optional[List[str]] = Form(None),
    item_contents2: Optional[List[str]] = Form(None, alias="item_contents[]"),

    item_start_y: Optional[List[str]] = Form(None),
    item_start_y2: Optional[List[str]] = Form(None, alias="item_start_y[]"),
    item_start_m: Optional[List[str]] = Form(None),
    item_start_m2: Optional[List[str]] = Form(None, alias="item_start_m[]"),
    item_start_d: Optional[List[str]] = Form(None),
    item_start_d2: Optional[List[str]] = Form(None, alias="item_start_d[]"),

    item_end_y: Optional[List[str]] = Form(None),
    item_end_y2: Optional[List[str]] = Form(None, alias="item_end_y[]"),
    item_end_m: Optional[List[str]] = Form(None),
    item_end_m2: Optional[List[str]] = Form(None, alias="item_end_m[]"),
    item_end_d: Optional[List[str]] = Form(None),
    item_end_d2: Optional[List[str]] = Form(None, alias="item_end_d[]"),

    item_statuses: Optional[List[str]] = Form(None),
    item_statuses2: Optional[List[str]] = Form(None, alias="item_statuses[]"),

    creator_kind: str = Form(""),

    _secret_check: Users = Depends(
        require_secret_lock(ActionCode.ASSIGN_TASK_DOWNSTREAM) if _ENABLE_SECRET_LOCK_PLANS else _skip_secret_lock
    ),
    db: Session = Depends(get_db),
):
    user = login_required(request, db)
    # Kiểm tra quyền lập kế hoạch theo vị trí + phạm vi đơn vị
    is_mgr_phong = _is_mgr_phong(db, user)
    is_mgr_to = _is_mgr_to(db, user)
    is_nv = _is_nv(db, user)

    unit = db.get(Units, unit_id)
    if not unit:
        raise HTTPException(status_code=400, detail="Đơn vị không hợp lệ.")

    kind = (creator_kind or "").strip().upper()
    scope_ids = set(accessible_unit_ids(db, user) or [])

    allowed = False

    if is_all_units_access(db, user):
        allowed = True

    elif is_mgr_phong:
        # Trưởng/Phó phòng: chỉ được tạo kế hoạch PHÒNG hoặc CÁ NHÂN trong phạm vi đơn vị được phép
        if unit_id in scope_ids and kind in ["PHONG", "NV", "NHANVIEN", ""]:
            allowed = True

    elif is_mgr_to:
        # Tổ trưởng/Tổ phó: chỉ được tạo kế hoạch TỔ hoặc CÁ NHÂN trong phạm vi đơn vị được phép
        if unit_id in scope_ids and kind in ["TO", "NV", "NHANVIEN", ""]:
            allowed = True

    elif is_nv:
        # Nhân viên: chỉ được tạo kế hoạch cá nhân trong phạm vi đơn vị được phép
        if unit_id in scope_ids and kind in ["NV", "NHANVIEN", ""]:
            allowed = True

    if not allowed:
        raise HTTPException(status_code=403, detail="Bạn không có quyền tạo loại kế hoạch này.")

    p = Plans(
        title=(title or "").strip(),
        year=int(year), month=int(month),
        description=(description or "").strip(),
        plan_kind=(
            "PHONG" if (creator_kind or "").strip().lower() == "phong"
            else "TO" if (creator_kind or "").strip().lower() == "to"
            else "NHANVIEN" if (creator_kind or "").strip().lower() in ("nhanvien", "nv")
            else None
        ),
        unit_id=unit_id, status=PlanStatus.DRAFT,
        created_by=user.id, created_at=datetime.utcnow(), updated_at=datetime.utcnow(),
    )
    db.add(p); db.commit(); db.refresh(p)

    db.flush()

    # Chọn nguồn dữ liệu: ưu tiên field có []
    contents = item_contents2 or item_contents
    sy_list  = item_start_y2 or item_start_y
    sm_list  = item_start_m2 or item_start_m
    sd_list  = item_start_d2 or item_start_d
    ey_list  = item_end_y2   or item_end_y
    em_list  = item_end_m2   or item_end_m
    ed_list  = item_end_d2   or item_end_d
    st_list  = item_statuses2 or item_statuses

    def _get(lst, i):
        return (lst[i] if lst and i < len(lst) else None)

    if contents:
        n = len(contents)
        for i in range(n):
            content = (_get(contents, i) or "").strip()

            sy = _get(sy_list, i) or str(year)
            ey = _get(ey_list, i) or str(year)
            sm = _get(sm_list, i)
            sd = _get(sd_list, i)
            em = _get(em_list, i)
            ed = _get(ed_list, i)

            start = _compose_date(sy, sm, sd)
            end   = _compose_date(ey, em, ed)
            raw_status = _get(st_list, i)

            # Bỏ dòng trống hoàn toàn
            if not content and not start and not end and not (raw_status or "").strip():
                continue

            status_norm = _normalize_item_status(raw_status)

            cf_count = 1 if status_norm == "Chuyển kỳ sau" else 0
            ever_cf = status_norm == "Chuyển kỳ sau"

            it = _build_plan_item(
                plan_id=p.id,
                content=content,
                start=start,
                end=end,
                status_txt=status_norm,
                work_key=str(uuid.uuid4()),
                source_item_id=None,
                carried_forward_count=cf_count,
                was_ever_carried_forward=ever_cf,
            )
            db.add(it)
            db.flush()

            if status_norm == "Chuyển kỳ sau":
                _auto_create_next_period_item(db, p, it)

    db.commit()
    return RedirectResponse(
        url=f"/plans?year={p.year}&month={p.month}&plan_id={p.id}",
        status_code=302,
    )

@router.post("/update", name="update_plan")
def update_plan(
    request: Request,
    plan_id: str = Form(...),
    title: str = Form(...),
    year: int = Form(...),
    month: int = Form(...),
    description: str = Form(""),

    # NHẬN CẢ HAI KIỂU TÊN TRƯỜNG: có [] và không có []
    item_contents: Optional[List[str]] = Form(None),
    item_contents2: Optional[List[str]] = Form(None, alias="item_contents[]"),

    item_start_y: Optional[List[str]] = Form(None),
    item_start_y2: Optional[List[str]] = Form(None, alias="item_start_y[]"),
    item_start_m: Optional[List[str]] = Form(None),
    item_start_m2: Optional[List[str]] = Form(None, alias="item_start_m[]"),
    item_start_d: Optional[List[str]] = Form(None),
    item_start_d2: Optional[List[str]] = Form(None, alias="item_start_d[]"),

    item_end_y: Optional[List[str]] = Form(None),
    item_end_y2: Optional[List[str]] = Form(None, alias="item_end_y[]"),
    item_end_m: Optional[List[str]] = Form(None),
    item_end_m2: Optional[List[str]] = Form(None, alias="item_end_m[]"),
    item_end_d: Optional[List[str]] = Form(None),
    item_end_d2: Optional[List[str]] = Form(None, alias="item_end_d[]"),

    item_statuses: Optional[List[str]] = Form(None),
    item_statuses2: Optional[List[str]] = Form(None, alias="item_statuses[]"),

    _secret_check: Users = Depends(
        require_secret_lock(ActionCode.ASSIGN_TASK_DOWNSTREAM) if _ENABLE_SECRET_LOCK_PLANS else _skip_secret_lock
    ),
    db: Session = Depends(get_db),
):
    user = login_required(request, db)
    p = db.get(Plans, plan_id)
    if not p:
        raise HTTPException(status_code=404, detail="Không tìm thấy kế hoạch.")
    if p.created_by != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Chỉ người tạo kế hoạch mới được cập nhật.")

    p.title = (title or "").strip()
    p.year = int(year)
    p.month = int(month)
    p.description = (description or "").strip()
    p.updated_at = datetime.utcnow()
    db.add(p)
    db.flush()

    # Chọn nguồn dữ liệu: ưu tiên field có []
    contents = item_contents2 or item_contents
    sy_list  = item_start_y2 or item_start_y
    sm_list  = item_start_m2 or item_start_m
    sd_list  = item_start_d2 or item_start_d
    ey_list  = item_end_y2   or item_end_y
    em_list  = item_end_m2   or item_end_m
    ed_list  = item_end_d2   or item_end_d
    st_list  = item_statuses2 or item_statuses

    def _get(lst, i):
        return (lst[i] if lst and i < len(lst) else None)

    old_rows = (
        db.query(PlanItems)
        .filter(PlanItems.plan_id == p.id)
        .order_by(PlanItems.created_at.asc(), PlanItems.id.asc())
        .all()
    )

    # Xóa toàn bộ dòng hiện tại rồi dựng lại nhưng vẫn giữ work_key / số lần carry theo dòng cũ
    db.query(PlanItems).filter(PlanItems.plan_id == p.id).delete(synchronize_session=False)

    if contents:
        n = len(contents)
        for i in range(n):
            old = old_rows[i] if i < len(old_rows) else None

            content = (_get(contents, i) or "").strip()

            sy = _get(sy_list, i) or str(year)
            ey = _get(ey_list, i) or str(year)
            sm = _get(sm_list, i)
            sd = _get(sd_list, i)
            em = _get(em_list, i)
            ed = _get(ed_list, i)

            start = _compose_date(sy, sm, sd)
            end   = _compose_date(ey, em, ed)
            raw_status = _get(st_list, i)

            if not content and not start and not end and not (raw_status or "").strip():
                if old and old.work_key:
                    _remove_auto_carried_forward_item(db, p, old.work_key, old.id)
                continue

            status_norm = _normalize_item_status(raw_status)

            old_status = ""
            if old:
                _, old_status = _extract_period_and_status_from_content(old.content or "", getattr(old, "due_date", None))
                old_status = _normalize_item_status(old_status)

            work_key = (old.work_key if old and old.work_key else str(uuid.uuid4()))
            source_item_id = (old.source_item_id if old else None)

            inherited_cf = int(getattr(old, "carried_forward_count", 0) or 0) if old else 0
            inherited_ever = bool(getattr(old, "was_ever_carried_forward", False)) if old else False

            if status_norm == "Chuyển kỳ sau":
                if old_status == "Chuyển kỳ sau":
                    cf_count = inherited_cf
                else:
                    cf_count = inherited_cf + 1
                ever_cf = True
            else:
                cf_count = inherited_cf
                ever_cf = inherited_ever

            new_item = _build_plan_item(
                plan_id=p.id,
                content=content,
                start=start,
                end=end,
                status_txt=status_norm,
                work_key=work_key,
                source_item_id=source_item_id,
                carried_forward_count=cf_count,
                was_ever_carried_forward=ever_cf,
            )
            db.add(new_item)
            db.flush()

            if status_norm == "Chuyển kỳ sau":
                _auto_create_next_period_item(db, p, new_item)
            elif old and old.work_key:
                _remove_auto_carried_forward_item(db, p, old.work_key, old.id)

    db.commit()
    return RedirectResponse(
        url=f"/plans?year={p.year}&month={p.month}&plan_id={p.id}",
        status_code=302,
    )

@router.post("/delete")
def delete_plan(request: Request, plan_id: str = Form(...), db: Session = Depends(get_db)):
    user = login_required(request, db)
    p = db.get(Plans, plan_id)
    if not p: raise HTTPException(status_code=404, detail="Không tìm thấy kế hoạch.")
    if p.created_by != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Chỉ người tạo kế hoạch mới được xóa.")
    y, m = p.year, p.month
    db.query(PlanItems).filter(PlanItems.plan_id == plan_id).delete(synchronize_session=False)
    db.delete(p); db.commit()
    return RedirectResponse(url=f"/plans?year={y}&month={m}", status_code=302)
