import os
import requests
from flask import Flask, request, jsonify, send_from_directory

app = Flask(__name__, static_folder='.')

JSONBIN_BIN_ID = os.environ.get('JSONBIN_BIN_ID', '')
JSONBIN_API_KEY = os.environ.get('JSONBIN_API_KEY', '')
TELEGRAM_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
TELEGRAM_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '')


def jsonbin_error():
    return jsonify({'ok': False, 'error': 'JSONBin is not configured'}), 503


@app.route('/api/dish', methods=['GET', 'PUT'])
def dish_api():
    if not JSONBIN_BIN_ID or not JSONBIN_API_KEY:
        return jsonbin_error()

    url = f'https://api.jsonbin.io/v3/b/{JSONBIN_BIN_ID}'
    if request.method == 'GET':
        url += '/latest'
        payload = None
    else:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or 'dish' not in payload:
            return jsonify({'ok': False, 'error': 'A dish field is required'}), 400

    try:
        response = requests.request(
            request.method,
            url,
            headers={'X-Master-Key': JSONBIN_API_KEY},
            json=payload,
            timeout=10,
        )
        try:
            result = response.json()
        except ValueError:
            result = {'ok': response.ok}
        return jsonify(result), response.status_code
    except requests.RequestException:
        return jsonify({'ok': False, 'error': 'JSONBin request failed'}), 502

@app.route('/send-telegram', methods=['POST'])
def send_telegram():
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return jsonify({'ok': False, 'error': 'Telegram is not configured'}), 503

    data = request.get_json(silent=True)
    text = data.get('text', '') if isinstance(data, dict) else ''
    if not isinstance(text, str) or not text:
        return jsonify({'ok': False, 'error': 'no text'}), 400
    try:
        response = requests.post(
            f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',
            json={'chat_id': TELEGRAM_CHAT_ID, 'text': text, 'parse_mode': 'HTML'},
            timeout=10
        )
        return jsonify(response.json()), response.status_code
    except (requests.RequestException, ValueError):
        return jsonify({'ok': False, 'error': 'Telegram request failed'}), 502

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def serve(path):
    if path in ('', 'index.html', 'admin.html'):
        return send_from_directory('.', path or 'index.html')

    # Serve only public assets from the project root, never source or config files.
    if (
        path
        and '/' not in path
        and not path.startswith('.')
        and os.path.splitext(path)[1].lower()
        in {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg', '.ico', '.css'}
        and os.path.isfile(path)
    ):
        return send_from_directory('.', path)

    return jsonify({'ok': False, 'error': 'Not found'}), 404

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=False)
