"""The Telegram channel: Bot API adapter, formatting, polling and the runner."""

import os

# python-telegram-bot 22 warns on int-valued durations unless this is set, and the test suite
# turns warnings into errors. Set before anything in this package imports `telegram`.
os.environ.setdefault("PTB_TIMEDELTA", "1")
