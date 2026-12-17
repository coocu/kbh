import hmac
import io
import json
import os
import uuid
import zipfile
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Table, Text, UniqueConstraint, delete, func, inspect, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from auth_adapter import AuthNotConfigured, verify_license_key
from db import Base, SessionLocal, engine
from models import (
    Academy, AdminCredential, AuthorizedUser, MemberCategory, MemberPolicy, MemberTicketUse,
    Reservation, Room, RoomSchedule, SubAdminCredential, UnavailableBlock,
)
from schemas import (
    AcademyCreateRequest,
    AcademyDeleteRequest,
    AcademyManagementRequest,
    AcademyRegistrationVerifyRequest,
    AcademyStatusRequest,
    AcademyUpdateRequest,
    AdminLoginRequest,
    AdminMemberReservationCreate,
    AdminReservationUpdate,
    AuthorizedUserCreate,
    AuthorizedUserUpdate,
    BlockCreate,
    BookingSchedule,
    CancelRequest,
    MemberCategoryCreate,
    MemberCategoryUpdate,
    MemberTicketSettings,
    PasswordChangeRequest,
    ReservationCreate,
    ReservationMoveRequest,
    RoomCreate,
    RoomUpdate,
    SubAdminPasswordRequest,
    UserLoginRequest,
)
from security import (
    create_academy_management_token,
    create_academy_registration_token,
    create_admin_app_token,
    create_admin_recovery_token,
    create_admin_session,
    create_app_token,
    hash_password,
    require_admin,
    require_app_token,
    verify_academy_management_token,
    verify_academy_registration_token,
    verify_admin_recovery_token,
    verify_password,
)


class MemberCategoryOrderPayload(BaseModel):
    category_ids: list[int]


MemberBatchId = Annotated[int, Field(strict=True, gt=0, le=2_147_483_647)]


class MemberBulkPayload(BaseModel, extra="forbid"):
    action: Literal["move", "delete"]
    user_ids: list[MemberBatchId] = Field(min_length=1)
    category_id: MemberBatchId | None = None

    @model_validator(mode="after")
    def validate_selection(self):
        if len(set(self.user_ids)) != len(self.user_ids):
            raise ValueError("선택한 이용자가 중복되었습니다.")
        if self.action == "move" and "category_id" not in self.model_fields_set:
            raise ValueError("이동할 카테고리 또는 미지정을 선택해 주세요.")
        if self.action == "delete" and "category_id" in self.model_fields_set:
            raise ValueError("삭제할 때는 카테고리를 지정할 수 없습니다.")
        return self


class RoomOrderPayload(BaseModel):
    room_ids: list[int]


class NoticeManagementAuthPayload(BaseModel):
    license_key: str = Field(min_length=1, max_length=200)


class NoticeManagementSavePayload(NoticeManagementAuthPayload):
    notice_type: str = Field(min_length=1, max_length=20)
    content: str = Field(max_length=10000)


class NoticeManagementTogglePayload(NoticeManagementAuthPayload):
    notice_type: str = Field(min_length=1, max_length=20)
    enabled: bool


class NoticeManagementApplyPayload(NoticeManagementAuthPayload):
    notice_type: str = Field(min_length=1, max_length=20)
    content: str = Field(max_length=10000)
    enabled: bool


class AcademyNoticeManagementPayload(BaseModel):
    registration_token: str = Field(min_length=1)
    academy_id: int = Field(gt=0)


class AcademyNoticeManagementApplyPayload(AcademyNoticeManagementPayload):
    content: str = Field(max_length=10000)
    enabled: bool


class PracticeJournalCreatePayload(BaseModel):
    content: str = Field(min_length=1, max_length=3000)

    @field_validator("content")
    @classmethod
    def trim_content(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("연습일지 내용을 입력해 주세요.")
        return value


class AdminPracticeJournalCreatePayload(BaseModel):
    user_id: int
    # 기존 예약 연결 방식 유지 + 관리자 날짜/시간 직접등록 추가
    reservation_id: str | None = Field(default=None, min_length=1, max_length=36)
    start_at: datetime | None = None
    end_at: datetime | None = None
    content: str = Field(min_length=1, max_length=3000)

    @field_validator("content")
    @classmethod
    def trim_content(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("연습일지 내용을 입력해 주세요.")
        return value


class PracticeJournalUpdatePayload(BaseModel):
    content: str = Field(min_length=1, max_length=3000)

    @field_validator("content")
    @classmethod
    def trim_content(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("연습일지 내용을 입력해 주세요.")
        return value


# 이용자 카테고리 표시 순서만 별도 테이블에 저장한다.
# 기존 카테고리/이용자 테이블 구조는 변경하지 않는다.
member_category_orders_table = Table(
    "academy_member_category_orders",
    Base.metadata,
    Column("category_id", Integer, ForeignKey("academy_member_categories.id", ondelete="CASCADE"), primary_key=True),
    Column("academy_id", Integer, ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("sort_order", Integer, nullable=False),
)


# 연습실 표시 순서만 별도 테이블에 저장한다.
# 기존 연습실/예약 테이블 구조는 변경하지 않는다.
room_orders_table = Table(
    "academy_room_orders",
    Base.metadata,
    Column("room_id", Integer, ForeignKey("academy_rooms.id", ondelete="CASCADE"), primary_key=True),
    Column("academy_id", Integer, ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("sort_order", Integer, nullable=False),
)


# 연습일지는 기존 예약/이용자/기관 테이블을 변경하지 않고 별도 테이블 하나만 추가한다.
practice_journals_table = Table(
    "academy_practice_journals",
    Base.metadata,
    Column("id", String(36), primary_key=True),
    Column("academy_id", Integer, ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("user_id", Integer, ForeignKey("academy_authorized_users.id", ondelete="SET NULL"), nullable=True, index=True),
    Column("reservation_id", String(36), ForeignKey("academy_reservations.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("content", Text, nullable=False),
    Column("authored_by", String(20), nullable=False, default="student"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("reservation_id", name="uq_academy_practice_journal_reservation"),
)


# 예약과 연결하지 않고 관리자가 날짜/시간을 직접 지정하는 연습일지.
# 기존 연습일지 테이블은 변경하지 않아 기존 DB/기능을 그대로 유지한다.
manual_practice_journals_table = Table(
    "academy_manual_practice_journals",
    Base.metadata,
    Column("id", String(36), primary_key=True),
    Column("academy_id", Integer, ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("user_id", Integer, ForeignKey("academy_authorized_users.id", ondelete="CASCADE"), nullable=False, index=True),
    Column("start_at", DateTime(timezone=True), nullable=False, index=True),
    Column("end_at", DateTime(timezone=True), nullable=False, index=True),
    Column("content", Text, nullable=False),
    Column("authored_by", String(20), nullable=False, default="admin"),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# 공지 관리 앱 전용 저장소. 관리자 웹 UI에는 노출하지 않는다.
# 기존 관리자 로그인 팝업은 아래 DB 내용을 PlainText로 받아 기존 모양 그대로 표시한다.
notice_settings_table = Table(
    "admin_notice_settings",
    Base.metadata,
    Column("notice_type", String(20), primary_key=True),
    Column("content", Text, nullable=False, default=""),
    Column("enabled", Integer, nullable=False, default=0),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

# 기관별 관리자 공지. 기존 전체공지 저장소와 분리해 전체공지 동작을 유지한다.
academy_notice_settings_table = Table(
    "academy_admin_notice_settings",
    Base.metadata,
    Column("academy_id", Integer, ForeignKey("academies.id", ondelete="CASCADE"), primary_key=True),
    Column("content", Text, nullable=False, default=""),
    Column("enabled", Integer, nullable=False, default=0),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

LEGACY_ACADEMY_NAME = os.getenv("ACADEMY_NAME", "킴스보컬미디학원").strip() or "킴스보컬미디학원"
LEGACY_RECOVERY_NAME = os.getenv("ADMIN_RECOVERY_NAME", "김병현").strip() or "김병현"
LEGACY_RECOVERY_PHONE_LAST4 = os.getenv("ADMIN_RECOVERY_PHONE_LAST4", "0667").strip() or "0667"

# 2026-08 기준 대한민국 시·도 / 시·군·구 목록.
# 기관 등록/수정 화면에서 항상 전체 지역을 선택할 수 있게 한다.
KOREA_REGION_DISTRICTS: dict[str, list[str]] = {
    "서울특별시": ["종로구", "중구", "용산구", "성동구", "광진구", "동대문구", "중랑구", "성북구", "강북구", "도봉구", "노원구", "은평구", "서대문구", "마포구", "양천구", "강서구", "구로구", "금천구", "영등포구", "동작구", "관악구", "서초구", "강남구", "송파구", "강동구"],
    "부산광역시": ["중구", "서구", "동구", "영도구", "부산진구", "동래구", "남구", "북구", "해운대구", "사하구", "금정구", "강서구", "연제구", "수영구", "사상구", "기장군"],
    "대구광역시": ["중구", "동구", "서구", "남구", "북구", "수성구", "달서구", "달성군", "군위군"],
    "인천광역시": ["계양구", "남동구", "미추홀구", "부평구", "연수구", "제물포구", "영종구", "서구", "검단구", "강화군", "옹진군"],
    "광주광역시": ["동구", "서구", "남구", "북구", "광산구"],
    "대전광역시": ["동구", "중구", "서구", "유성구", "대덕구"],
    "울산광역시": ["중구", "남구", "동구", "북구", "울주군"],
    "세종특별자치시": ["세종특별자치시"],
    "경기도": ["수원시", "용인시", "고양시", "화성시", "성남시", "부천시", "남양주시", "안산시", "평택시", "안양시", "시흥시", "파주시", "김포시", "의정부시", "광주시", "하남시", "광명시", "군포시", "양주시", "오산시", "이천시", "안성시", "구리시", "의왕시", "포천시", "여주시", "동두천시", "과천시", "가평군", "양평군", "연천군"],
    "강원특별자치도": ["춘천시", "원주시", "강릉시", "동해시", "태백시", "속초시", "삼척시", "홍천군", "횡성군", "영월군", "평창군", "정선군", "철원군", "화천군", "양구군", "인제군", "고성군", "양양군"],
    "충청북도": ["청주시", "충주시", "제천시", "보은군", "옥천군", "영동군", "증평군", "진천군", "괴산군", "음성군", "단양군"],
    "충청남도": ["천안시", "공주시", "보령시", "아산시", "서산시", "논산시", "계룡시", "당진시", "금산군", "부여군", "서천군", "청양군", "홍성군", "예산군", "태안군"],
    "전북특별자치도": ["전주시", "군산시", "익산시", "정읍시", "남원시", "김제시", "완주군", "진안군", "무주군", "장수군", "임실군", "순창군", "고창군", "부안군"],
    "전라남도": ["목포시", "여수시", "순천시", "나주시", "광양시", "담양군", "곡성군", "구례군", "고흥군", "보성군", "화순군", "장흥군", "강진군", "해남군", "영암군", "무안군", "함평군", "영광군", "장성군", "완도군", "진도군", "신안군"],
    "경상북도": ["포항시", "경주시", "김천시", "안동시", "구미시", "영주시", "영천시", "상주시", "문경시", "경산시", "의성군", "청송군", "영양군", "영덕군", "청도군", "고령군", "성주군", "칠곡군", "예천군", "봉화군", "울진군", "울릉군"],
    "경상남도": ["창원시", "진주시", "통영시", "사천시", "김해시", "밀양시", "거제시", "양산시", "의령군", "함안군", "창녕군", "고성군", "남해군", "하동군", "산청군", "함양군", "거창군", "합천군"],
    "제주특별자치도": ["제주시", "서귀포시"],
}


def _validate_academy_location(region: str, district: str) -> tuple[str, str]:
    region = region.strip()
    district = district.strip()
    if region not in KOREA_REGION_DISTRICTS:
        raise HTTPException(status_code=422, detail="지역을 선택해 주세요.")
    if district not in KOREA_REGION_DISTRICTS[region]:
        raise HTTPException(status_code=422, detail="선택한 지역에 맞는 시·군·구를 선택해 주세요.")
    return region, district


BOOKING_TIMEZONE_NAME = os.getenv("BOOKING_TIMEZONE", "Asia/Seoul").strip() or "Asia/Seoul"
BOOKING_TIMEZONE = ZoneInfo(BOOKING_TIMEZONE_NAME)
ALL_OPERATING_DAYS = 127

# 이용 중 조기 종료는 기존 DB 스키마를 변경하지 않기 위해 cancel_reason에
# 내부 마커를 붙여 저장한다. cancelled_at은 설정하지 않으므로 취소 예약과 구분된다.
EARLY_END_REASON_PREFIX = "__EARLY_END__:"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def normalize_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _legacy_datetime(value):
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        text_value = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text_value)
        except ValueError:
            return None
    return value


def _is_early_ended(r: Reservation) -> bool:
    return (
        r.cancelled_at is None
        and isinstance(r.cancel_reason, str)
        and r.cancel_reason.startswith(EARLY_END_REASON_PREFIX)
    )


def _visible_reservation_reason(r: Reservation) -> str | None:
    if not r.cancel_reason:
        return None
    if _is_early_ended(r):
        value = r.cancel_reason[len(EARLY_END_REASON_PREFIX):].strip()
        return value or None
    return r.cancel_reason


def reservation_status(r: Reservation, now: datetime | None = None) -> str:
    now = _aware_utc(now or now_utc())
    start_at = _aware_utc(r.start_at)
    end_at = _aware_utc(r.end_at)
    if r.cancelled_at is not None:
        return "취소됨"
    if _is_early_ended(r):
        return "이용중 종료"
    if now < start_at:
        return "예약중"
    if start_at <= now < end_at:
        return "사용중"
    return "사용종료"


def public_reservation(r: Reservation) -> dict:
    return {
        "id": r.id,
        "room_id": r.room_id,
        "start_at": r.start_at,
        "end_at": r.end_at,
        "status": reservation_status(r),
        "booking_period_name": r.booking_period_name,
        "booking_period_group": r.booking_period_group,
    }


def admin_reservation(r: Reservation) -> dict:
    return {
        **public_reservation(r),
        "nickname": r.nickname,
        "phone_last4": r.phone_last4,
        "cancelled_at": r.cancelled_at,
        "cancel_reason": _visible_reservation_reason(r),
        "created_at": r.created_at,
    }


def _practice_duration_hours(start_at: datetime, end_at: datetime) -> float:
    seconds = (_aware_utc(end_at) - _aware_utc(start_at)).total_seconds()
    return max(0.0, seconds / 3600.0)


def _current_member(
    db: Session, academy_id: int, name: str | None, phone_last4: str | None, *, for_update: bool = False
) -> AuthorizedUser | None:
    if not name or not phone_last4:
        return None
    stmt = select(AuthorizedUser).where(
        AuthorizedUser.academy_id == academy_id,
        AuthorizedUser.name == name,
        AuthorizedUser.phone_last4 == phone_last4,
    )
    return db.scalar(stmt.with_for_update() if for_update else stmt)


def _practice_journal_for_reservation(db: Session, reservation_id: str):
    return db.execute(
        select(practice_journals_table).where(
            practice_journals_table.c.reservation_id == reservation_id
        )
    ).mappings().first()


def _practice_journal_dict(db: Session, row, reservation: Reservation) -> dict:
    room_name = db.scalar(
        select(Room.name).where(Room.id == reservation.room_id)
    )
    return {
        "id": row["id"],
        "reservation_id": reservation.id,
        "room_id": reservation.room_id,
        "room_name": room_name,
        "start_at": reservation.start_at,
        "end_at": reservation.end_at,
        "duration_hours": _practice_duration_hours(reservation.start_at, reservation.end_at),
        "content": row["content"],
        "authored_by": row["authored_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _manual_practice_journal_dict(row) -> dict:
    # 현재 iOS PracticeJournalItem의 필수 필드를 그대로 유지한다.
    return {
        "id": row["id"],
        "reservation_id": row["id"],
        "room_id": 0,
        "room_name": "관리자 등록",
        "start_at": row["start_at"],
        "end_at": row["end_at"],
        "duration_hours": _practice_duration_hours(row["start_at"], row["end_at"]),
        "content": row["content"],
        "authored_by": row["authored_by"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _practice_pending_dict(db: Session, reservation: Reservation) -> dict:
    room_name = db.scalar(select(Room.name).where(Room.id == reservation.room_id))
    return {
        "reservation_id": reservation.id,
        "room_id": reservation.room_id,
        "room_name": room_name,
        "start_at": reservation.start_at,
        "end_at": reservation.end_at,
        "duration_hours": _practice_duration_hours(reservation.start_at, reservation.end_at),
    }


def _practice_total_hours_for_member(db: Session, academy_id: int, name: str, phone_last4: str) -> float:
    rows = db.scalars(
        select(Reservation).where(
            Reservation.academy_id == academy_id,
            Reservation.nickname == name,
            Reservation.phone_last4 == phone_last4,
            Reservation.cancelled_at.is_(None),
            Reservation.end_at <= now_utc(),
        )
    ).all()
    total = sum(_practice_duration_hours(row.start_at, row.end_at) for row in rows)

    member = db.scalar(
        select(AuthorizedUser).where(
            AuthorizedUser.academy_id == academy_id,
            AuthorizedUser.name == name,
            AuthorizedUser.phone_last4 == phone_last4,
        )
    )
    if member is not None:
        manual_rows = db.execute(
            select(manual_practice_journals_table).where(
                manual_practice_journals_table.c.academy_id == academy_id,
                manual_practice_journals_table.c.user_id == member.id,
            )
        ).mappings().all()
        total += sum(_practice_duration_hours(row["start_at"], row["end_at"]) for row in manual_rows)

    return total


def _schedule_values(schedule: RoomSchedule | None) -> tuple[int, int]:
    if schedule is None:
        return 0, 24
    return schedule.open_hour, schedule.close_hour


def _advance_booking_values(schedule: RoomSchedule | None) -> tuple[bool, int, int]:
    if schedule is None:
        return False, 20, 1
    return (
        bool(schedule.advance_booking_enabled),
        schedule.advance_booking_open_hour,
        schedule.advance_booking_days,
    )


def _operating_days_value(schedule: RoomSchedule | None) -> int:
    if schedule is None:
        return ALL_OPERATING_DAYS
    return int(schedule.operating_days)


def room_dict(room: Room, schedule: RoomSchedule | None = None) -> dict:
    open_hour, close_hour = _schedule_values(schedule)
    advance_enabled, advance_open_hour, advance_days = _advance_booking_values(schedule)
    return {
        "id": room.id,
        "name": room.name,
        "allow_concurrent_booking": bool(room.allow_concurrent_booking),
        "is_paused": room.is_paused,
        "pause_reason": room.pause_reason,
        "open_hour": open_hour,
        "close_hour": close_hour,
        "booking_unit_minutes": schedule.booking_unit_minutes if schedule else 60,
        "booking_periods": schedule.booking_periods if schedule else [],
        "advance_booking_enabled": advance_enabled,
        "advance_booking_open_hour": advance_open_hour,
        "advance_booking_days": advance_days,
        "operating_days": _operating_days_value(schedule),
    }


def academy_dict(academy: Academy) -> dict:
    return {
        "id": academy.id,
        "name": academy.name,
        "region": academy.region,
        "district": academy.district,
    }


def academy_management_dict(academy: Academy) -> dict:
    return {
        "id": academy.id,
        "name": academy.name,
        "region": academy.region,
        "district": academy.district,
        "is_active": bool(academy.is_active),
    }


def category_dict(row: MemberCategory) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "created_at": row.created_at,
    }


TICKET_FIELDS = frozenset(MemberTicketSettings.model_fields)
SUBADMIN_USER_FIELDS = TICKET_FIELDS | {"allow_additional_booking", "booking_blocked"}


def _ticket_settings(policy: MemberPolicy | None) -> dict:
    return {
        name: getattr(policy, name, field.default)
        for name, field in MemberTicketSettings.model_fields.items()
    }


def authorized_user_dict(
    row: AuthorizedUser,
    policy: MemberPolicy | None = None,
    category: MemberCategory | None = None,
) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "phone_last4": row.phone_last4,
        "category_id": policy.category_id if policy else None,
        "category_name": category.name if category else None,
        "booking_limit_hours": policy.booking_limit_hours if policy else None,
        "allow_additional_booking": bool(policy.allow_additional_booking) if policy else False,
        "booking_blocked": bool(policy and policy.booking_blocked),
        **_ticket_settings(policy),
        "created_at": row.created_at,
    }


def _get_room_schedule(db: Session, room: Room, create: bool = False) -> RoomSchedule | None:
    schedule = db.get(RoomSchedule, room.id)
    if schedule is None and create:
        schedule = RoomSchedule(
            room_id=room.id,
            academy_id=room.academy_id,
            open_hour=0,
            close_hour=24,
            advance_booking_enabled=False,
            advance_booking_open_hour=20,
            advance_booking_days=1,
            operating_days=ALL_OPERATING_DAYS,
        )
        db.add(schedule)
        db.flush()
    return schedule


def _get_member_policy(db: Session, user: AuthorizedUser, create: bool = False) -> MemberPolicy | None:
    policy = db.get(MemberPolicy, user.id)
    if policy is None and create:
        policy = MemberPolicy(
            user_id=user.id,
            academy_id=user.academy_id,
            category_id=None,
            booking_limit_hours=None,
            allow_additional_booking=False,
        )
        db.add(policy)
        db.flush()
    return policy


def _validate_category_for_academy(db: Session, academy_id: int, category_id: int | None) -> MemberCategory | None:
    if category_id is None:
        return None
    category = db.scalar(
        select(MemberCategory).where(
            MemberCategory.id == category_id,
            MemberCategory.academy_id == academy_id,
        )
    )
    if category is None:
        raise HTTPException(status_code=404, detail="이용자 카테고리를 찾을 수 없습니다.")
    return category


def _local_day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=BOOKING_TIMEZONE)
    return start, start + timedelta(days=1)


def _room_open_bounds(day: date, open_hour: int, close_hour: int) -> tuple[datetime, datetime]:
    day_start, next_day = _local_day_bounds(day)
    open_at = day_start + timedelta(hours=open_hour)
    close_at = next_day if close_hour == 24 else day_start + timedelta(hours=close_hour)
    return open_at, close_at


def _is_room_operating_day(start_at: datetime, schedule: RoomSchedule | None) -> bool:
    local_start = _aware_utc(start_at).astimezone(BOOKING_TIMEZONE)
    day_index = (local_start.weekday() + 1) % 7  # 일요일=0, 월요일=1, ..., 토요일=6
    return bool(_operating_days_value(schedule) & (1 << day_index))


def _is_within_room_schedule(
    start_at: datetime,
    end_at: datetime,
    schedule: RoomSchedule | None,
) -> bool:
    if not _is_room_operating_day(start_at, schedule):
        return False
    open_hour, close_hour = _schedule_values(schedule)
    local_start = _aware_utc(start_at).astimezone(BOOKING_TIMEZONE)
    local_end = _aware_utc(end_at).astimezone(BOOKING_TIMEZONE)
    open_at, close_at = _room_open_bounds(local_start.date(), open_hour, close_hour)
    return local_start >= open_at and local_end <= close_at and local_end > local_start


def _operating_hours_error(schedule: RoomSchedule | None, start_at: datetime | None = None) -> str:
    if start_at is not None and not _is_room_operating_day(start_at, schedule):
        return "선택한 날짜는 이 연습실의 비운영일입니다."
    open_hour, close_hour = _schedule_values(schedule)
    return f"이 연습실의 운영시간은 {open_hour:02d}:00 ~ {close_hour:02d}:00입니다."


def _period_bounds(schedule: RoomSchedule, midnight: datetime):
    for period in schedule.booking_periods:
        start_hour, start_minute = map(int, period["start"].split(":"))
        end_hour, end_minute = map(int, period["end"].split(":"))
        yield (
            midnight + timedelta(hours=start_hour, minutes=start_minute),
            midnight + timedelta(hours=end_hour, minutes=end_minute),
            period["name"],
        )


def _current_booking_slot_start(now: datetime, schedule: RoomSchedule | None) -> datetime:
    local_now = _aware_utc(now).astimezone(BOOKING_TIMEZONE)
    unit = schedule.booking_unit_minutes if schedule else 60
    if unit:
        return local_now.replace(minute=local_now.minute // unit * unit, second=0, microsecond=0)
    midnight, _ = _local_day_bounds(local_now.date())
    for start, end, _ in _period_bounds(schedule, midnight):
        if start <= local_now < end:
            return start
    return local_now


def _validate_booking_slot(
    schedule: RoomSchedule | None, start_at: datetime, end_at: datetime, *, in_progress: bool = False,
) -> str | None:
    """서버의 시간표를 기준으로 검증하고 예약 당시의 교시 이름을 반환한다."""
    start = _aware_utc(start_at).astimezone(BOOKING_TIMEZONE)
    end = _aware_utc(end_at).astimezone(BOOKING_TIMEZONE)
    unit = schedule.booking_unit_minutes if schedule else 60
    if unit:
        # 이용 중 이동은 실제 이동 시각부터 남은 시간만 옮긴다.
        times = (end,) if in_progress else (start, end)
        if any(t.minute % unit or t.second or t.microsecond for t in times):
            label = "1시간" if unit == 60 else f"{unit}분"
            raise HTTPException(status_code=409, detail=f"이 연습실은 {label} 단위로만 예약할 수 있습니다.")
        return None

    midnight, _ = _local_day_bounds(start.date())
    for begin, finish, name in _period_bounds(schedule, midnight):
        if end == finish and (start == begin or (in_progress and begin <= start < finish)):
            return name
    raise HTTPException(status_code=409, detail="이 연습실은 지정된 교시 전체를 한 교시씩 예약해 주세요.")


def _advance_booking_max_date(schedule: RoomSchedule | None, now: datetime) -> date | None:
    enabled, open_hour, days = _advance_booking_values(schedule)
    if not enabled:
        return None

    local_now = _aware_utc(now).astimezone(BOOKING_TIMEZONE)
    today = local_now.date()
    today_open = datetime.combine(today, time(hour=open_hour), tzinfo=BOOKING_TIMEZONE)

    # 사전예약 설정 시 지정시간 전에는 당일만, 지정시간 이후에는
    # 다음날부터 설정한 일수만큼 미래 날짜를 예약할 수 있다.
    if local_now < today_open:
        return today
    return today + timedelta(days=days)


def _enforce_member_room_booking_window(
    start_at: datetime,
    end_at: datetime,
    schedule: RoomSchedule | None,
    now: datetime,
) -> None:
    # 현재 진행 중인 한 칸(교시)은 종료 전까지 예약할 수 있다.
    if end_at <= now or start_at < _current_booking_slot_start(now, schedule):
        raise HTTPException(status_code=409, detail="지난 시간은 예약할 수 없습니다.")

    max_date = _advance_booking_max_date(schedule, now)
    if max_date is None:
        return

    local_start = _aware_utc(start_at).astimezone(BOOKING_TIMEZONE)
    local_now = _aware_utc(now).astimezone(BOOKING_TIMEZONE)
    if local_start.date() <= local_now.date():
        return
    if local_start.date() > max_date:
        enabled, open_hour, days = _advance_booking_values(schedule)
        raise HTTPException(
            status_code=409,
            detail=f"이 연습실은 당일 예약만 가능하며, 사전예약은 매일 {open_hour:02d}:00 이후 다음날부터 최대 {days}일치까지 가능합니다.",
        )


def _member_booking_window_blocks_for_range(
    room: Room,
    schedule: RoomSchedule | None,
    from_at: datetime,
    to_at: datetime,
    now: datetime,
) -> list[dict]:
    local_from = _aware_utc(from_at).astimezone(BOOKING_TIMEZONE)
    local_to = _aware_utc(to_at).astimezone(BOOKING_TIMEZONE)
    local_now = _aware_utc(now).astimezone(BOOKING_TIMEZONE)
    rows: list[dict] = []

    # 현재 시간대는 끝날 때까지 예약 가능하게 두고, 그 이전 시간대만 막는다.
    current_slot_start = _current_booking_slot_start(now, schedule)
    past_start = max(local_from, datetime.combine(local_now.date(), time.min, tzinfo=BOOKING_TIMEZONE))
    past_end = min(local_to, current_slot_start)
    if past_end > past_start:
        rows.append({
            "id": f"member-past-{room.id}-{local_now.date().isoformat()}",
            "room_id": room.id,
            "start_at": past_start.astimezone(timezone.utc),
            "end_at": past_end.astimezone(timezone.utc),
            "reason": "지난 시간",
            "system_generated": True,
        })

    max_date = _advance_booking_max_date(schedule, now)
    if max_date is not None:
        blocked_from = datetime.combine(max_date + timedelta(days=1), time.min, tzinfo=BOOKING_TIMEZONE)
        start = max(local_from, blocked_from)
        end = local_to
        if end > start:
            rows.append({
                "id": f"advance-window-{room.id}-{max_date.isoformat()}",
                "room_id": room.id,
                "start_at": start.astimezone(timezone.utc),
                "end_at": end.astimezone(timezone.utc),
                "reason": "사전예약 오픈 전",
                "system_generated": True,
            })

    return rows


def _schedule_blocks_for_range(
    room: Room,
    schedule: RoomSchedule | None,
    from_at: datetime,
    to_at: datetime,
) -> list[dict]:
    open_hour, close_hour = _schedule_values(schedule)
    operating_days = _operating_days_value(schedule)
    if open_hour == 0 and close_hour == 24 and operating_days == ALL_OPERATING_DAYS:
        return []

    local_from = _aware_utc(from_at).astimezone(BOOKING_TIMEZONE)
    local_to = _aware_utc(to_at).astimezone(BOOKING_TIMEZONE)
    day = local_from.date()
    last_day = local_to.date()
    rows: list[dict] = []

    while day <= last_day:
        day_start, next_day = _local_day_bounds(day)
        open_at, close_at = _room_open_bounds(day, open_hour, close_hour)
        day_index = (day.weekday() + 1) % 7

        if not operating_days & (1 << day_index):
            start = max(day_start, local_from)
            end = min(next_day, local_to)
            if end > start:
                rows.append({
                    "id": f"schedule-{room.id}-{day.isoformat()}-closed",
                    "room_id": room.id,
                    "start_at": start.astimezone(timezone.utc),
                    "end_at": end.astimezone(timezone.utc),
                    "reason": "비운영일",
                    "system_generated": True,
                })
            day += timedelta(days=1)
            continue

        if open_at > day_start:
            start = max(day_start, local_from)
            end = min(open_at, local_to)
            if end > start:
                rows.append({
                    "id": f"schedule-{room.id}-{day.isoformat()}-before",
                    "room_id": room.id,
                    "start_at": start.astimezone(timezone.utc),
                    "end_at": end.astimezone(timezone.utc),
                    "reason": "운영시간 외",
                    "system_generated": True,
                })

        if close_at < next_day:
            start = max(close_at, local_from)
            end = min(next_day, local_to)
            if end > start:
                rows.append({
                    "id": f"schedule-{room.id}-{day.isoformat()}-after",
                    "room_id": room.id,
                    "start_at": start.astimezone(timezone.utc),
                    "end_at": end.astimezone(timezone.utc),
                    "reason": "운영시간 외",
                    "system_generated": True,
                })
        day += timedelta(days=1)

    return rows


def _has_room_conflict(
    db: Session, room: Room, start: datetime, end: datetime,
    nickname: str, phone_last4: str, exclude_reservation_id: str | None = None,
) -> bool:
    """연습실 행을 잠근 뒤 검사한다. 동시 예약을 허용해도 본인 예약은 겹칠 수 없다."""
    stmt = select(Reservation.id).where(
        Reservation.academy_id == room.academy_id,
        Reservation.room_id == room.id,
        Reservation.cancelled_at.is_(None),
        Reservation.start_at < end,
        Reservation.end_at > start,
    )
    if room.allow_concurrent_booking:
        stmt = stmt.where(Reservation.nickname == nickname, Reservation.phone_last4 == phone_last4)
    if exclude_reservation_id is not None:
        stmt = stmt.where(Reservation.id != exclude_reservation_id)
    return db.scalar(stmt.limit(1)) is not None


def _member_reserved_units_for_day(
    db: Session,
    user: AuthorizedUser,
    target_day: date,
    exclude_reservation_id: str | None = None,
    *,
    by_period: bool = False,
    exclude_period_group: str | None = None,
) -> float:
    day_start, next_day = _local_day_bounds(target_day)
    day_start_utc = day_start.astimezone(timezone.utc)
    next_day_utc = next_day.astimezone(timezone.utc)

    stmt = select(Reservation).where(
        Reservation.academy_id == user.academy_id,
        Reservation.nickname == user.name,
        Reservation.phone_last4 == user.phone_last4,
        Reservation.cancelled_at.is_(None),
        Reservation.start_at < next_day_utc,
        Reservation.end_at > day_start_utc,
    )
    if exclude_reservation_id is not None:
        stmt = stmt.where(Reservation.id != exclude_reservation_id)

    # 같은 날짜라도 시간제와 교시제의 한도는 분리한다. 이동으로 쪼개진 교시는 한 번만 센다.
    if by_period:
        groups = db.execute(stmt.where(Reservation.booking_period_name.is_not(None)).with_only_columns(
            Reservation.id, Reservation.booking_period_group,
        ))
        return len({group or rid for rid, group in groups} - {exclude_period_group})

    total_seconds = 0.0
    for reservation in db.scalars(stmt.where(Reservation.booking_period_name.is_(None))).all():
        start_at = max(_aware_utc(reservation.start_at), day_start_utc)
        end_at = min(_aware_utc(reservation.end_at), next_day_utc)
        if end_at > start_at:
            total_seconds += (end_at - start_at).total_seconds()
    return total_seconds / 3600.0


BOOKING_BLOCKED_MESSAGE = "현재 예약이 제한된 이용자입니다."
TICKET_TIMEZONE = ZoneInfo("Asia/Seoul")


def _begin_member_write(db: Session) -> None:
    # PostgreSQL은 대상 행을 잠근다. FOR UPDATE가 없는 SQLite는
    # 예약 중복과 이용권 초과 사용을 방지하기 위해 조회 전에 쓰기 잠금을 잡는다.
    if db.get_bind().dialect.name == "sqlite" and not db.in_transaction():
        db.execute(text("BEGIN IMMEDIATE"))


def _ticket_balance(
    db: Session, policy: MemberPolicy | None, kind: str, today: date
) -> dict[str, int]:
    """한국 날짜 기준으로 양수인 한도만 집계한다. 빈 결과는 해당 이용권이 없다는 뜻이다."""
    if policy is None:
        return {}
    starts = {
        "daily": today,
        "weekly": today - timedelta(days=today.isoweekday() % 7),  # 일요일부터 토요일까지
        "monthly": today.replace(day=1),
    }
    limits = {
        period: limit for period in starts
        if (limit := getattr(policy, f"{kind}_{period}_limit") or 0) > 0
    }
    if not limits:
        return {}

    # 1건의 사용 내역을 일·주·월 모두에 반영한다. 자정에 별도 초기화 작업은 필요 없다.
    counts = db.execute(
        select(*(
            func.count().filter(MemberTicketUse.used_on >= starts[p]).label(p) for p in limits
        )).where(
            MemberTicketUse.academy_id == policy.academy_id,
            MemberTicketUse.user_id == policy.user_id,
            MemberTicketUse.kind == kind,
            MemberTicketUse.used_on.between(min(starts[p] for p in limits), today),
        )
    ).mappings().one()
    return {period: max(0, limit - counts[period]) for period, limit in limits.items()}


def _check_ticket(
    db: Session, policy: MemberPolicy | None, kind: str, now: datetime
) -> date | None:
    """추가기능을 켠 이용자만 한도를 검사하고 차감 기준일을 반환한다."""
    if policy is None or not policy.ticket_limits_enabled:
        return None
    today = _aware_utc(now).astimezone(TICKET_TIMEZONE).date()
    remaining = _ticket_balance(db, policy, kind, today)
    label = "예약권" if kind == "booking" else "취소권"
    if not remaining:
        raise HTTPException(status_code=409, detail=f"사용 가능한 {label}이 없습니다. 관리자에게 문의해 주세요.")
    for period, count in remaining.items():
        if count == 0:
            when = {"daily": "오늘", "weekly": "이번 주", "monthly": "이번 달"}[period]
            raise HTTPException(status_code=409, detail=f"{when} 사용 가능한 {label}이 없습니다.")
    return today


def _record_ticket(
    db: Session, user: AuthorizedUser, reservation_id: str, kind: str, used_on: date
) -> None:
    db.add(MemberTicketUse(
        academy_id=user.academy_id, user_id=user.id, reservation_id=reservation_id,
        kind=kind, used_on=used_on,
    ))


class BookingLimitExceeded(HTTPException):
    """관리자가 비밀번호로 일회성 승인을 할 수 있는 시간 초과만 구분한다."""


def _app_booking_blocked(db: Session, auth: dict) -> bool:
    # 로그인 이후 바뀐 상태도 반영하며 다른 기관의 동명이인과 구분한다.
    return bool(db.scalar(
        select(MemberPolicy.booking_blocked)
        .join(AuthorizedUser, AuthorizedUser.id == MemberPolicy.user_id)
        .where(
            AuthorizedUser.academy_id == auth["academy_id"],
            AuthorizedUser.name == auth.get("name"),
            AuthorizedUser.phone_last4 == auth.get("phone_last4"),
        )
    ))


def _require_booking_allowed(db: Session, user: AuthorizedUser) -> MemberPolicy | None:
    policy = _get_member_policy(db, user)
    if policy and policy.booking_blocked:
        raise HTTPException(status_code=409, detail=BOOKING_BLOCKED_MESSAGE)
    return policy


def _enforce_member_booking_policy(
    db: Session,
    user: AuthorizedUser,
    start_at: datetime,
    end_at: datetime,
    exclude_reservation_id: str | None = None,
    *,
    period_name: str | None = None,
    period_group: str | None = None,
) -> None:
    policy = _require_booking_allowed(db, user)
    if policy is None or policy.booking_limit_hours is None:
        return

    limit = float(policy.booking_limit_hours)
    duration = 1 if period_name else (_aware_utc(end_at) - _aware_utc(start_at)).total_seconds() / 3600.0
    if duration > limit + 1e-9:
        raise BookingLimitExceeded(
            status_code=409,
            detail=f"이용자에게 설정된 예약시간은 1회 최대 {policy.booking_limit_hours}시간입니다.",
        )

    if policy.allow_additional_booking:
        return

    target_day = _aware_utc(start_at).astimezone(BOOKING_TIMEZONE).date()
    reserved = _member_reserved_units_for_day(
        db, user, target_day, exclude_reservation_id=exclude_reservation_id,
        by_period=period_name is not None, exclude_period_group=period_group,
    )
    if reserved + duration > limit + 1e-9:
        if period_name:
            raise BookingLimitExceeded(
                status_code=409,
                detail=f"선택한 날짜에 예약할 수 있는 {policy.booking_limit_hours}개 교시를 모두 사용했습니다.",
            )
        available = max(0.0, limit - reserved)
        if available <= 1e-9:
            raise BookingLimitExceeded(
                status_code=409,
                detail=f"선택한 날짜의 예약 가능한 {policy.booking_limit_hours}시간을 모두 사용했습니다.",
            )
        raise BookingLimitExceeded(
            status_code=409,
            detail=f"선택한 날짜에 추가로 예약 가능한 시간은 최대 {available:g}시간입니다.",
        )


def _find_logged_in_user_for_update(db: Session, auth: dict) -> AuthorizedUser:
    row = _current_member(
        db, auth["academy_id"], auth.get("name"), auth.get("phone_last4"), for_update=True
    )
    if row is None:
        raise HTTPException(status_code=401, detail="등록된 이용자 정보를 다시 확인해 주세요.")
    return row


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_academy(db: Session, academy_id: int) -> Academy:
    academy = db.get(Academy, academy_id)
    if academy is None or not academy.is_active:
        raise HTTPException(status_code=404, detail="등록된 기관을 찾을 수 없습니다.")
    return academy


def get_admin_credential(db: Session, academy_id: int) -> AdminCredential:
    credential = db.get(AdminCredential, academy_id)
    if credential is None:
        raise HTTPException(status_code=503, detail="관리자 비밀번호가 설정되어 있지 않습니다.")
    return credential


def get_subadmin_credential(db: Session, academy_id: int) -> SubAdminCredential | None:
    return db.get(SubAdminCredential, academy_id)


def _admin_academy_id(request: Request) -> int:
    auth = require_admin(request)
    academy_id = auth.get("academy_id")
    if not isinstance(academy_id, int):
        raise HTTPException(status_code=401, detail="관리자 로그인을 다시 해 주세요.")
    return academy_id


def _main_admin_academy_id(request: Request) -> int:
    auth = require_admin(request)
    if auth.get("role") != "admin":
        raise HTTPException(status_code=403, detail="메인 관리자만 사용할 수 있는 기능입니다.")
    academy_id = auth.get("academy_id")
    if not isinstance(academy_id, int):
        raise HTTPException(status_code=401, detail="관리자 로그인을 다시 해 주세요.")
    return academy_id


def _has_legacy_data(db: Session, tables: set[str]) -> bool:
    candidates = ["admin_credentials", "rooms", "authorized_users", "reservations", "unavailable_blocks"]
    for table_name in candidates:
        if table_name not in tables:
            continue
        try:
            count = db.execute(text(f"SELECT COUNT(*) FROM {table_name}")).scalar_one()
        except Exception:
            continue
        if int(count or 0) > 0:
            return True
    return False


def _ensure_academy_location_columns() -> None:
    """기존 기관 데이터를 유지한 채 위치 컬럼만 안전하게 추가한다."""
    inspector = inspect(engine)
    if "academies" not in set(inspector.get_table_names()):
        return

    existing_columns = {
        column["name"]
        for column in inspector.get_columns("academies")
    }
    statements: list[str] = []
    if "region" not in existing_columns:
        statements.append("ALTER TABLE academies ADD COLUMN region VARCHAR(30)")
    if "district" not in existing_columns:
        statements.append("ALTER TABLE academies ADD COLUMN district VARCHAR(60)")

    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _ensure_member_policy_columns() -> None:
    # create_all은 기존 테이블에 컬럼을 추가하지 않는다. 기존 이용자는 횟수 제한 없이 시작한다.
    flag = "BOOLEAN NOT NULL DEFAULT FALSE"
    columns = {"booking_blocked": flag}
    for name, field in MemberTicketSettings.model_fields.items():
        columns[name] = "INTEGER" if field.default is None else flag
    with engine.begin() as connection:
        existing = {col["name"] for col in inspect(connection).get_columns("academy_member_policies")}
        guard = "IF NOT EXISTS " if connection.dialect.name == "postgresql" else ""
        for name, definition in columns.items():
            if name not in existing:
                connection.execute(text(
                    f"ALTER TABLE academy_member_policies ADD COLUMN {guard}{name} {definition}"
                ))


def _ensure_room_booking_column() -> None:
    with engine.begin() as connection:
        columns = inspect(connection).get_columns("academy_rooms")
        if not any(column["name"] == "allow_concurrent_booking" for column in columns):
            guard = "IF NOT EXISTS " if connection.dialect.name == "postgresql" else ""
            connection.execute(text(
                f"ALTER TABLE academy_rooms ADD COLUMN {guard}allow_concurrent_booking BOOLEAN NOT NULL DEFAULT FALSE"
            ))


def _ensure_booking_unit_columns() -> None:
    additions = {
        "academy_room_schedules": {
            "booking_unit_minutes": "INTEGER NOT NULL DEFAULT 60",
            "booking_periods": "JSON NOT NULL DEFAULT '[]'",
        },
        "academy_reservations": {
            "booking_period_name": "VARCHAR(30)",
            "booking_period_group": "VARCHAR(36)",
        },
    }
    with engine.begin() as connection:
        guard = "IF NOT EXISTS " if connection.dialect.name == "postgresql" else ""
        for table, columns in additions.items():
            existing = {col["name"] for col in inspect(connection).get_columns(table)}
            for name, column_type in columns.items():
                if name not in existing:
                    connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {guard}{name} {column_type}"))


def _ensure_room_schedule_columns() -> None:
    """기존 Render DB의 운영시간 테이블에 새 설정 컬럼을 안전하게 추가한다."""
    inspector = inspect(engine)
    if "academy_room_schedules" not in set(inspector.get_table_names()):
        return

    existing_columns = {
        column["name"]
        for column in inspector.get_columns("academy_room_schedules")
    }
    statements: list[str] = []
    if "advance_booking_enabled" not in existing_columns:
        statements.append(
            "ALTER TABLE academy_room_schedules "
            "ADD COLUMN advance_booking_enabled BOOLEAN NOT NULL DEFAULT FALSE"
        )
    if "advance_booking_open_hour" not in existing_columns:
        statements.append(
            "ALTER TABLE academy_room_schedules "
            "ADD COLUMN advance_booking_open_hour INTEGER NOT NULL DEFAULT 20"
        )
    if "advance_booking_days" not in existing_columns:
        statements.append(
            "ALTER TABLE academy_room_schedules "
            "ADD COLUMN advance_booking_days INTEGER NOT NULL DEFAULT 1"
        )
    if "operating_days" not in existing_columns:
        statements.append(
            "ALTER TABLE academy_room_schedules "
            "ADD COLUMN operating_days INTEGER NOT NULL DEFAULT 127"
        )

    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def _migrate_legacy_single_academy():
    """
    기존 단일 기관용 테이블은 삭제하지 않고 그대로 보존한다.
    최초 1회만 새 다중 기관 테이블로 복사해 현재 기관 데이터가 사라지지 않게 한다.
    """
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    with SessionLocal() as db:
        if db.scalar(select(func.count(Academy.id))) not in (None, 0):
            return
        if not _has_legacy_data(db, tables):
            return

        academy = Academy(
            name=LEGACY_ACADEMY_NAME,
            recovery_name=LEGACY_RECOVERY_NAME,
            recovery_phone_last4=LEGACY_RECOVERY_PHONE_LAST4,
        )
        db.add(academy)
        db.flush()

        legacy_hash = None
        if "admin_credentials" in tables:
            row = db.execute(text("SELECT password_hash FROM admin_credentials WHERE id = 1")).mappings().first()
            if row:
                legacy_hash = row.get("password_hash")
        if not legacy_hash:
            initial_password = os.getenv("WEB_ADMIN_PASSWORD", "").strip()
            if initial_password:
                legacy_hash = hash_password(initial_password)
        if not legacy_hash:
            raise RuntimeError("기존 기관 관리자 비밀번호를 이전할 수 없습니다.")

        db.add(AdminCredential(academy_id=academy.id, password_hash=legacy_hash))

        room_map: dict[int, int] = {}
        if "rooms" in tables:
            rows = db.execute(text(
                "SELECT id, name, is_paused, pause_reason, is_deleted, created_at, updated_at FROM rooms ORDER BY id"
            )).mappings().all()
            for old in rows:
                room = Room(
                    academy_id=academy.id,
                    name=old["name"],
                    is_paused=bool(old["is_paused"]),
                    pause_reason=old["pause_reason"],
                    is_deleted=bool(old["is_deleted"]),
                    created_at=_legacy_datetime(old["created_at"]) or now_utc(),
                    updated_at=_legacy_datetime(old["updated_at"]) or now_utc(),
                )
                db.add(room)
                db.flush()
                room_map[int(old["id"])] = room.id

        if "authorized_users" in tables:
            rows = db.execute(text(
                "SELECT name, phone_last4, created_at FROM authorized_users ORDER BY id"
            )).mappings().all()
            for old in rows:
                db.add(AuthorizedUser(
                    academy_id=academy.id,
                    name=old["name"],
                    phone_last4=old["phone_last4"],
                    created_at=_legacy_datetime(old["created_at"]) or now_utc(),
                ))

        if "reservations" in tables:
            rows = db.execute(text(
                "SELECT id, room_id, nickname, phone_last4, start_at, end_at, cancelled_at, cancel_reason, created_at "
                "FROM reservations"
            )).mappings().all()
            for old in rows:
                new_room_id = room_map.get(int(old["room_id"]))
                if not new_room_id:
                    continue
                db.add(Reservation(
                    id=str(old["id"]),
                    academy_id=academy.id,
                    room_id=new_room_id,
                    nickname=old["nickname"],
                    phone_last4=old["phone_last4"],
                    start_at=_legacy_datetime(old["start_at"]),
                    end_at=_legacy_datetime(old["end_at"]),
                    cancelled_at=_legacy_datetime(old["cancelled_at"]),
                    cancel_reason=old["cancel_reason"],
                    created_at=_legacy_datetime(old["created_at"]) or now_utc(),
                ))

        if "unavailable_blocks" in tables:
            rows = db.execute(text(
                "SELECT id, room_id, start_at, end_at, reason, created_at FROM unavailable_blocks"
            )).mappings().all()
            for old in rows:
                new_room_id = room_map.get(int(old["room_id"]))
                if not new_room_id:
                    continue
                db.add(UnavailableBlock(
                    id=str(old["id"]),
                    academy_id=academy.id,
                    room_id=new_room_id,
                    start_at=_legacy_datetime(old["start_at"]),
                    end_at=_legacy_datetime(old["end_at"]),
                    reason=old["reason"],
                    created_at=_legacy_datetime(old["created_at"]) or now_utc(),
                ))

        db.commit()


NOTICE_TYPES = {"regular", "emergency"}


def _normalize_notice_type(value: str) -> str:
    notice_type = value.strip().lower()
    if notice_type not in NOTICE_TYPES:
        raise HTTPException(status_code=422, detail="공지 종류를 확인해 주세요.")
    return notice_type


def _notice_state(db: Session, notice_type: str) -> dict:
    row = db.execute(
        select(notice_settings_table).where(
            notice_settings_table.c.notice_type == notice_type
        )
    ).mappings().first()
    if row is None:
        return {"enabled": False, "content": ""}
    return {
        "enabled": bool(row["enabled"]),
        "content": str(row["content"] or ""),
    }


def _save_notice_state(
    db: Session,
    notice_type: str,
    *,
    content: str | None = None,
    enabled: bool | None = None,
) -> dict:
    current = _notice_state(db, notice_type)
    next_content = current["content"] if content is None else content
    next_enabled = current["enabled"] if enabled is None else bool(enabled)
    now = now_utc()

    exists = db.execute(
        select(notice_settings_table.c.notice_type).where(
            notice_settings_table.c.notice_type == notice_type
        )
    ).first() is not None

    if exists:
        db.execute(
            notice_settings_table.update()
            .where(notice_settings_table.c.notice_type == notice_type)
            .values(
                content=next_content,
                enabled=1 if next_enabled else 0,
                updated_at=now,
            )
        )
    else:
        db.execute(
            notice_settings_table.insert().values(
                notice_type=notice_type,
                content=next_content,
                enabled=1 if next_enabled else 0,
                updated_at=now,
            )
        )
    db.commit()
    return {"enabled": next_enabled, "content": next_content}


def _academy_notice_state(db: Session, academy_id: int) -> dict:
    row = db.execute(
        select(academy_notice_settings_table).where(
            academy_notice_settings_table.c.academy_id == academy_id
        )
    ).mappings().first()
    if row is None:
        return {"academy_id": academy_id, "content": "", "enabled": False}
    return {
        "academy_id": academy_id,
        "content": str(row["content"] or ""),
        "enabled": bool(row["enabled"]),
    }


def _save_academy_notice_state(
    db: Session,
    academy_id: int,
    *,
    content: str,
    enabled: bool,
) -> dict:
    values = {
        "content": content,
        "enabled": 1 if enabled else 0,
        "updated_at": now_utc(),
    }
    insert_values = {"academy_id": academy_id, **values}
    dialect_name = db.get_bind().dialect.name
    if dialect_name == "postgresql":
        statement = postgresql_insert(academy_notice_settings_table).values(**insert_values)
        db.execute(
            statement.on_conflict_do_update(
                index_elements=[academy_notice_settings_table.c.academy_id],
                set_=values,
            )
        )
    elif dialect_name == "sqlite":
        statement = sqlite_insert(academy_notice_settings_table).values(**insert_values)
        db.execute(
            statement.on_conflict_do_update(
                index_elements=[academy_notice_settings_table.c.academy_id],
                set_=values,
            )
        )
    else:
        updated = db.execute(
            academy_notice_settings_table.update()
            .where(academy_notice_settings_table.c.academy_id == academy_id)
            .values(**values)
        )
        if not updated.rowcount:
            db.execute(academy_notice_settings_table.insert().values(**insert_values))
    db.commit()
    return {"academy_id": academy_id, "content": content, "enabled": bool(enabled)}


def _seed_notice_settings_from_existing_files() -> None:
    """최초 적용 시 기존 txt 공지 내용/ON-OFF 상태를 DB로 한 번만 옮긴다."""
    sources = {
        "regular": (BASE_DIR / "admin_notice.txt", BASE_DIR / "admin_notice_off.txt"),
        "emergency": (
            BASE_DIR / "admin_emergency_notice.txt",
            BASE_DIR / "admin_emergency_notice_off.txt",
        ),
    }
    with SessionLocal() as db:
        for notice_type, (active_path, inactive_path) in sources.items():
            exists = db.execute(
                select(notice_settings_table.c.notice_type).where(
                    notice_settings_table.c.notice_type == notice_type
                )
            ).first() is not None
            if exists:
                continue

            enabled = False
            content = ""
            if active_path.exists():
                enabled = True
                content = active_path.read_text(encoding="utf-8").strip()
            elif inactive_path.exists():
                content = inactive_path.read_text(encoding="utf-8").strip()

            db.execute(
                notice_settings_table.insert().values(
                    notice_type=notice_type,
                    content=content,
                    enabled=1 if enabled and bool(content) else 0,
                    updated_at=now_utc(),
                )
            )
        db.commit()


async def _verify_notice_management_key(license_key: str) -> str:
    candidate = license_key.strip()
    if "kyh" not in candidate.lower():
        raise HTTPException(status_code=403, detail="공지 관리 권한이 없는 인증키입니다.")
    try:
        verified = await verify_license_key(candidate)
    except AuthNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not verified:
        raise HTTPException(status_code=401, detail="인증키를 확인해 주세요.")
    return candidate


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)
    _seed_notice_settings_from_existing_files()
    _ensure_academy_location_columns()
    _ensure_member_policy_columns()
    _ensure_room_booking_column()
    _ensure_room_schedule_columns()
    _ensure_booking_unit_columns()
    _migrate_legacy_single_academy()

    if os.getenv("RENDER") == "true":
        if not os.getenv("ADMIN_SESSION_SECRET"):
            raise RuntimeError("Render production requires ADMIN_SESSION_SECRET.")
        if os.getenv("DATABASE_URL", "").startswith("sqlite"):
            raise RuntimeError("Render production must use Postgres DATABASE_URL, not local SQLite.")

    yield


app = FastAPI(
    title="연습실 예약 시스템 서버",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
def health():
    return {"ok": True, "service": "recording-room-reservation-api"}


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse(url="/admin")


# -----------------------------
# Academy registration / selection
# -----------------------------

@app.get("/api/v1/academies")
def list_academies(db: Session = Depends(get_db)):
    rows = db.scalars(
        select(Academy).where(Academy.is_active.is_(True)).order_by(Academy.name.asc(), Academy.id.asc())
    ).all()
    return [academy_dict(row) for row in rows]


@app.post("/api/v1/academy-registration/verify")
async def verify_academy_registration_key(payload: AcademyRegistrationVerifyRequest):
    try:
        verified = await verify_license_key(payload.license_key)
    except AuthNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if not verified:
        raise HTTPException(status_code=401, detail="인증키를 확인해 주세요.")

    return {
        "verified": True,
        "registration_token": create_academy_registration_token(),
    }


@app.post("/api/v1/academies", status_code=201)
def register_academy(payload: AcademyCreateRequest, db: Session = Depends(get_db)):
    verify_academy_registration_token(payload.registration_token)

    academy_name = payload.academy_name.strip()
    recovery_name = payload.recovery_name.strip()
    region, district = _validate_academy_location(payload.region, payload.district)

    if db.scalar(select(Academy).where(Academy.name == academy_name)) is not None:
        raise HTTPException(status_code=409, detail="이미 등록된 기관명입니다.")

    academy = Academy(
        name=academy_name,
        region=region,
        district=district,
        recovery_name=recovery_name,
        recovery_phone_last4=payload.recovery_phone_last4,
    )
    db.add(academy)
    try:
        db.flush()
        db.add(AdminCredential(
            academy_id=academy.id,
            password_hash=hash_password(payload.admin_password),
        ))
        db.commit()
        db.refresh(academy)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 등록된 기관명입니다.")

    return academy_dict(academy)


@app.post("/api/v1/academy-management/verify")
async def verify_academy_management_key(payload: AcademyRegistrationVerifyRequest):
    candidate = payload.license_key.strip()
    if "kyh" not in candidate.lower():
        raise HTTPException(status_code=401, detail="사용할 수 없는 인증키입니다.")

    try:
        verified = await verify_license_key(candidate)
    except AuthNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if not verified:
        raise HTTPException(status_code=401, detail="인증키를 확인해 주세요.")

    return {
        "verified": True,
        "management_token": create_academy_management_token(),
    }


@app.post("/api/v1/academy-management/list")
def list_academies_for_management(payload: AcademyManagementRequest, db: Session = Depends(get_db)):
    # 기관 삭제 버튼에서 kyh 포함 인증키 확인 후 발급된 기관 관리 전용 토큰만 허용한다.
    verify_academy_management_token(payload.registration_token)
    rows = db.scalars(
        select(Academy).order_by(Academy.name.asc(), Academy.id.asc())
    ).all()
    return [academy_management_dict(row) for row in rows]


def _get_academy_for_management(db: Session, academy_id: int) -> Academy:
    academy = db.get(Academy, academy_id)
    if academy is None:
        raise HTTPException(status_code=404, detail="등록된 기관을 찾을 수 없습니다.")
    return academy


def _delete_legacy_academy_data_if_needed(db: Session, academy_name: str) -> None:
    # 최초 단일 기관 데이터를 다중 기관 DB로 이전했던 기관을 삭제/이름변경하는 경우,
    # 남아 있는 구형 테이블 데이터도 함께 지워 서버 재시작 때 다시 복원되지 않게 한다.
    if academy_name != LEGACY_ACADEMY_NAME:
        return

    tables = set(inspect(engine).get_table_names())
    for table_name in (
        "unavailable_blocks",
        "reservations",
        "authorized_users",
        "rooms",
        "admin_credentials",
    ):
        if table_name in tables:
            db.execute(text(f"DELETE FROM {table_name}"))


@app.post("/api/v1/academy-management/update")
def update_academy(payload: AcademyUpdateRequest, db: Session = Depends(get_db)):
    verify_academy_management_token(payload.registration_token)
    academy = _get_academy_for_management(db, payload.academy_id)
    new_name = payload.academy_name.strip()

    if not new_name:
        raise HTTPException(status_code=422, detail="기관명을 입력해 주세요.")
    if db.scalar(select(Academy).where(Academy.name == new_name, Academy.id != academy.id)) is not None:
        raise HTTPException(status_code=409, detail="이미 등록된 기관명입니다.")

    # 기존 이름수정 API 호출도 깨지지 않게 지역값은 둘 다 전달된 경우에만 변경한다.
    new_region = academy.region
    new_district = academy.district
    if payload.region is not None or payload.district is not None:
        if payload.region is None or payload.district is None:
            raise HTTPException(status_code=422, detail="지역과 시·군·구를 모두 선택해 주세요.")
        new_region, new_district = _validate_academy_location(payload.region, payload.district)

    if academy.name == new_name and academy.region == new_region and academy.district == new_district:
        return academy_management_dict(academy)

    old_name = academy.name
    academy.name = new_name
    academy.region = new_region
    academy.district = new_district
    try:
        if old_name != new_name:
            _delete_legacy_academy_data_if_needed(db, old_name)
        db.commit()
        db.refresh(academy)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 등록된 기관명입니다.")
    return academy_management_dict(academy)


@app.post("/api/v1/academy-management/status")
def set_academy_status(payload: AcademyStatusRequest, db: Session = Depends(get_db)):
    verify_academy_management_token(payload.registration_token)
    academy = _get_academy_for_management(db, payload.academy_id)
    academy.is_active = bool(payload.is_active)
    db.add(academy)
    db.commit()
    db.refresh(academy)
    return academy_management_dict(academy)


@app.post("/api/v1/academy-management/notice")
def academy_notice_for_management(
    payload: AcademyNoticeManagementPayload,
    db: Session = Depends(get_db),
):
    verify_academy_management_token(payload.registration_token)
    _get_academy_for_management(db, payload.academy_id)
    return _academy_notice_state(db, payload.academy_id)


@app.post("/api/v1/academy-management/notice/apply")
def apply_academy_notice_for_management(
    payload: AcademyNoticeManagementApplyPayload,
    db: Session = Depends(get_db),
):
    verify_academy_management_token(payload.registration_token)
    _get_academy_for_management(db, payload.academy_id)
    content = payload.content.strip()
    if payload.enabled and not content:
        raise HTTPException(status_code=422, detail="공지 내용을 입력해 주세요.")
    return _save_academy_notice_state(
        db,
        payload.academy_id,
        content=content,
        enabled=payload.enabled,
    )


@app.post("/api/v1/academy-management/delete")
def delete_academy(payload: AcademyDeleteRequest, db: Session = Depends(get_db)):
    # 기관 관리 팝업 진입 시 받은 전용 토큰을 사용하므로 내부 기능에서는 인증키를 다시 묻지 않는다.
    verify_academy_management_token(payload.registration_token)
    academy = _get_academy_for_management(db, payload.academy_id)
    academy_name = academy.name

    # 기관에 속한 자료를 자식 -> 부모 순서로 명시적으로 삭제한다.
    db.execute(delete(UnavailableBlock).where(UnavailableBlock.academy_id == academy.id))
    db.execute(delete(manual_practice_journals_table).where(manual_practice_journals_table.c.academy_id == academy.id))
    db.execute(delete(practice_journals_table).where(practice_journals_table.c.academy_id == academy.id))
    db.execute(delete(MemberTicketUse).where(MemberTicketUse.academy_id == academy.id))
    db.execute(delete(Reservation).where(Reservation.academy_id == academy.id))
    db.execute(delete(MemberPolicy).where(MemberPolicy.academy_id == academy.id))
    db.execute(delete(MemberCategory).where(MemberCategory.academy_id == academy.id))
    db.execute(delete(AuthorizedUser).where(AuthorizedUser.academy_id == academy.id))
    db.execute(delete(academy_notice_settings_table).where(academy_notice_settings_table.c.academy_id == academy.id))
    db.execute(delete(AdminCredential).where(AdminCredential.academy_id == academy.id))
    db.execute(delete(RoomSchedule).where(RoomSchedule.academy_id == academy.id))
    db.execute(delete(Room).where(Room.academy_id == academy.id))
    db.delete(academy)

    _delete_legacy_academy_data_if_needed(db, academy_name)
    db.commit()

    return {
        "deleted": True,
        "academy_id": payload.academy_id,
        "academy_name": academy_name,
    }


# -----------------------------
# App authentication
# -----------------------------

@app.post("/api/v1/auth/login")
def user_app_login(payload: UserLoginRequest, db: Session = Depends(get_db)):
    academy = get_academy(db, payload.academy_id)
    name = payload.name.strip()
    row = db.scalar(
        select(AuthorizedUser).where(
            AuthorizedUser.academy_id == academy.id,
            AuthorizedUser.name == name,
            AuthorizedUser.phone_last4 == payload.phone_last4,
        )
    )
    if row is None:
        raise HTTPException(status_code=401, detail="선택한 기관에 등록된 이름과 전화번호 끝 4자리를 확인해 주세요.")

    policy = _get_member_policy(db, row, create=False)
    category = _validate_category_for_academy(db, academy.id, policy.category_id) if policy and policy.category_id else None

    return {
        "academy_id": academy.id,
        "academy_name": academy.name,
        "access_token": create_app_token(academy.id, academy.name, row.name, row.phone_last4),
        "token_type": "bearer",
        "role": "user",
        "name": row.name,
        "phone_last4": row.phone_last4,
        "category_id": policy.category_id if policy else None,
        "category_name": category.name if category else None,
        "booking_limit_hours": policy.booking_limit_hours if policy else None,
        "allow_additional_booking": bool(policy.allow_additional_booking) if policy else False,
        "booking_blocked": bool(policy and policy.booking_blocked),
        "ticket_limits_enabled": bool(policy and policy.ticket_limits_enabled),
    }


@app.post("/api/v1/auth/admin-login")
def admin_app_login(payload: AdminLoginRequest, db: Session = Depends(get_db)):
    academy = get_academy(db, payload.academy_id)
    credential = get_admin_credential(db, academy.id)
    role = "admin"
    password_hash = credential.password_hash

    if not verify_password(payload.password, credential.password_hash):
        subadmin = get_subadmin_credential(db, academy.id)
        if subadmin is None or not verify_password(payload.password, subadmin.password_hash):
            raise HTTPException(status_code=401, detail="관리자 또는 서브관리자 비밀번호가 올바르지 않습니다.")
        role = "subadmin"
        password_hash = subadmin.password_hash

    return {
        "academy_id": academy.id,
        "academy_name": academy.name,
        "access_token": create_admin_app_token(academy.id, academy.name, password_hash, role=role),
        "token_type": "bearer",
        "role": "admin",
        "admin_role": role,
        "name": None,
        "phone_last4": None,
    }


def _sorted_rooms(db: Session, academy_id: int, include_deleted: bool = False) -> list[Room]:
    stmt = select(Room).where(Room.academy_id == academy_id)
    if not include_deleted:
        stmt = stmt.where(Room.is_deleted.is_(False))
    rows = db.scalars(stmt.order_by(Room.id.asc())).all()
    order_rows = db.execute(
        select(
            room_orders_table.c.room_id,
            room_orders_table.c.sort_order,
        ).where(room_orders_table.c.academy_id == academy_id)
    ).all()
    order_map = {int(room_id): int(sort_order) for room_id, sort_order in order_rows}
    rows.sort(key=lambda row: (order_map.get(row.id, 2_147_483_647), row.id))
    return rows


# -----------------------------
# Public iOS app API
# -----------------------------

@app.get("/api/v1/bootstrap")
def bootstrap(request: Request, db: Session = Depends(get_db)):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    academy = get_academy(db, academy_id)
    rooms = _sorted_rooms(db, academy_id)
    schedules = {
        row.room_id: row
        for row in db.scalars(
            select(RoomSchedule).where(RoomSchedule.academy_id == academy_id)
        ).all()
    }

    user = db.scalar(
        select(AuthorizedUser).where(
            AuthorizedUser.academy_id == academy_id,
            AuthorizedUser.name == auth.get("name"),
            AuthorizedUser.phone_last4 == auth.get("phone_last4"),
        )
    )
    policy = _get_member_policy(db, user, create=False) if user else None
    category = (
        _validate_category_for_academy(db, academy_id, policy.category_id)
        if policy and policy.category_id
        else None
    )

    return {
        "academy_id": academy.id,
        "academy_name": academy.name,
        "server_time": now_utc(),
        "booking_limit_months": 3,
        "user_name": auth.get("name"),
        "phone_last4": auth.get("phone_last4"),
        "category_id": policy.category_id if policy else None,
        "category_name": category.name if category else None,
        "booking_limit_hours": policy.booking_limit_hours if policy else None,
        "allow_additional_booking": bool(policy.allow_additional_booking) if policy else False,
        "booking_blocked": bool(policy and policy.booking_blocked),
        "ticket_limits_enabled": bool(policy and policy.ticket_limits_enabled),
        "rooms": [room_dict(r, schedules.get(r.id)) for r in rooms],
    }


@app.get("/api/v1/rooms")
def list_rooms(request: Request, db: Session = Depends(get_db)):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    rooms = _sorted_rooms(db, academy_id)
    schedules = {
        row.room_id: row
        for row in db.scalars(
            select(RoomSchedule).where(RoomSchedule.academy_id == academy_id)
        ).all()
    }
    return [room_dict(r, schedules.get(r.id)) for r in rooms]


@app.get("/api/v1/reservations")
def list_public_reservations(
    request: Request,
    room_id: int | None = None,
    from_at: datetime | None = Query(default=None),
    to_at: datetime | None = Query(default=None),
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]

    # 기존 앱은 반환된 모든 예약을 잠긴 시간으로 처리한다. 동시 예약 방은
    # 본인 일정만 내려주며 관리자 전체 현황과 /my-reservations에는 영향이 없다.
    mine = (Reservation.nickname == auth.get("name")) & (Reservation.phone_last4 == auth.get("phone_last4"))
    stmt = select(Reservation, Room.name, mine.label("is_mine")).join(
        Room, Room.id == Reservation.room_id
    ).where(
        Reservation.academy_id == academy_id,
        Room.academy_id == academy_id,
        Reservation.cancelled_at.is_(None),
        Room.allow_concurrent_booking.is_(False) | mine,
    )
    if room_id is not None:
        stmt = stmt.where(Reservation.room_id == room_id)
    if from_at is not None:
        if from_at.tzinfo is None:
            raise HTTPException(status_code=422, detail="from_at에는 시간대가 필요합니다.")
        stmt = stmt.where(Reservation.end_at > normalize_utc(from_at))
    if to_at is not None:
        if to_at.tzinfo is None:
            raise HTTPException(status_code=422, detail="to_at에는 시간대가 필요합니다.")
        stmt = stmt.where(Reservation.start_at < normalize_utc(to_at))

    result = []
    for reservation, room_name, is_mine in db.execute(stmt.order_by(Reservation.start_at.asc())):
        item = public_reservation(reservation)
        item["room_name"] = room_name
        item["is_mine"] = is_mine
        result.append(item)
    return result


@app.get("/api/v1/blocks")
def list_public_blocks(
    request: Request,
    room_id: int | None = None,
    from_at: datetime | None = Query(default=None),
    to_at: datetime | None = Query(default=None),
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]

    stmt = select(UnavailableBlock).where(UnavailableBlock.academy_id == academy_id)
    if room_id is not None:
        stmt = stmt.where(UnavailableBlock.room_id == room_id)
    if from_at is not None:
        if from_at.tzinfo is None:
            raise HTTPException(status_code=422, detail="from_at에는 시간대가 포함되어야 합니다.")
        stmt = stmt.where(UnavailableBlock.end_at > normalize_utc(from_at))
    if to_at is not None:
        if to_at.tzinfo is None:
            raise HTTPException(status_code=422, detail="to_at에는 시간대가 포함되어야 합니다.")
        stmt = stmt.where(UnavailableBlock.start_at < normalize_utc(to_at))

    rows = db.scalars(stmt.order_by(UnavailableBlock.start_at.asc())).all()
    result = [
        {
            "id": b.id,
            "room_id": b.room_id,
            "start_at": b.start_at,
            "end_at": b.end_at,
            "reason": b.reason,
            "system_generated": False,
        }
        for b in rows
    ]

    # 기존 iOS 앱은 예약불가 목록을 이용해 시간 버튼을 비활성화하므로,
    # 오픈/마감시간 바깥 구간도 서버가 예약불가 항목처럼 동적으로 내려준다.
    local_now = now_utc().astimezone(BOOKING_TIMEZONE)
    synthetic_from = from_at or datetime.combine(local_now.date(), time.min, tzinfo=BOOKING_TIMEZONE)
    synthetic_to = to_at or (synthetic_from + relativedelta(months=3) + timedelta(days=1))
    if synthetic_from.tzinfo is None or synthetic_to.tzinfo is None:
        raise HTTPException(status_code=422, detail="예약불가 조회 시간에는 시간대가 포함되어야 합니다.")

    room_stmt = select(Room).where(
        Room.academy_id == academy_id,
        Room.is_deleted.is_(False),
    )
    if room_id is not None:
        room_stmt = room_stmt.where(Room.id == room_id)
    room_rows = db.scalars(room_stmt).all()
    # 기존 앱의 시간 선택 화면에도 이 이용자에게만 예약 불가 구간을 내려준다.
    if _app_booking_blocked(db, auth) and synthetic_to > synthetic_from:
        # 양쪽 앱의 3개월 조회는 마지막 선택 가능일의 00:00에 끝난다.
        blocked_until = synthetic_to
        if synthetic_to == synthetic_from.astimezone(BOOKING_TIMEZONE) + relativedelta(months=3):
            blocked_until += timedelta(days=1)
        result.extend({
            "id": f"member-blocked-{room.id}",
            "room_id": room.id,
            "start_at": synthetic_from.astimezone(timezone.utc),
            "end_at": blocked_until.astimezone(timezone.utc),
            "reason": BOOKING_BLOCKED_MESSAGE,
            "system_generated": True,
        } for room in room_rows)
        result.sort(key=lambda item: _aware_utc(item["start_at"]))
        return result
    schedule_map = {
        row.room_id: row
        for row in db.scalars(
            select(RoomSchedule).where(RoomSchedule.academy_id == academy_id)
        ).all()
    }
    for room in room_rows:
        room_schedule = schedule_map.get(room.id)
        result.extend(
            _schedule_blocks_for_range(
                room,
                room_schedule,
                synthetic_from,
                synthetic_to,
            )
        )
        result.extend(
            _member_booking_window_blocks_for_range(
                room,
                room_schedule,
                synthetic_from,
                synthetic_to,
                now_utc(),
            )
        )

    result.sort(key=lambda item: _aware_utc(item["start_at"]))
    return result


@app.post("/api/v1/reservations", status_code=201)
def create_reservation(
    payload: ReservationCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]

    start = normalize_utc(payload.start_at)
    end = normalize_utc(payload.end_at)
    now = now_utc()
    max_start = now + relativedelta(months=3)

    if start > max_start:
        raise HTTPException(status_code=409, detail="예약은 현재 시점부터 최대 3개월까지만 가능합니다.")

    try:
        _begin_member_write(db)
        user = _find_logged_in_user_for_update(db, auth)
        policy = _require_booking_allowed(db, user)
        used_on = _check_ticket(db, policy, "booking", now_utc())

        room = db.scalar(
            select(Room)
            .where(
                Room.id == payload.room_id,
                Room.academy_id == academy_id,
                Room.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if room is None:
            raise HTTPException(status_code=404, detail="연습실을 찾을 수 없습니다.")
        if room.is_paused:
            raise HTTPException(
                status_code=409,
                detail=room.pause_reason or "현재 이 연습실은 일시 사용중지 상태입니다.",
            )

        schedule = _get_room_schedule(db, room, create=False)
        _enforce_member_room_booking_window(start, end, schedule, now)
        if not _is_within_room_schedule(start, end, schedule):
            raise HTTPException(status_code=409, detail=_operating_hours_error(schedule, start))

        period_name = _validate_booking_slot(schedule, start, end)
        _enforce_member_booking_policy(db, user, start, end, period_name=period_name)

        if _has_room_conflict(db, room, start, end, user.name, user.phone_last4):
            raise HTTPException(status_code=409, detail="이미 예약된 시간과 겹칩니다.")

        conflict_block = db.scalar(
            select(UnavailableBlock).where(
                UnavailableBlock.academy_id == academy_id,
                UnavailableBlock.room_id == room.id,
                UnavailableBlock.start_at < end,
                UnavailableBlock.end_at > start,
            )
        )
        if conflict_block:
            raise HTTPException(status_code=409, detail="관리자가 예약불가로 지정한 시간입니다.")

        reservation = Reservation(
            academy_id=academy_id,
            room_id=room.id,
            nickname=user.name,
            phone_last4=user.phone_last4,
            booking_period_name=period_name,
            start_at=start,
            end_at=end,
        )
        db.add(reservation)
        if used_on is not None:
            db.flush()
            _record_ticket(db, user, reservation.id, "booking", used_on)
        db.commit()
        db.refresh(reservation)
        return public_reservation(reservation)
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


@app.get("/api/v1/my-reservations")
def list_my_reservations(
    request: Request,
    include_cancelled: bool = False,
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    booking_blocked = _app_booking_blocked(db, auth)
    stmt = select(Reservation).where(
        Reservation.academy_id == academy_id,
        Reservation.nickname == auth.get("name"),
        Reservation.phone_last4 == auth.get("phone_last4"),
    )
    if not include_cancelled:
        stmt = stmt.where(Reservation.cancelled_at.is_(None))

    rows = db.scalars(stmt.order_by(Reservation.start_at.desc())).all()
    room_names = {
        room.id: room.name
        for room in db.scalars(select(Room).where(Room.academy_id == academy_id)).all()
    }
    result = []
    for row in rows:
        item = public_reservation(row)
        item["room_name"] = room_names.get(row.room_id)
        current = now_utc()
        item["can_move"] = (
            not booking_blocked
            and row.cancelled_at is None
            and _aware_utc(row.end_at) > current
        )
        result.append(item)
    return result



@app.patch("/api/v1/reservations/{reservation_id}")
def update_my_reservation(
    reservation_id: str,
    payload: AdminReservationUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    """예약 시작 전 본인 예약의 연습실/날짜/시간을 변경한다.

    기존 예약 1건을 수정하므로 기존 예약은 충돌/이용자 예약시간 계산에서 제외한다.
    이용이 시작된 뒤에는 기존 '남은 시간 연습실 이동' / '이용 종료' 기능을 사용한다.
    """
    auth = require_app_token(request)
    academy_id = auth["academy_id"]

    try:
        _begin_member_write(db)
        row = db.scalar(
            select(Reservation)
            .where(
                Reservation.id == reservation_id,
                Reservation.academy_id == academy_id,
                Reservation.nickname == auth.get("name"),
                Reservation.phone_last4 == auth.get("phone_last4"),
            )
            .with_for_update()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="본인 예약을 찾을 수 없습니다.")
        if row.cancelled_at is not None:
            raise HTTPException(status_code=409, detail="취소된 예약은 변경할 수 없습니다.")
        if _is_early_ended(row):
            raise HTTPException(status_code=409, detail="이용중 종료된 예약은 변경할 수 없습니다.")

        current = now_utc()
        if _aware_utc(row.start_at) <= current:
            raise HTTPException(
                status_code=409,
                detail="이미 시작된 예약은 시간을 변경할 수 없습니다. 이용 중에는 남은 시간 연습실 이동 또는 이용 종료를 이용해 주세요.",
            )

        room_id = payload.room_id if payload.room_id is not None else row.room_id
        start = normalize_utc(payload.start_at) if payload.start_at is not None else _aware_utc(row.start_at)
        end = normalize_utc(payload.end_at) if payload.end_at is not None else _aware_utc(row.end_at)

        if end <= start:
            raise HTTPException(status_code=422, detail="종료 시간은 시작 시간보다 뒤여야 합니다.")
        if start > current + relativedelta(months=3):
            raise HTTPException(status_code=409, detail="예약은 현재 시점부터 최대 3개월까지만 변경할 수 있습니다.")

        user = _find_logged_in_user_for_update(db, auth)
        _require_booking_allowed(db, user)

        room = db.scalar(
            select(Room)
            .where(
                Room.id == room_id,
                Room.academy_id == academy_id,
                Room.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if room is None:
            raise HTTPException(status_code=404, detail="연습실을 찾을 수 없습니다.")
        if room.is_paused:
            raise HTTPException(status_code=409, detail=room.pause_reason or "해당 연습실은 현재 사용중지 상태입니다.")

        schedule = _get_room_schedule(db, room, create=False)
        _enforce_member_room_booking_window(start, end, schedule, current)
        if not _is_within_room_schedule(start, end, schedule):
            raise HTTPException(status_code=409, detail=_operating_hours_error(schedule, start))

        period_name = _validate_booking_slot(schedule, start, end)
        _enforce_member_booking_policy(db, user, start, end, row.id, period_name=period_name)

        if _has_room_conflict(db, room, start, end, row.nickname, row.phone_last4, row.id):
            raise HTTPException(status_code=409, detail="변경하려는 시간에 이미 다른 예약이 있습니다.")

        conflict_block = db.scalar(
            select(UnavailableBlock).where(
                UnavailableBlock.academy_id == academy_id,
                UnavailableBlock.room_id == room.id,
                UnavailableBlock.start_at < end,
                UnavailableBlock.end_at > start,
            )
        )
        if conflict_block:
            raise HTTPException(status_code=409, detail="변경하려는 시간은 예약불가로 지정되어 있습니다.")

        # 분할 이동한 기록의 시간을 새로 지정하면 원래 교시와 별도로 집계한다.
        if row.booking_period_group and (start != _aware_utc(row.start_at) or end != _aware_utc(row.end_at)):
            row.booking_period_group = None
        row.room_id = room.id
        row.booking_period_name = period_name
        row.start_at = start
        row.end_at = end
        db.commit()
        db.refresh(row)

        item = public_reservation(row)
        item["room_name"] = room.name
        item["can_move"] = True
        return item
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


@app.patch("/api/v1/reservations/{reservation_id}/move")
def move_my_reservation(
    reservation_id: str,
    payload: ReservationMoveRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]

    try:
        _begin_member_write(db)
        reservation = db.scalar(
            select(Reservation)
            .where(
                Reservation.id == reservation_id,
                Reservation.academy_id == academy_id,
                Reservation.nickname == auth.get("name"),
                Reservation.phone_last4 == auth.get("phone_last4"),
            )
            .with_for_update()
        )
        if reservation is None:
            raise HTTPException(status_code=404, detail="본인 예약을 찾을 수 없습니다.")
        if reservation.cancelled_at is not None:
            raise HTTPException(status_code=409, detail="취소된 예약은 이동할 수 없습니다.")

        user = _find_logged_in_user_for_update(db, auth)
        _require_booking_allowed(db, user)
        current = now_utc()
        reservation_start = _aware_utc(reservation.start_at)
        reservation_end = _aware_utc(reservation.end_at)
        if reservation_end <= current:
            raise HTTPException(status_code=409, detail="이미 종료된 예약은 이동할 수 없습니다.")

        # 예약 시작 전이면 기존처럼 예약 전체를 이동한다.
        # 이미 이용 중이면 '지금부터 종료시간까지' 남은 구간만 새 연습실로 이동한다.
        move_start = reservation_start if current < reservation_start else current

        if payload.room_id == reservation.room_id:
            item = public_reservation(reservation)
            room_name = db.scalar(
                select(Room.name).where(
                    Room.id == reservation.room_id,
                    Room.academy_id == academy_id,
                )
            )
            item["room_name"] = room_name
            item["can_move"] = True
            return item

        room = db.scalar(
            select(Room)
            .where(
                Room.id == payload.room_id,
                Room.academy_id == academy_id,
                Room.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if room is None:
            raise HTTPException(status_code=404, detail="이동할 연습실을 찾을 수 없습니다.")
        if room.is_paused:
            raise HTTPException(status_code=409, detail=room.pause_reason or "해당 연습실은 현재 사용중지 상태입니다.")

        schedule = _get_room_schedule(db, room, create=False)
        if current < reservation_start:
            _enforce_member_room_booking_window(move_start, reservation_end, schedule, current)
        if not _is_within_room_schedule(move_start, reservation_end, schedule):
            raise HTTPException(status_code=409, detail=_operating_hours_error(schedule, move_start))

        period_name = _validate_booking_slot(
            schedule, move_start, reservation_end, in_progress=current > reservation_start,
        )
        # 시간제와 교시제 사이의 이동은 대상 한도를 확인한다. 같은 방식은 재차 차감하지 않는다.
        if bool(period_name) != bool(reservation.booking_period_name):
            _enforce_member_booking_policy(
                db, user, move_start, reservation_end, reservation.id,
                period_name=period_name, period_group=reservation.booking_period_group,
            )

        if _has_room_conflict(
            db, room, move_start, reservation_end, reservation.nickname, reservation.phone_last4, reservation.id,
        ):
            raise HTTPException(status_code=409, detail="이동하려는 연습실에 남은 이용시간과 겹치는 예약이 있습니다.")

        conflict_block = db.scalar(
            select(UnavailableBlock).where(
                UnavailableBlock.academy_id == academy_id,
                UnavailableBlock.room_id == room.id,
                UnavailableBlock.start_at < reservation_end,
                UnavailableBlock.end_at > move_start,
            )
        )
        if conflict_block:
            raise HTTPException(status_code=409, detail="이동하려는 연습실은 남은 이용시간 중 예약불가 시간이 있습니다.")

        if current <= reservation_start:
            # 시작 시각과 정확히 같을 때도 이용 시간이 0인 기록을 남기지 않는다.
            reservation.room_id = room.id
            reservation.booking_period_name = period_name
            db.commit()
            db.refresh(reservation)
            moved_reservation = reservation
        else:
            # 이용 중: 현재 연습실의 사용 이력은 보존하고 현재 시각에서 예약을 분리한다.
            original_end = reservation.end_at
            reservation.end_at = move_start
            if reservation.booking_period_name or period_name:
                reservation.booking_period_group = reservation.booking_period_group or str(uuid.uuid4())

            moved_reservation = Reservation(
                academy_id=academy_id,
                room_id=room.id,
                nickname=reservation.nickname,
                phone_last4=reservation.phone_last4,
                booking_period_name=period_name,
                booking_period_group=reservation.booking_period_group,
                start_at=move_start,
                end_at=original_end,
            )
            db.add(moved_reservation)
            db.commit()
            db.refresh(moved_reservation)

        item = public_reservation(moved_reservation)
        item["room_name"] = room.name
        item["can_move"] = _aware_utc(moved_reservation.end_at) > now_utc()
        return item
    except HTTPException:
        db.rollback()
        raise



@app.post("/api/v1/reservations/{reservation_id}/cancel")
def cancel_my_reservation(
    reservation_id: str,
    payload: CancelRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=422, detail="취소 사유를 입력해 주세요.")

    _begin_member_write(db)
    row = db.scalar(
        select(Reservation).where(
            Reservation.id == reservation_id,
            Reservation.academy_id == academy_id,
            Reservation.nickname == auth.get("name"),
            Reservation.phone_last4 == auth.get("phone_last4"),
        ).with_for_update()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="본인 예약을 찾을 수 없습니다.")
    if row.cancelled_at is not None:
        raise HTTPException(status_code=409, detail="이미 취소된 예약입니다.")
    user = _find_logged_in_user_for_update(db, auth)
    current = now_utc()
    if _aware_utc(row.start_at) <= current:
        raise HTTPException(status_code=409, detail="이미 시작된 예약은 직접 취소할 수 없습니다. 관리자에게 문의해 주세요.")

    policy = _get_member_policy(db, user)
    used_on = _check_ticket(db, policy, "cancellation", current)
    if used_on is not None and policy is not None:
        # 즉시 반환을 선택해도 잔여 취소권 검사는 그대로 하고, 순차감만 생략한다.
        if not policy.refund_cancellation:
            _record_ticket(db, user, row.id, "cancellation", used_on)
        if policy.refund_booking_on_cancel:
            # 이용자가 직접 차감한 원래 신청일의 예약권만 복구한다.
            db.execute(delete(MemberTicketUse).where(
                MemberTicketUse.academy_id == academy_id,
                MemberTicketUse.user_id == user.id,
                MemberTicketUse.reservation_id == row.id,
                MemberTicketUse.kind == "booking",
            ))
    row.cancelled_at = current
    row.cancel_reason = reason
    db.commit()
    db.refresh(row)
    return admin_reservation(row)


@app.post("/api/v1/reservations/{reservation_id}/end")
def end_my_reservation(
    reservation_id: str,
    payload: CancelRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=422, detail="이용종료 사유를 입력해 주세요.")

    try:
        row = db.scalar(
            select(Reservation)
            .where(
                Reservation.id == reservation_id,
                Reservation.academy_id == academy_id,
                Reservation.nickname == auth.get("name"),
                Reservation.phone_last4 == auth.get("phone_last4"),
            )
            .with_for_update()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="본인 예약을 찾을 수 없습니다.")
        if row.cancelled_at is not None:
            raise HTTPException(status_code=409, detail="취소된 예약은 이용종료할 수 없습니다.")
        if _is_early_ended(row):
            raise HTTPException(status_code=409, detail="이미 이용종료 처리된 예약입니다.")

        current = now_utc()
        start_at = _aware_utc(row.start_at)
        end_at = _aware_utc(row.end_at)

        if current < start_at:
            raise HTTPException(status_code=409, detail="예약 시작 전에는 이용종료할 수 없습니다. 예약 취소를 이용해 주세요.")
        if current >= end_at:
            raise HTTPException(status_code=409, detail="이미 이용시간이 종료된 예약입니다.")

        # 실제 종료 시각까지만 이용한 것으로 반영한다.
        # 남은 예약시간은 즉시 비워져 다른 이용자가 다시 예약할 수 있고,
        # 이용현황/연습일지도 실제 시작~종료 시간으로 계산된다.
        row.end_at = current
        row.cancel_reason = EARLY_END_REASON_PREFIX + reason
        db.commit()
        db.refresh(row)

        result = admin_reservation(row)
        result["room_name"] = db.scalar(
            select(Room.name).where(
                Room.id == row.room_id,
                Room.academy_id == academy_id,
            )
        )
        result["can_move"] = False
        return result
    except HTTPException:
        db.rollback()
        raise


@app.get("/api/v1/practice-journals")
def list_my_practice_journals(request: Request, db: Session = Depends(get_db)):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    member = _current_member(db, academy_id, auth.get("name"), auth.get("phone_last4"))
    if member is None:
        raise HTTPException(status_code=401, detail="등록된 이용자 정보를 다시 확인해 주세요.")

    journal_rows = db.execute(
        select(practice_journals_table)
        .where(
            practice_journals_table.c.academy_id == academy_id,
            practice_journals_table.c.user_id == member.id,
        )
        .order_by(practice_journals_table.c.created_at.desc())
    ).mappings().all()

    items = []
    for journal in journal_rows:
        reservation = db.scalar(
            select(Reservation).where(
                Reservation.id == journal["reservation_id"],
                Reservation.academy_id == academy_id,
            )
        )
        if reservation is not None:
            items.append(_practice_journal_dict(db, journal, reservation))

    manual_rows = db.execute(
        select(manual_practice_journals_table)
        .where(
            manual_practice_journals_table.c.academy_id == academy_id,
            manual_practice_journals_table.c.user_id == member.id,
        )
        .order_by(manual_practice_journals_table.c.start_at.desc())
    ).mappings().all()
    items.extend(_manual_practice_journal_dict(row) for row in manual_rows)
    items.sort(key=lambda item: _aware_utc(item["start_at"]), reverse=True)

    return {
        "items": items,
        "total_hours": _practice_total_hours_for_member(db, academy_id, member.name, member.phone_last4),
        "count": len(items),
    }


@app.get("/api/v1/practice-journals/pending")
def list_my_pending_practice_journals(request: Request, db: Session = Depends(get_db)):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    member = _current_member(db, academy_id, auth.get("name"), auth.get("phone_last4"))
    if member is None:
        raise HTTPException(status_code=401, detail="등록된 이용자 정보를 다시 확인해 주세요.")

    reservations = db.scalars(
        select(Reservation).where(
            Reservation.academy_id == academy_id,
            Reservation.nickname == member.name,
            Reservation.phone_last4 == member.phone_last4,
            Reservation.cancelled_at.is_(None),
            Reservation.end_at <= now_utc(),
        ).order_by(Reservation.end_at.desc())
    ).all()

    return [
        _practice_pending_dict(db, reservation)
        for reservation in reservations
        if _practice_journal_for_reservation(db, reservation.id) is None
    ]


@app.post("/api/v1/practice-journals/{reservation_id}", status_code=201)
def create_my_practice_journal(
    reservation_id: str,
    payload: PracticeJournalCreatePayload,
    request: Request,
    db: Session = Depends(get_db),
):
    auth = require_app_token(request)
    academy_id = auth["academy_id"]
    member = _current_member(db, academy_id, auth.get("name"), auth.get("phone_last4"))
    if member is None:
        raise HTTPException(status_code=401, detail="등록된 이용자 정보를 다시 확인해 주세요.")

    reservation = db.scalar(
        select(Reservation).where(
            Reservation.id == reservation_id,
            Reservation.academy_id == academy_id,
            Reservation.nickname == member.name,
            Reservation.phone_last4 == member.phone_last4,
        )
    )
    if reservation is None:
        raise HTTPException(status_code=404, detail="본인 예약을 찾을 수 없습니다.")
    if reservation.cancelled_at is not None:
        raise HTTPException(status_code=409, detail="취소된 예약에는 연습일지를 작성할 수 없습니다.")
    if _aware_utc(reservation.end_at) > now_utc():
        raise HTTPException(status_code=409, detail="예약시간이 종료된 후 연습일지를 작성할 수 있습니다.")
    if _practice_journal_for_reservation(db, reservation.id) is not None:
        raise HTTPException(status_code=409, detail="이미 작성된 연습일지가 있습니다. 이용자는 작성 후 수정할 수 없습니다.")

    now = now_utc()
    journal_id = str(uuid.uuid4())
    db.execute(
        practice_journals_table.insert().values(
            id=journal_id,
            academy_id=academy_id,
            user_id=member.id,
            reservation_id=reservation.id,
            content=payload.content,
            authored_by="student",
            created_at=now,
            updated_at=now,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 작성된 연습일지가 있습니다.")

    row = _practice_journal_for_reservation(db, reservation.id)
    return _practice_journal_dict(db, row, reservation)



# -----------------------------
# Admin web login / password recovery
# -----------------------------

def _academy_options(db: Session):
    return db.scalars(
        select(Academy).where(Academy.is_active.is_(True)).order_by(Academy.name.asc(), Academy.id.asc())
    ).all()


@app.get("/admin", response_class=HTMLResponse, include_in_schema=False)
def admin_page(request: Request, db: Session = Depends(get_db)):
    try:
        auth = require_admin(request)
        academy = get_academy(db, auth["academy_id"])
    except HTTPException:
        academy = None

    if academy is None:
        selected_id = request.query_params.get("academy_id", "")
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "academies": _academy_options(db),
                "selected_academy_id": selected_id,
                "login_error": request.query_params.get("error") == "1",
                "password_reset": request.query_params.get("reset") == "1",
                "reauth": request.query_params.get("reauth") == "1",
                "korea_region_districts": KOREA_REGION_DISTRICTS,
            },
        )

    return templates.TemplateResponse(
        request=request,
        name="admin.html",
        context={
            "academy_name": academy.name,
            "academy_id": academy.id,
            "admin_role": auth.get("role", "admin"),
            "login_notice": request.query_params.get("login") == "1",
            "booking_blocked_message": BOOKING_BLOCKED_MESSAGE,
        },
    )


@app.get("/admin/forgot", response_class=HTMLResponse, include_in_schema=False)
def admin_forgot_password_page(request: Request, db: Session = Depends(get_db)):
    return templates.TemplateResponse(
        request=request,
        name="forgot_password.html",
        context={
            "academies": _academy_options(db),
            "selected_academy_id": request.query_params.get("academy_id", ""),
            "error": request.query_params.get("error", ""),
        },
    )


@app.post("/admin/forgot/verify", include_in_schema=False)
async def admin_forgot_password_verify(
    academy_id: int = Form(...),
    name: str = Form(...),
    phone_last4: str = Form(...),
    license_key: str = Form(...),
    db: Session = Depends(get_db),
):
    try:
        academy = get_academy(db, academy_id)
    except HTTPException:
        return RedirectResponse(url="/admin/forgot?error=1", status_code=303)

    supplied_name = name.strip()
    supplied_phone = phone_last4.strip()

    matched = (
        hmac.compare_digest(
            supplied_name.encode("utf-8"),
            academy.recovery_name.encode("utf-8"),
        )
        and hmac.compare_digest(
            supplied_phone.encode("utf-8"),
            academy.recovery_phone_last4.encode("utf-8"),
        )
    )
    if not matched:
        return RedirectResponse(url=f"/admin/forgot?error=1&academy_id={academy.id}", status_code=303)

    try:
        key_verified = await verify_license_key(license_key)
    except AuthNotConfigured:
        return RedirectResponse(url=f"/admin/forgot?error=server&academy_id={academy.id}", status_code=303)

    if not key_verified:
        return RedirectResponse(url=f"/admin/forgot?error=1&academy_id={academy.id}", status_code=303)

    response = RedirectResponse(url="/admin/reset-password", status_code=303)
    response.set_cookie(
        "kbh_admin_recovery",
        create_admin_recovery_token(academy.id),
        httponly=True,
        secure=os.getenv("RENDER") == "true",
        samesite="strict",
        max_age=60 * 10,
    )
    return response


@app.get("/admin/reset-password", response_class=HTMLResponse, include_in_schema=False)
def admin_reset_password_page(request: Request, db: Session = Depends(get_db)):
    token = request.cookies.get("kbh_admin_recovery", "")
    if not token:
        return RedirectResponse(url="/admin/forgot", status_code=303)

    try:
        data = verify_admin_recovery_token(token)
        academy = get_academy(db, data["academy_id"])
    except HTTPException:
        response = RedirectResponse(url="/admin/forgot?error=1", status_code=303)
        response.delete_cookie("kbh_admin_recovery")
        return response

    return templates.TemplateResponse(
        request=request,
        name="reset_password.html",
        context={
            "academy_name": academy.name,
            "error": request.query_params.get("error"),
        },
    )


@app.post("/admin/reset-password", include_in_schema=False)
def admin_reset_password(
    request: Request,
    new_password: str = Form(...),
    new_password_confirm: str = Form(...),
    db: Session = Depends(get_db),
):
    token = request.cookies.get("kbh_admin_recovery", "")
    if not token:
        return RedirectResponse(url="/admin/forgot", status_code=303)

    try:
        data = verify_admin_recovery_token(token)
        academy_id = data["academy_id"]
        academy = get_academy(db, academy_id)
    except HTTPException:
        response = RedirectResponse(url="/admin/forgot?error=1", status_code=303)
        response.delete_cookie("kbh_admin_recovery")
        return response

    if len(new_password) < 4:
        return RedirectResponse(url="/admin/reset-password?error=short", status_code=303)
    if new_password != new_password_confirm:
        return RedirectResponse(url="/admin/reset-password?error=mismatch", status_code=303)

    credential = get_admin_credential(db, academy_id)
    credential.password_hash = hash_password(new_password)
    credential.updated_at = now_utc()
    db.add(credential)
    db.commit()

    with SessionLocal() as verify_db:
        saved = verify_db.get(AdminCredential, academy_id)
        if saved is None or not verify_password(new_password, saved.password_hash):
            return RedirectResponse(url="/admin/reset-password?error=save", status_code=303)

    response = RedirectResponse(url=f"/admin?reset=1&academy_id={academy.id}", status_code=303)
    response.delete_cookie("kbh_admin_recovery")
    response.delete_cookie("kbh_admin")
    return response


@app.post("/admin/login", include_in_schema=False)
def admin_login(
    academy_id: int = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    try:
        academy = get_academy(db, academy_id)
        credential = get_admin_credential(db, academy.id)
    except HTTPException:
        return RedirectResponse(url="/admin?error=1", status_code=303)

    role = "admin"
    password_hash = credential.password_hash
    if not verify_password(password, credential.password_hash):
        subadmin = get_subadmin_credential(db, academy.id)
        if subadmin is None or not verify_password(password, subadmin.password_hash):
            return RedirectResponse(url=f"/admin?error=1&academy_id={academy.id}", status_code=303)
        role = "subadmin"
        password_hash = subadmin.password_hash

    response = RedirectResponse(url="/admin?login=1", status_code=303)
    response.set_cookie(
        "kbh_admin",
        create_admin_session(academy.id, password_hash, role=role),
        httponly=True,
        secure=os.getenv("RENDER") == "true",
        samesite="strict",
        max_age=60 * 60 * 12,
    )
    return response


@app.get("/admin/app-login", include_in_schema=False)
def admin_app_web_login(request: Request, db: Session = Depends(get_db)):
    auth = require_admin(request)
    academy = get_academy(db, auth["academy_id"])
    role = auth.get("role", "admin")
    if role == "subadmin":
        credential = get_subadmin_credential(db, academy.id)
        if credential is None:
            raise HTTPException(status_code=401, detail="서브관리자 로그인을 다시 해 주세요.")
    else:
        credential = get_admin_credential(db, academy.id)

    response = RedirectResponse(url="/admin?login=1", status_code=303)
    response.set_cookie(
        "kbh_admin",
        create_admin_session(academy.id, credential.password_hash, role=role),
        httponly=True,
        secure=os.getenv("RENDER") == "true",
        samesite="strict",
        max_age=60 * 60 * 12,
    )
    return response


@app.post("/admin/logout", include_in_schema=False)
def admin_logout():
    response = RedirectResponse(url="/admin", status_code=303)
    response.delete_cookie("kbh_admin")
    return response


# -----------------------------
# Admin API - scoped to selected academy
# -----------------------------

@app.get("/api/admin/notice", response_class=PlainTextResponse, include_in_schema=False)
def admin_notice(request: Request, db: Session = Depends(get_db)):
    auth = require_admin(request)
    if auth.get("role", "admin") != "admin":
        raise HTTPException(status_code=403, detail="메인 관리자만 확인할 수 있습니다.")

    state = _notice_state(db, "regular")
    notices = [state["content"].strip()] if state["enabled"] and state["content"].strip() else []

    # 기존 앱이 일반공지 API만 호출하는 경우에도 앱 수정 없이 자기 기관 공지를 받는다.
    # 웹 화면은 기관 공지를 별도 API로 표시하므로 앱 Bearer 토큰일 때만 합친다.
    if auth.get("scope") == "admin_app":
        academy_state = _academy_notice_state(db, auth["academy_id"])
        academy_content = academy_state["content"].strip()
        if academy_state["enabled"] and academy_content:
            notices.append(academy_content)

    return PlainTextResponse(
        "\n\n".join(notices),
        headers={"Cache-Control": "private, no-store", "Vary": "Authorization, Cookie"},
    )


@app.get("/api/admin/emergency-notice", response_class=PlainTextResponse, include_in_schema=False)
def admin_emergency_notice(request: Request, db: Session = Depends(get_db)):
    auth = require_admin(request)
    if auth.get("role", "admin") != "admin":
        raise HTTPException(status_code=403, detail="메인 관리자만 확인할 수 있습니다.")

    state = _notice_state(db, "emergency")
    return state["content"].strip() if state["enabled"] else ""


@app.get("/api/admin/academy-notice", response_class=PlainTextResponse, include_in_schema=False)
def academy_admin_notice(request: Request, db: Session = Depends(get_db)):
    auth = require_admin(request)
    if auth.get("role") != "admin":
        raise HTTPException(status_code=403, detail="메인 관리자만 사용할 수 있는 기능입니다.")
    academy_id = auth.get("academy_id")
    if not isinstance(academy_id, int):
        raise HTTPException(status_code=401, detail="관리자 로그인을 다시 해 주세요.")
    state = _academy_notice_state(db, academy_id)
    content = state["content"].strip() if state["enabled"] else ""
    return PlainTextResponse(
        content,
        headers={"Cache-Control": "private, no-store", "Vary": "Authorization, Cookie"},
    )


# 아래 API는 '뮤싱크 공지' 앱 전용이다. 관리자 웹 화면/메뉴에는 연결하지 않는다.
# 상태 조회는 인증키 없이 가능하지만, 서버에 쓰는 동작은 모두 kyh 포함 실제 유효 인증키가 필요하다.
@app.get("/api/notice-management/state", include_in_schema=False)
def notice_management_state(db: Session = Depends(get_db)):
    return {
        "regular": _notice_state(db, "regular"),
        "emergency": _notice_state(db, "emergency"),
    }


@app.post("/api/notice-management/save", include_in_schema=False)
async def notice_management_save(
    payload: NoticeManagementSavePayload,
    db: Session = Depends(get_db),
):
    await _verify_notice_management_key(payload.license_key)
    notice_type = _normalize_notice_type(payload.notice_type)
    # 일반 텍스트와 줄바꿈만 저장한다. HTML/서식은 사용하지 않는다.
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=422, detail="공지 내용을 입력해 주세요.")
    state = _save_notice_state(db, notice_type, content=content)
    return {"notice_type": notice_type, **state}


@app.post("/api/notice-management/toggle", include_in_schema=False)
async def notice_management_toggle(
    payload: NoticeManagementTogglePayload,
    db: Session = Depends(get_db),
):
    await _verify_notice_management_key(payload.license_key)
    notice_type = _normalize_notice_type(payload.notice_type)
    current = _notice_state(db, notice_type)
    if payload.enabled and not current["content"].strip():
        raise HTTPException(status_code=422, detail="공지 내용을 먼저 저장해 주세요.")
    state = _save_notice_state(db, notice_type, enabled=payload.enabled)
    return {"notice_type": notice_type, **state}


@app.post("/api/notice-management/apply", include_in_schema=False)
async def notice_management_apply(
    payload: NoticeManagementApplyPayload,
    db: Session = Depends(get_db),
):
    await _verify_notice_management_key(payload.license_key)
    notice_type = _normalize_notice_type(payload.notice_type)
    content = payload.content.strip()
    if payload.enabled and not content:
        raise HTTPException(status_code=422, detail="공지 내용을 입력해 주세요.")
    state = _save_notice_state(
        db,
        notice_type,
        content=content,
        enabled=payload.enabled,
    )
    return {"notice_type": notice_type, **state}


@app.get("/api/admin/subadmin")
def admin_subadmin_status(request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    return {"configured": get_subadmin_credential(db, academy_id) is not None}


@app.post("/api/admin/subadmin")
def admin_set_subadmin_password(
    payload: SubAdminPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    credential = get_subadmin_credential(db, academy_id)
    if credential is None:
        credential = SubAdminCredential(
            academy_id=academy_id,
            password_hash=hash_password(payload.password),
        )
    else:
        credential.password_hash = hash_password(payload.password)
        credential.updated_at = now_utc()
    db.add(credential)
    db.commit()
    return {"ok": True, "configured": True}


def _sorted_member_categories(db: Session, academy_id: int) -> list[MemberCategory]:
    rows = db.scalars(
        select(MemberCategory)
        .where(MemberCategory.academy_id == academy_id)
        .order_by(MemberCategory.id.asc())
    ).all()
    order_rows = db.execute(
        select(
            member_category_orders_table.c.category_id,
            member_category_orders_table.c.sort_order,
        ).where(member_category_orders_table.c.academy_id == academy_id)
    ).all()
    order_map = {int(category_id): int(sort_order) for category_id, sort_order in order_rows}
    rows.sort(key=lambda row: (order_map.get(row.id, 2_147_483_647), row.id))
    return rows


@app.get("/api/admin/categories")
def admin_list_categories(request: Request, db: Session = Depends(get_db)):
    academy_id = _admin_academy_id(request)
    return [category_dict(row) for row in _sorted_member_categories(db, academy_id)]


@app.post("/api/admin/categories/reorder")
def admin_reorder_categories(
    payload: MemberCategoryOrderPayload,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    existing_ids = db.scalars(
        select(MemberCategory.id)
        .where(MemberCategory.academy_id == academy_id)
        .order_by(MemberCategory.id.asc())
    ).all()
    requested_ids = [int(category_id) for category_id in payload.category_ids]
    if len(requested_ids) != len(set(requested_ids)) or set(requested_ids) != set(existing_ids):
        raise HTTPException(status_code=409, detail="카테고리 목록이 변경되었습니다. 새로고침 후 다시 시도해 주세요.")

    db.execute(
        delete(member_category_orders_table)
        .where(member_category_orders_table.c.academy_id == academy_id)
    )
    for sort_order, category_id in enumerate(requested_ids):
        db.execute(
            member_category_orders_table.insert().values(
                academy_id=academy_id,
                category_id=category_id,
                sort_order=sort_order,
            )
        )
    db.commit()
    return {"ok": True}


@app.post("/api/admin/categories", status_code=201)
def admin_create_category(
    payload: MemberCategoryCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    row = MemberCategory(academy_id=academy_id, name=payload.name.strip())
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 같은 이름의 카테고리가 있습니다.")
    return category_dict(row)


@app.patch("/api/admin/categories/{category_id}")
def admin_update_category(
    category_id: int,
    payload: MemberCategoryUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    row = db.scalar(
        select(MemberCategory).where(
            MemberCategory.id == category_id,
            MemberCategory.academy_id == academy_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="카테고리를 찾을 수 없습니다.")
    row.name = payload.name.strip()
    try:
        db.commit()
        db.refresh(row)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 같은 이름의 카테고리가 있습니다.")
    return category_dict(row)


@app.delete("/api/admin/categories/{category_id}")
def admin_delete_category(category_id: int, request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    row = db.scalar(
        select(MemberCategory).where(
            MemberCategory.id == category_id,
            MemberCategory.academy_id == academy_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="카테고리를 찾을 수 없습니다.")

    policies = db.scalars(
        select(MemberPolicy).where(
            MemberPolicy.academy_id == academy_id,
            MemberPolicy.category_id == category_id,
        )
    ).all()
    for policy in policies:
        policy.category_id = None
    db.execute(
        delete(member_category_orders_table)
        .where(member_category_orders_table.c.category_id == category_id)
    )
    db.delete(row)
    db.commit()
    return {"ok": True}


@app.get("/api/admin/users")
def admin_list_users(request: Request, db: Session = Depends(get_db)):
    academy_id = _admin_academy_id(request)
    rows = db.scalars(
        select(AuthorizedUser)
        .where(AuthorizedUser.academy_id == academy_id)
        .order_by(AuthorizedUser.name.asc(), AuthorizedUser.id.asc())
    ).all()
    policies = {
        row.user_id: row
        for row in db.scalars(
            select(MemberPolicy).where(MemberPolicy.academy_id == academy_id)
        ).all()
    }
    categories = {
        row.id: row
        for row in db.scalars(
            select(MemberCategory).where(MemberCategory.academy_id == academy_id)
        ).all()
    }
    return [
        authorized_user_dict(
            row,
            policies.get(row.id),
            categories.get(policies[row.id].category_id) if row.id in policies and policies[row.id].category_id else None,
        )
        for row in rows
    ]


@app.get("/api/admin/users/{user_id}/ticket-balance")
def admin_ticket_balance(user_id: int, request: Request, db: Session = Depends(get_db)):
    academy_id = _admin_academy_id(request)
    user = db.scalar(select(AuthorizedUser).where(
        AuthorizedUser.id == user_id, AuthorizedUser.academy_id == academy_id,
    ))
    if user is None:
        raise HTTPException(status_code=404, detail="등록된 이용자를 찾을 수 없습니다.")
    policy = _get_member_policy(db, user)
    local_now = now_utc().astimezone(TICKET_TIMEZONE)
    return {
        "as_of_kst": local_now.strftime("%Y.%m.%d %H:%M"),
        "booking": _ticket_balance(db, policy, "booking", local_now.date()),
        "cancellation": _ticket_balance(db, policy, "cancellation", local_now.date()),
    }


@app.post("/api/admin/users", status_code=201)
def admin_create_user(payload: AuthorizedUserCreate, request: Request, db: Session = Depends(get_db)):
    academy_id = _admin_academy_id(request)
    category = _validate_category_for_academy(db, academy_id, payload.category_id)
    row = AuthorizedUser(
        academy_id=academy_id,
        name=payload.name.strip(),
        phone_last4=payload.phone_last4,
    )
    db.add(row)
    try:
        db.flush()
        policy = MemberPolicy(
            user_id=row.id,
            academy_id=academy_id,
            category_id=category.id if category else None,
            booking_limit_hours=payload.booking_limit_hours,
            allow_additional_booking=payload.allow_additional_booking,
            booking_blocked=payload.booking_blocked,
            **payload.model_dump(include=TICKET_FIELDS),
        )
        db.add(policy)
        db.commit()
        db.refresh(row)
        db.refresh(policy)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 같은 이름과 전화번호 끝 4자리가 등록되어 있습니다.")
    return authorized_user_dict(row, policy, category)


@app.patch("/api/admin/users/{user_id}")
def admin_update_user(
    user_id: int,
    payload: AuthorizedUserUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    auth = require_admin(request)
    academy_id = auth["academy_id"]
    fields = payload.model_fields_set
    is_subadmin = auth["role"] == "subadmin"
    if is_subadmin:
        # 기존 관리자 화면은 다른 설정을 저장할 때도 현재 카테고리를 함께 보낸다.
        fields = fields - {"category_id"}
        if not fields or fields - SUBADMIN_USER_FIELDS:
            raise HTTPException(status_code=403, detail="서브관리자는 추가예약, 예약 불가 및 이용권 설정만 수정할 수 있습니다.")

    row = db.scalar(
        select(AuthorizedUser).where(
            AuthorizedUser.id == user_id,
            AuthorizedUser.academy_id == academy_id,
        ).with_for_update()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="등록된 이용자를 찾을 수 없습니다.")

    policy = _get_member_policy(db, row, create=True)
    if is_subadmin and "category_id" in payload.model_fields_set and payload.category_id != policy.category_id:
        raise HTTPException(status_code=403, detail="이용자 카테고리는 메인관리자만 변경할 수 있습니다.")

    if payload.name is not None:
        row.name = payload.name.strip()
    if payload.phone_last4 is not None:
        row.phone_last4 = payload.phone_last4

    if "category_id" in fields:
        category = _validate_category_for_academy(db, academy_id, payload.category_id)
        policy.category_id = category.id if category else None
    else:
        category = _validate_category_for_academy(db, academy_id, policy.category_id) if policy.category_id else None

    if "booking_limit_hours" in fields:
        policy.booking_limit_hours = payload.booking_limit_hours
    if "allow_additional_booking" in fields and payload.allow_additional_booking is not None:
        policy.allow_additional_booking = payload.allow_additional_booking
    if "booking_blocked" in fields and payload.booking_blocked is not None:
        policy.booking_blocked = payload.booking_blocked
    for name in fields & TICKET_FIELDS:
        setattr(policy, name, getattr(payload, name))
    policy.updated_at = now_utc()

    try:
        db.commit()
        db.refresh(row)
        db.refresh(policy)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 같은 이름과 전화번호 끝 4자리가 등록되어 있습니다.")
    return authorized_user_dict(row, policy, category)


def _delete_members(db: Session, academy_id: int, user_ids: list[int]) -> None:
    # 예약과 취소 이력은 남기고 SQLite에서도 외래키의 SET NULL / CASCADE 규칙을 적용한다.
    db.execute(update(practice_journals_table).where(
        practice_journals_table.c.academy_id == academy_id,
        practice_journals_table.c.user_id.in_(user_ids),
    ).values(user_id=None))
    db.execute(delete(manual_practice_journals_table).where(
        manual_practice_journals_table.c.academy_id == academy_id,
        manual_practice_journals_table.c.user_id.in_(user_ids),
    ))
    for model in (MemberTicketUse, MemberPolicy):
        db.execute(delete(model).where(model.academy_id == academy_id, model.user_id.in_(user_ids)))
    db.execute(delete(AuthorizedUser).where(
        AuthorizedUser.academy_id == academy_id, AuthorizedUser.id.in_(user_ids),
    ))


def _move_members(db: Session, academy_id: int, user_ids: list[int], category_id: int | None) -> None:
    # 기존 시간 제한, 이용권과 차단 설정은 그대로 두고 카테고리만 변경한다.
    where = (MemberPolicy.academy_id == academy_id, MemberPolicy.user_id.in_(user_ids))
    db.execute(update(MemberPolicy).where(*where).values(category_id=category_id, updated_at=now_utc()))
    if category_id is not None:
        existing = set(db.scalars(select(MemberPolicy.user_id).where(*where)))
        db.add_all(
            MemberPolicy(academy_id=academy_id, user_id=user_id, category_id=category_id)
            for user_id in user_ids if user_id not in existing
        )


def _apply_member_batch(
    db: Session, academy_id: int, user_ids: list[int], *, action: Literal["move", "delete"],
    category_id: int | None = None,
) -> None:
    _begin_member_write(db)
    if action == "move":
        _validate_category_for_academy(db, academy_id, category_id)
    # 같은 순서로 행을 잠그고 모든 대상이 해당 기관 소속인지 확인한 뒤 한 번에 커밋한다.
    ordered = sorted(user_ids)
    batches = [ordered[i:i+500] for i in range(0, len(ordered), 500)]
    for ids in batches:
        found = db.scalars(select(AuthorizedUser.id).where(
            AuthorizedUser.academy_id == academy_id, AuthorizedUser.id.in_(ids),
        ).order_by(AuthorizedUser.id).with_for_update()).all()
        if len(found) != len(ids):
            raise HTTPException(status_code=404, detail="등록된 이용자를 찾을 수 없습니다.")
    try:
        for ids in batches:
            if action == "delete":
                _delete_members(db, academy_id, ids)
            else:
                _move_members(db, academy_id, ids, category_id)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="이용자 또는 카테고리 정보가 변경되었습니다. 새로고침 후 다시 시도해 주세요.") from exc


@app.post("/api/admin/users/bulk")
def admin_bulk_users(payload: MemberBulkPayload, request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    _apply_member_batch(db, academy_id, payload.user_ids, action=payload.action, category_id=payload.category_id)
    return {"ok": True, "count": len(payload.user_ids)}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    _apply_member_batch(db, academy_id, [user_id], action="delete")
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/reservations", status_code=201)
def admin_create_member_reservation(
    user_id: int,
    payload: AdminMemberReservationCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)
    start = normalize_utc(payload.start_at)
    end = normalize_utc(payload.end_at)
    current = now_utc()
    max_start = current + relativedelta(months=3)

    if start < current:
        raise HTTPException(status_code=409, detail="지난 시간은 예약할 수 없습니다.")
    if start > max_start:
        raise HTTPException(status_code=409, detail="예약은 현재 시점부터 최대 3개월까지만 가능합니다.")

    try:
        _begin_member_write(db)
        user = db.scalar(
            select(AuthorizedUser)
            .where(
                AuthorizedUser.id == user_id,
                AuthorizedUser.academy_id == academy_id,
            )
            .with_for_update()
        )
        if user is None:
            raise HTTPException(status_code=404, detail="등록된 이용자를 찾을 수 없습니다.")

        _require_booking_allowed(db, user)
        room = db.scalar(
            select(Room)
            .where(
                Room.id == payload.room_id,
                Room.academy_id == academy_id,
                Room.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if room is None:
            raise HTTPException(status_code=404, detail="연습실을 찾을 수 없습니다.")
        if room.is_paused:
            raise HTTPException(
                status_code=409,
                detail=room.pause_reason or "현재 이 연습실은 일시 사용중지 상태입니다.",
            )

        schedule = _get_room_schedule(db, room, create=False)
        if not _is_within_room_schedule(start, end, schedule):
            raise HTTPException(status_code=409, detail=_operating_hours_error(schedule, start))

        period_name = _validate_booking_slot(schedule, start, end)
        # 이용자에게 설정된 예약시간 제한을 그대로 적용한다.
        # 제한을 초과하는 경우에만 관리자 비밀번호를 다시 확인하여 이번 예약 1건을 예외 승인한다.
        policy_error = None
        try:
            _enforce_member_booking_policy(db, user, start, end, period_name=period_name)
        except BookingLimitExceeded as exc:
            policy_error = exc

        if policy_error is not None:
            auth = require_admin(request)
            if auth.get("role") == "subadmin":
                credential = get_subadmin_credential(db, academy_id)
                credential_hash = credential.password_hash if credential is not None else ""
            else:
                credential_hash = get_admin_credential(db, academy_id).password_hash
            password = (payload.admin_password or "").strip()
            if not password or not credential_hash or not verify_password(password, credential_hash):
                detail = getattr(policy_error, "detail", "이용자 예약시간 제한을 초과했습니다.")
                approval = "추가 교시를" if period_name else "추가시간을"
                raise HTTPException(
                    status_code=409,
                    detail=f"{detail} 현재 로그인한 관리자 비밀번호를 입력하면 이번 예약에 한해 {approval} 승인할 수 있습니다.",
                )

        if _has_room_conflict(db, room, start, end, user.name, user.phone_last4):
            raise HTTPException(status_code=409, detail="이미 예약된 시간과 겹칩니다.")

        conflict_block = db.scalar(
            select(UnavailableBlock).where(
                UnavailableBlock.academy_id == academy_id,
                UnavailableBlock.room_id == room.id,
                UnavailableBlock.start_at < end,
                UnavailableBlock.end_at > start,
            )
        )
        if conflict_block:
            raise HTTPException(status_code=409, detail="관리자가 예약불가로 지정한 시간입니다.")

        reservation = Reservation(
            academy_id=academy_id,
            room_id=room.id,
            nickname=user.name,
            phone_last4=user.phone_last4,
            booking_period_name=period_name,
            start_at=start,
            end_at=end,
        )
        db.add(reservation)
        db.commit()
        db.refresh(reservation)
        result = admin_reservation(reservation)
        result["room_name"] = room.name
        result["admin_override"] = policy_error is not None
        return result
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise



@app.get("/api/admin/practice-journals")
def admin_list_practice_journals(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)
    user = db.scalar(
        select(AuthorizedUser).where(
            AuthorizedUser.id == user_id,
            AuthorizedUser.academy_id == academy_id,
        )
    )
    if user is None:
        raise HTTPException(status_code=404, detail="이용자를 찾을 수 없습니다.")

    journal_rows = db.execute(
        select(practice_journals_table)
        .where(
            practice_journals_table.c.academy_id == academy_id,
            practice_journals_table.c.user_id == user.id,
        )
    ).mappings().all()

    items = []
    for journal in journal_rows:
        reservation = db.scalar(
            select(Reservation).where(
                Reservation.id == journal["reservation_id"],
                Reservation.academy_id == academy_id,
            )
        )
        if reservation is not None:
            items.append(_practice_journal_dict(db, journal, reservation))

    manual_rows = db.execute(
        select(manual_practice_journals_table)
        .where(
            manual_practice_journals_table.c.academy_id == academy_id,
            manual_practice_journals_table.c.user_id == user.id,
        )
        .order_by(manual_practice_journals_table.c.start_at.desc())
    ).mappings().all()
    items.extend(_manual_practice_journal_dict(row) for row in manual_rows)
    items.sort(key=lambda item: _aware_utc(item["start_at"]), reverse=True)

    return {
        "items": items,
        "total_hours": _practice_total_hours_for_member(db, academy_id, user.name, user.phone_last4),
        "count": len(items),
    }


@app.get("/api/admin/practice-journals/pending")
def admin_list_pending_practice_journals(
    request: Request,
    user_id: int,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)
    user = db.scalar(
        select(AuthorizedUser).where(
            AuthorizedUser.id == user_id,
            AuthorizedUser.academy_id == academy_id,
        )
    )
    if user is None:
        raise HTTPException(status_code=404, detail="이용자를 찾을 수 없습니다.")

    reservations = db.scalars(
        select(Reservation).where(
            Reservation.academy_id == academy_id,
            Reservation.nickname == user.name,
            Reservation.phone_last4 == user.phone_last4,
            Reservation.cancelled_at.is_(None),
            Reservation.end_at <= now_utc(),
        ).order_by(Reservation.end_at.desc())
    ).all()

    return [
        _practice_pending_dict(db, reservation)
        for reservation in reservations
        if _practice_journal_for_reservation(db, reservation.id) is None
    ]


@app.post("/api/admin/practice-journals", status_code=201)
def admin_create_practice_journal(
    payload: AdminPracticeJournalCreatePayload,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)
    user = db.scalar(
        select(AuthorizedUser).where(
            AuthorizedUser.id == payload.user_id,
            AuthorizedUser.academy_id == academy_id,
        )
    )
    if user is None:
        raise HTTPException(status_code=404, detail="이용자를 찾을 수 없습니다.")

    # 기존 기능: 종료된 예약에서 등록
    if payload.reservation_id:
        reservation = db.scalar(
            select(Reservation).where(
                Reservation.id == payload.reservation_id,
                Reservation.academy_id == academy_id,
                Reservation.nickname == user.name,
                Reservation.phone_last4 == user.phone_last4,
            )
        )
        if reservation is None:
            raise HTTPException(status_code=404, detail="이용자의 예약을 찾을 수 없습니다.")
        if reservation.cancelled_at is not None:
            raise HTTPException(status_code=409, detail="취소된 예약에는 연습일지를 등록할 수 없습니다.")
        if _aware_utc(reservation.end_at) > now_utc():
            raise HTTPException(status_code=409, detail="예약시간이 종료된 후 연습일지를 등록할 수 있습니다.")
        if _practice_journal_for_reservation(db, reservation.id) is not None:
            raise HTTPException(status_code=409, detail="이미 등록된 연습일지가 있습니다.")

        now = now_utc()
        db.execute(
            practice_journals_table.insert().values(
                id=str(uuid.uuid4()),
                academy_id=academy_id,
                user_id=user.id,
                reservation_id=reservation.id,
                content=payload.content,
                authored_by="admin",
                created_at=now,
                updated_at=now,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(status_code=409, detail="이미 등록된 연습일지가 있습니다.")

        row = _practice_journal_for_reservation(db, reservation.id)
        return _practice_journal_dict(db, row, reservation)

    # 추가 기능: 날짜/시간 직접 등록
    if payload.start_at is None or payload.end_at is None:
        raise HTTPException(status_code=422, detail="연습 날짜와 시작/종료 시간을 입력해 주세요.")

    start_at = _aware_utc(payload.start_at)
    end_at = _aware_utc(payload.end_at)
    if end_at <= start_at:
        raise HTTPException(status_code=422, detail="종료 시간은 시작 시간보다 늦어야 합니다.")

    now = now_utc()
    journal_id = str(uuid.uuid4())
    db.execute(
        manual_practice_journals_table.insert().values(
            id=journal_id,
            academy_id=academy_id,
            user_id=user.id,
            start_at=start_at,
            end_at=end_at,
            content=payload.content,
            authored_by="admin",
            created_at=now,
            updated_at=now,
        )
    )
    db.commit()

    row = db.execute(
        select(manual_practice_journals_table).where(
            manual_practice_journals_table.c.id == journal_id
        )
    ).mappings().first()
    return _manual_practice_journal_dict(row)


@app.patch("/api/admin/practice-journals/{journal_id}")
def admin_update_practice_journal(
    journal_id: str,
    payload: PracticeJournalUpdatePayload,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)

    row = db.execute(
        select(practice_journals_table).where(
            practice_journals_table.c.id == journal_id,
            practice_journals_table.c.academy_id == academy_id,
        )
    ).mappings().first()

    if row is not None:
        db.execute(
            practice_journals_table.update()
            .where(practice_journals_table.c.id == journal_id)
            .values(content=payload.content, updated_at=now_utc())
        )
        db.commit()

        updated = db.execute(
            select(practice_journals_table).where(practice_journals_table.c.id == journal_id)
        ).mappings().first()
        reservation = db.scalar(select(Reservation).where(Reservation.id == updated["reservation_id"]))
        if reservation is None:
            raise HTTPException(status_code=404, detail="연결된 예약을 찾을 수 없습니다.")
        return _practice_journal_dict(db, updated, reservation)

    manual_row = db.execute(
        select(manual_practice_journals_table).where(
            manual_practice_journals_table.c.id == journal_id,
            manual_practice_journals_table.c.academy_id == academy_id,
        )
    ).mappings().first()
    if manual_row is None:
        raise HTTPException(status_code=404, detail="연습일지를 찾을 수 없습니다.")

    db.execute(
        manual_practice_journals_table.update()
        .where(manual_practice_journals_table.c.id == journal_id)
        .values(content=payload.content, updated_at=now_utc())
    )
    db.commit()

    updated = db.execute(
        select(manual_practice_journals_table).where(
            manual_practice_journals_table.c.id == journal_id
        )
    ).mappings().first()
    return _manual_practice_journal_dict(updated)



BACKUP_FORMAT = "our-recording-room-operational-data"
BACKUP_VERSION = 1
BACKUP_MAX_UPLOAD_BYTES = 50 * 1024 * 1024


def _backup_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _aware_utc(value).isoformat()


def _backup_datetime(value, field_name: str, allow_none: bool = False) -> datetime | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=422, detail=f"백업 파일의 {field_name} 값이 올바르지 않습니다.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail=f"백업 파일의 {field_name} 날짜 형식이 올바르지 않습니다.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _require_backup_list(data: dict, key: str) -> list:
    value = data.get(key)
    if not isinstance(value, list):
        raise HTTPException(status_code=422, detail=f"백업 파일에 {key} 데이터가 없습니다.")
    return value


def _validate_operational_backup(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="백업 데이터 형식이 올바르지 않습니다.")
    if payload.get("format") != BACKUP_FORMAT or payload.get("version") != BACKUP_VERSION:
        raise HTTPException(status_code=422, detail="지원하지 않는 백업 파일입니다.")

    data = payload.get("data")
    if not isinstance(data, dict):
        raise HTTPException(status_code=422, detail="백업 운영 데이터가 없습니다.")

    categories = _require_backup_list(data, "member_categories")
    users = _require_backup_list(data, "authorized_users")
    policies = _require_backup_list(data, "member_policies")
    ticket_uses = data.setdefault("member_ticket_uses", [])
    if not isinstance(ticket_uses, list):
        raise HTTPException(status_code=422, detail="백업 파일의 이용권 사용 내역이 올바르지 않습니다.")
    rooms = _require_backup_list(data, "rooms")
    schedules = _require_backup_list(data, "room_schedules")
    reservations = _require_backup_list(data, "reservations")
    blocks = _require_backup_list(data, "unavailable_blocks")
    journals = _require_backup_list(data, "practice_journals")
    manual_journals = data.get("manual_practice_journals", [])
    if not isinstance(manual_journals, list):
        raise HTTPException(status_code=422, detail="백업 파일의 관리자 직접등록 연습일지 형식이 올바르지 않습니다.")

    def source_ids(rows: list, label: str) -> set:
        result = set()
        for row in rows:
            if not isinstance(row, dict) or row.get("source_id") is None:
                raise HTTPException(status_code=422, detail=f"백업 파일의 {label} 식별자가 올바르지 않습니다.")
            source_id = str(row["source_id"])
            if source_id in result:
                raise HTTPException(status_code=422, detail=f"백업 파일의 {label} 식별자가 중복되었습니다.")
            result.add(source_id)
        return result

    category_ids = source_ids(categories, "카테고리")
    user_ids = source_ids(users, "이용자")
    room_ids = source_ids(rooms, "연습실")
    reservation_ids = source_ids(reservations, "예약")
    source_ids(blocks, "예약불가")
    source_ids(journals, "연습일지")
    source_ids(manual_journals, "관리자 직접등록 연습일지")

    for row in categories:
        if not str(row.get("name", "")).strip():
            raise HTTPException(status_code=422, detail="백업 파일의 카테고리 이름이 올바르지 않습니다.")
        _backup_datetime(row.get("created_at"), "카테고리 생성일")

    for row in users:
        if not str(row.get("name", "")).strip() or len(str(row.get("phone_last4", ""))) != 4:
            raise HTTPException(status_code=422, detail="백업 파일의 이용자 정보가 올바르지 않습니다.")
        _backup_datetime(row.get("created_at"), "이용자 생성일")

    for row in policies:
        user_source_id = str(row.get("user_source_id"))
        category_source_id = row.get("category_source_id")
        if user_source_id not in user_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 이용자 정책 연결정보가 올바르지 않습니다.")
        if category_source_id is not None and str(category_source_id) not in category_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 이용자 카테고리 연결정보가 올바르지 않습니다.")
        limit = row.get("booking_limit_hours")
        if limit is not None and (not isinstance(limit, int) or limit < 1 or limit > 24):
            raise HTTPException(status_code=422, detail="백업 파일의 예약시간 제한값이 올바르지 않습니다.")
        if not isinstance(row.get("booking_blocked", False), bool):
            raise HTTPException(status_code=422, detail="백업 파일의 예약 불가 설정이 올바르지 않습니다.")
        try:
            MemberTicketSettings.model_validate(row)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="백업 파일의 예약권 또는 취소권 설정이 올바르지 않습니다.") from exc
        _backup_datetime(row.get("updated_at"), "이용자 정책 수정일")

    ticket_keys = set()
    for entry in ticket_uses:
        if not isinstance(entry, dict) or str(entry.get("user_source_id")) not in user_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 이용권 소유자가 올바르지 않습니다.")
        kind = entry.get("kind")
        if kind not in ("booking", "cancellation"):
            raise HTTPException(status_code=422, detail="백업 파일의 이용권 종류가 올바르지 않습니다.")
        try:
            date.fromisoformat(entry.get("used_on"))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="백업 파일의 이용권 사용일이 올바르지 않습니다.") from exc
        source_id = entry.get("reservation_source_id")
        if source_id is not None:
            key = (str(source_id), kind)
            if str(source_id) not in reservation_ids or key in ticket_keys:
                raise HTTPException(status_code=422, detail="백업 파일의 이용권과 예약 연결 정보가 올바르지 않습니다.")
            ticket_keys.add(key)

    for row in rooms:
        if not str(row.get("name", "")).strip():
            raise HTTPException(status_code=422, detail="백업 파일의 연습실 이름이 올바르지 않습니다.")
        if not isinstance(row.get("allow_concurrent_booking", False), bool):
            raise HTTPException(status_code=422, detail="백업 파일의 동시 예약 설정이 올바르지 않습니다.")
        _backup_datetime(row.get("created_at"), "연습실 생성일")
        _backup_datetime(row.get("updated_at"), "연습실 수정일")

    for row in schedules:
        if str(row.get("room_source_id")) not in room_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 연습실 운영시간 연결정보가 올바르지 않습니다.")
        open_hour = row.get("open_hour")
        close_hour = row.get("close_hour")
        if not isinstance(open_hour, int) or not isinstance(close_hour, int) or not (0 <= open_hour <= 23) or not (1 <= close_hour <= 24) or close_hour <= open_hour:
            raise HTTPException(status_code=422, detail="백업 파일의 연습실 운영시간이 올바르지 않습니다.")
        try:
            config = BookingSchedule.model_validate(row)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail="백업 파일의 예약 단위 또는 교시 설정이 올바르지 않습니다.") from exc
        row["booking_periods"] = config.model_dump()["booking_periods"]
        advance_open_hour = row.get("advance_booking_open_hour", 20)
        advance_days = row.get("advance_booking_days", 1)
        operating_days = row.get("operating_days", ALL_OPERATING_DAYS)
        if not isinstance(advance_open_hour, int) or not (0 <= advance_open_hour <= 23):
            raise HTTPException(status_code=422, detail="백업 파일의 사전예약 오픈시간이 올바르지 않습니다.")
        if not isinstance(advance_days, int) or not (1 <= advance_days <= 90):
            raise HTTPException(status_code=422, detail="백업 파일의 사전예약 일수가 올바르지 않습니다.")
        if not isinstance(operating_days, int) or not (0 <= operating_days <= ALL_OPERATING_DAYS):
            raise HTTPException(status_code=422, detail="백업 파일의 연습실 운영일이 올바르지 않습니다.")
        _backup_datetime(row.get("updated_at"), "연습실 운영시간 수정일")

    for row in reservations:
        if str(row.get("room_source_id")) not in room_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 예약 연습실 연결정보가 올바르지 않습니다.")
        period_name = row.get("booking_period_name")
        group = row.get("booking_period_group")
        if period_name is not None and (not isinstance(period_name, str) or not period_name.strip() or len(period_name) > 30):
            raise HTTPException(status_code=422, detail="백업 파일의 예약 교시가 올바르지 않습니다.")
        if group is not None and (not isinstance(group, str) or not group or len(group) > 36):
            raise HTTPException(status_code=422, detail="백업 파일의 예약 교시 연결정보가 올바르지 않습니다.")
        start_at = _backup_datetime(row.get("start_at"), "예약 시작시간")
        end_at = _backup_datetime(row.get("end_at"), "예약 종료시간")
        if end_at <= start_at:
            raise HTTPException(status_code=422, detail="백업 파일의 예약시간 범위가 올바르지 않습니다.")
        _backup_datetime(row.get("cancelled_at"), "예약 취소시간", allow_none=True)
        _backup_datetime(row.get("created_at"), "예약 생성일")

    for row in blocks:
        if str(row.get("room_source_id")) not in room_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 예약불가 연습실 연결정보가 올바르지 않습니다.")
        start_at = _backup_datetime(row.get("start_at"), "예약불가 시작시간")
        end_at = _backup_datetime(row.get("end_at"), "예약불가 종료시간")
        if end_at <= start_at:
            raise HTTPException(status_code=422, detail="백업 파일의 예약불가 시간 범위가 올바르지 않습니다.")
        _backup_datetime(row.get("created_at"), "예약불가 생성일")

    for row in journals:
        if str(row.get("reservation_source_id")) not in reservation_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 연습일지 예약 연결정보가 올바르지 않습니다.")
        user_source_id = row.get("user_source_id")
        if user_source_id is not None and str(user_source_id) not in user_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 연습일지 이용자 연결정보가 올바르지 않습니다.")
        if not str(row.get("content", "")).strip():
            raise HTTPException(status_code=422, detail="백업 파일의 연습일지 내용이 올바르지 않습니다.")
        _backup_datetime(row.get("created_at"), "연습일지 생성일")
        _backup_datetime(row.get("updated_at"), "연습일지 수정일")

    for row in manual_journals:
        if str(row.get("user_source_id")) not in user_ids:
            raise HTTPException(status_code=422, detail="백업 파일의 관리자 직접등록 연습일지 이용자 연결정보가 올바르지 않습니다.")
        start_at = _backup_datetime(row.get("start_at"), "관리자 직접등록 연습 시작시간")
        end_at = _backup_datetime(row.get("end_at"), "관리자 직접등록 연습 종료시간")
        if end_at <= start_at:
            raise HTTPException(status_code=422, detail="백업 파일의 관리자 직접등록 연습시간 범위가 올바르지 않습니다.")
        if not str(row.get("content", "")).strip():
            raise HTTPException(status_code=422, detail="백업 파일의 관리자 직접등록 연습일지 내용이 올바르지 않습니다.")
        _backup_datetime(row.get("created_at"), "관리자 직접등록 연습일지 생성일")
        _backup_datetime(row.get("updated_at"), "관리자 직접등록 연습일지 수정일")

    data["manual_practice_journals"] = manual_journals
    return data


def _build_operational_backup(db: Session, academy_id: int) -> dict:
    categories = _sorted_member_categories(db, academy_id)
    users = db.scalars(select(AuthorizedUser).where(AuthorizedUser.academy_id == academy_id).order_by(AuthorizedUser.id.asc())).all()
    policies = db.scalars(select(MemberPolicy).where(MemberPolicy.academy_id == academy_id).order_by(MemberPolicy.user_id.asc())).all()
    ticket_uses = db.scalars(select(MemberTicketUse).where(MemberTicketUse.academy_id == academy_id)).all()
    rooms = _sorted_rooms(db, academy_id, include_deleted=True)
    schedules = db.scalars(select(RoomSchedule).where(RoomSchedule.academy_id == academy_id).order_by(RoomSchedule.room_id.asc())).all()
    reservations = db.scalars(select(Reservation).where(Reservation.academy_id == academy_id).order_by(Reservation.created_at.asc())).all()
    blocks = db.scalars(select(UnavailableBlock).where(UnavailableBlock.academy_id == academy_id).order_by(UnavailableBlock.created_at.asc())).all()
    journals = db.execute(select(practice_journals_table).where(practice_journals_table.c.academy_id == academy_id).order_by(practice_journals_table.c.created_at.asc())).mappings().all()
    manual_journals = db.execute(
        select(manual_practice_journals_table)
        .where(manual_practice_journals_table.c.academy_id == academy_id)
        .order_by(manual_practice_journals_table.c.created_at.asc())
    ).mappings().all()

    return {
        "format": BACKUP_FORMAT,
        "version": BACKUP_VERSION,
        "created_at": now_utc().isoformat(),
        "data": {
            # 기관명/기관ID/활성상태/최초관리자/관리자비밀번호 등 기관 계정 자체는 백업하지 않는다.
            "member_categories": [
                {"source_id": row.id, "name": row.name, "created_at": _backup_iso(row.created_at)}
                for row in categories
            ],
            "authorized_users": [
                {"source_id": row.id, "name": row.name, "phone_last4": row.phone_last4, "created_at": _backup_iso(row.created_at)}
                for row in users
            ],
            "member_policies": [
                {
                    "user_source_id": row.user_id,
                    "category_source_id": row.category_id,
                    "booking_limit_hours": row.booking_limit_hours,
                    "allow_additional_booking": bool(row.allow_additional_booking),
                    "booking_blocked": bool(row.booking_blocked),
                    **_ticket_settings(row),
                    "updated_at": _backup_iso(row.updated_at),
                }
                for row in policies
            ],
            "member_ticket_uses": [
                {
                    "user_source_id": entry.user_id,
                    "reservation_source_id": entry.reservation_id,
                    "kind": entry.kind,
                    "used_on": entry.used_on.isoformat(),
                }
                for entry in ticket_uses
            ],
            "rooms": [
                {
                    "source_id": row.id,
                    "name": row.name,
                    "allow_concurrent_booking": bool(row.allow_concurrent_booking),
                    "is_paused": bool(row.is_paused),
                    "pause_reason": row.pause_reason,
                    "is_deleted": bool(row.is_deleted),
                    "created_at": _backup_iso(row.created_at),
                    "updated_at": _backup_iso(row.updated_at),
                }
                for row in rooms
            ],
            "room_schedules": [
                {
                    "room_source_id": row.room_id,
                    "open_hour": row.open_hour,
                    "close_hour": row.close_hour,
                    "booking_unit_minutes": row.booking_unit_minutes,
                    "booking_periods": row.booking_periods,
                    "advance_booking_enabled": bool(row.advance_booking_enabled),
                    "advance_booking_open_hour": row.advance_booking_open_hour,
                    "advance_booking_days": row.advance_booking_days,
                    "operating_days": row.operating_days,
                    "updated_at": _backup_iso(row.updated_at),
                }
                for row in schedules
            ],
            "reservations": [
                {
                    "source_id": row.id,
                    "room_source_id": row.room_id,
                    "nickname": row.nickname,
                    "phone_last4": row.phone_last4,
                    "start_at": _backup_iso(row.start_at),
                    "end_at": _backup_iso(row.end_at),
                    "booking_period_name": row.booking_period_name,
                    "booking_period_group": row.booking_period_group,
                    "cancelled_at": _backup_iso(row.cancelled_at),
                    "cancel_reason": row.cancel_reason,
                    "created_at": _backup_iso(row.created_at),
                }
                for row in reservations
            ],
            "unavailable_blocks": [
                {
                    "source_id": row.id,
                    "room_source_id": row.room_id,
                    "start_at": _backup_iso(row.start_at),
                    "end_at": _backup_iso(row.end_at),
                    "reason": row.reason,
                    "created_at": _backup_iso(row.created_at),
                }
                for row in blocks
            ],
            "practice_journals": [
                {
                    "source_id": row["id"],
                    "user_source_id": row["user_id"],
                    "reservation_source_id": row["reservation_id"],
                    "content": row["content"],
                    "authored_by": row["authored_by"],
                    "created_at": _backup_iso(row["created_at"]),
                    "updated_at": _backup_iso(row["updated_at"]),
                }
                for row in journals
            ],
            "manual_practice_journals": [
                {
                    "source_id": row["id"],
                    "user_source_id": row["user_id"],
                    "start_at": _backup_iso(row["start_at"]),
                    "end_at": _backup_iso(row["end_at"]),
                    "content": row["content"],
                    "authored_by": row["authored_by"],
                    "created_at": _backup_iso(row["created_at"]),
                    "updated_at": _backup_iso(row["updated_at"]),
                }
                for row in manual_journals
            ],
        },
    }


@app.get("/api/admin/backup")
def admin_download_backup(request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    # 로그인한 현재 기관의 운영데이터만 백업한다. Academy/AdminCredential 행은 포함하지 않는다.
    payload = _build_operational_backup(db, academy_id)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        manifest = {
            "format": BACKUP_FORMAT,
            "version": BACKUP_VERSION,
            "created_at": payload["created_at"],
        }
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.writestr("data.json", json.dumps(payload, ensure_ascii=False, indent=2))
    buffer.seek(0)
    filename = f"recording_backup_{now_utc().astimezone(BOOKING_TIMEZONE).strftime('%Y%m%d_%H%M')}.zip"
    return StreamingResponse(
        buffer,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/admin/restore")
async def admin_restore_backup(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    filename = (file.filename or "").lower()
    if not filename.endswith(".zip"):
        raise HTTPException(status_code=422, detail="뮤싱크 백업 ZIP 파일을 선택해 주세요.")

    raw = await file.read(BACKUP_MAX_UPLOAD_BYTES + 1)
    if not raw:
        raise HTTPException(status_code=422, detail="백업 ZIP 파일이 비어 있습니다.")
    if len(raw) > BACKUP_MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="백업 ZIP 파일은 50MB 이하만 복원할 수 있습니다.")

    # 기존 운영데이터를 지우기 전에 ZIP 전체 구조와 연결관계를 먼저 검증한다.
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
            names = set(archive.namelist())
            if "manifest.json" not in names or "data.json" not in names:
                raise HTTPException(status_code=422, detail="뮤싱크 백업 파일 형식이 아닙니다.")
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            payload = json.loads(archive.read("data.json").decode("utf-8"))
    except HTTPException:
        raise
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=422, detail="백업 ZIP 파일이 손상되었거나 형식이 올바르지 않습니다.")

    if not isinstance(manifest, dict) or manifest.get("format") != BACKUP_FORMAT or manifest.get("version") != BACKUP_VERSION:
        raise HTTPException(status_code=422, detail="지원하지 않는 백업 ZIP 파일입니다.")
    data = _validate_operational_backup(payload)

    try:
        # 현재 기관의 운영데이터만 교체한다. 기관명/활성상태/복구정보/관리자 비밀번호는 그대로 유지한다.
        db.execute(delete(manual_practice_journals_table).where(manual_practice_journals_table.c.academy_id == academy_id))
        db.execute(delete(practice_journals_table).where(practice_journals_table.c.academy_id == academy_id))
        db.execute(delete(UnavailableBlock).where(UnavailableBlock.academy_id == academy_id))
        db.execute(delete(MemberTicketUse).where(MemberTicketUse.academy_id == academy_id))
        db.execute(delete(Reservation).where(Reservation.academy_id == academy_id))
        db.execute(delete(MemberPolicy).where(MemberPolicy.academy_id == academy_id))
        db.execute(delete(member_category_orders_table).where(member_category_orders_table.c.academy_id == academy_id))
        db.execute(delete(MemberCategory).where(MemberCategory.academy_id == academy_id))
        db.execute(delete(AuthorizedUser).where(AuthorizedUser.academy_id == academy_id))
        db.execute(delete(RoomSchedule).where(RoomSchedule.academy_id == academy_id))
        db.execute(delete(room_orders_table).where(room_orders_table.c.academy_id == academy_id))
        db.execute(delete(Room).where(Room.academy_id == academy_id))
        db.flush()

        category_map: dict[str, int] = {}
        for sort_order, source in enumerate(data["member_categories"]):
            row = MemberCategory(
                academy_id=academy_id,
                name=str(source["name"]).strip(),
                created_at=_backup_datetime(source["created_at"], "카테고리 생성일"),
            )
            db.add(row)
            db.flush()
            category_map[str(source["source_id"])] = row.id
            db.execute(
                member_category_orders_table.insert().values(
                    academy_id=academy_id,
                    category_id=row.id,
                    sort_order=sort_order,
                )
            )

        user_map: dict[str, int] = {}
        for source in data["authorized_users"]:
            row = AuthorizedUser(
                academy_id=academy_id,
                name=str(source["name"]).strip(),
                phone_last4=str(source["phone_last4"]),
                created_at=_backup_datetime(source["created_at"], "이용자 생성일"),
            )
            db.add(row)
            db.flush()
            user_map[str(source["source_id"])] = row.id

        for source in data["member_policies"]:
            category_source_id = source.get("category_source_id")
            db.add(MemberPolicy(
                user_id=user_map[str(source["user_source_id"])],
                academy_id=academy_id,
                category_id=category_map.get(str(category_source_id)) if category_source_id is not None else None,
                booking_limit_hours=source.get("booking_limit_hours"),
                allow_additional_booking=bool(source.get("allow_additional_booking", False)),
                booking_blocked=source.get("booking_blocked", False),
                **MemberTicketSettings.model_validate(source).model_dump(),
                updated_at=_backup_datetime(source["updated_at"], "이용자 정책 수정일"),
            ))

        room_map: dict[str, int] = {}
        for source in data["rooms"]:
            row = Room(
                academy_id=academy_id,
                name=str(source["name"]).strip(),
                allow_concurrent_booking=source.get("allow_concurrent_booking", False),
                is_paused=bool(source.get("is_paused", False)),
                pause_reason=source.get("pause_reason"),
                is_deleted=bool(source.get("is_deleted", False)),
                created_at=_backup_datetime(source["created_at"], "연습실 생성일"),
                updated_at=_backup_datetime(source["updated_at"], "연습실 수정일"),
            )
            db.add(row)
            db.flush()
            room_map[str(source["source_id"])] = row.id
            db.execute(
                room_orders_table.insert().values(
                    academy_id=academy_id,
                    room_id=row.id,
                    sort_order=len(room_map) - 1,
                )
            )

        for source in data["room_schedules"]:
            db.add(RoomSchedule(
                room_id=room_map[str(source["room_source_id"])],
                academy_id=academy_id,
                open_hour=int(source["open_hour"]),
                close_hour=int(source["close_hour"]),
                booking_unit_minutes=source.get("booking_unit_minutes", 60),
                booking_periods=source.get("booking_periods", []),
                advance_booking_enabled=bool(source.get("advance_booking_enabled", False)),
                advance_booking_open_hour=int(source.get("advance_booking_open_hour", 20)),
                advance_booking_days=int(source.get("advance_booking_days", 1)),
                operating_days=int(source.get("operating_days", ALL_OPERATING_DAYS)),
                updated_at=_backup_datetime(source["updated_at"], "연습실 운영시간 수정일"),
            ))

        reservation_map: dict[str, str] = {}
        for source in data["reservations"]:
            new_id = str(uuid.uuid4())
            row = Reservation(
                id=new_id,
                academy_id=academy_id,
                room_id=room_map[str(source["room_source_id"])],
                nickname=str(source.get("nickname", "")),
                phone_last4=str(source.get("phone_last4", "")),
                booking_period_name=source.get("booking_period_name"),
                booking_period_group=source.get("booking_period_group"),
                start_at=_backup_datetime(source["start_at"], "예약 시작시간"),
                end_at=_backup_datetime(source["end_at"], "예약 종료시간"),
                cancelled_at=_backup_datetime(source.get("cancelled_at"), "예약 취소시간", allow_none=True),
                cancel_reason=source.get("cancel_reason"),
                created_at=_backup_datetime(source["created_at"], "예약 생성일"),
            )
            db.add(row)
            reservation_map[str(source["source_id"])] = new_id

        for source in data["unavailable_blocks"]:
            db.add(UnavailableBlock(
                id=str(uuid.uuid4()),
                academy_id=academy_id,
                room_id=room_map[str(source["room_source_id"])],
                start_at=_backup_datetime(source["start_at"], "예약불가 시작시간"),
                end_at=_backup_datetime(source["end_at"], "예약불가 종료시간"),
                reason=source.get("reason"),
                created_at=_backup_datetime(source["created_at"], "예약불가 생성일"),
            ))

        db.flush()
        for entry in data["member_ticket_uses"]:
            source_id = entry.get("reservation_source_id")
            db.add(MemberTicketUse(
                academy_id=academy_id,
                user_id=user_map[str(entry["user_source_id"])],
                reservation_id=reservation_map[str(source_id)] if source_id is not None else None,
                kind=entry["kind"],
                used_on=date.fromisoformat(entry["used_on"]),
            ))
        now = now_utc()
        for source in data["practice_journals"]:
            user_source_id = source.get("user_source_id")
            db.execute(practice_journals_table.insert().values(
                id=str(uuid.uuid4()),
                academy_id=academy_id,
                user_id=user_map.get(str(user_source_id)) if user_source_id is not None else None,
                reservation_id=reservation_map[str(source["reservation_source_id"])],
                content=str(source["content"]),
                authored_by=str(source.get("authored_by") or "student"),
                created_at=_backup_datetime(source["created_at"], "연습일지 생성일") or now,
                updated_at=_backup_datetime(source["updated_at"], "연습일지 수정일") or now,
            ))

        for source in data["manual_practice_journals"]:
            db.execute(manual_practice_journals_table.insert().values(
                id=str(uuid.uuid4()),
                academy_id=academy_id,
                user_id=user_map[str(source["user_source_id"])],
                start_at=_backup_datetime(source["start_at"], "관리자 직접등록 연습 시작시간"),
                end_at=_backup_datetime(source["end_at"], "관리자 직접등록 연습 종료시간"),
                content=str(source["content"]),
                authored_by=str(source.get("authored_by") or "admin"),
                created_at=_backup_datetime(source["created_at"], "관리자 직접등록 연습일지 생성일") or now,
                updated_at=_backup_datetime(source["updated_at"], "관리자 직접등록 연습일지 수정일") or now,
            ))

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="백업 데이터를 복원하는 중 중복 데이터가 확인되었습니다. 현재 데이터는 변경되지 않았습니다.") from exc
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail="백업 복원에 실패했습니다. 현재 데이터는 변경되지 않았습니다.") from exc

    return {
        "ok": True,
        "message": "운영데이터 복원이 완료되었습니다.",
        "counts": {
            "member_categories": len(data["member_categories"]),
            "authorized_users": len(data["authorized_users"]),
            "rooms": len(data["rooms"]),
            "reservations": len(data["reservations"]),
            "practice_journals": len(data["practice_journals"]) + len(data["manual_practice_journals"]),
        },
    }


@app.post("/api/admin/password")
def admin_change_password(
    payload: PasswordChangeRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    credential = get_admin_credential(db, academy_id)

    if not verify_password(payload.current_password, credential.password_hash):
        raise HTTPException(status_code=400, detail="현재 관리자 비밀번호가 올바르지 않습니다.")
    if payload.current_password == payload.new_password:
        raise HTTPException(status_code=409, detail="새 비밀번호는 현재 비밀번호와 다르게 입력해 주세요.")

    credential.password_hash = hash_password(payload.new_password)
    credential.updated_at = now_utc()
    db.add(credential)
    db.commit()

    with SessionLocal() as verify_db:
        saved = verify_db.get(AdminCredential, academy_id)
        if saved is None or not verify_password(payload.new_password, saved.password_hash):
            raise HTTPException(status_code=500, detail="관리자 비밀번호 변경을 저장하지 못했습니다.")

    return {"ok": True, "logout_required": True}


@app.get("/api/admin/rooms")
def admin_list_rooms(request: Request, db: Session = Depends(get_db)):
    academy_id = _admin_academy_id(request)
    rooms = _sorted_rooms(db, academy_id)
    schedules = {
        row.room_id: row
        for row in db.scalars(
            select(RoomSchedule).where(RoomSchedule.academy_id == academy_id)
        ).all()
    }
    return [room_dict(r, schedules.get(r.id)) for r in rooms]


@app.post("/api/admin/rooms/reorder")
def admin_reorder_rooms(
    payload: RoomOrderPayload,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    existing_ids = db.scalars(
        select(Room.id).where(
            Room.academy_id == academy_id,
            Room.is_deleted.is_(False),
        ).order_by(Room.id.asc())
    ).all()
    requested_ids = [int(room_id) for room_id in payload.room_ids]
    if len(requested_ids) != len(set(requested_ids)) or set(requested_ids) != set(existing_ids):
        raise HTTPException(status_code=409, detail="연습실 목록이 변경되었습니다. 새로고침 후 다시 시도해 주세요.")

    db.execute(
        delete(room_orders_table)
        .where(room_orders_table.c.academy_id == academy_id)
    )
    for sort_order, room_id in enumerate(requested_ids):
        db.execute(
            room_orders_table.insert().values(
                academy_id=academy_id,
                room_id=room_id,
                sort_order=sort_order,
            )
        )
    db.commit()
    return {"ok": True}


@app.post("/api/admin/rooms", status_code=201)
def admin_create_room(payload: RoomCreate, request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    name = payload.name.strip()

    existing = db.scalar(
        select(Room).where(
            Room.academy_id == academy_id,
            Room.name == name,
        )
    )
    if existing is not None:
        if existing.is_deleted:
            existing.is_deleted = False
            existing.is_paused = False
            existing.allow_concurrent_booking = payload.allow_concurrent_booking
            existing.pause_reason = None
            schedule = _get_room_schedule(db, existing, create=True)
            schedule.open_hour = payload.open_hour
            schedule.close_hour = payload.close_hour
            schedule.booking_unit_minutes = payload.booking_unit_minutes
            schedule.booking_periods = [p.model_dump() for p in payload.booking_periods]
            schedule.advance_booking_enabled = payload.advance_booking_enabled
            schedule.advance_booking_open_hour = payload.advance_booking_open_hour
            schedule.advance_booking_days = payload.advance_booking_days
            schedule.operating_days = payload.operating_days
            schedule.updated_at = now_utc()
            db.commit()
            db.refresh(existing)
            db.refresh(schedule)
            return room_dict(existing, schedule)
        raise HTTPException(status_code=409, detail="이미 같은 이름의 연습실이 있습니다.")

    room = Room(academy_id=academy_id, name=name, allow_concurrent_booking=payload.allow_concurrent_booking)
    db.add(room)
    try:
        db.flush()
        schedule = RoomSchedule(
            room_id=room.id,
            academy_id=academy_id,
            open_hour=payload.open_hour,
            close_hour=payload.close_hour,
            booking_unit_minutes=payload.booking_unit_minutes,
            booking_periods=[p.model_dump() for p in payload.booking_periods],
            advance_booking_enabled=payload.advance_booking_enabled,
            advance_booking_open_hour=payload.advance_booking_open_hour,
            advance_booking_days=payload.advance_booking_days,
            operating_days=payload.operating_days,
        )
        db.add(schedule)
        db.commit()
        db.refresh(room)
        db.refresh(schedule)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 같은 이름의 연습실이 있습니다.")
    return room_dict(room, schedule)


@app.patch("/api/admin/rooms/{room_id}")
def admin_update_room(
    room_id: int,
    payload: RoomUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _main_admin_academy_id(request)
    room = db.scalar(
        select(Room).where(
            Room.id == room_id,
            Room.academy_id == academy_id,
            Room.is_deleted.is_(False),
        ).with_for_update()
    )
    if room is None:
        raise HTTPException(status_code=404, detail="연습실을 찾을 수 없습니다.")

    if payload.name is not None:
        room.name = payload.name.strip()
    if payload.allow_concurrent_booking is not None:
        room.allow_concurrent_booking = payload.allow_concurrent_booking
    if payload.is_paused is not None:
        room.is_paused = payload.is_paused
    if payload.pause_reason is not None or payload.is_paused is False:
        room.pause_reason = payload.pause_reason if payload.is_paused is not False else None

    schedule = _get_room_schedule(db, room, create=True)
    open_hour = payload.open_hour if payload.open_hour is not None else schedule.open_hour
    close_hour = payload.close_hour if payload.close_hour is not None else schedule.close_hour
    unit = schedule.booking_unit_minutes if payload.booking_unit_minutes is None else payload.booking_unit_minutes
    periods = payload.booking_periods
    if periods is None:
        periods = schedule.booking_periods if unit == 0 else []
    try:
        config = BookingSchedule(
            open_hour=open_hour, close_hour=close_hour,
            booking_unit_minutes=unit, booking_periods=periods,
        )
    except ValidationError as exc:
        message = exc.errors()[0]["msg"].removeprefix("Value error, ")
        raise HTTPException(status_code=422, detail=message) from exc
    schedule.open_hour = config.open_hour
    schedule.close_hour = config.close_hour
    schedule.booking_unit_minutes = config.booking_unit_minutes
    schedule.booking_periods = [p.model_dump() for p in config.booking_periods]
    if payload.advance_booking_enabled is not None:
        schedule.advance_booking_enabled = payload.advance_booking_enabled
    if payload.advance_booking_open_hour is not None:
        schedule.advance_booking_open_hour = payload.advance_booking_open_hour
    if payload.advance_booking_days is not None:
        schedule.advance_booking_days = payload.advance_booking_days
    if payload.operating_days is not None:
        schedule.operating_days = payload.operating_days
    schedule.updated_at = now_utc()

    try:
        db.commit()
        db.refresh(room)
        db.refresh(schedule)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="이미 같은 이름의 연습실이 있습니다.")
    return room_dict(room, schedule)


@app.delete("/api/admin/rooms/{room_id}")
def admin_delete_room(room_id: int, request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    room = db.scalar(
        select(Room).where(
            Room.id == room_id,
            Room.academy_id == academy_id,
            Room.is_deleted.is_(False),
        )
    )
    if room is None:
        raise HTTPException(status_code=404, detail="연습실을 찾을 수 없습니다.")
    room.is_deleted = True
    room.is_paused = True
    db.execute(delete(room_orders_table).where(room_orders_table.c.room_id == room.id))
    db.commit()
    return {"ok": True}


@app.get("/api/admin/reservations")
def admin_list_reservations(
    request: Request,
    room_id: int | None = None,
    include_cancelled: bool = False,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)
    stmt = select(Reservation).where(Reservation.academy_id == academy_id)
    if room_id is not None:
        stmt = stmt.where(Reservation.room_id == room_id)
    if not include_cancelled:
        stmt = stmt.where(Reservation.cancelled_at.is_(None))
    rows = db.scalars(stmt.order_by(Reservation.start_at.desc())).all()
    return [admin_reservation(r) for r in rows]


@app.patch("/api/admin/reservations/{reservation_id}")
def admin_update_reservation(
    reservation_id: str,
    payload: AdminReservationUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)

    try:
        _begin_member_write(db)
        row = db.scalar(
            select(Reservation)
            .where(
                Reservation.id == reservation_id,
                Reservation.academy_id == academy_id,
            )
            .with_for_update()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="예약을 찾을 수 없습니다.")
        if row.cancelled_at is not None:
            raise HTTPException(status_code=409, detail="취소된 예약은 수정할 수 없습니다.")
        if _aware_utc(row.end_at) <= now_utc():
            raise HTTPException(status_code=409, detail="이미 종료된 예약은 수정할 수 없습니다.")

        member = _current_member(db, academy_id, row.nickname, row.phone_last4, for_update=True)
        if member is not None:
            _require_booking_allowed(db, member)

        room_id = payload.room_id if payload.room_id is not None else row.room_id
        start = normalize_utc(payload.start_at) if payload.start_at is not None else _aware_utc(row.start_at)
        end = normalize_utc(payload.end_at) if payload.end_at is not None else _aware_utc(row.end_at)

        if end <= start:
            raise HTTPException(status_code=422, detail="종료 시간은 시작 시간보다 뒤여야 합니다.")

        room = db.scalar(
            select(Room)
            .where(
                Room.id == room_id,
                Room.academy_id == academy_id,
                Room.is_deleted.is_(False),
            )
            .with_for_update()
        )
        if room is None:
            raise HTTPException(status_code=404, detail="연습실을 찾을 수 없습니다.")
        if room.is_paused:
            raise HTTPException(status_code=409, detail=room.pause_reason or "해당 연습실은 현재 사용중지 상태입니다.")

        schedule = _get_room_schedule(db, room, create=False)
        if not _is_within_room_schedule(start, end, schedule):
            raise HTTPException(status_code=409, detail=_operating_hours_error(schedule, start))

        period_name = _validate_booking_slot(schedule, start, end)
        if _has_room_conflict(db, room, start, end, row.nickname, row.phone_last4, row.id):
            raise HTTPException(status_code=409, detail="수정하려는 시간에 다른 예약이 있습니다.")

        conflict_block = db.scalar(
            select(UnavailableBlock).where(
                UnavailableBlock.academy_id == academy_id,
                UnavailableBlock.room_id == room.id,
                UnavailableBlock.start_at < end,
                UnavailableBlock.end_at > start,
            )
        )
        if conflict_block:
            raise HTTPException(status_code=409, detail="수정하려는 시간은 예약불가로 지정되어 있습니다.")

        # 분할 이동한 기록의 시간을 새로 지정하면 원래 교시와 별도로 집계한다.
        if row.booking_period_group and (start != _aware_utc(row.start_at) or end != _aware_utc(row.end_at)):
            row.booking_period_group = None
        row.room_id = room.id
        row.booking_period_name = period_name
        row.start_at = start
        row.end_at = end
        db.commit()
        db.refresh(row)
        return admin_reservation(row)
    except HTTPException:
        db.rollback()
        raise


@app.post("/api/admin/reservations/{reservation_id}/cancel")
def admin_cancel_reservation(
    reservation_id: str,
    payload: CancelRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)
    row = db.scalar(
        select(Reservation).where(
            Reservation.id == reservation_id,
            Reservation.academy_id == academy_id,
        ).with_for_update()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="예약을 찾을 수 없습니다.")
    if _is_early_ended(row):
        raise HTTPException(status_code=409, detail="이용중 종료 기록은 취소 예약으로 변경할 수 없습니다.")
    if row.cancelled_at is None:
        row.cancelled_at = now_utc()
        row.cancel_reason = payload.reason
        db.commit()
        db.refresh(row)
    return admin_reservation(row)


@app.delete("/api/admin/reservations/{reservation_id}")
def admin_delete_cancelled_reservation(
    reservation_id: str,
    request: Request,
    db: Session = Depends(get_db),
):
    academy_id = _admin_academy_id(request)
    row = db.scalar(
        select(Reservation).where(
            Reservation.id == reservation_id,
            Reservation.academy_id == academy_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="예약을 찾을 수 없습니다.")
    if row.cancelled_at is None and not _is_early_ended(row):
        raise HTTPException(status_code=409, detail="취소 또는 이용중 종료 기록만 삭제할 수 있습니다.")

    db.execute(update(MemberTicketUse).where(MemberTicketUse.reservation_id == row.id).values(reservation_id=None))
    db.execute(
        delete(practice_journals_table).where(practice_journals_table.c.reservation_id == row.id)
    )
    db.delete(row)
    db.commit()
    return {"ok": True}


@app.get("/api/admin/blocks")
def admin_list_blocks(request: Request, db: Session = Depends(get_db)):
    academy_id = _admin_academy_id(request)
    rows = db.scalars(
        select(UnavailableBlock)
        .where(UnavailableBlock.academy_id == academy_id)
        .order_by(UnavailableBlock.start_at.desc())
    ).all()
    return [
        {
            "id": b.id,
            "room_id": b.room_id,
            "start_at": b.start_at,
            "end_at": b.end_at,
            "reason": b.reason,
        }
        for b in rows
    ]


@app.post("/api/admin/blocks", status_code=201)
def admin_create_block(payload: BlockCreate, request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    start = normalize_utc(payload.start_at)
    end = normalize_utc(payload.end_at)

    room = db.scalar(
        select(Room)
        .where(
            Room.id == payload.room_id,
            Room.academy_id == academy_id,
            Room.is_deleted.is_(False),
        )
        .with_for_update()
    )
    if room is None:
        db.rollback()
        raise HTTPException(status_code=404, detail="연습실을 찾을 수 없습니다.")

    existing_reservation = db.scalar(
        select(Reservation).where(
            Reservation.academy_id == academy_id,
            Reservation.room_id == room.id,
            Reservation.cancelled_at.is_(None),
            Reservation.start_at < end,
            Reservation.end_at > start,
        )
    )
    if existing_reservation:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="해당 시간에 기존 예약이 있습니다. 먼저 예약을 취소한 뒤 예약불가로 지정해 주세요.",
        )

    block = UnavailableBlock(
        academy_id=academy_id,
        room_id=room.id,
        start_at=start,
        end_at=end,
        reason=payload.reason,
    )
    db.add(block)
    db.commit()
    db.refresh(block)
    return {
        "id": block.id,
        "room_id": block.room_id,
        "start_at": block.start_at,
        "end_at": block.end_at,
        "reason": block.reason,
    }


@app.delete("/api/admin/blocks/{block_id}")
def admin_delete_block(block_id: str, request: Request, db: Session = Depends(get_db)):
    academy_id = _main_admin_academy_id(request)
    row = db.scalar(
        select(UnavailableBlock).where(
            UnavailableBlock.id == block_id,
            UnavailableBlock.academy_id == academy_id,
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="예약불가 항목을 찾을 수 없습니다.")
    db.delete(row)
    db.commit()
    return {"ok": True}
