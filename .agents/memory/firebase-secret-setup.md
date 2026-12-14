---
name: Firebase secret setup
description: Safely configure and verify the service-account key used by QR table ordering.
---

The `FIREBASE_SERVICE_ACCOUNT_JSON` secret must contain the complete JSON object downloaded with **Generate new private key**. A service-account email, SDK code snippet, or file path is not sufficient. The `(default)` Firestore database must exist in the same Firebase project as that key.

**Why:** A secret can be present while still failing JSON parsing, and a valid key can still point to a project without a reachable default Firestore database.

**How to apply:** Request the credential only through the secure secrets flow. Never ask the user to paste or upload it in chat. Restart the app after an update, then verify Firestore through the public table lookup: an unknown table should return 404; setup or connectivity failures return 503.
