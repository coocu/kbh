from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator


def validate_last4_value(value: str) -> str:
    value = value.strip()
    if len(value) != 4 or not value.isdigit():
        raise ValueError("전화번호 끝 4자리는 숫자 4자리여야 합니다.")
    return value


class UserLoginRequest(BaseModel):
    academy_id: int
    name: str = Field(min_length=1, max_length=40)
    phone_last4: str

    @field_validator("phone_last4")
    @classmethod
    def validate_last4(cls, value: str) -> str:
        return validate_last4_value(value)


class AdminLoginRequest(BaseModel):
    academy_id: int
    password: str = Field(min_length=1, max_length=128)


class AcademyRegistrationVerifyRequest(BaseModel):
    license_key: str = Field(min_length=1, max_length=200)


class AcademyCreateRequest(BaseModel):
    registration_token: str = Field(min_length=1)
    region: str = Field(min_length=1, max_length=30)
    district: str = Field(min_length=1, max_length=60)
    academy_name: str = Field(min_length=1, max_length=100)
    recovery_name: str = Field(min_length=1, max_length=40)
    recovery_phone_last4: str
    admin_password: str = Field(min_length=4, max_length=128)

    @field_validator("recovery_phone_last4")
    @classmethod
    def validate_recovery_last4(cls, value: str) -> str:
        return validate_last4_value(value)


class AcademyManagementRequest(BaseModel):
    registration_token: str = Field(min_length=1)


class AcademyDeleteRequest(BaseModel):
    registration_token: str = Field(min_length=1)
    academy_id: int


class AcademyUpdateRequest(BaseModel):
    registration_token: str = Field(min_length=1)
    academy_id: int
    academy_name: str = Field(min_length=1, max_length=100)
    region: str | None = Field(default=None, min_length=1, max_length=30)
    district: str | None = Field(default=None, min_length=1, max_length=60)


class AcademyStatusRequest(BaseModel):
    registration_token: str = Field(min_length=1)
    academy_id: int
    is_active: bool


TicketCount = Annotated[int, Field(strict=True, ge=0, le=2147483647)]


class MemberTicketSettings(BaseModel):
    ticket_limits_enabled: StrictBool = False
    booking_daily_limit: TicketCount | None = None
    booking_weekly_limit: TicketCount | None = None
    booking_monthly_limit: TicketCount | None = None
    cancellation_daily_limit: TicketCount | None = None
    cancellation_weekly_limit: TicketCount | None = None
    cancellation_monthly_limit: TicketCount | None = None
    refund_booking_on_cancel: StrictBool = False
    refund_cancellation: StrictBool = False


class AuthorizedUserCreate(MemberTicketSettings):
    name: str = Field(min_length=1, max_length=40)
    phone_last4: str
    category_id: int | None = None
    booking_limit_hours: int | None = Field(default=None, ge=1, le=24)
    allow_additional_booking: bool = False
    booking_blocked: bool = False

    @field_validator("phone_last4")
    @classmethod
    def validate_last4(cls, value: str) -> str:
        return validate_last4_value(value)


class AuthorizedUserUpdate(MemberTicketSettings):
    name: str | None = Field(default=None, min_length=1, max_length=40)
    phone_last4: str | None = None
    category_id: int | None = None
    booking_limit_hours: int | None = Field(default=None, ge=1, le=24)
    allow_additional_booking: bool | None = None
    booking_blocked: bool | None = None

    @field_validator("phone_last4")
    @classmethod
    def validate_optional_last4(cls, value: str | None) -> str | None:
        return validate_last4_value(value) if value is not None else None


class MemberCategoryCreate(BaseModel, str_strip_whitespace=True):
    name: str = Field(min_length=1, max_length=60)


class MemberCategoryUpdate(BaseModel, str_strip_whitespace=True):
    name: str = Field(min_length=1, max_length=60)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=4, max_length=128)


class SubAdminPasswordRequest(BaseModel):
    password: str = Field(min_length=4, max_length=128)


class BookingPeriod(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str = Field(min_length=1, max_length=30)
    start: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str = Field(pattern=r"^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)$")


BookingUnit = Annotated[int, Field(strict=True, ge=0, le=60)]


class BookingSchedule(BaseModel):
    open_hour: int = Field(default=0, ge=0, le=23)
    close_hour: int = Field(default=24, ge=1, le=24)
    booking_unit_minutes: BookingUnit = 60  # 0이면 교시별 시간표
    booking_periods: list[BookingPeriod] = Field(default_factory=list, max_length=1440)

    @model_validator(mode="after")
    def validate_hours(self):
        if self.close_hour <= self.open_hour:
            raise ValueError("마감시간은 오픈시간보다 뒤여야 합니다.")
        if self.booking_unit_minutes not in (0, 10, 30, 60):
            raise ValueError("예약 단위는 1시간, 30분, 10분, 교시별 중에서 선택해 주세요.")
        if self.booking_unit_minutes and self.booking_periods:
            raise ValueError("교시별 예약에서만 시간표를 지정할 수 있습니다.")
        if not self.booking_unit_minutes and not self.booking_periods:
            raise ValueError("교시별 예약은 한 교시 이상 설정해 주세요.")
        names = set()
        previous_end = f"{self.open_hour:02d}:00"
        for period in self.booking_periods:
            if period.name in names:
                raise ValueError("교시 이름이 중복됩니다.")
            if not (previous_end <= period.start < period.end <= f"{self.close_hour:02d}:00"):
                raise ValueError("운영시간 안에서 교시가 겹치지 않도록 시작 순서대로 설정해 주세요.")
            previous_end = period.end
            names.add(period.name)
        return self


class RoomCreate(BookingSchedule):
    name: str = Field(min_length=1, max_length=80)
    allow_concurrent_booking: StrictBool = False
    advance_booking_enabled: bool = False
    advance_booking_open_hour: int = Field(default=20, ge=0, le=23)
    advance_booking_days: int = Field(default=1, ge=1, le=90)
    operating_days: int = Field(default=127, ge=0, le=127)


class RoomUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    allow_concurrent_booking: StrictBool | None = None
    is_paused: bool | None = None
    pause_reason: str | None = Field(default=None, max_length=200)
    open_hour: int | None = Field(default=None, ge=0, le=23)
    close_hour: int | None = Field(default=None, ge=1, le=24)
    booking_unit_minutes: BookingUnit | None = None
    booking_periods: list[BookingPeriod] | None = Field(default=None, max_length=1440)
    advance_booking_enabled: bool | None = None
    advance_booking_open_hour: int | None = Field(default=None, ge=0, le=23)
    advance_booking_days: int | None = Field(default=None, ge=1, le=90)
    operating_days: int | None = Field(default=None, ge=0, le=127)


class ReservationCreate(BaseModel):
    room_id: int
    nickname: str = Field(min_length=1, max_length=40)
    phone_last4: str
    start_at: datetime
    end_at: datetime

    @field_validator("phone_last4")
    @classmethod
    def validate_last4(cls, value: str) -> str:
        return validate_last4_value(value)

    @model_validator(mode="after")
    def validate_range(self):
        if self.start_at.tzinfo is None or self.end_at.tzinfo is None:
            raise ValueError("예약 시간에는 시간대(UTC offset)가 포함되어야 합니다.")
        if self.end_at <= self.start_at:
            raise ValueError("종료 시간은 시작 시간보다 뒤여야 합니다.")
        return self


class BlockCreate(BaseModel):
    room_id: int
    start_at: datetime
    end_at: datetime
    reason: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def validate_range(self):
        if self.start_at.tzinfo is None or self.end_at.tzinfo is None:
            raise ValueError("예약불가 시간에는 시간대가 포함되어야 합니다.")
        if self.end_at <= self.start_at:
            raise ValueError("종료 시간은 시작 시간보다 뒤여야 합니다.")
        return self


class CancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


class ReservationMoveRequest(BaseModel):
    room_id: int


class AdminMemberReservationCreate(BaseModel):
    room_id: int
    start_at: datetime
    end_at: datetime
    admin_password: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def validate_range(self):
        if self.start_at.tzinfo is None or self.end_at.tzinfo is None:
            raise ValueError("예약 시간에는 시간대(UTC offset)가 포함되어야 합니다.")
        if self.end_at <= self.start_at:
            raise ValueError("종료 시간은 시작 시간보다 뒤여야 합니다.")
        return self


class AdminReservationUpdate(BaseModel):
    room_id: int | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None

    @model_validator(mode="after")
    def validate_optional_range(self):
        if (self.start_at is None) != (self.end_at is None):
            raise ValueError("예약시간 수정 시 시작시간과 종료시간을 함께 입력해 주세요.")
        if self.start_at is not None and self.end_at is not None:
            if self.start_at.tzinfo is None or self.end_at.tzinfo is None:
                raise ValueError("예약 시간에는 시간대(UTC offset)가 포함되어야 합니다.")
            if self.end_at <= self.start_at:
                raise ValueError("종료 시간은 시작 시간보다 뒤여야 합니다.")
        return self
