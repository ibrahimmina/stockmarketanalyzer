#!/usr/bin/env python3
"""One-time MongoDB setup for Portfolio Desk: creates the indexes, and with
--seed adds one example user so you can test the mailer.

    export MONGODB_URI="mongodb+srv://..."   # and optionally MONGODB_DB
    python setup_mongo.py            # indexes only
    python setup_mongo.py --seed you@example.com "Your Name"
"""
import datetime as dt
import os
import sys

from pymongo import ASCENDING, MongoClient


def main():
    uri = (os.environ.get("MONGODB_URI") or "").strip()
    if not uri:
        sys.exit("Set MONGODB_URI first.")
    db = MongoClient(uri, serverSelectionTimeoutMS=20000)[os.environ.get("MONGODB_DB") or "portfolio_desk"]
    db.users.create_index([("email", ASCENDING)], unique=True, name="email_unique")
    db.positions.create_index([("user_id", ASCENDING), ("ticker", ASCENDING)], unique=True, name="user_ticker_unique")
    print("Indexes ready.")
    if "--seed" in sys.argv:
        i = sys.argv.index("--seed")
        email = sys.argv[i + 1].strip().lower()
        name = sys.argv[i + 2] if len(sys.argv) > i + 2 else None
        now = dt.datetime.now(dt.timezone.utc)
        u = db.users.find_one_and_update(
            {"email": email},
            {"$setOnInsert": {"email": email, "name": name, "active": True, "created_at": now}},
            upsert=True, return_document=True)
        db.positions.update_one(
            {"user_id": u["_id"], "ticker": "NVDA"},
            {"$setOnInsert": {"user_id": u["_id"], "ticker": "NVDA", "shares": 5, "avg_cost": 154.76,
                              "buy_date": dt.datetime(2026, 11, 17), "updated_at": now}},
            upsert=True)
        print(f"Seeded user {email} with one NVDA position.")


if __name__ == "__main__":
    main()
