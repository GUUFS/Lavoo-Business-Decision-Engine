"""
Tests for one review per person (prototype v37): sending a review again replaces
the person's review instead of adding a second, the change goes back for approval
and comes off the homepage, and a review is reported live only when an admin has
picked it for the homepage or marked it published.
"""
from api.routes.support.reviews import create_review
from database.pg_models import DisplayedReview, Review, User


def _person(db, email):
    """A signed-up person who can write a review."""
    user = User(name="Ada Review", email=email, password="x", confirm_password="x", total_chops=0)
    db.add(user)
    db.flush()
    return user


def test_a_second_review_replaces_the_first_and_goes_back_for_approval(db):
    user = _person(db, "one@review.test")
    # 1. The first review, then an admin picks it for the homepage.
    first = create_review({"rating": 4, "review_text": "Helped me focus.", "review_title": "Good",
                           "business_name": "Lavoo"}, user, db)
    assert first["is_live"] is False
    db.add(DisplayedReview(review_id=first["id"], display_order=0))
    db.commit()
    # 2. Sending again changes the same review.
    second = create_review({"rating": 5, "review_text": "Sales went up.", "review_title": "Great",
                            "business_name": "Lavoo"}, user, db)
    assert second["id"] == first["id"]
    assert db.query(Review).filter(Review.user_id == user.id).count() == 1
    assert second["rating"] == 5 and second["review_text"] == "Sales went up."
    # 3. It is waiting for approval again and is off the homepage.
    assert second["status"] == "Submitted" and second["is_live"] is False
    assert db.query(DisplayedReview).filter(DisplayedReview.review_id == first["id"]).count() == 0


def test_a_published_review_is_live(db):
    user = _person(db, "live@review.test")
    out = create_review({"rating": 5, "review_text": "Clear plan.", "review_title": "Clear",
                         "business_name": "Lavoo"}, user, db)
    # An admin marks it published.
    row = db.query(Review).get(out["id"])
    row.status = "published"
    db.commit()
    from api.routes.support.reviews import format_review_response
    assert format_review_response(row, db)["is_live"] is True


def test_only_the_writer_can_delete_a_review(db):
    import pytest
    from fastapi import HTTPException
    from api.routes.support.reviews import delete_my_review
    writer, other = _person(db, "writer@review.test"), _person(db, "other@review.test")
    out = create_review({"rating": 3, "review_text": "Okay so far.", "review_title": "Okay",
                         "business_name": "Lavoo"}, writer, db)
    # 1. Someone else cannot delete it.
    with pytest.raises(HTTPException) as e:
        delete_my_review(out["id"], other, db)
    assert e.value.status_code == 404
    # 2. The writer can, and it is gone.
    assert delete_my_review(out["id"], writer, db) == {"success": True}
    assert db.query(Review).filter(Review.id == out["id"]).count() == 0
