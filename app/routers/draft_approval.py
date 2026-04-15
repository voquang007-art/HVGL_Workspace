from __future__ import annotations

import os
import shutil
import uuid
import mimetypes
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from ..chat.realtime import manager
from ..config import settings
from ..database import Base, engine, get_db
from ..models import (
    DocumentDraftActions,
    DocumentDraftFiles,
    DocumentDrafts,
    Files,
    RoleCode,
    Roles,
    UnitStatus,
    Units,
    UserRoles,
    UserStatus,
    UserUnitMemberships,
    Users,
)
from ..security.deps import login_required

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

_ALLOWED_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".jpg", ".jpeg", ".png", ".webp", ".txt"
}
_INLINE_MIME_PREFIXES = ("image/", "text/")
_INLINE_MIME_EXACT = {
    "application/pdf",
}
_COORDINATION_ACTION = "COORDINATE"

_STATUS_LABELS = {
    "DRAFT": "Nháp",
    "RETURNED_FOR_EDIT": "Trả lại để chỉnh sửa",
    "SUBMITTED_TO_TO_MANAGER": "Chờ QL tổ xử lý",
    "SUBMITTED_TO_DEPT_MANAGER": "Chờ QL phòng xử lý",
    "SUBMITTED_TO_HDTV": "Chờ HĐTV phê duyệt",
    "IN_COORDINATION": "Đang phối hợp",
    "FINISHED": "Đã kết thúc",
}

_ACTION_LABELS = {
    "CREATE": "Tạo hồ sơ",
    "SUBMIT": "Trình dự thảo",
    "UPLOAD_REPLACEMENT": "Cập nhật tài liệu dự thảo",
    "COORDINATE": "Gửi phối hợp",
    "COORDINATE_REPLY": "Phản hồi phối hợp",
    "APPROVE_FORWARD": "Đồng ý và trình cấp trên",
    "RETURN_FOR_EDIT": "Trả lại để tự sửa",
    "RETURN_WITH_EDITED_FILE": "Trả lại kèm file đã sửa",
    "HDTV_APPROVED": "HĐTV phê duyệt nội dung",
    "FINISHED": "Kết thúc hồ sơ",
}

_FILE_ROLE_LABELS = {
    "DRAFT_UPLOAD": "Tài liệu dự thảo",
    "RETURNED_EDITED_FILE": "Tài liệu trả lại đã sửa",
}

def _ensure_tables() -> None:
    Base.metadata.create_all(
        bind=engine,
        tables=[
            DocumentDrafts.__table__,
            DocumentDraftFiles.__table__,
            DocumentDraftActions.__table__,
        ],
        checkfirst=True,
    )


def _now() -> datetime:
    return datetime.utcnow()


def _project_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _upload_root() -> str:
    path = os.path.join(_project_root(), "data", "draft_approvals")
    os.makedirs(path, exist_ok=True)
    return path


def _normalize_role_code(value: object) -> str:
    if value is None:
        return ""
    raw = getattr(value, "value", value)
    return str(raw).strip().upper()


def _load_role_codes_for_user(db: Session, user_id: str) -> Set[str]:
    rows = (
        db.query(Roles.code)
        .join(UserRoles, UserRoles.role_id == Roles.id)
        .filter(UserRoles.user_id == user_id)
        .all()
    )
    return {_normalize_role_code(code) for (code,) in rows}


def _is_admin(role_codes: Set[str]) -> bool:
    return "ROLE_ADMIN" in role_codes


def _is_board(role_codes: Set[str]) -> bool:
    return bool({"ROLE_LANH_DAO", "ROLE_ADMIN"} & role_codes)


def _is_room_manager(role_codes: Set[str]) -> bool:
    return bool({"ROLE_TRUONG_PHONG", "ROLE_PHO_PHONG"} & role_codes)


def _is_team_manager(role_codes: Set[str]) -> bool:
    return bool({"ROLE_TO_TRUONG", "ROLE_PHO_TO"} & role_codes)
    
def _is_truong_phong(role_codes: Set[str]) -> bool:
    return "ROLE_TRUONG_PHONG" in role_codes


def _is_pho_phong(role_codes: Set[str]) -> bool:
    return "ROLE_PHO_PHONG" in role_codes


def _is_to_truong(role_codes: Set[str]) -> bool:
    return "ROLE_TO_TRUONG" in role_codes


def _is_pho_to(role_codes: Set[str]) -> bool:
    return "ROLE_PHO_TO" in role_codes   


def _is_employee(role_codes: Set[str]) -> bool:
    return "ROLE_NHAN_VIEN" in role_codes


def _get_primary_membership(db: Session, user_id: str) -> Optional[UserUnitMemberships]:
    membership = (
        db.query(UserUnitMemberships)
        .filter(UserUnitMemberships.user_id == user_id)
        .order_by(UserUnitMemberships.is_primary.desc(), UserUnitMemberships.unit_id.asc())
        .first()
    )
    return membership


def _get_membership_units(db: Session, user_id: str) -> List[Units]:
    return (
        db.query(Units)
        .join(UserUnitMemberships, UserUnitMemberships.unit_id == Units.id)
        .filter(UserUnitMemberships.user_id == user_id)
        .all()
    )


def _get_accessible_unit_ids(db: Session, user: Users, role_codes: Set[str]) -> Set[str]:
    member_units = _get_membership_units(db, user.id)
    member_ids = {u.id for u in member_units}
    if _is_board(role_codes):
        return {row[0] for row in db.query(Units.id).all()}
    if _is_room_manager(role_codes):
        child_ids = {row[0] for row in db.query(Units.id).filter(Units.parent_id.in_(list(member_ids))).all()} if member_ids else set()
        return member_ids | child_ids
    if _is_team_manager(role_codes):
        return member_ids
    return member_ids


def _get_unit(db: Session, unit_id: Optional[str]) -> Optional[Units]:
    if not unit_id:
        return None
    return db.get(Units, unit_id)


def _unit_label(unit: Optional[Units]) -> str:
    if not unit:
        return ""
    return getattr(unit, "ten_don_vi", None) or unit.id


def _status_label(value: Optional[str]) -> str:
    return _STATUS_LABELS.get((value or '').strip(), value or '—')


def _action_label(value: Optional[str]) -> str:
    return _ACTION_LABELS.get((value or '').strip(), value or '—')


def _file_role_label(value: Optional[str]) -> str:
    return _FILE_ROLE_LABELS.get((value or '').strip(), value or 'Tài liệu')


async def _notify_draft_users(user_ids: Iterable[str], payload: Dict[str, Any]) -> None:
    """
    Realtime cho module draft approval.
    Dùng await trực tiếp, tránh lặp lại lỗi from_thread.run như task/inbox trước đó.
    """
    clean_ids: List[str] = []
    for raw_user_id in user_ids:
        uid = str(raw_user_id or "").strip()
        if uid and uid not in clean_ids:
            clean_ids.append(uid)

    if not clean_ids:
        return

    await manager.notify_users_json(clean_ids, payload)


def _user_label(user: Optional[Users]) -> str:
    if not user:
        return ""
    return user.full_name or user.username or user.id

def _safe_filename(filename: str) -> str:
    return Path(filename or "file").name.replace("..", "_")


def _is_allowed_file(filename: str) -> bool:
    return Path(filename or "").suffix.lower() in _ALLOWED_EXTENSIONS


def _save_upload(upload: UploadFile, draft_id: str) -> Tuple[str, int, str]:
    original_name = _safe_filename(upload.filename or "tep_dinh_kem")
    ext = Path(original_name).suffix.lower()
    if ext not in _ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Định dạng tệp không được hỗ trợ.")
    folder = os.path.join(_upload_root(), draft_id)
    os.makedirs(folder, exist_ok=True)
    stored_name = f"{datetime.utcnow().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex}{ext}"
    dest = os.path.join(folder, stored_name)
    with open(dest, "wb") as fh:
        shutil.copyfileobj(upload.file, fh)
    size = os.path.getsize(dest)
    mime_type = upload.content_type or mimetypes.guess_type(original_name)[0] or "application/octet-stream"
    return dest, size, mime_type


def _deactivate_active_files(db: Session, draft_id: str) -> None:
    rows = (
        db.query(DocumentDraftFiles)
        .filter(DocumentDraftFiles.draft_id == draft_id, DocumentDraftFiles.is_deleted.is_(False), DocumentDraftFiles.is_active.is_(True))
        .all()
    )
    for row in rows:
        row.is_active = False
        db.add(row)


def _add_file_record(
    db: Session,
    draft: DocumentDrafts,
    upload: UploadFile,
    uploaded_by: str,
    file_role: str,
    activate: bool = True,
) -> DocumentDraftFiles:
    if activate:
        _deactivate_active_files(db, draft.id)
    path, size, mime_type = _save_upload(upload, draft.id)
    rec = DocumentDraftFiles(
        draft_id=draft.id,
        file_name=_safe_filename(upload.filename or "tep_dinh_kem"),
        file_path=path,
        mime_type=mime_type,
        size_bytes=size,
        file_role=file_role,
        uploaded_by=uploaded_by,
        is_active=activate,
        is_deleted=False,
    )
    db.add(rec)
    db.flush()
    return rec


def _log_action(
    db: Session,
    draft: DocumentDrafts,
    action_type: str,
    from_user_id: Optional[str] = None,
    to_user_id: Optional[str] = None,
    from_unit_id: Optional[str] = None,
    to_unit_id: Optional[str] = None,
    comment: str = "",
    linked_file_id: Optional[str] = None,
    is_pending: bool = False,
    response_text: Optional[str] = None,
    responded_at: Optional[datetime] = None,
) -> DocumentDraftActions:
    action = DocumentDraftActions(
        draft_id=draft.id,
        action_type=action_type,
        from_user_id=from_user_id,
        to_user_id=to_user_id,
        from_unit_id=from_unit_id,
        to_unit_id=to_unit_id,
        comment=(comment or "").strip(),
        linked_file_id=linked_file_id,
        is_pending=is_pending,
        response_text=response_text,
        responded_at=responded_at,
    )
    db.add(action)
    db.flush()
    return action


def _active_file(db: Session, draft_id: str) -> Optional[DocumentDraftFiles]:
    return (
        db.query(DocumentDraftFiles)
        .filter(
            DocumentDraftFiles.draft_id == draft_id,
            DocumentDraftFiles.is_deleted.is_(False),
            DocumentDraftFiles.is_active.is_(True),
        )
        .order_by(DocumentDraftFiles.uploaded_at.desc())
        .first()
    )


def _find_team_manager(db: Session, team_unit_id: str) -> Optional[Users]:
    rows = (
        db.query(Users)
        .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
        .join(UserRoles, UserRoles.user_id == Users.id)
        .join(Roles, Roles.id == UserRoles.role_id)
        .filter(
            Users.status == UserStatus.ACTIVE,
            UserUnitMemberships.unit_id == team_unit_id,
            Roles.code.in_([RoleCode.ROLE_TO_TRUONG, RoleCode.ROLE_PHO_TO]),
        )
        .order_by(Users.full_name.asc(), Users.username.asc())
        .all()
    )
    return rows[0] if rows else None


def _find_room_manager(db: Session, room_unit_id: str) -> Optional[Users]:
    rows = (
        db.query(Users)
        .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
        .join(UserRoles, UserRoles.user_id == Users.id)
        .join(Roles, Roles.id == UserRoles.role_id)
        .filter(
            Users.status == UserStatus.ACTIVE,
            UserUnitMemberships.unit_id == room_unit_id,
            Roles.code.in_([RoleCode.ROLE_TRUONG_PHONG, RoleCode.ROLE_PHO_PHONG]),
        )
        .order_by(Users.full_name.asc(), Users.username.asc())
        .all()
    )
    return rows[0] if rows else None


def _find_board_user(db: Session) -> Optional[Users]:
    rows = (
        db.query(Users)
        .join(UserRoles, UserRoles.user_id == Users.id)
        .join(Roles, Roles.id == UserRoles.role_id)
        .filter(
            Users.status == UserStatus.ACTIVE,
            Roles.code.in_([RoleCode.ROLE_LANH_DAO, RoleCode.ROLE_ADMIN]),
        )
        .order_by(Users.full_name.asc(), Users.username.asc())
        .all()
    )
    return rows[0] if rows else None


def _find_submit_target(db: Session, user: Users, role_codes: Set[str], primary_unit: Optional[Units]) -> Tuple[Optional[Users], Optional[Units], str]:
    if _is_team_manager(role_codes):
        if not primary_unit or not primary_unit.parent_id:
            return None, None, "Không xác định được phòng cha của tổ để trình tiếp."
        room_unit = db.get(Units, primary_unit.parent_id)
        target_user = _find_room_manager(db, room_unit.id) if room_unit else None
        if not target_user:
            return None, None, "Không tìm thấy QL phòng để trình duyệt."
        return target_user, room_unit, "SUBMITTED_TO_DEPT_MANAGER"

    if _is_room_manager(role_codes):
        target_user = _find_board_user(db)
        if not target_user:
            return None, None, "Không tìm thấy HĐTV để trình duyệt."
        target_membership = _get_primary_membership(db, target_user.id)
        target_unit = db.get(Units, target_membership.unit_id) if target_membership and target_membership.unit_id else None
        return target_user, target_unit, "SUBMITTED_TO_HDTV"

    if primary_unit and getattr(primary_unit, "cap_do", None) == 3:
        target_user = _find_team_manager(db, primary_unit.id)
        if not target_user:
            return None, None, "Không tìm thấy QL tổ để trình duyệt."
        return target_user, primary_unit, "SUBMITTED_TO_TO_MANAGER"

    if primary_unit and getattr(primary_unit, "cap_do", None) == 2:
        target_user = _find_room_manager(db, primary_unit.id)
        if not target_user:
            return None, None, "Không tìm thấy QL phòng để trình duyệt."
        return target_user, primary_unit, "SUBMITTED_TO_DEPT_MANAGER"

    return None, None, "Không xác định được tuyến trình phù hợp cho tài khoản này."

def _get_submit_candidates(
    db: Session,
    user: Users,
    role_codes: Set[str],
    primary_unit: Optional[Units],
) -> List[Dict[str, Any]]:
    """
    Danh sách người nhận hợp lệ cho dropdown Trình duyệt / Đồng ý và trình cấp trên.
    Trả về list[{"user": Users, "unit": Units|None, "next_status": str, "display_label": str}]
    """
    candidates: List[Dict[str, Any]] = []

    def _append_unique(target_user: Optional[Users], target_unit: Optional[Units], next_status: str) -> None:
        if not target_user or not next_status:
            return
        key = str(target_user.id)
        if any(str(item["user"].id) == key for item in candidates):
            return

        label_parts = [target_user.full_name or target_user.username or str(target_user.id)]

        target_role_codes = _load_role_codes_for_user(db, target_user.id)
        if _is_board(target_role_codes):
            label_parts.append("HĐTV")
        elif _is_truong_phong(target_role_codes):
            label_parts.append("Trưởng phòng")
        elif _is_pho_phong(target_role_codes):
            label_parts.append("Phó phòng")
        elif _is_to_truong(target_role_codes):
            label_parts.append("Tổ trưởng")
        elif _is_pho_to(target_role_codes):
            label_parts.append("Tổ phó")
        elif _is_employee(target_role_codes):
            label_parts.append("Nhân viên")

        if target_unit:
            label_parts.append(_unit_label(target_unit))

        candidates.append({
            "user": target_user,
            "unit": target_unit,
            "next_status": next_status,
            "display_label": " - ".join([x for x in label_parts if x]),
        })

    # QL tổ -> QL phòng của phòng cha
    if _is_team_manager(role_codes):
        if primary_unit and primary_unit.parent_id:
            room_unit = db.get(Units, primary_unit.parent_id)
            rows = (
                db.query(Users)
                .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
                .join(UserRoles, UserRoles.user_id == Users.id)
                .join(Roles, Roles.id == UserRoles.role_id)
                .filter(
                    Users.status == UserStatus.ACTIVE,
                    UserUnitMemberships.unit_id == room_unit.id,
                    Roles.code.in_([RoleCode.ROLE_TRUONG_PHONG, RoleCode.ROLE_PHO_PHONG]),
                )
                .order_by(Users.full_name.asc(), Users.username.asc())
                .all()
            ) if room_unit else []
            for item in rows:
                _append_unique(item, room_unit, "SUBMITTED_TO_DEPT_MANAGER")

    # QL phòng -> HĐTV
    elif _is_room_manager(role_codes):
        rows = (
            db.query(Users)
            .join(UserRoles, UserRoles.user_id == Users.id)
            .join(Roles, Roles.id == UserRoles.role_id)
            .filter(
                Users.status == UserStatus.ACTIVE,
                Roles.code.in_([RoleCode.ROLE_LANH_DAO, RoleCode.ROLE_ADMIN]),
            )
            .order_by(Users.full_name.asc(), Users.username.asc())
            .all()
        )
        for item in rows:
            target_membership = _get_primary_membership(db, item.id)
            target_unit = db.get(Units, target_membership.unit_id) if target_membership and target_membership.unit_id else None
            _append_unique(item, target_unit, "SUBMITTED_TO_HDTV")

    # Nhân viên thuộc tổ -> QL tổ
    elif primary_unit and getattr(primary_unit, "cap_do", None) == 3:
        rows = (
            db.query(Users)
            .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
            .join(UserRoles, UserRoles.user_id == Users.id)
            .join(Roles, Roles.id == UserRoles.role_id)
            .filter(
                Users.status == UserStatus.ACTIVE,
                UserUnitMemberships.unit_id == primary_unit.id,
                Roles.code.in_([RoleCode.ROLE_TO_TRUONG, RoleCode.ROLE_PHO_TO]),
            )
            .order_by(Users.full_name.asc(), Users.username.asc())
            .all()
        )
        for item in rows:
            _append_unique(item, primary_unit, "SUBMITTED_TO_TO_MANAGER")

    # Nhân viên thuộc phòng (không thuộc tổ) -> QL phòng
    elif primary_unit and getattr(primary_unit, "cap_do", None) == 2:
        rows = (
            db.query(Users)
            .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
            .join(UserRoles, UserRoles.user_id == Users.id)
            .join(Roles, Roles.id == UserRoles.role_id)
            .filter(
                Users.status == UserStatus.ACTIVE,
                UserUnitMemberships.unit_id == primary_unit.id,
                Roles.code.in_([RoleCode.ROLE_TRUONG_PHONG, RoleCode.ROLE_PHO_PHONG]),
            )
            .order_by(Users.full_name.asc(), Users.username.asc())
            .all()
        )
        for item in rows:
            _append_unique(item, primary_unit, "SUBMITTED_TO_DEPT_MANAGER")

    return candidates
    
def _get_coordination_candidates(db: Session, user: Users, role_codes: Set[str], primary_unit: Optional[Units]) -> List[Users]:
    """
    Phối hợp:
    1) Nhân viên trong tổ -> các nhân viên khác trong cùng tổ
    2) Nhân viên thuộc phòng (không thuộc tổ) -> các nhân viên khác cùng phòng
    3) Tổ trưởng/Tổ phó -> Tổ trưởng/Tổ phó các tổ khác cùng phòng
    4) Trưởng phòng/Phó phòng -> Trưởng phòng/Phó phòng các phòng khác
    """
    if not primary_unit:
        return []

    candidates: List[Users] = []

    # 1) Nhân viên thuộc TỔ -> nhân viên khác trong cùng TỔ
    if _is_employee(role_codes) and getattr(primary_unit, "cap_do", None) == 3:
        candidates = (
            db.query(Users)
            .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
            .join(UserRoles, UserRoles.user_id == Users.id)
            .join(Roles, Roles.id == UserRoles.role_id)
            .filter(
                Users.status == UserStatus.ACTIVE,
                UserUnitMemberships.unit_id == primary_unit.id,
                UserUnitMemberships.is_primary.is_(True),
                Roles.code == RoleCode.ROLE_NHAN_VIEN,
                Users.id != user.id,
            )
            .order_by(Users.full_name.asc(), Users.username.asc())
            .all()
        )

    # 2) Nhân viên thuộc PHÒNG (không thuộc tổ) -> nhân viên khác cùng PHÒNG
    elif _is_employee(role_codes) and getattr(primary_unit, "cap_do", None) == 2:
        candidates = (
            db.query(Users)
            .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
            .join(UserRoles, UserRoles.user_id == Users.id)
            .join(Roles, Roles.id == UserRoles.role_id)
            .join(Units, Units.id == UserUnitMemberships.unit_id)
            .filter(
                Users.status == UserStatus.ACTIVE,
                UserUnitMemberships.unit_id == primary_unit.id,
                UserUnitMemberships.is_primary.is_(True),
                Units.cap_do == 2,
                Roles.code == RoleCode.ROLE_NHAN_VIEN,
                Users.id != user.id,
            )
            .order_by(Users.full_name.asc(), Users.username.asc())
            .all()
        )

    # 3) Tổ trưởng/Tổ phó -> Tổ trưởng/Tổ phó các tổ khác cùng PHÒNG
    elif _is_team_manager(role_codes):
        room_id = primary_unit.parent_id
        if not room_id:
            return []
        team_ids = [
            row[0]
            for row in db.query(Units.id)
            .filter(
                Units.parent_id == room_id,
                Units.id != primary_unit.id,
                Units.trang_thai == UnitStatus.ACTIVE,
            )
            .all()
        ]
        if not team_ids:
            return []
        candidates = (
            db.query(Users)
            .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
            .join(UserRoles, UserRoles.user_id == Users.id)
            .join(Roles, Roles.id == UserRoles.role_id)
            .filter(
                Users.status == UserStatus.ACTIVE,
                UserUnitMemberships.unit_id.in_(team_ids),
                UserUnitMemberships.is_primary.is_(True),
                Roles.code.in_([RoleCode.ROLE_TO_TRUONG, RoleCode.ROLE_PHO_TO]),
                Users.id != user.id,
            )
            .order_by(Users.full_name.asc(), Users.username.asc())
            .all()
        )

    # 4) Trưởng phòng/Phó phòng -> Trưởng phòng/Phó phòng phòng khác
    elif _is_room_manager(role_codes):
        room_ids = [
            row[0]
            for row in db.query(Units.id)
            .filter(
                Units.cap_do == 2,
                Units.id != primary_unit.id,
                Units.trang_thai == UnitStatus.ACTIVE,
            )
            .all()
        ]
        if not room_ids:
            return []
        candidates = (
            db.query(Users)
            .join(UserUnitMemberships, UserUnitMemberships.user_id == Users.id)
            .join(UserRoles, UserRoles.user_id == Users.id)
            .join(Roles, Roles.id == UserRoles.role_id)
            .filter(
                Users.status == UserStatus.ACTIVE,
                UserUnitMemberships.unit_id.in_(room_ids),
                UserUnitMemberships.is_primary.is_(True),
                Roles.code.in_([RoleCode.ROLE_TRUONG_PHONG, RoleCode.ROLE_PHO_PHONG]),
                Users.id != user.id,
            )
            .order_by(Users.full_name.asc(), Users.username.asc())
            .all()
        )

    unique: Dict[str, Users] = {}
    for item in candidates:
        unique[item.id] = item
    return list(unique.values())


def _get_pending_coordination_for_user(db: Session, draft_id: str, user_id: str) -> List[DocumentDraftActions]:
    return (
        db.query(DocumentDraftActions)
        .filter(
            DocumentDraftActions.draft_id == draft_id,
            DocumentDraftActions.action_type == _COORDINATION_ACTION,
            DocumentDraftActions.to_user_id == user_id,
            DocumentDraftActions.is_pending.is_(True),
        )
        .order_by(DocumentDraftActions.created_at.asc())
        .all()
    )


def _can_view_draft(db: Session, draft: DocumentDrafts, user: Users, role_codes: Set[str]) -> bool:
    if _is_board(role_codes):
        return True
    if draft.created_by == user.id or draft.current_handler_user_id == user.id:
        return True
    if _get_pending_coordination_for_user(db, draft.id, user.id):
        return True
    accessible_ids = _get_accessible_unit_ids(db, user, role_codes)
    return bool({draft.created_unit_id, draft.current_handler_unit_id} & accessible_ids)


def _can_edit_draft(draft: DocumentDrafts, user: Users) -> bool:
    return draft.created_by == user.id and draft.current_handler_user_id == user.id and draft.current_status in {"DRAFT", "RETURNED_FOR_EDIT"}


def _can_approve_forward(draft: DocumentDrafts, user: Users) -> bool:
    return draft.current_handler_user_id == user.id and draft.current_status in {
        "SUBMITTED_TO_TO_MANAGER",
        "SUBMITTED_TO_DEPT_MANAGER",
        "SUBMITTED_TO_HDTV",
        "IN_COORDINATION",
    }

def _can_finish_draft(draft: DocumentDrafts, user: Users, role_codes: Set[str]) -> bool:
    """
    Quyền kết thúc phê duyệt hoàn thành:
    - Luồng 2.2: QL tổ đang giữ hồ sơ được kết thúc
    - Luồng 2.3: QL phòng đang giữ hồ sơ được kết thúc
    - Luồng 2.1: HĐTV đang giữ hồ sơ được kết thúc
    - Luồng phối hợp: người tạo luồng phối hợp được kết thúc khi hồ sơ đang IN_COORDINATION
    """
    if draft.current_status == "IN_COORDINATION" and draft.created_by == user.id and draft.current_handler_user_id == user.id:
        return True

    if draft.current_handler_user_id != user.id:
        return False

    if _is_board(role_codes) and draft.current_status == "SUBMITTED_TO_HDTV":
        return True

    if _is_team_manager(role_codes) and draft.current_status == "SUBMITTED_TO_TO_MANAGER":
        return True

    if _is_room_manager(role_codes) and draft.current_status == "SUBMITTED_TO_DEPT_MANAGER":
        return True

    return False
    
def _build_draft_row(db: Session, draft: DocumentDrafts) -> Dict[str, object]:
    active_file = _active_file(db, draft.id)
    creator = db.get(Users, draft.created_by) if draft.created_by else None
    handler = db.get(Users, draft.current_handler_user_id) if draft.current_handler_user_id else None
    created_unit = db.get(Units, draft.created_unit_id) if draft.created_unit_id else None
    pending_coord_count = (
        db.query(DocumentDraftActions)
        .filter(
            DocumentDraftActions.draft_id == draft.id,
            DocumentDraftActions.action_type == _COORDINATION_ACTION,
            DocumentDraftActions.is_pending.is_(True),
        )
        .count()
    )
    return {
        "obj": draft,
        "id": draft.id,
        "title": draft.title,
        "document_type": draft.document_type,
        "creator_name": _user_label(creator),
        "created_unit_name": _unit_label(created_unit),
        "handler_name": _user_label(handler),
        "status": draft.current_status,
        "status_label": _status_label(draft.current_status),
        "active_file": active_file,
        "pending_coord_count": pending_coord_count,
    }


def _load_visible_drafts(db: Session, user: Users, role_codes: Set[str], only_mode: str = "") -> List[Dict[str, object]]:
    rows = db.query(DocumentDrafts).filter(DocumentDrafts.is_deleted.is_(False)).order_by(DocumentDrafts.updated_at.desc()).all()
    result: List[Dict[str, object]] = []
    for draft in rows:
        if not _can_view_draft(db, draft, user, role_codes):
            continue
        if only_mode == "mine" and draft.created_by != user.id:
            continue
        if only_mode == "pending" and draft.current_handler_user_id != user.id and not _get_pending_coordination_for_user(db, draft.id, user.id):
            continue
        if only_mode == "finished" and draft.current_status != "FINISHED":
            continue
        if only_mode not in {"", "mine", "pending", "finished"} and draft.current_status != only_mode:
            continue
        result.append(_build_draft_row(db, draft))
    return result


def _view_media_type(file_rec: DocumentDraftFiles) -> str:
    return file_rec.mime_type or mimetypes.guess_type(file_rec.file_name or "")[0] or "application/octet-stream"


def _ensure_draft_access(db: Session, draft_id: str, user: Users, role_codes: Set[str]) -> DocumentDrafts:
    draft = db.get(DocumentDrafts, draft_id)
    if not draft or draft.is_deleted:
        raise HTTPException(status_code=404, detail="Không tìm thấy hồ sơ dự thảo.")
    if not _can_view_draft(db, draft, user, role_codes):
        raise HTTPException(status_code=403, detail="Bạn không có quyền truy cập hồ sơ này.")
    return draft


def _load_status_options() -> List[Tuple[str, str]]:
    return [
        ("", "Tất cả"),
        ("mine", "Do tôi tạo"),
        ("pending", "Chờ tôi xử lý"),
        ("finished", "Đã kết thúc"),
        ("DRAFT", "Nháp"),
        ("RETURNED_FOR_EDIT", "Bị trả lại"),
        ("SUBMITTED_TO_TO_MANAGER", "Chờ QL tổ"),
        ("SUBMITTED_TO_DEPT_MANAGER", "Chờ QL phòng"),
        ("SUBMITTED_TO_HDTV", "Chờ HĐTV"),
        ("IN_COORDINATION", "Đang phối hợp"),
        ("FINISHED", "Kết thúc"),
    ]


@router.get("", response_class=HTMLResponse)
def draft_approval_index(
    request: Request,
    selected_id: str = "",
    status: str = "",
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    primary_membership = _get_primary_membership(db, user.id)
    primary_unit = db.get(Units, primary_membership.unit_id) if primary_membership and primary_membership.unit_id else None

    drafts = _load_visible_drafts(db, user, role_codes, status)
    selected_draft = None
    if selected_id:
        selected_draft = _ensure_draft_access(db, selected_id, user, role_codes)
    elif drafts:
        selected_draft = drafts[0]["obj"]

    detail = None
    if selected_draft:
        active_file = _active_file(db, selected_draft.id)
        files = (
            db.query(DocumentDraftFiles)
            .filter(DocumentDraftFiles.draft_id == selected_draft.id, DocumentDraftFiles.is_deleted.is_(False))
            .order_by(DocumentDraftFiles.uploaded_at.desc())
            .all()
        )
        actions = (
            db.query(DocumentDraftActions)
            .filter(DocumentDraftActions.draft_id == selected_draft.id)
            .order_by(DocumentDraftActions.created_at.asc())
            .all()
        )
        pending_coord = _get_pending_coordination_for_user(db, selected_draft.id, user.id)
        coord_candidates = _get_coordination_candidates(db, user, role_codes, primary_unit) if selected_draft.current_handler_user_id == user.id else []
        submit_candidates = _get_submit_candidates(db, user, role_codes, primary_unit) if selected_draft.current_handler_user_id == user.id else []
        for file_row in files:
            setattr(file_row, "file_role_label", _file_role_label(getattr(file_row, "file_role", None)))
        for action_row in actions:
            setattr(action_row, "action_label", _action_label(getattr(action_row, "action_type", None)))
        detail = {
            "draft": selected_draft,
            "active_file": active_file,
            "files": files,
            "actions": actions,
            "status_label": _status_label(selected_draft.current_status),
            "pending_coord": pending_coord,
            "coord_candidates": [] if _is_admin(role_codes) else coord_candidates,
            "submit_candidates": [] if _is_admin(role_codes) else submit_candidates,
            "can_edit": _can_edit_draft(selected_draft, user),
            "can_approve_forward": _can_approve_forward(selected_draft, user),
            "can_finish": _can_finish_draft(selected_draft, user, role_codes),
            "is_hdtv_handler": selected_draft.current_handler_user_id == user.id and _is_board(role_codes),
        }

    return templates.TemplateResponse(
        "draft_approval.html",
        {
            "request": request,
            "app_name": getattr(settings, "APP_NAME", "HVGL_Workspace"),
            "company_name": getattr(settings, "COMPANY_NAME", ""),
            "draft_rows": drafts,
            "selected_detail": detail,
            "status_options": _load_status_options(),
            "selected_status": status,
            "selected_id": selected_draft.id if selected_draft else "",
            "me": user,
            "me_role_codes": role_codes,
            "primary_unit": primary_unit,
        },
    )


@router.post("/create")
async def create_draft(
    request: Request,
    title: str = Form(...),
    document_type: str = Form("Dự thảo văn bản"),
    summary: str = Form(""),
    upfile: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    primary_membership = _get_primary_membership(db, user.id)
    if not primary_membership or not primary_membership.unit_id:
        return RedirectResponse(url="/draft-approvals?error=Tài khoản chưa được gán đơn vị chính.", status_code=302)

    primary_unit = db.get(Units, primary_membership.unit_id)
    if not upfile or not upfile.filename or not _is_allowed_file(upfile.filename):
        return RedirectResponse(url="/draft-approvals?error=Chưa chọn đúng định dạng tài liệu.", status_code=302)

    draft = DocumentDrafts(
        title=(title or "").strip(),
        document_type=(document_type or "Dự thảo văn bản").strip(),
        summary=(summary or "").strip(),
        created_by=user.id,
        created_unit_id=primary_unit.id if primary_unit else None,
        current_status="DRAFT",
        current_handler_user_id=user.id,
        current_handler_unit_id=primary_unit.id if primary_unit else None,
        current_role_code="CREATOR",
        last_submitter_id=user.id,
    )
    db.add(draft)
    db.flush()
    file_rec = _add_file_record(db, draft, upfile, user.id, "DRAFT_UPLOAD", activate=True)
    _log_action(
        db,
        draft,
        action_type="CREATE",
        from_user_id=user.id,
        to_user_id=user.id,
        from_unit_id=primary_unit.id if primary_unit else None,
        to_unit_id=primary_unit.id if primary_unit else None,
        comment="Tạo hồ sơ dự thảo.",
        linked_file_id=file_rec.id,
    )
    db.commit()

    try:
        payload = {
            "module": "draft",
            "type": "draft_created",
            "draft_id": str(draft.id),
            "from_user_id": str(user.id),
            "to_user_id": str(user.id),
            "timestamp": datetime.utcnow().isoformat(),
        }
        await _notify_draft_users([str(user.id)], payload)
    except Exception:
        pass

    return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&msg=Tạo hồ sơ dự thảo thành công.", status_code=302)


@router.post("/{draft_id}/upload")
async def upload_replacement_file(
    draft_id: str,
    request: Request,
    upfile: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    draft = _ensure_draft_access(db, draft_id, user, role_codes)
    if not _can_edit_draft(draft, user):
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Bạn không có quyền upload thay thế ở bước hiện tại.", status_code=302)
    if not upfile or not upfile.filename or not _is_allowed_file(upfile.filename):
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Định dạng tài liệu không được hỗ trợ.", status_code=302)

    rec = _add_file_record(db, draft, upfile, user.id, "DRAFT_UPLOAD", activate=True)
    draft.updated_at = _now()
    _log_action(db, draft, "UPLOAD_REPLACEMENT", from_user_id=user.id, to_user_id=user.id, comment="Cập nhật tài liệu dự thảo.", linked_file_id=rec.id)
    db.commit()
    return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&msg=Upload tài liệu thành công.", status_code=302)


@router.post("/{draft_id}/submit")
async def submit_draft(
    draft_id: str,
    request: Request,
    recipient_id: str = Form(...),
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    draft = _ensure_draft_access(db, draft_id, user, role_codes)
    if draft.current_handler_user_id != user.id:
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Hồ sơ này không nằm ở bước xử lý của bạn.", status_code=302)

    primary_membership = _get_primary_membership(db, user.id)
    primary_unit = db.get(Units, primary_membership.unit_id) if primary_membership and primary_membership.unit_id else None

    submit_candidates = _get_submit_candidates(db, user, role_codes, primary_unit)
    candidate_map = {str(item["user"].id): item for item in submit_candidates if item.get("user")}
    chosen = candidate_map.get(str(recipient_id or "").strip())

    if not chosen:
        return RedirectResponse(
            url=f"/draft-approvals?selected_id={draft.id}&error=Người nhận trình duyệt không hợp lệ.",
            status_code=302,
        )

    target_user = chosen["user"]
    target_unit = chosen["unit"]
    next_status = chosen["next_status"]

    draft.current_status = next_status
    draft.current_handler_user_id = target_user.id
    draft.current_handler_unit_id = target_unit.id if target_unit else None
    draft.current_role_code = ",".join(sorted(_load_role_codes_for_user(db, target_user.id)))
    draft.last_submitter_id = user.id
    draft.last_submitted_at = _now()
    draft.updated_at = _now()
    _log_action(
        db,
        draft,
        action_type="SUBMIT",
        from_user_id=user.id,
        to_user_id=target_user.id,
        from_unit_id=primary_unit.id if primary_unit else None,
        to_unit_id=target_unit.id if target_unit else None,
        comment=(comment or "").strip() or "Trình dự thảo lên cấp phê duyệt tiếp theo.",
        linked_file_id=_active_file(db, draft.id).id if _active_file(db, draft.id) else None,
    )
    db.commit()

    try:
        payload = {
            "module": "draft",
            "type": "draft_submitted",
            "draft_id": str(draft.id),
            "from_user_id": str(user.id),
            "to_user_id": str(target_user.id),
            "timestamp": datetime.utcnow().isoformat(),
        }
        await _notify_draft_users(
            [str(target_user.id), str(user.id)],
            payload,
        )
    except Exception:
        pass

    return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&msg=Trình dự thảo thành công.", status_code=302)


@router.post("/{draft_id}/approve")
async def approve_forward(
    draft_id: str,
    request: Request,
    recipient_id: str = Form(""),
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    draft = _ensure_draft_access(db, draft_id, user, role_codes)
    if not _can_approve_forward(draft, user):
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Bạn không có quyền phê duyệt hồ sơ này.", status_code=302)

    active_file = _active_file(db, draft.id)
    primary_membership = _get_primary_membership(db, user.id)
    primary_unit = db.get(Units, primary_membership.unit_id) if primary_membership and primary_membership.unit_id else None

    if _is_board(role_codes):
        draft.current_status = "FINISHED"
        draft.current_handler_user_id = draft.last_submitter_id
        draft.current_handler_unit_id = draft.created_unit_id
        draft.current_role_code = "FINISHED"
        draft.finished_at = _now()
        draft.updated_at = _now()
        _log_action(
            db,
            draft,
            action_type="HDTV_APPROVED",
            from_user_id=user.id,
            to_user_id=draft.last_submitter_id,
            from_unit_id=primary_unit.id if primary_unit else None,
            to_unit_id=draft.current_handler_unit_id,
            comment=(comment or "").strip() or "HĐTV phê duyệt nội dung văn bản. Hồ sơ tại tab này kết thúc.",
            linked_file_id=active_file.id if active_file else None,
        )
    else:
        submit_candidates = _get_submit_candidates(db, user, role_codes, primary_unit)
        candidate_map = {str(item["user"].id): item for item in submit_candidates if item.get("user")}
        chosen = candidate_map.get(str(recipient_id or "").strip())

        if not chosen:
            return RedirectResponse(
                url=f"/draft-approvals?selected_id={draft.id}&error=Người nhận trình duyệt không hợp lệ.",
                status_code=302,
            )

        target_user = chosen["user"]
        target_unit = chosen["unit"]
        next_status = chosen["next_status"]
        draft.current_status = next_status
        draft.current_handler_user_id = target_user.id
        draft.current_handler_unit_id = target_unit.id if target_unit else None
        draft.current_role_code = ",".join(sorted(_load_role_codes_for_user(db, target_user.id)))
        draft.last_submitter_id = user.id
        draft.last_submitted_at = _now()
        draft.updated_at = _now()
        _log_action(
            db,
            draft,
            action_type="APPROVE_FORWARD",
            from_user_id=user.id,
            to_user_id=target_user.id,
            from_unit_id=primary_unit.id if primary_unit else None,
            to_unit_id=target_unit.id if target_unit else None,
            comment=(comment or "").strip() or "Đồng ý nội dung và trình cấp trên tiếp theo.",
            linked_file_id=active_file.id if active_file else None,
        )
    db.commit()

    try:
        if _is_board(role_codes):
            payload = {
                "module": "draft",
                "type": "draft_approved",
                "draft_id": str(draft.id),
                "from_user_id": str(user.id),
                "to_user_id": str(draft.last_submitter_id or ""),
                "timestamp": datetime.utcnow().isoformat(),
            }
            await _notify_draft_users(
                [str(draft.last_submitter_id or ""), str(user.id)],
                payload,
            )
        else:
            payload = {
                "module": "draft",
                "type": "draft_submitted",
                "draft_id": str(draft.id),
                "from_user_id": str(user.id),
                "to_user_id": str(target_user.id),
                "timestamp": datetime.utcnow().isoformat(),
            }
            await _notify_draft_users(
                [str(target_user.id), str(user.id)],
                payload,
            )
    except Exception:
        pass

    return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&msg=Xử lý phê duyệt thành công.", status_code=302)

@router.post("/{draft_id}/finish")
async def finish_draft(
    draft_id: str,
    request: Request,
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    draft = _ensure_draft_access(db, draft_id, user, role_codes)

    if not _can_finish_draft(draft, user, role_codes):
        return RedirectResponse(
            url=f"/draft-approvals?selected_id={draft.id}&error=Bạn không có quyền kết thúc hồ sơ này.",
            status_code=302,
        )

    primary_membership = _get_primary_membership(db, user.id)
    primary_unit = db.get(Units, primary_membership.unit_id) if primary_membership and primary_membership.unit_id else None
    active_file = _active_file(db, draft.id)

    draft.current_status = "FINISHED"
    draft.current_handler_user_id = draft.created_by
    draft.current_handler_unit_id = draft.created_unit_id
    draft.current_role_code = "FINISHED"
    draft.finished_at = _now()
    draft.updated_at = _now()

    _log_action(
        db,
        draft,
        action_type="FINISHED",
        from_user_id=user.id,
        to_user_id=draft.created_by,
        from_unit_id=primary_unit.id if primary_unit else None,
        to_unit_id=draft.created_unit_id,
        comment=(comment or "").strip() or "Kết thúc phê duyệt hoàn thành hồ sơ.",
        linked_file_id=active_file.id if active_file else None,
    )

    db.commit()

    try:
        payload = {
            "module": "draft",
            "type": "draft_approved",
            "draft_id": str(draft.id),
            "from_user_id": str(user.id),
            "to_user_id": str(draft.created_by or ""),
            "timestamp": datetime.utcnow().isoformat(),
        }
        await _notify_draft_users(
            [str(draft.created_by or ""), str(user.id)],
            payload,
        )
    except Exception:
        pass

    return RedirectResponse(
        url=f"/draft-approvals?selected_id={draft.id}&msg=Đã kết thúc phê duyệt hoàn thành.",
        status_code=302,
    )
    
@router.post("/{draft_id}/return")
async def return_for_edit(
    draft_id: str,
    request: Request,
    comment: str = Form(...),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    draft = _ensure_draft_access(db, draft_id, user, role_codes)
    if draft.current_handler_user_id != user.id:
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Bạn không phải người đang xử lý hồ sơ.", status_code=302)
    if not (comment or "").strip():
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Phải nhập ý kiến sửa đổi, bổ sung khi trả lại.", status_code=302)

    primary_membership = _get_primary_membership(db, user.id)
    primary_unit = db.get(Units, primary_membership.unit_id) if primary_membership and primary_membership.unit_id else None
    return_user_id = draft.last_submitter_id or draft.created_by
    return_membership = _get_primary_membership(db, return_user_id) if return_user_id else None
    draft.current_status = "RETURNED_FOR_EDIT"
    draft.current_handler_user_id = return_user_id
    draft.current_handler_unit_id = return_membership.unit_id if return_membership else draft.created_unit_id
    draft.current_role_code = "RETURNED"
    draft.updated_at = _now()
    _log_action(
        db,
        draft,
        action_type="RETURN_FOR_EDIT",
        from_user_id=user.id,
        to_user_id=return_user_id,
        from_unit_id=primary_unit.id if primary_unit else None,
        to_unit_id=draft.current_handler_unit_id,
        comment=(comment or "").strip(),
        linked_file_id=_active_file(db, draft.id).id if _active_file(db, draft.id) else None,
    )
    db.commit()

    try:
        payload = {
            "module": "draft",
            "type": "draft_returned",
            "draft_id": str(draft.id),
            "from_user_id": str(user.id),
            "to_user_id": str(return_user_id or ""),
            "timestamp": datetime.utcnow().isoformat(),
        }
        await _notify_draft_users(
            [str(return_user_id or ""), str(user.id)],
            payload,
        )
    except Exception:
        pass

    return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&msg=Đã trả lại hồ sơ để chỉnh sửa.", status_code=302)


@router.post("/{draft_id}/return-edited")
async def return_with_edited_file(
    draft_id: str,
    request: Request,
    comment: str = Form(...),
    upfile: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    draft = _ensure_draft_access(db, draft_id, user, role_codes)
    if draft.current_handler_user_id != user.id:
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Bạn không phải người đang xử lý hồ sơ.", status_code=302)
    if not (comment or "").strip():
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Phải nhập ý kiến sửa đổi, bổ sung khi trả lại.", status_code=302)
    if not upfile or not upfile.filename or not _is_allowed_file(upfile.filename):
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Phải upload file đã sửa hợp lệ khi trả lại theo luồng này.", status_code=302)

    primary_membership = _get_primary_membership(db, user.id)
    primary_unit = db.get(Units, primary_membership.unit_id) if primary_membership and primary_membership.unit_id else None
    return_user_id = draft.last_submitter_id or draft.created_by
    return_membership = _get_primary_membership(db, return_user_id) if return_user_id else None
    returned_file = _add_file_record(db, draft, upfile, user.id, "RETURNED_EDITED_FILE", activate=True)
    draft.current_status = "RETURNED_FOR_EDIT"
    draft.current_handler_user_id = return_user_id
    draft.current_handler_unit_id = return_membership.unit_id if return_membership else draft.created_unit_id
    draft.current_role_code = "RETURNED"
    draft.updated_at = _now()
    _log_action(
        db,
        draft,
        action_type="RETURN_WITH_EDITED_FILE",
        from_user_id=user.id,
        to_user_id=return_user_id,
        from_unit_id=primary_unit.id if primary_unit else None,
        to_unit_id=draft.current_handler_unit_id,
        comment=(comment or "").strip(),
        linked_file_id=returned_file.id,
    )
    db.commit()

    try:
        payload = {
            "module": "draft",
            "type": "draft_returned",
            "draft_id": str(draft.id),
            "from_user_id": str(user.id),
            "to_user_id": str(return_user_id or ""),
            "timestamp": datetime.utcnow().isoformat(),
        }
        await _notify_draft_users(
            [str(return_user_id or ""), str(user.id)],
            payload,
        )
    except Exception:
        pass

    return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&msg=Đã trả lại hồ sơ kèm file đã sửa.", status_code=302)


@router.post("/{draft_id}/coordinate")
async def send_for_coordination(
    draft_id: str,
    request: Request,
    recipient_ids: List[str] = Form([]),
    comment: str = Form(""),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    draft = _ensure_draft_access(db, draft_id, user, role_codes)
    if draft.current_handler_user_id != user.id:
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Chỉ người đang xử lý chính mới được gửi phối hợp.", status_code=302)
    clean_recipient_ids: List[str] = []
    for rid in recipient_ids or []:
        rid = str(rid or "").strip()
        if rid and rid not in clean_recipient_ids:
            clean_recipient_ids.append(rid)

    if not clean_recipient_ids:
        return RedirectResponse(
            url=f"/draft-approvals?selected_id={draft.id}&error=Chưa chọn người nhận phối hợp.",
            status_code=302,
        )

    primary_membership = _get_primary_membership(db, user.id)
    primary_unit = db.get(Units, primary_membership.unit_id) if primary_membership and primary_membership.unit_id else None

    coord_candidates = _get_coordination_candidates(db, user, role_codes, primary_unit)
    candidate_map = {str(item.id): item for item in coord_candidates}

    invalid_ids = [rid for rid in clean_recipient_ids if rid not in candidate_map]
    if invalid_ids:
        return RedirectResponse(
            url=f"/draft-approvals?selected_id={draft.id}&error=Có người nhận phối hợp không hợp lệ.",
            status_code=302,
        )

    chosen_ids = clean_recipient_ids
    if not chosen_ids:
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&error=Danh sách nhận phối hợp không hợp lệ.", status_code=302)

    draft.current_status = "IN_COORDINATION"
    draft.updated_at = _now()
    linked_file = _active_file(db, draft.id)
    for recipient_id in chosen_ids:
        rec_m = _get_primary_membership(db, recipient_id)
        _log_action(
            db,
            draft,
            action_type=_COORDINATION_ACTION,
            from_user_id=user.id,
            to_user_id=recipient_id,
            from_unit_id=primary_unit.id if primary_unit else None,
            to_unit_id=rec_m.unit_id if rec_m else None,
            comment=(comment or "").strip() or "Đề nghị phối hợp góp ý dự thảo văn bản.",
            linked_file_id=linked_file.id if linked_file else None,
            is_pending=True,
        )
    db.commit()

    try:
        payload = {
            "module": "draft",
            "type": "draft_coordination_requested",
            "draft_id": str(draft.id),
            "from_user_id": str(user.id),
            "to_user_id": ",".join(chosen_ids),
            "timestamp": datetime.utcnow().isoformat(),
        }
        await _notify_draft_users(
            [str(rid) for rid in chosen_ids] + [str(user.id)],
            payload,
        )
    except Exception:
        pass

    return RedirectResponse(url=f"/draft-approvals?selected_id={draft.id}&msg=Đã gửi phối hợp thành công.", status_code=302)


@router.post("/{draft_id}/coordinate-reply/{action_id}")
async def reply_coordination(
    draft_id: str,
    action_id: str,
    request: Request,
    response_text: str = Form(...),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    _ = _ensure_draft_access(db, draft_id, user, role_codes)
    action = db.get(DocumentDraftActions, action_id)
    if not action or action.draft_id != draft_id or action.action_type != _COORDINATION_ACTION:
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft_id}&error=Không tìm thấy yêu cầu phối hợp.", status_code=302)
    if action.to_user_id != user.id:
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft_id}&error=Bạn không phải người nhận phối hợp của yêu cầu này.", status_code=302)
    if not (response_text or "").strip():
        return RedirectResponse(url=f"/draft-approvals?selected_id={draft_id}&error=Phải nhập ý kiến phản hồi phối hợp.", status_code=302)

    action.response_text = (response_text or "").strip()
    action.responded_at = _now()
    action.is_pending = False
    db.add(action)
    db.commit()

    try:
        payload = {
            "module": "draft",
            "type": "draft_coordination_replied",
            "draft_id": str(draft_id),
            "from_user_id": str(user.id),
            "to_user_id": str(action.from_user_id or ""),
            "timestamp": datetime.utcnow().isoformat(),
        }
        await _notify_draft_users(
            [str(action.from_user_id or ""), str(user.id)],
            payload,
        )
    except Exception:
        pass

    return RedirectResponse(url=f"/draft-approvals?selected_id={draft_id}&msg=Đã phản hồi phối hợp.", status_code=302)


@router.get("/file/{file_id}/download")
def draft_file_download(file_id: str, request: Request, db: Session = Depends(get_db)):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    rec = db.get(DocumentDraftFiles, file_id)
    if not rec or rec.is_deleted:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu.")
    draft = _ensure_draft_access(db, rec.draft_id, user, role_codes)
    _ = draft
    if not rec.file_path or not os.path.exists(rec.file_path):
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp trên máy chủ.")
    return FileResponse(rec.file_path, filename=rec.file_name, media_type=_view_media_type(rec))


@router.get("/file/{file_id}/view")
def draft_file_view(file_id: str, request: Request, db: Session = Depends(get_db)):
    _ensure_tables()
    user = login_required(request, db)
    role_codes = _load_role_codes_for_user(db, user.id)
    rec = db.get(DocumentDraftFiles, file_id)
    if not rec or rec.is_deleted:
        raise HTTPException(status_code=404, detail="Không tìm thấy tài liệu.")
    _ensure_draft_access(db, rec.draft_id, user, role_codes)
    if not rec.file_path or not os.path.exists(rec.file_path):
        raise HTTPException(status_code=404, detail="Không tìm thấy tệp trên máy chủ.")

    media_type = _view_media_type(rec)
    headers = {"Content-Disposition": f'inline; filename="{rec.file_name}"'}
    if media_type in _INLINE_MIME_EXACT or any(media_type.startswith(p) for p in _INLINE_MIME_PREFIXES):
        return FileResponse(rec.file_path, media_type=media_type, headers=headers)
    return FileResponse(rec.file_path, media_type=media_type, headers=headers)
