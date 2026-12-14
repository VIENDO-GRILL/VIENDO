---
name: QR order storage
description: Storage decision for QR table definitions and incoming table orders.
---

Store QR tables and incoming table orders locally in `restaurant_orders.db` (Python built-in SQLite) rather than Firebase/Firestore or any external cloud database.

**Why:** The user explicitly stated they do not want any Cloud or external database setup and want everything completely free.

**How to apply:** Keep table management and QR order persistence local in `server.py` unless the user explicitly asks to migrate to an external service later.
