import uuid
from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Academy(Base):
    __tablename__ = "academies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    region: Mapped[str | None] = mapped_column(String(30), nullable=True, index=True)
    district: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    recovery_name: Mapped[str] = mapped_column(String(40), nullable=False)
    recovery_phone_last4: Mapped[str] = mapped_column(String(4), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class Room(Base):
    __tablename__ = "academy_rooms"
    __table_args__ = (
        UniqueConstraint("academy_id", "name", name="uq_academy_room_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    allow_concurrent_booking: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    pause_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class Reservation(Base):
    __tablename__ = "academy_reservations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("academy_rooms.id"), index=True, nullable=False)
    nickname: Mapped[str] = mapped_column(String(40), nullable=False)
    phone_last4: Mapped[str] = mapped_column(String(4), nullable=False)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    # 시간표가 바뀌어도 예약 당시 교시를 유지한다. 이용 중 이동으로 분리된 교시는 한 건이다.
    booking_period_name: Mapped[str | None] = mapped_column(String(30))
    booking_period_group: Mapped[str | None] = mapped_column(String(36))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class UnavailableBlock(Base):
    __tablename__ = "academy_unavailable_blocks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True)
    room_id: Mapped[int] = mapped_column(ForeignKey("academy_rooms.id"), index=True, nullable=False)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AuthorizedUser(Base):
    __tablename__ = "academy_authorized_users"
    __table_args__ = (
        UniqueConstraint("academy_id", "name", "phone_last4", name="uq_academy_authorized_user_identity"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    phone_last4: Mapped[str] = mapped_column(String(4), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class AdminCredential(Base):
    __tablename__ = "academy_admin_credentials"

    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(300), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class SubAdminCredential(Base):
    __tablename__ = "academy_subadmin_credentials"

    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(300), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class MemberCategory(Base):
    __tablename__ = "academy_member_categories"
    __table_args__ = (
        UniqueConstraint("academy_id", "name", name="uq_academy_member_category_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(60), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class MemberPolicy(Base):
    __tablename__ = "academy_member_policies"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("academy_authorized_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True)
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("academy_member_categories.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    booking_limit_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    allow_additional_booking: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    booking_blocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    # 추가기능을 꺼도 기존 한도 및 사용 내역은 보존한다.
    ticket_limits_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    # 켠 경우 권종별로 일·주·월 중 양수인 한도만 적용한다. 모두 None 또는 0이면 사용 불가.
    booking_daily_limit: Mapped[int | None] = mapped_column(Integer)
    booking_weekly_limit: Mapped[int | None] = mapped_column(Integer)
    booking_monthly_limit: Mapped[int | None] = mapped_column(Integer)
    cancellation_daily_limit: Mapped[int | None] = mapped_column(Integer)
    cancellation_weekly_limit: Mapped[int | None] = mapped_column(Integer)
    cancellation_monthly_limit: Mapped[int | None] = mapped_column(Integer)
    refund_booking_on_cancel: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    refund_cancellation: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class MemberTicketUse(Base):
    """이용자가 직접 사용한 횟수. 관리자가 취소 내역을 지워도 사용 횟수는 보존한다."""
    __tablename__ = "academy_member_ticket_uses"
    __table_args__ = (
        Index("ix_ticket_user_kind_day", "academy_id", "user_id", "kind", "used_on"),
        UniqueConstraint("reservation_id", "kind", name="uq_ticket_reservation_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"))
    user_id: Mapped[int] = mapped_column(ForeignKey("academy_authorized_users.id", ondelete="CASCADE"))
    reservation_id: Mapped[str | None] = mapped_column(ForeignKey("academy_reservations.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(20))
    used_on: Mapped[date] = mapped_column(Date)


class RoomSchedule(Base):
    __tablename__ = "academy_room_schedules"

    room_id: Mapped[int] = mapped_column(
        ForeignKey("academy_rooms.id", ondelete="CASCADE"),
        primary_key=True,
    )
    academy_id: Mapped[int] = mapped_column(ForeignKey("academies.id", ondelete="CASCADE"), nullable=False, index=True)
    open_hour: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    close_hour: Mapped[int] = mapped_column(Integer, default=24, nullable=False)
    booking_unit_minutes: Mapped[int] = mapped_column(Integer, default=60, server_default="60", nullable=False)
    booking_periods: Mapped[list[dict[str, str]]] = mapped_column(JSON, default=list, server_default="[]", nullable=False)
    advance_booking_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    advance_booking_open_hour: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    advance_booking_days: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    operating_days: Mapped[int] = mapped_column(Integer, default=127, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
