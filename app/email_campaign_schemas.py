"""Admin email composition and audience validation."""
from datetime import date
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas import EmailAddress


class Audience(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id_from: int | None = Field(default=None, ge=1)
    id_to: int | None = Field(default=None, ge=1)
    registered_from: date | None = None
    registered_to: date | None = None
    inactive_days: int | None = Field(default=None, ge=1, le=36500)
    timezone: str = Field(default="UTC", max_length=100)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Unknown timezone") from None
        return value

    @model_validator(mode="after")
    def ordered_ranges(self):
        for lower, upper in ((self.id_from, self.id_to), (self.registered_from, self.registered_to)):
            if lower is not None and upper is not None and lower > upper:
                raise ValueError("Range start must not exceed its end")
        if self.registered_to == date.max:
            raise ValueError("Registration end date is too large")
        return self


class EmailContent(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    subject: str = Field(min_length=1, max_length=200)
    html: str = Field(min_length=1, max_length=100_000)

    @field_validator("subject")
    @classmethod
    def no_header_injection(cls, value):
        if any(char in value for char in ("\r", "\n", "\x00")):
            raise ValueError("Subject must be a single line")
        return value


class CampaignPreview(EmailContent):
    audience: Audience


class TestEmail(EmailContent, EmailAddress):
    pass
