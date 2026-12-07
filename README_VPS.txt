SHOPIFY PUBLIC SITE CHECKER - VPS SETUP
======================================

FILES
- main.py: Telegram bot
- rq.txt: Python dependencies (requirements.txt is also included)
- reports/: generated TXT reports are saved here on the VPS

REQUIREMENTS
- Ubuntu/Debian VPS
- Python 3.10 or newer
- A Telegram bot token from BotFather

INSTALL
1. Upload and extract this ZIP on your VPS.
2. Open the extracted folder in SSH.
3. Create a virtual environment and install dependencies:

   python3 -m venv venv
   source venv/bin/activate
   pip install --upgrade pip
   pip install -r rq.txt

SET BOT TOKEN (do not paste your token into public code/repositories)

   export BOT_TOKEN='PASTE_YOUR_BOTFATHER_TOKEN_HERE'

START

   python main.py

Keep the process running with your VPS process manager (recommended: systemd).
For a quick temporary background run:

   nohup python main.py > bot.log 2>&1 &

OPTIONAL SETTINGS

   export MAX_URLS_PER_BATCH=3000
   export REQUEST_TIMEOUT=8
   export CONCURRENCY=8
   export REPORT_DIR=reports

BOT COMMANDS
/start /help - welcome and instructions
/check or /web - usage instructions
/status - whether a batch is running
/stop - stop the current batch; completed results are sent as a partial TXT report

INPUT
- Send URLs as text, one per line
- Or upload a .txt/.csv file (maximum upload size configured as 1 MB)
- Maximum 3000 unique URLs per batch

REPORTS
After a batch, the bot sends one TXT document in Telegram. A copy is also saved
on the VPS under reports/. Partial results are saved and sent if /stop is used.

IMPORTANT SCOPE
This bot checks publicly accessible website pages and storefront route responses.
It does not submit checkout forms, enter payment/card details, test cards, or place
orders. Public payment-provider text hints are not proof that a gateway is active.
Only check websites you own or are authorized to assess.
