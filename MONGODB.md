# MongoDB structure

Database `portfolio_desk` (override with the `MONGODB_DB` secret). Two collections.

## `users`: one document per recipient
```json
{ "_id": ObjectId("..."), "email": "mina@example.com", "name": "Mina",
  "active": true, "created_at": ISODate("2026-12-04T00:00:00Z") }
```
- `email`: lowercase, unique index. This is where the dashboard is sent.
- `active`: set `false` to pause a user's emails without deleting anything. Missing counts as active.
- `name`: optional, shown in the email header.

## `positions`: one document per holding per user
```json
{ "_id": ObjectId("..."), "user_id": ObjectId("<users._id>"), "ticker": "NVDA",
  "shares": 5, "avg_cost": 154.76, "buy_date": ISODate("2026-11-17T00:00:00Z"),
  "updated_at": ISODate("2026-12-04T00:00:00Z") }
```
- Unique index on `(user_id, ticker)`: one document per ticker. When a user buys more, update `shares` and the blended `avg_cost` on that document.
- `shares` > 0 and `avg_cost` >= 0. Invalid rows are skipped with a warning.
- Each holding is its own document, so changing one position is a single small update.

## Setup
```
pip install "pymongo[srv]"
export MONGODB_URI="mongodb+srv://..."
python setup_mongo.py --seed you@example.com "Your Name"
```

## GitHub secrets
`MONGODB_URI` and optionally `MONGODB_DB`, next to the SMTP secrets.

## Security notes
- Give the script a **read-only** database user limited to this database.
- GitHub Actions runners have changing IP addresses, so Atlas Network Access has to allow `0.0.0.0/0`. A strong password on a read-only user is what protects it.
- This repository is public. In MongoDB mode the script writes no dashboard files and its logs show only masked addresses (`m***@gmail.com`) with no figures. Do not commit real user data.
