# Running this project on Replit

This project is a Flask-served website. The `Start application` workflow runs
`python server.py` on port 5000.

Install the packages in `requirements.txt` with:

```sh
pip install -r requirements.txt
```

The website loads at `/`, and the daily-dish editor loads at `/admin.html`.
Integration credentials must be added as Replit Secrets; do not put them in
client-side JavaScript or commit them:

- `JSONBIN_BIN_ID`
- `JSONBIN_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`
