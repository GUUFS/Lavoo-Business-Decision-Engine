"""
Give published Signal posts an address (slug) that matches their title
(SEO tickets 2, ticket 4: post 41 "untitled-draft-8", post 48 an old title).

    venv/bin/python -m database.fix_signal_slugs                # list mismatches, change nothing
    venv/bin/python -m database.fix_signal_slugs --apply 41 48  # fix those posts

Old addresses keep working: the main app's middleware sends any old slug to
the post's current one with a 301 (lavoo_main_app/lib/public-routes.ts).
"""
import argparse
import re
import unicodedata

from database.pg_connections import SessionLocal
from database.pg_models import Signal


def _generate_slug(title: str) -> str:
    """The title as an address (same as api/routes/signals/signals.py, which
    can't be imported here without the app's secret settings)."""
    if not title:
        return "post"
    value = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^\w\s-]", "", value).strip().lower()
    value = re.sub(r"[-\s]+", "-", value).strip("-")
    return value or "post"


def _unique_slug(base_slug: str, db, exclude_id: int) -> str:
    """The slug, with -1, -2 ... added if another post already has it."""
    slug, counter = base_slug, 1
    while db.query(Signal).filter(Signal.slug == slug, Signal.id != exclude_id).first():
        slug, counter = f"{base_slug}-{counter}", counter + 1
    return slug


def mismatches(db) -> list[Signal]:
    """Published posts whose slug does not start with their title's slug."""
    posts = db.query(Signal).filter(Signal.status == "published").order_by(Signal.id).all()
    return [p for p in posts if not (p.slug or "").startswith(_generate_slug(p.title))]


def main() -> None:
    """List the mismatches, or fix the given post ids with --apply."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="change the slugs of the given ids")
    parser.add_argument("ids", nargs="*", type=int, help="post ids to fix (with --apply)")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        # 1. Show every published post whose address doesn't match its title.
        for post in mismatches(db):
            print(f"{post.id:>5}  /l/thesignal/{post.id}/{post.slug}\n       title: {post.title}\n"
                  f"       would be: /l/thesignal/{post.id}/{_generate_slug(post.title)}")
        if not args.apply:
            print("\nNothing changed. Run with --apply and the ids to fix.")
            return
        # 2. Fix the chosen posts, one by one.
        for post_id in args.ids:
            post = db.get(Signal, post_id)
            if not post:
                print(f"{post_id}: not found")
                continue
            old = post.slug
            post.slug = _unique_slug(_generate_slug(post.title), db, exclude_id=post.id)
            print(f"{post_id}: {old} -> {post.slug}")
        db.commit()
    finally:
        db.close()


if __name__ == "__main__":
    main()
