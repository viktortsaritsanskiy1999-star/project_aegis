from datetime import datetime
from typing import List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field


UserNotificationType = Literal[
    "athena_message",
    "wellness_daily",
    "weekly_medical_update",
]


class PushTokenRegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fcm_token: str = Field(..., min_length=16, max_length=512)
    platform: str = Field(default="android", min_length=2, max_length=32)


class PushTokenRegisterResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registered: bool
    device_id: str
    platform: str
    updated_at_utc: str


class PushTokenUnregisterResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    unregistered: bool
    device_id: str


class PendingUserNotificationItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = "1"
    notification_id: str
    notification_type: UserNotificationType
    patient_hash: str
    cycle_id: str
    entity_id: str
    chat_id: Optional[str] = None
    message_id: Optional[str] = None
    report_id: Optional[str] = None
    calendar_week: Optional[int] = None
    calendar_day: Optional[int] = None
    sprint_id: Optional[str] = None
    sprint_number: Optional[int] = None
    created_at_utc: str


class PendingUserNotificationsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cycle_id: Optional[str] = None
    notifications: List[PendingUserNotificationItem] = Field(default_factory=list)
    server_time_utc: str


class AckUserNotificationsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    notification_ids: List[str] = Field(default_factory=list, max_length=100)


class AckUserNotificationsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acknowledged_count: int
