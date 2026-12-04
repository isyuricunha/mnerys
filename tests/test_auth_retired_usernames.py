"""Deleting a login must not hand retained username-owned records to a new account."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import auth, database


@pytest.fixture
def manager(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'retired-user-fixture.db'}")
    database.Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(auth, "_hash_password", lambda _: "synthetic-password-hash")
    current = auth.AuthManager(str(tmp_path / "auth.json"))
    assert current.create_user("fixture-admin", "fixture-unused", is_admin=True)
    assert current.create_user("former-owner", "fixture-unused")
    with database.SessionLocal.begin() as db:
        db.add(database.Session(id="retained-conversation", owner="former-owner", name="Fixture",
                                model="fixture", endpoint_url="http://127.0.0.1:9/v1"))
    try:
        yield current
    finally:
        engine.dispose()


def test_deleted_username_stays_retired_after_reopen(manager):
    assert manager.delete_user(" Former-Owner ", "fixture-admin")
    assert "former-owner" not in manager.users
    with database.SessionLocal() as db:
        assert db.get(database.Session, "retained-conversation").owner == "former-owner"
    assert not manager.create_user("FORMER-OWNER", "fixture-unused")
    assert manager.create_user("different-owner", "fixture-unused")
    assert not manager.rename_user("different-owner", "former-owner", "fixture-admin")

    reopened = auth.AuthManager(manager.auth_path)
    assert "former-owner" not in reopened.users
    assert not reopened.create_user("former-owner", "fixture-unused")
    assert not reopened.rename_user("different-owner", "FoRmEr-OwNeR", "fixture-admin")


def test_failed_delete_persistence_does_not_leave_account_missing(manager, monkeypatch):
    def refuse_write():
        raise OSError("fixture failed to commit auth configuration")

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_save", refuse_write)
        with pytest.raises(OSError, match="failed to commit"):
            manager.delete_user("former-owner", "fixture-admin")
        assert "former-owner" in manager.users
    assert "former-owner" in auth.AuthManager(manager.auth_path).users
    assert manager.delete_user("former-owner", "fixture-admin")
    assert not auth.AuthManager(manager.auth_path).create_user("former-owner", "fixture-unused")
