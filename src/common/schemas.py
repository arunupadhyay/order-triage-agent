from datetime import datetime, timezone
from typing import Literal
from pydantic import BaseModel, Field


EventType = Literal["progress", "token", "final", "error"]


class StreamEvent(BaseModel):
    type: EventType
    run_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    message: str = Field(min_length=1)
    step: str | None = None
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))