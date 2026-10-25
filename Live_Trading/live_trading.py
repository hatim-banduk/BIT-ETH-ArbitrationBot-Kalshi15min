#!/usr/bin/env python3
"""
LIVE pair strategy (BTC/ETH 15m Kalshi markets).  Launcher for the `pairbot` package.

Requires:  pip install cryptography

SAFETY: orders are only sent when KALSHI_LIVE_ORDERS=1 is set in the environment.
Without it the bot runs in DRY-RUN mode (no orders, no fund transfers).

Credentials (never hard-code them):
    KALSHI_API_KEY_ID        your API key id
    KALSHI_PRIVATE_KEY_PATH  path to your RSA private key PEM file
    KALSHI_KEY_PASSPHRASE    (optional) key passphrase
Fallback: live_reactions/apikey.json and live_reactions/privatekey.json (each with a "code"
field), resolved relative to this file, are read if the env vars are not set.

Tune the strategy in pairbot/config.py.
"""
from Live_Trading.bot import PairLiveBot

if __name__ == "__main__":
    try:
        PairLiveBot().run()
    except KeyboardInterrupt:
        print("\nStopped.")
