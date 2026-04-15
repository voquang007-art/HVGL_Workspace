from fastapi import APIRouter, Request, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import func
from pathlib import Path
from typing import Optional, List, Tuple
import logging
import os
import sys
import json

from app.database import get_db
from app.models import Users, UserStatus, Units, UserUnitMemberships, Roles, UserRoles
from app.security.crypto import hash_password, verify_password

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
logger = logging.getLogger(__name__)

# -------------------------
# Helpers (dùng comment thay docstring để tránh SyntaxError)
# -------------------------

def _get_or_create_role(db: Session, code: str) -> Roles:
    # Tìm role theo code (Enum hoặc str). Không có thì tạo mới.
    code_up = str(getattr(code, "value", code)).upper()
    role = db.query(Roles).filter(func.upper(func.coalesce(Roles.code, "")) == code_up).first()
    if role:
        return role
    role = Roles(code=code_up, name=code_up) if hasattr(Roles, "name") else Roles(code=code_up)
    db.add(role)
    db.commit()
    db.refresh(role)
    return role


def _assign_role_if_missing(db: Session, user: Users, code: str) -> None:
    # Gán role cho user nếu chưa có
    role = _get_or_create_role(db, code)
    exists = db.query(UserRoles).filter(
        UserRoles.user_id == user.id,
        UserRoles.role_id == role.id
    ).first()
    if not exists:
        db.add(UserRoles(user_id=user.id, role_id=role.id))
        db.commit()


def _add_membership_if_missing(db: Session, user: Users, unit_id: str, is_primary: bool = False) -> None:
    # Gán membership đơn vị nếu chưa có; nếu đã có thì cập nhật lại cờ is_primary cho đúng
    exists = db.query(UserUnitMemberships).filter(
        UserUnitMemberships.user_id == user.id,
        UserUnitMemberships.unit_id == unit_id
    ).first()

    if exists:
        if hasattr(exists, "is_primary"):
            exists.is_primary = is_primary
            db.add(exists)
            db.commit()
        return

    payload = {
        "user_id": user.id,
        "unit_id": unit_id,
    }
    if hasattr(UserUnitMemberships, "is_primary"):
        payload["is_primary"] = is_primary

    db.add(UserUnitMemberships(**payload))
    db.commit()


def _reset_user_memberships(db: Session, user: Users) -> None:
    db.query(UserUnitMemberships).filter(
        UserUnitMemberships.user_id == user.id
    ).delete(synchronize_session=False)
    db.commit()


def _rebuild_memberships_after_register(
    db: Session,
    user: Users,
    pos: str,
    unit_id: Optional[str],
) -> None:
    if not unit_id:
        return

    unit = db.get(Units, unit_id)
    if not unit:
        return

    cap = getattr(unit, "cap_do", None)
    parent_id = getattr(unit, "parent_id", None)
    pos = (pos or "").upper().strip()

    _reset_user_memberships(db, user)

    # HĐTV/Lãnh đạo: giữ đúng đơn vị được chọn làm đơn vị chính để hiển thị
    if pos == "LANH_DAO":
        _add_membership_if_missing(db, user, unit.id, is_primary=True)
        return

    # Trưởng/Phó phòng: đơn vị chính phải là PHÒNG
    if pos in {"TRUONG_PHONG", "PHO_PHONG"}:
        if cap == 2:
            _add_membership_if_missing(db, user, unit.id, is_primary=True)
            return
        if cap == 3 and parent_id:
            _add_membership_if_missing(db, user, parent_id, is_primary=True)
            return
        _add_membership_if_missing(db, user, unit.id, is_primary=True)
        return

    # Tổ trưởng/Tổ phó: đơn vị chính là TỔ, đồng thời có phòng cha là phụ
    if pos in {"TO_TRUONG", "PHO_TO"}:
        if cap == 3:
            _add_membership_if_missing(db, user, unit.id, is_primary=True)
            if parent_id:
                _add_membership_if_missing(db, user, parent_id, is_primary=False)
            return
        _add_membership_if_missing(db, user, unit.id, is_primary=True)
        return

    # Nhân viên:
    # - Nếu đăng ký ở Tổ: Tổ là chính, Phòng cha là phụ
    # - Nếu đăng ký ở Phòng: Phòng là chính
    if pos == "NHAN_VIEN":
        if cap == 3:
            _add_membership_if_missing(db, user, unit.id, is_primary=True)
            if parent_id:
                _add_membership_if_missing(db, user, parent_id, is_primary=False)
            return

        _add_membership_if_missing(db, user, unit.id, is_primary=True)
        return

    # fallback an toàn
    _add_membership_if_missing(db, user, unit.id, is_primary=True)
    
    
def _load_role_codes_for_user(db: Session, user_id: str) -> List[str]:
    # Lấy danh sách mã quyền cho user, trả về list[str] UPPER
    rows = (
        db.query(Roles.code)
        .join(UserRoles, UserRoles.role_id == Roles.id)
        .filter(UserRoles.user_id == user_id)
        .all()
    )
    codes: List[str] = []
    for (c,) in rows:
        code_up = str(getattr(c, "value", c)).upper() if c is not None else ""
        if code_up:
            codes.append(code_up)
    return codes


def _write_role_flags_to_session(request: Request, role_codes: List[str]) -> None:
    # Ghi các khóa session phục vụ giao diện (menu)
    # - roles: list[str]
    # - is_admin: bool (ROLE_ADMIN)
    # - is_admin_or_leader: bool (ROLE_ADMIN hoặc ROLE_LANH_DAO)
    request.session["roles"] = role_codes
    is_admin = "ROLE_ADMIN" in role_codes
    is_admin_or_leader = bool(set(role_codes) & {"ROLE_ADMIN", "ROLE_LANH_DAO"})
    request.session["is_admin"] = is_admin
    request.session["is_admin_or_leader"] = is_admin_or_leader


# -------------------------
# Secret code helpers
# Đồng bộ contract dữ liệu với account_secrets.py
# -------------------------

def _runtime_root_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


RUNTIME_ROOT_DIR = _runtime_root_dir()
APP_DATA_DIR = os.path.join(RUNTIME_ROOT_DIR, "data")
DEFAULT_KEYS_DIR = os.path.join(APP_DATA_DIR, "keys")
STORE_CONFIG_PATH = os.path.join(APP_DATA_DIR, "secret_store_config.json")


def _normalize_storage_dir(raw: Optional[str]) -> str:
    val = (raw or "").strip()
    if not val:
        return DEFAULT_KEYS_DIR
    return os.path.abspath(os.path.expanduser(val))


def _load_store_config() -> dict:
    try:
        if os.path.exists(STORE_CONFIG_PATH):
            with open(STORE_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _get_storage_dir() -> str:
    cfg = _load_store_config()
    return _normalize_storage_dir(cfg.get("storage_dir"))


def _get_secret_store_paths() -> dict:
    storage_dir = _get_storage_dir()
    return {
        "storage_dir": storage_dir,
        "global_key_path": os.path.join(storage_dir, "position_secret.key"),
        "unit_keys_path": os.path.join(storage_dir, "position_secrets.json"),
    }


def _load_global_secret() -> str:
    paths = _get_secret_store_paths()
    path = paths["global_key_path"]
    try:
        if os.path.exists(path):
            return (Path(path).read_text(encoding="utf-8").strip())
    except Exception:
        return ""
    return ""


def _load_unit_secret_map() -> dict:
    paths = _get_secret_store_paths()
    path = paths["unit_keys_path"]
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _extract_secret_from_unit_entry(raw) -> str:
    """
    Hỗ trợ cả 2 kiểu dữ liệu:
    - Kiểu cũ: "unit_id": "ABC123"
    - Kiểu mới: "unit_id": {"secret": "ABC123", ...}
    """
    if isinstance(raw, dict):
        return str(raw.get("secret", "") or "").strip()
    return str(raw or "").strip()
    
    
def _resolve_target_unit_for_secret(
    db: Session,
    position: str,
    unit_id: Optional[str],
) -> Optional[Units]:
    """
    Xác định đúng đơn vị phải kiểm khóa:
    - LANH_DAO: không dùng unit
    - TRUONG_PHONG / PHO_PHONG: dùng chính PHÒNG; nếu chọn nhầm Tổ thì quy về PHÒNG cha
    - TO_TRUONG / PHO_TO: dùng chính TỔ; không quy về PHÒNG cha
    """
    pos = (position or "").upper().strip()
    if not unit_id:
        return None

    unit = db.get(Units, unit_id)
    if not unit:
        return None

    cap = getattr(unit, "cap_do", None)
    parent_id = getattr(unit, "parent_id", None)

    if pos in {"TRUONG_PHONG", "PHO_PHONG"}:
        if cap == 2:
            return unit
        if cap == 3 and parent_id:
            parent = db.get(Units, parent_id)
            if parent and getattr(parent, "cap_do", None) == 2:
                return parent
        return None

    if pos in {"TO_TRUONG", "PHO_TO"}:
        if cap == 3:
            return unit
        return None

    return None


def _validate_position_secret(
    db: Session,
    position: str,
    unit_id: Optional[str],
    secret_code: Optional[str],
) -> Tuple[bool, Optional[str]]:
    pos = (position or "").upper().strip()
    entered = (secret_code or "").strip()
    notice = "Xin hãy liên lạc admin để nhận mã khóa"

    if pos not in {"LANH_DAO", "TRUONG_PHONG", "PHO_PHONG", "TO_TRUONG", "PHO_TO"}:
        return True, None

    if not entered:
        return False, f"Khóa bí mật bắt buộc với vị trí đã chọn. {notice}"

    # HĐTV / Lãnh đạo dùng khóa Global
    if pos == "LANH_DAO":
        global_secret = _load_global_secret()
        if not global_secret:
            return False, f"Hệ thống chưa được cấu hình khóa Global. {notice}"
        if entered != global_secret:
            return False, f"Khóa bí mật không đúng. {notice}"
        return True, None

    # Trưởng/Phó phòng dùng khóa của chính Phòng
    # Tổ trưởng/Tổ phó dùng khóa của chính Tổ
    target_unit = _resolve_target_unit_for_secret(db, pos, unit_id)
    if not target_unit:
        if pos in {"TO_TRUONG", "PHO_TO"}:
            return False, "Không xác định được Tổ để kiểm tra khóa bí mật. Xin hãy chọn đúng Tổ và liên lạc admin để nhận mã khóa"
        return False, "Không xác định được Phòng để kiểm tra khóa bí mật. Xin hãy chọn đúng đơn vị và liên lạc admin để nhận mã khóa"

    unit_secret_map = _load_unit_secret_map()
    target_secret = _extract_secret_from_unit_entry(unit_secret_map.get(target_unit.id))

    if not target_secret:
        unit_type = "Tổ" if getattr(target_unit, "cap_do", None) == 3 else "Phòng"
        return False, f"{unit_type} '{getattr(target_unit, 'ten_don_vi', '')}' chưa được cấp mã khóa. {notice}"

    if entered != target_secret:
        return False, f"Khóa bí mật không đúng. {notice}"

    return True, None


def _load_register_units(db: Session):
    return (
        db.query(Units.id, Units.ten_don_vi.label("ten_don_vi"), Units.cap_do.label("cap_do"))
        .order_by(Units.cap_do.asc(), Units.ten_don_vi.asc())
        .all()
    )


def _render_register(request: Request, db: Session, error: Optional[str] = None, form_data: Optional[dict] = None, status_code: int = 200):
    return templates.TemplateResponse(
        "register.html",
        {
            "request": request,
            "units": _load_register_units(db),
            "error": error,
            "app_name": "QLCV",
            "company_name": "Hùng Vương Gia Lai",
            "secret_notice": "Xin hãy liên lạc admin để nhận mã khóa",
            "form_data": form_data or {},
        },
        status_code=status_code,
    )


# -------------------------
# Login / Logout
# -------------------------

@router.get("/login", response_class=HTMLResponse)
def login_get(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@router.post("/login")
def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    u = db.query(Users).filter(Users.username == username).first()
    if not u or not verify_password(password, u.password_hash):
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Sai tài khoản hoặc mật khẩu"},
            status_code=401
        )
    if u.status != UserStatus.ACTIVE:
        return templates.TemplateResponse(
            "login.html",
            {"request": request, "error": "Tài khoản chưa hoạt động"},
            status_code=403
        )

    # set session (tương thích ngược)
    request.session["user_id"] = u.id
    request.session["username"] = u.username

    # Nạp role codes và ghi vào session để menu hiển thị đúng
    role_codes = _load_role_codes_for_user(db, u.id)
    _write_role_flags_to_session(request, role_codes)

    # Điều hướng về dashboard (main.py sẽ xử lý điều hướng mềm nếu cần)
    return RedirectResponse(url="/dashboard", status_code=302)


@router.get("/logout")
def logout(request: Request):
    # Xóa session và điều hướng về trang đăng nhập
    request.session.clear()
    # 307 để giữ semantics nếu logout từ POST; GET vẫn hoạt động bình thường
    return RedirectResponse(url="/login", status_code=307)


# -------------------------
# Register (nếu hệ thống dùng; giữ nguyên URL)
# -------------------------

@router.get("/register", response_class=HTMLResponse)
def register_get(request: Request, db: Session = Depends(get_db)):
    return _render_register(request, db)


@router.post("/register", response_class=HTMLResponse)
def register_post(
    request: Request,
    full_name: str = Form(...),
    username: str = Form(...),
    email: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    password: str = Form(...),
    confirm_password: str = Form(...),
    unit_id: Optional[str] = Form(None),
    position: str = Form(...),  # NHAN_VIEN | LANH_DAO | TRUONG_PHONG | PHO_PHONG | TO_TRUONG | PHO_TO
    secret_code: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    # Validate cơ bản
    if password != confirm_password:
        return _render_register(
            request, db,
            error="Mật khẩu nhập lại không khớp",
            form_data={
                "full_name": full_name, "username": username, "email": email or "", "phone": phone or "",
                "unit_id": unit_id or "", "position": position or "NHAN_VIEN", "secret_code": secret_code or "",
            },
            status_code=400,
        )
    if db.query(Users).filter(Users.username == username).first():
        return _render_register(
            request, db,
            error="Tên đăng nhập đã tồn tại",
            form_data={
                "full_name": full_name, "username": username, "email": email or "", "phone": phone or "",
                "unit_id": unit_id or "", "position": position or "NHAN_VIEN", "secret_code": secret_code or "",
            },
            status_code=400,
        )

    # Xác thực thật secret_code cho các vị trí nhạy cảm
    pos = (position or "").upper()
    ok_secret, secret_error = _validate_position_secret(db, pos, unit_id, secret_code)
    if not ok_secret:
        return _render_register(
            request, db,
            error=secret_error,
            form_data={
                "full_name": full_name, "username": username, "email": email or "", "phone": phone or "",
                "unit_id": unit_id or "", "position": position or "NHAN_VIEN", "secret_code": secret_code or "",
            },
            status_code=400,
        )

    # Tạo user
    u = Users(
        full_name=full_name,
        username=username,
        email=email,
        phone=phone,
        password_hash=hash_password(password),
        status=UserStatus.ACTIVE,
    )
    db.add(u)
    db.commit()
    db.refresh(u)

    # Gán role theo vị trí (tương thích ngược)
    role_map = {
        "LANH_DAO": "ROLE_LANH_DAO",
        "TRUONG_PHONG": "ROLE_TRUONG_PHONG",
        "PHO_PHONG": "ROLE_PHO_PHONG",
        "TO_TRUONG": "ROLE_TO_TRUONG",
        "PHO_TO": "ROLE_PHO_TO",
        "NHAN_VIEN": "ROLE_NHAN_VIEN",
    }
    _assign_role_if_missing(db, u, role_map.get(pos, "ROLE_NHAN_VIEN"))

    # Gán membership đơn vị theo chuẩn dữ liệu dùng chung toàn hệ thống
    if unit_id:
        _rebuild_memberships_after_register(db, u, pos, unit_id)

    # set session sau khi đăng ký để vào thẳng hệ thống
    request.session["user_id"] = u.id
    request.session["username"] = u.username

    # Nạp role codes và ghi vào session để menu hiển thị đúng
    role_codes = _load_role_codes_for_user(db, u.id)
    _write_role_flags_to_session(request, role_codes)

    # Điều hướng về trang giao việc (giữ nguyên route)
    return RedirectResponse(url="/tasks", status_code=302)
