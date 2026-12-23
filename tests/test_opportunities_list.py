"""
Tests for the Opportunities early list (Rewards -> Opportunities, not open yet):
joining saves the choice on the user, it survives a fresh read, leaving clears it,
and other keys in user_metadata are kept.
"""
from api.routes.user.earnings import get_opportunities_list, set_opportunities_list
from database.pg_models import User


def test_joining_and_leaving_the_opportunities_list(db):
    # 1. A user with some unrelated settings already saved.
    user = User(name="Ada List", email="list@opps.test", password="x", confirm_password="x",
                total_chops=0, user_metadata={"theme": "dark"})
    db.add(user)
    db.flush()
    assert get_opportunities_list(user) == {"on": False}
    # 2. Join: stored, and the other setting is kept.
    assert set_opportunities_list({"on": True}, user, db) == {"on": True}
    db.refresh(user)
    assert get_opportunities_list(user) == {"on": True}
    assert user.user_metadata["theme"] == "dark"
    assert user.user_metadata["opportunities_list_at"]
    # 3. Leave: cleared.
    assert set_opportunities_list({"on": False}, user, db) == {"on": False}
    db.refresh(user)
    assert get_opportunities_list(user) == {"on": False}
    assert user.user_metadata == {"theme": "dark"}
