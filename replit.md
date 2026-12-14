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

The Flask admin session uses the existing `SESSION_SECRET` secret. Product
defaults are in `products.json` and seed the local SQLite catalog on first run;
the app copies any existing saved prices from JSONBin during that one-time
migration. Product names, categories, and prices are then stored locally. The
daily-dish selection continues to use the configured JSONBin record and stores
an array of dishes with a separate price for each selected dish.

QR table definitions and incoming table orders are stored locally in
`restaurant_orders.db` (Python's built-in SQLite, requiring no external cloud
account). Public QR pages can only check whether a table is active, while order
lists and table management require an admin session.

Orders submitted from the main website checkout are also saved in this local
database and appear in the admin order list as website orders. Telegram is an
optional notification channel; a Telegram failure must not discard a saved
order or show a false checkout success before local persistence succeeds.
The QR menu does not ask for or store a customer phone number on new orders;
the main website checkout still asks for it.
