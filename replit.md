# Running this project on Replit

This project is a Flask-served website. The `Start application` workflow runs
`python server.py` on port 5000.

Install the packages in `requirements.txt` with:

```sh
pip install -r requirements.txt
```

The website loads at `/`, and the admin dashboard loads at `/admin.html`.
Integration credentials must be added as Replit Secrets; do not put them in
client-side JavaScript or commit them:

- `JSONBIN_BIN_ID`
- `JSONBIN_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
- `ADMIN_PASSWORD` (choose a new dashboard password)
- `FIREBASE_SERVICE_ACCOUNT_JSON` (paste the complete downloaded service-account JSON object, not the SDK snippet or file path)

The Flask admin session uses the existing `SESSION_SECRET` secret. The product
catalog defaults are in `products.json`; saved prices and the daily dish share
the configured JSONBin record without overwriting each other.

QR table orders and table definitions are stored in Firestore. The service
account credential stays server-side; public QR pages can only read whether a
table is active, while order lists and table management require an admin session.
Create the `(default)` Firestore database in the same Firebase project as the
service-account key before using table ordering.
