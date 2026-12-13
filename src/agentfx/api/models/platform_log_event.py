from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from ..core.database import Base


class PlatformLogEvent(Base):
    __tablename__ = "platform_log_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    incomplete: Mapped[bool]
    kind: Mapped[str | None] = mapped_column(String(32))
    level: Mapped[int | None]
    component: Mapped[str | None] = mapped_column(String(160))
    message: Mapped[str | None] = mapped_column(String(2048))
