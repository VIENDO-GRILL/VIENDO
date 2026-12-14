---
name: Restaurant data storage
description: Storage and deletion decisions for the local restaurant catalog, tables, and QR orders.
---

Store menu products, categories, product prices, QR tables, and incoming table orders locally in `restaurant_orders.db` (Python built-in SQLite) rather than Firebase/Firestore or any external cloud database. Deleting a category also removes its products from the current menu; past order snapshots remain unchanged.

**Why:** The user explicitly stated they do not want any Cloud or external database setup and want everything completely free. They also chose to remove all products when deleting their category.

**How to apply:** Keep the live catalog, table management, and QR order persistence local unless the user explicitly asks to migrate to an external service later. Preserve product names and prices in historical order snapshots when current catalog entries are deleted.
