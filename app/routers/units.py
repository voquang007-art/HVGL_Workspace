from fastapi import APIRouter, Request, Depends, Form, HTTPException, status
from sqlalchemy.orm import Session
from starlette.responses import RedirectResponse
from starlette.templating import Jinja2Templates
import os, re

from ..security.deps import get_db, login_required, user_has_any_role
from ..security.scope import accessible_unit_ids, is_all_units_access
from ..models import Units, UnitStatus, Roles, RoleCode, UserUnitMemberships, UserRoles
from ..config import settings

router = APIRouter()
templates = Jinja2Templates(directory=os.path.join(os.path.dirname(__file__), "..", "templates"))

def build_path(parent: Units | None, name: str) -> str:
    def slugify(s: str) -> str:
        s = s.strip().lower()
        s = re.sub(r"[^a-z0-9]+", "-", s)
        return s.strip("-")
    base = "/org"
    if parent:
        return f"{parent.path}/{slugify(name)}"
    return f"{base}/{slugify(name)}"

def build_path(parent: Units | None, name: str) -> str:
    def slugify(s: str) -> str:
        s = s.strip().lower()
        s = re.sub(r"[^a-z0-9]+", "-", s)
        return s.strip("-")
    base = "/org"
    if parent:
        return f"{parent.path}/{slugify(name)}"
    return f"{base}/{slugify(name)}"


def _rebuild_descendant_paths(db: Session, parent_unit: Units) -> None:
    """
    Cascade cập nhật path cho toàn bộ đơn vị con/cháu khi path của đơn vị cha thay đổi.
    Chỉ cập nhật path nhánh con; không tác động đơn vị cha của parent_unit.
    """
    children = (
        db.query(Units)
        .filter(Units.parent_id == parent_unit.id)
        .order_by(Units.cap_do, Units.order_index, Units.ten_don_vi)
        .all()
    )

    for child in children:
        child.path = build_path(parent_unit, child.ten_don_vi)
        db.add(child)
        _rebuild_descendant_paths(db, child)


def _has_active_children(db: Session, unit_id: str) -> bool:
    return (
        db.query(Units)
        .filter(Units.parent_id == unit_id, Units.trang_thai == UnitStatus.ACTIVE)
        .first()
        is not None
    )

def _load_role_codes_for_user(db: Session, user) -> set[str]:
    rows = (
        db.query(Roles.code)
        .join(UserRoles, UserRoles.role_id == Roles.id)
        .filter(UserRoles.user_id == user.id)
        .all()
    )
    codes = set()
    for (c,) in rows:
        if c is None:
            continue
        codes.add(str(getattr(c, "value", c)).upper())
    return codes


def _is_admin_or_leader_codes(role_codes: set[str]) -> bool:
    return ("ROLE_ADMIN" in role_codes) or ("ROLE_LANH_DAO" in role_codes)


def _is_truong_phong_codes(role_codes: set[str]) -> bool:
    return "ROLE_TRUONG_PHONG" in role_codes


def _membership_units_of_user(db: Session, user_id: str) -> list[Units]:
    rows = (
        db.query(Units)
        .join(UserUnitMemberships, UserUnitMemberships.unit_id == Units.id)
        .filter(UserUnitMemberships.user_id == user_id)
        .filter(Units.trang_thai == UnitStatus.ACTIVE)
        .order_by(Units.cap_do.asc(), Units.order_index.asc(), Units.ten_don_vi.asc())
        .all()
    )

    dedup = {}
    for u in rows:
        if u and getattr(u, "id", None):
            dedup[u.id] = u
    return list(dedup.values())


def _room_scope_ids_for_truong_phong(db: Session, user_id: str) -> set[str]:
    """
    Trưởng phòng:
    - thấy Phòng của mình
    - thấy các Tổ trực thuộc Phòng của mình
    """
    units = _membership_units_of_user(db, user_id)

    room_ids = set()
    for u in units:
        if getattr(u, "cap_do", None) == 2:
            room_ids.add(u.id)
        elif getattr(u, "cap_do", None) == 3 and getattr(u, "parent_id", None):
            room_ids.add(u.parent_id)

    if not room_ids:
        return set()

    child_ids = {
        r[0] for r in db.query(Units.id)
        .filter(Units.parent_id.in_(list(room_ids)), Units.trang_thai == UnitStatus.ACTIVE)
        .all()
    }

    return set(room_ids) | set(child_ids)

def _is_pho_phong_codes(role_codes: set[str]) -> bool:
    return "ROLE_PHO_PHONG" in role_codes


def _can_create_unit(role_codes: set[str]) -> bool:
    return _is_admin_or_leader_codes(role_codes) or _is_truong_phong_codes(role_codes) or _is_pho_phong_codes(role_codes)


def _allowed_room_ids_for_creator(db: Session, user, role_codes: set[str]) -> set[str]:
    """
    Phòng được phép dùng làm đơn vị cha khi tạo Tổ.
    - Admin/Lãnh đạo: toàn bộ phòng ACTIVE
    - Trưởng phòng/Phó phòng: chỉ phòng mình đang quản lý/tham gia chính
    """
    if _is_admin_or_leader_codes(role_codes):
        return {
            r[0] for r in db.query(Units.id)
            .filter(Units.trang_thai == UnitStatus.ACTIVE, Units.cap_do == 2)
            .all()
        }

    if _is_truong_phong_codes(role_codes) or _is_pho_phong_codes(role_codes):
        room_ids = set()
        for u in _membership_units_of_user(db, user.id):
            if getattr(u, "cap_do", None) == 2:
                room_ids.add(u.id)
            elif getattr(u, "cap_do", None) == 3 and getattr(u, "parent_id", None):
                room_ids.add(u.parent_id)
        return room_ids

    return set()
    
    
def _visible_unit_ids_for_units_tab(db: Session, user, role_codes: set[str]) -> set[str]:
    """
    Quy tắc:
    - Admin/HĐTV: thấy toàn bộ
    - Trưởng phòng: thấy phòng mình + các tổ trực thuộc
    - Phó phòng trở xuống: chỉ thấy các đơn vị mình đang thuộc
      + nhân viên/tổ trưởng/tổ phó thuộc tổ => thấy Tổ + Phòng mẹ
      + nhân viên/phó phòng thuộc phòng => thấy Phòng của mình
    """
    if _is_admin_or_leader_codes(role_codes):
        return {
            r[0] for r in db.query(Units.id)
            .filter(Units.trang_thai == UnitStatus.ACTIVE)
            .all()
        }

    if _is_truong_phong_codes(role_codes):
        return _room_scope_ids_for_truong_phong(db, user.id)

    return {u.id for u in _membership_units_of_user(db, user.id) if getattr(u, "id", None)}


def _can_manage_unit_row(db: Session, user, role_codes: set[str], unit_obj: Units) -> bool:
    """
    Quyền thao tác Đổi / Thu hồi:
    - Admin / HĐTV: toàn quyền
    - Trưởng phòng: chỉ được thao tác với Phòng của mình và các Tổ trực thuộc phòng mình
    - Phó phòng trở xuống: không có quyền
    """
    if not unit_obj:
        return False

    if _is_admin_or_leader_codes(role_codes):
        return True

    if _is_truong_phong_codes(role_codes):
        return unit_obj.id in _room_scope_ids_for_truong_phong(db, user.id)

    return False
    
def _room_options_for_form(db: Session, user) -> list[Units]:
    """
    Danh sách Phòng (cấp 2) để đưa vào combobox chọn đơn vị cha.
    - Admin/Lãnh đạo: thấy toàn bộ phòng ACTIVE
    - User khác: chỉ thấy các phòng trong phạm vi nhìn thấy
    """
    if is_all_units_access(db, user):
        return (
            db.query(Units)
            .filter(Units.trang_thai == UnitStatus.ACTIVE, Units.cap_do == 2)
            .order_by(Units.order_index, Units.ten_don_vi)
            .all()
        )

    ids = accessible_unit_ids(db, user)
    if not ids:
        return []

    return (
        db.query(Units)
        .filter(
            Units.trang_thai == UnitStatus.ACTIVE,
            Units.cap_do == 2,
            Units.id.in_(list(ids)),
        )
        .order_by(Units.order_index, Units.ten_don_vi)
        .all()
    )    

def _root_options_for_form(db: Session, user) -> list[Units]:
    """
    Danh sách đơn vị cấp 1 (Hội đồng thành viên) để đưa vào combobox chọn đơn vị cha
    khi tạo Phòng.
    - Admin/Lãnh đạo: thấy toàn bộ đơn vị cấp 1 ACTIVE
    - User khác: chỉ thấy các đơn vị cấp 1 trong phạm vi nhìn thấy
    """
    if is_all_units_access(db, user):
        return (
            db.query(Units)
            .filter(Units.trang_thai == UnitStatus.ACTIVE, Units.cap_do == 1)
            .order_by(Units.order_index, Units.ten_don_vi)
            .all()
        )

    ids = accessible_unit_ids(db, user)
    if not ids:
        return []

    return (
        db.query(Units)
        .filter(
            Units.trang_thai == UnitStatus.ACTIVE,
            Units.cap_do == 1,
            Units.id.in_(list(ids)),
        )
        .order_by(Units.order_index, Units.ten_don_vi)
        .all()
    )
    
@router.get("")
def list_units(request: Request, db: Session = Depends(get_db)):
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user)

    visible_ids = _visible_unit_ids_for_units_tab(db, user, role_codes)

    if not visible_ids:
        units = []
    else:
        units = (
            db.query(Units)
              .filter(Units.trang_thai == UnitStatus.ACTIVE, Units.id.in_(list(visible_ids)))
              .order_by(Units.cap_do, Units.order_index, Units.ten_don_vi)
              .all()
        )

    parent_ids = {u.parent_id for u in units if getattr(u, "parent_id", None)}
    parent_map = {}
    if parent_ids:
        parents = db.query(Units).filter(Units.id.in_(list(parent_ids))).all()
        parent_map = {p.id: p for p in parents}

    unit_rows = []
    for u in units:
        parent_name = ""
        if getattr(u, "parent_id", None):
            p = parent_map.get(u.parent_id)
            if p and getattr(p, "ten_don_vi", None):
                parent_name = p.ten_don_vi

        if getattr(u, "cap_do", None) == 2:
            unit_type_label = "Phòng"
        elif getattr(u, "cap_do", None) == 3:
            unit_type_label = "Tổ"
        else:
            unit_type_label = f"Cấp {u.cap_do}"

        unit_rows.append({
            "id": u.id,
            "ten_don_vi": u.ten_don_vi,
            "cap_do": u.cap_do,
            "unit_type_label": unit_type_label,
            "parent_id": u.parent_id,
            "parent_name": parent_name,
            "path": u.path,
            "trang_thai": u.trang_thai.value if getattr(u, "trang_thai", None) else "",
            "can_manage": _can_manage_unit_row(db, user, role_codes, u),
        })

    can_create = _can_create_unit(role_codes)

    if _is_admin_or_leader_codes(role_codes):
        root_options = _root_options_for_form(db, user)
        room_options = _room_options_for_form(db, user)
        create_scope = "ALL"
    elif _is_truong_phong_codes(role_codes) or _is_pho_phong_codes(role_codes):
        root_options = []
        allowed_room_ids = _allowed_room_ids_for_creator(db, user, role_codes)
        if allowed_room_ids:
            room_options = (
                db.query(Units)
                .filter(
                    Units.trang_thai == UnitStatus.ACTIVE,
                    Units.cap_do == 2,
                    Units.id.in_(list(allowed_room_ids)),
                )
                .order_by(Units.order_index, Units.ten_don_vi)
                .all()
            )
        else:
            room_options = []
        create_scope = "TEAM_ONLY"
    else:
        root_options = []
        room_options = []
        create_scope = "NONE"

    return templates.TemplateResponse(
        "units.html",
        {
            "request": request,
            "app_name": settings.APP_NAME,
            "company_name": settings.COMPANY_NAME,
            "units": unit_rows,
            "root_options": root_options,
            "room_options": room_options,
            "can_create": can_create,
            "create_scope": create_scope,
        }
    )

@router.post("/create")
def create_unit(request: Request,
                ten_don_vi: str = Form(...),
                cap_do: int = Form(...),
                parent_id: str | None = Form(None),
                db: Session = Depends(get_db)):
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user)

    if not _can_create_unit(role_codes):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bạn không có quyền thêm đơn vị.")

    ten_don_vi = (ten_don_vi or "").strip()
    if not ten_don_vi:
        raise HTTPException(status_code=400, detail="Tên đơn vị không được để trống.")

    parent = db.get(Units, parent_id) if parent_id else None

    # ===== Admin/Lãnh đạo: được tạo Phòng và Tổ =====
    if _is_admin_or_leader_codes(role_codes):
        if cap_do == 2:
            if not parent:
                raise HTTPException(status_code=400, detail="Phòng bắt buộc phải chọn đơn vị cha là Hội đồng thành viên.")
            if getattr(parent, "cap_do", None) != 1:
                raise HTTPException(status_code=400, detail="Đơn vị cha của Phòng phải là Hội đồng thành viên.")
        elif cap_do == 3:
            if not parent:
                raise HTTPException(status_code=400, detail="Tổ bắt buộc phải chọn đơn vị cha là Phòng.")
            if getattr(parent, "cap_do", None) != 2:
                raise HTTPException(status_code=400, detail="Đơn vị cha của Tổ phải là Phòng.")
        else:
            raise HTTPException(status_code=400, detail="Cấp độ đơn vị không hợp lệ.")

    # ===== Trưởng phòng / Phó phòng: chỉ được tạo Tổ thuộc Phòng mình =====
    elif _is_truong_phong_codes(role_codes) or _is_pho_phong_codes(role_codes):
        if cap_do != 3:
            raise HTTPException(status_code=403, detail="Bạn chỉ được thêm Tổ.")
        if not parent:
            raise HTTPException(status_code=400, detail="Tổ bắt buộc phải chọn Phòng cha.")
        if getattr(parent, "cap_do", None) != 2:
            raise HTTPException(status_code=400, detail="Đơn vị cha của Tổ phải là Phòng.")
        allowed_room_ids = _allowed_room_ids_for_creator(db, user, role_codes)
        if parent.id not in allowed_room_ids:
            raise HTTPException(status_code=403, detail="Bạn chỉ được thêm Tổ thuộc Phòng của mình.")

    else:
        raise HTTPException(status_code=403, detail="Bạn không có quyền thêm đơn vị.")

    # Chặn trùng tên trong cùng đơn vị cha, chỉ xét đơn vị ACTIVE
    existed = (
        db.query(Units)
        .filter(
            Units.trang_thai == UnitStatus.ACTIVE,
            Units.cap_do == cap_do,
            Units.parent_id == (parent.id if parent else None),
            func.lower(func.trim(Units.ten_don_vi)) == ten_don_vi.strip().lower(),
        )
        .first()
    )
    if existed:
        raise HTTPException(status_code=400, detail="Đơn vị này đã tồn tại trong cùng phạm vi cha.")

    path = build_path(parent, ten_don_vi)
    u = Units(ten_don_vi=ten_don_vi, cap_do=cap_do, parent_id=(parent.id if parent else None), path=path)
    db.add(u)
    db.commit()
    return RedirectResponse(url="/units", status_code=302)

@router.post("/rename")
def rename_unit(request: Request,
                unit_id: str = Form(...),
                ten_don_vi_moi: str = Form(...),
                db: Session = Depends(get_db)):
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user)

    u = db.get(Units, unit_id)
    if not u:
        return RedirectResponse(url="/units", status_code=302)

    if not _can_manage_unit_row(db, user, role_codes, u):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bạn không có quyền đổi tên đơn vị này.")
        
    if not u:
        return RedirectResponse(url="/units", status_code=302)

    ten_don_vi_moi = (ten_don_vi_moi or "").strip()
    if not ten_don_vi_moi:
        raise HTTPException(status_code=400, detail="Tên đơn vị mới không được để trống.")

    parent = db.get(Units, u.parent_id) if u.parent_id else None

    u.ten_don_vi = ten_don_vi_moi
    u.path = build_path(parent, ten_don_vi_moi)
    db.add(u)

    # Nếu đổi tên đơn vị cha thì toàn bộ path của con/cháu phải được cập nhật theo path mới của cha.
    # Nếu đổi tên đơn vị con thì chỉ cập nhật nhánh con của chính đơn vị đó, không ảnh hưởng path của cha.
    _rebuild_descendant_paths(db, u)

    db.commit()
    return RedirectResponse(url="/units", status_code=302)

@router.post("/retire")
def retire_unit(request: Request,
                unit_id: str = Form(...),
                reason: str = Form(""),
                db: Session = Depends(get_db)):
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user)

    u = db.get(Units, unit_id)
    if not u:
        return RedirectResponse(url="/units", status_code=302)

    if not _can_manage_unit_row(db, user, role_codes, u):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bạn không có quyền thu hồi đơn vị này.")
        
    if not u:
        return RedirectResponse(url="/units", status_code=302)

    reason = (reason or "").strip()

    # Chặn thu hồi đơn vị cha nếu còn đơn vị con đang ACTIVE
    if _has_active_children(db, u.id):
        raise HTTPException(
            status_code=400,
            detail="Không thể thu hồi đơn vị này vì còn đơn vị con đang hoạt động."
        )

    u.trang_thai = UnitStatus.RETIRED
    db.add(u)

    # Ghi chú:
    # - Thu hồi đơn vị con không ảnh hưởng đơn vị cha vì không sửa parent/path/trạng thái của cha.
    # - Hiện model Units chưa có cột lưu lý do thu hồi, nên chưa thể lưu reason vào DB
    #   nếu không thay đổi schema/model.
    # - reason hiện chỉ được nhận và kiểm tra, chưa persist.
    db.commit()
    return RedirectResponse(url="/units", status_code=302)
