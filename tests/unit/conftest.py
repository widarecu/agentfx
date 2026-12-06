import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from agentfx.api.core.database import Base


@pytest.fixture
def evidence_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'evidence.sqlite'}")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            yield db
    finally:
        engine.dispose()
