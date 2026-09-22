import time, urllib.request, urllib.error
import live_trading as m

s = m.KalshiSigner()
print("key id:", repr(s.key_id), "| private key loaded:", s.private_key is not None)

path = "/trade-api/v2/portfolio/balance"
for base in ["https://external-api.kalshi.com",
             "https://api.elections.kalshi.com",
             "https://demo-api.kalshi.co"]:
    ts = str(int(time.time() * 1000))
    req = urllib.request.Request(base + path, headers={
        "KALSHI-ACCESS-KEY": s.key_id,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "KALSHI-ACCESS-SIGNATURE": s.sign(ts + "GET" + path),
        "User-Agent": "Mozilla/5.0"})
    try:
        r = urllib.request.urlopen(req, timeout=5)
        print(base, r.status, r.read()[:200])
    except urllib.error.HTTPError as e:
        print(base, e.code, e.read()[:300])
    except Exception as e:
        print(base, "ERR", e)