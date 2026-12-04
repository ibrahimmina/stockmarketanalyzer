#!/usr/bin/env python3
"""Portfolio Desk mailer: builds the stock dashboard and emails it once a day.

Runs on GitHub Actions after the US close.

Sections: unrealized P/L, one table of positions with signals and Fibonacci
levels, news and analyst ratings per holding, and the most active stocks.

Users and portfolios come from MongoDB when MONGODB_URI is set (one email per
active user, built from that user's positions). Without it the script falls
back to portfolio.csv and MAIL_TO, which is what the Colab test uses.

Quotes come from Yahoo Finance through yfinance, so they are delayed and each
one is labelled with its own date.

Usage:
    python dashboard_mailer.py            # send if it is after the close on a weekday
    python dashboard_mailer.py --force    # build and send now
    python dashboard_mailer.py --dry-run  # write the dashboards, send nothing
    python dashboard_mailer.py --only me@example.com --force   # one MongoDB user
"""
import argparse
import csv
import datetime as dt
import html
import os
import smtplib
import re
import socket
import ssl
import sys
import time
from email.message import EmailMessage
from zoneinfo import ZoneInfo

import yfinance as yf

NY = ZoneInfo("America/New_York")

# The workflow fires twice a day (US daylight and standard time). Only the
# firing that lands in this New York window sends, so you get one email a day
# all year. The US market closes at 16:00 New York time.
SEND_WINDOW = (16 * 60, 16 * 60 + 45)


# ----------------------------------------------------------------- schedule
def in_send_window(now=None):
    now = now or dt.datetime.now(NY)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return SEND_WINDOW[0] <= minutes < SEND_WINDOW[1]


# ---------------------------------------------------------------- portfolio
def load_portfolio(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            r = {k.strip().lower(): (v or "").strip() for k, v in r.items()}
            if not r.get("ticker"):
                continue
            rows.append({
                "ticker": r["ticker"].upper(),
                "shares": float(r["shares"]),
                "avg_cost": float(r["avg_cost"]),
                "buy_date": r.get("buy_date", ""),
            })
    return rows


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def mask_email(addr):
    """m***@gmail.com. GitHub Actions logs of a public repo are public, so logs never show full addresses."""
    name, _, domain = (addr or "").partition("@")
    return f"{name[:1]}***@{domain}" if domain else "***"


def load_users_from_mongo(only=None):
    """Active users with their positions, from MongoDB.

    users:     {_id, email, name, active}
    positions: {user_id -> users._id, ticker, shares, avg_cost, buy_date}
    See MONGODB.md. Rows that do not validate are skipped with a warning.
    """
    uri = clean_env("MONGODB_URI")
    if not uri:
        raise MailError("MONGODB_URI is not set.")
    from pymongo import MongoClient          # imported here so the CSV/Colab path needs no pymongo
    client = MongoClient(uri, serverSelectionTimeoutMS=20000)
    try:
        db = client[clean_env("MONGODB_DB") or "portfolio_desk"]
        query = {"active": {"$ne": False}}
        if only:
            query["email"] = only.strip().lower()
        users, seen = [], set()
        for u in db["users"].find(query, {"email": 1, "name": 1}):
            email = str(u.get("email") or "").strip().lower()
            if not EMAIL_RE.match(email):
                print(f"skip user {u['_id']}: invalid email", file=sys.stderr)
                continue
            if email in seen:
                print(f"skip duplicate user {mask_email(email)}", file=sys.stderr)
                continue
            seen.add(email)
            users.append({"id": u["_id"], "email": email, "name": u.get("name"), "positions": []})
        by_id = {u["id"]: u for u in users}
        if by_id:
            for r in db["positions"].find({"user_id": {"$in": list(by_id)}}):
                try:
                    pos = {"ticker": str(r["ticker"]).strip().upper(), "shares": float(r["shares"]),
                           "avg_cost": float(r["avg_cost"]), "buy_date": str(r.get("buy_date") or "")[:10]}
                    if not pos["ticker"] or pos["shares"] <= 0 or pos["avg_cost"] < 0:
                        raise ValueError("non-positive shares or cost")
                except (KeyError, TypeError, ValueError) as exc:
                    print(f"skip position {r.get('_id')}: {exc}", file=sys.stderr)
                    continue
                by_id[r["user_id"]]["positions"].append(pos)
        return users
    finally:
        client.close()


# ------------------------------------------------------------------- quotes
def parse_news(item):
    c = item.get("content", item)
    provider = c.get("provider") or {}
    link = c.get("canonicalUrl") or c.get("clickThroughUrl") or {}
    return {
        "title": c.get("title") or "",
        "source": provider.get("displayName") or c.get("publisher") or "",
        "when": (c.get("pubDate") or c.get("displayTime") or "")[:10],
        "url": link.get("url") if isinstance(link, dict) else c.get("link"),
    }


# ---------------------------------------------------------------- turning points
LOOKBACK = 60          # sessions used to find the peak
FALL_PCT = 10.0        # peak-falling: latest close at least this far under the peak
RISE_PCT = 8.0         # trough-rising: latest close at least this far above the low
DEEP_PCT = 20.0        # trough-rising: the low was at least this far under the peak
FRESH_LOW = 5          # trough-rising: the low was set within this many sessions


def sma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def ema(vals, n):
    if len(vals) < n:
        return None
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    for v in vals[n:]:
        e = v * k + e * (1 - k)
    return e


def analyze_turning(closes, dates):
    """Peak-then-falling and trough-then-rising screen from daily closes, plus
    EMA 20/50, SMA 50/200 and Bollinger Bands (20, 2 sigma). Pure function."""
    n = len(closes)
    if n < 20:
        return None
    w0 = max(0, n - LOOKBACK)
    win = closes[w0:]
    hi_i = max(range(len(win)), key=lambda i: win[i])
    lo_i = min(range(hi_i, len(win)), key=lambda i: win[i])   # lowest close after the peak
    hi, lo, last = win[hi_i], win[lo_i], win[-1]
    drop = (lo / hi - 1) * 100
    bounce = (last / lo - 1) * 100
    since_low = len(win) - 1 - lo_i
    if since_low <= FRESH_LOW and drop <= -DEEP_PCT and bounce >= RISE_PCT:
        sig = "trough_rising"
    elif last <= hi * (1 - FALL_PCT / 100) and bounce < RISE_PCT:
        sig = "peak_falling"
    else:
        sig = "none"
    m20 = sma(closes, 20)
    sd = (sum((v - m20) ** 2 for v in closes[-20:]) / 20) ** 0.5
    up, lowb = m20 + 2 * sd, m20 - 2 * sd
    return dict(signal=sig, peak=hi, peak_date=dates[w0 + hi_i], trough=lo, trough_date=dates[w0 + lo_i],
                drop=drop, bounce=bounce, last=last, sessions=n,
                ema20=ema(closes, 20), ema50=ema(closes, 50), sma50=sma(closes, 50), sma200=sma(closes, 200),
                bb_up=up, bb_mid=m20, bb_low=lowb,
                bb_pos=(last - lowb) / (up - lowb) * 100 if up > lowb else None,
                fibs=[(f"{int(r * 1000) / 10:g}%", lo + (hi - lo) * r) for r in (0.236, 0.382, 0.5, 0.618)])


def fib_text(a):
    """Nearest Fibonacci retracement level above and below the last price."""
    up = next(((n, p) for n, p in a["fibs"] if p > a["last"]), None)
    dn = [(n, p) for n, p in a["fibs"] if p <= a["last"]]
    dn = dn[-1] if dn else ("trough", a["trough"])
    top = f"Up {up[0]} {usd(up[1])}" if up else "Above 61.8%"
    return top, f"Down {dn[0]} {usd(dn[1])}"


_MARKET = {}   # ticker -> market data, so a ticker held by many users is fetched once per run


def get_holding(pos):
    sym = pos["ticker"]
    if sym not in _MARKET:
        _MARKET[sym] = _fetch_market({"ticker": sym})
    return {**_MARKET[sym], **pos}


def _fetch_market(pos):
    sym = pos["ticker"]
    out = dict(pos, name=sym, price=None, change=None, as_of=None, rating=None,
               target=None, analysts=None, pe=None, news=[], error=None)
    try:
        t = yf.Ticker(sym)
        hist = t.history(period="1y", interval="1d", auto_adjust=False)
        hist = hist.dropna(subset=["Close"])
        if hist.empty:
            out["error"] = "no price data"
            return out
        out["price"] = float(hist["Close"].iloc[-1])
        out["as_of"] = hist.index[-1].date().isoformat()
        if len(hist) > 1:
            prev = float(hist["Close"].iloc[-2])
            out["change"] = (out["price"] / prev - 1) * 100 if prev else None
        out["turn"] = analyze_turning(hist["Close"].astype(float).tolist(),
                                      [d.date().isoformat() for d in hist.index])
    except Exception as exc:  # network or parsing problem
        out["error"] = str(exc)[:120]
        return out
    try:
        info = t.info or {}
        out["name"] = info.get("shortName") or sym
        out["rating"] = info.get("recommendationKey")
        out["target"] = info.get("targetMeanPrice")
        out["analysts"] = info.get("numberOfAnalystOpinions")
        out["pe"] = info.get("trailingPE")
    except Exception:
        pass
    try:
        out["news"] = [parse_news(n) for n in (t.news or [])[:3]]
    except Exception:
        pass
    return out


def get_trending(limit=8):
    try:
        res = yf.screen("most_actives", count=limit)
        rows = []
        for q in res.get("quotes", [])[:limit]:
            rows.append({
                "symbol": q.get("symbol"),
                "name": q.get("shortName") or q.get("symbol"),
                "price": q.get("regularMarketPrice"),
                "change": q.get("regularMarketChangePercent"),
                "volume": q.get("regularMarketVolume"),
            })
        return rows
    except Exception as exc:
        print(f"trending list unavailable: {exc}", file=sys.stderr)
        return []


# ------------------------------------------------------------------- render
C = {"fg": "#14202b", "muted": "#5d6b78", "line": "#dde3e8", "bg": "#f3f5f7",
     "card": "#ffffff", "gain": "#0f7a45", "loss": "#b3261e", "accent": "#0b6e7f", "warn": "#8a5a00"}
FONT = "font-family:Arial,Helvetica,sans-serif;"
MONO = "font-family:Consolas,Menlo,monospace;"


def usd(x, d=2):
    return f"{'-' if x < 0 else ''}${abs(x):,.{d}f}"


def signed_usd(x, d=2):
    return ("+" if x > 0 else "") + usd(x, d)


def pct(x):
    return f"{'+' if x > 0 else ''}{x:.2f}%"


def color(x):
    return C["gain"] if x > 0 else C["loss"] if x < 0 else C["muted"]


def esc(x):
    return html.escape(str(x if x is not None else ""))


def th(label, left=False):
    return (f'<th style="{FONT}font-size:11px;text-transform:uppercase;color:{C["muted"]};'
            f'text-align:{"left" if left else "right"};padding:6px 8px;border-bottom:1px solid {C["line"]}">{label}</th>')


def td(content, left=False, extra=""):
    return (f'<td style="{FONT}font-size:13px;text-align:{"left" if left else "right"};padding:8px;'
            f'border-bottom:1px solid {C["line"]};{extra}">{content}</td>')


def section(title, body):
    return (f'<table width="100%" cellpadding="0" cellspacing="0" style="margin-top:16px;background:{C["card"]};'
            f'border:1px solid {C["line"]}"><tr><td style="padding:14px">'
            f'<div style="{FONT}font-size:12px;font-weight:bold;letter-spacing:1px;text-transform:uppercase;'
            f'color:{C["muted"]};margin-bottom:8px">{title}</div>{body}</td></tr></table>')


def render(holdings, trending, now, name=None):
    priced = [h for h in holdings if h["price"] is not None]
    for h in holdings:
        h["basis"] = h["shares"] * h["avg_cost"]
        if h["price"] is not None:
            h["value"] = h["shares"] * h["price"]
            h["pl"] = h["value"] - h["basis"]
            h["plp"] = h["pl"] / h["basis"] * 100
    mv = sum(h["value"] for h in priced)
    cb = sum(h["basis"] for h in priced)
    pl = mv - cb
    plp = pl / cb * 100 if cb else 0.0

    kpi = (f'<table width="100%" cellpadding="0" cellspacing="0"><tr>'
           f'<td style="{FONT}padding:4px 16px 4px 0"><div style="font-size:12px;color:{C["muted"]}">Unrealized P/L</div>'
           f'<div style="{MONO}font-size:26px;color:{color(pl)}">{signed_usd(pl)}</div>'
           f'<div style="{MONO}font-size:12px;color:{color(pl)}">{pct(plp)} on cost</div></td>'
           f'<td style="{FONT}padding:4px 16px"><div style="font-size:12px;color:{C["muted"]}">Market value</div>'
           f'<div style="{MONO}font-size:20px">{usd(mv, 0)}</div></td>'
           f'<td style="{FONT}padding:4px 0 4px 16px"><div style="font-size:12px;color:{C["muted"]}">Cost basis</div>'
           f'<div style="{MONO}font-size:20px">{usd(cb, 0)}</div></td></tr></table>')

    SIG = {"trough_rising": ("Trough, rising", C["gain"]), "peak_falling": ("Peak, falling", C["loss"]),
           "none": ("No turn", C["muted"])}
    sub = f'color:{C["muted"]};font-size:11px'
    rows = ("<tr>" + th("Holding", True) + th("Day %") + th("P/L") + th("Return") + th("Signal", True) + th("Last")
            + th("Peak") + th("Trough") + th("EMA 20/50") + th("Fibonacci") + "</tr>")
    for h in holdings:
        name = f'<b>{esc(h["ticker"])}</b><br><span style="{sub}">{h["shares"]:g} sh @ {usd(h["avg_cost"])}</span>'
        if h["price"] is None:
            rows += ("<tr>" + td(name, True) + td(f'no quote ({esc(h["error"])})', True, f"color:{C['warn']}")
                     + "".join(td("") for _ in range(8)) + "</tr>")
            continue
        a = h.get("turn")
        lab, col = SIG[a["signal"]] if a else ("n/a", C["muted"])
        if a:
            e20, e50 = a["ema20"], a["ema50"]
            ema_t = (f'{e20:.1f} / {e50:.1f}<br><span style="{sub}">20 {"above" if e20 > e50 else "below"} 50</span>'
                     if e50 else "n/a")
            f_up, f_dn = fib_text(a)
            fib_t = f'{f_up}<br><span style="{sub}">{f_dn}</span>'
            peak = f'{usd(a["peak"])}<br><span style="{sub}">{a["peak_date"]}</span>'
            trough = f'{usd(a["trough"])}<br><span style="{sub}">{a["trough_date"]}</span>'
        else:
            ema_t = fib_t = peak = trough = "n/a"
        day = pct(h["change"]) if h["change"] is not None else "-"
        rows += ("<tr>" + td(name, True)
                 + td(day, False, MONO + f"color:{color(h['change'] or 0)}")
                 + td(signed_usd(h["pl"]), False, MONO + f"color:{color(h['pl'])}")
                 + td(pct(h["plp"]), False, MONO + f"color:{color(h['plp'])}")
                 + td(f'<b style="color:{col}">{lab}</b>', True)
                 + td(f'{usd(h["price"])}<br><span style="{sub}">{esc(h["as_of"])}</span>', False, MONO)
                 + td(peak, False, MONO) + td(trough, False, MONO) + td(ema_t, False, MONO) + td(fib_t, False, MONO) + "</tr>")
    positions = (f'<div style="overflow-x:auto"><table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;min-width:640px">{rows}</table></div>'
                 f'<div style="{FONT}font-size:11px;color:{C["muted"]};margin-top:8px">Prices are daily bars from Yahoo Finance; the date under each price is the bar it comes from. '
                 f'Peak is the highest close in the last {LOOKBACK} sessions. Peak, falling: close at least {FALL_PCT:g}% under the peak with under {RISE_PCT:g}% bounce off the low. '
                 f'Trough, rising: low set in the last {FRESH_LOW} sessions, at least {DEEP_PCT:g}% under the peak, bounce of {RISE_PCT:g}% or more. '
                 f'Fibonacci levels are 23.6, 38.2, 50 and 61.8% retracements of the peak-to-trough fall. A screen of price action, not advice.</div>')

    news = ""
    for h in holdings:
        label = (h["rating"] or "n/a").replace("_", " ").title()
        meta = []
        if h["target"]:
            meta.append(f'avg target {usd(h["target"], 0)}')
        if h["analysts"]:
            meta.append(f'{h["analysts"]} analysts')
        if h["pe"]:
            meta.append(f'P/E {h["pe"]:.1f}')
        news += (f'<div style="{FONT}margin-bottom:12px"><b style="font-size:13px">{esc(h["ticker"])}</b> '
                 f'<span style="font-size:12px;color:{C["accent"]};font-weight:bold">{esc(label)}</span> '
                 f'<span style="font-size:12px;color:{C["muted"]}">{esc(" · ".join(meta))}</span>')
        for n in h["news"]:
            title = esc(n["title"])
            if n.get("url"):
                title = f'<a href="{esc(n["url"])}" style="color:{C["fg"]}">{title}</a>'
            news += (f'<div style="font-size:13px;margin-top:4px">{title} '
                     f'<span style="font-size:11px;color:{C["muted"]}">{esc(n["source"])} · {esc(n["when"])}</span></div>')
        if not h["news"]:
            news += f'<div style="font-size:12px;color:{C["muted"]};margin-top:4px">No headlines returned.</div>'
        news += "</div>"

    trend = ""
    if trending:
        r = "<tr>" + th("Stock", True) + th("Price") + th("Change") + th("Volume") + "</tr>"
        for q in trending:
            chg = q["change"] or 0
            vol = f'{q["volume"] / 1e6:.1f}M' if q["volume"] else "-"
            r += ("<tr>" + td(f'{esc(q["name"])} <span style="color:{C["muted"]}">{esc(q["symbol"])}</span>', True)
                  + td(usd(q["price"]) if q["price"] else "-", False, MONO)
                  + td(pct(chg), False, MONO + f"color:{color(chg)}") + td(vol, False, MONO) + "</tr>")
        trend = f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{r}</table>'

    stamp = now.strftime("%a %d %b %Y, %H:%M %Z")
    body = (f'<table width="100%" cellpadding="0" cellspacing="0" style="background:{C["bg"]}"><tr><td align="center" style="padding:16px">'
            f'<table width="720" cellpadding="0" cellspacing="0" style="max-width:720px;width:100%"><tr><td>'
            f'<div style="{FONT}font-size:22px;font-weight:bold;color:{C["fg"]}">Portfolio Desk</div>'
            f'<div style="{FONT}font-size:12px;color:{C["muted"]}">Daily update{(" for " + esc(name)) if name else ""} · {stamp}</div>'
            + section("Unrealized P/L", kpi)
            + section("Positions, signals and levels", positions)
            + section("News and analyst ratings", news)
            + (section("Most active stocks", trend) if trend else "")
            + '</td></tr></table></td></tr></table>')
    page = f'<!doctype html><html><head><meta charset="utf-8"><title>Portfolio Desk</title></head><body style="margin:0">{body}</body></html>'
    return page, pl, plp


# --------------------------------------------------------------------- mail
def clean_env(name):
    """Read a secret and strip the mistakes people make when pasting it:
    spaces, newlines and surrounding quotes."""
    return (os.environ.get(name) or "").strip().strip("\"'").strip()


def clean_host(raw):
    """smtp.gmail.com, even if the secret was pasted as smtps://smtp.gmail.com:465/."""
    host = raw
    for prefix in ("smtps://", "smtp://", "https://", "http://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix):]
    host = host.split("/")[0]
    port = None
    if ":" in host:
        host, port = host.rsplit(":", 1)
    return host.strip(), port


class MailError(Exception):
    """A configuration or mail-server problem with a readable message."""


def open_smtp():
    need = ["SMTP_HOST", "SMTP_USER", "SMTP_PASS"]
    missing = [k for k in need if not clean_env(k)]
    if missing:
        raise MailError(f"Missing secrets: {', '.join(missing)}")
    host, host_port = clean_host(clean_env("SMTP_HOST"))
    port = int(clean_env("SMTP_PORT") or host_port or 465)
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            smtp = smtplib.SMTP_SSL(host, port, context=ctx, timeout=60)
        else:
            smtp = smtplib.SMTP(host, port, timeout=60)
            smtp.starttls(context=ctx)
        smtp.login(clean_env("SMTP_USER"), clean_env("SMTP_PASS"))
        return smtp
    except socket.gaierror:
        raise MailError(f"Cannot find the mail server {host!r} (port {port}). Check the SMTP_HOST secret: "
                        "it should be just a name such as smtp.gmail.com, with no spaces, quotes or https://.")
    except smtplib.SMTPAuthenticationError:
        raise MailError("The mail server rejected the login. For Gmail, SMTP_PASS must be a 16-character "
                        "app password and SMTP_USER your full address.")


def send_email(subject, html_body, to=None, smtp=None):
    """Send one email. Pass an open `smtp` connection to reuse it for many recipients."""
    to = to or clean_env("MAIL_TO")
    if not to:
        raise MailError("Missing recipient: set MAIL_TO, or use MongoDB users.")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = clean_env("MAIL_FROM") or clean_env("SMTP_USER")
    msg["To"] = to
    msg.set_content("This email needs an HTML-capable mail client.")
    msg.add_alternative(html_body, subtype="html")
    own = smtp is None
    smtp = smtp or open_smtp()
    try:
        smtp.send_message(msg)
    finally:
        if own:
            try:
                smtp.quit()
            except Exception:
                pass


def run(portfolio="portfolio.csv", force=False, dry_run=False, source="auto", only=None):
    """Build the dashboard(s) and email them.

    source: "mongo", "csv" or "auto" (mongo when MONGODB_URI is set).
    CSV mode returns the HTML page, or None if skipped (importable from a notebook:
    dashboard_mailer.run(force=True, dry_run=True)). MongoDB mode returns a summary dict.
    """
    now = dt.datetime.now(NY)
    if not force and not in_send_window(now):
        print(f"{now:%a %H:%M %Z}: outside the daily send window (16:00-16:45 ET, weekdays), nothing to send.")
        return None
    mongo = source == "mongo" or (source == "auto" and bool(clean_env("MONGODB_URI")))
    if not mongo:
        holdings = [get_holding(p) for p in load_portfolio(portfolio)]
        page, pl, plp = render(holdings, get_trending(), now)
        with open("dashboard.html", "w", encoding="utf-8") as f:
            f.write(page)
        subject = f"Portfolio Desk: unrealized P/L {signed_usd(pl, 0)} ({pct(plp)})"
        print(subject)
        if dry_run:
            print("Dry run: wrote dashboard.html, no email sent.")
            return page
        send_email(subject, page)
        print("Email sent.")
        return page

    users = load_users_from_mongo(only)
    print(f"{len(users)} active user(s) from MongoDB.")
    trending = get_trending()
    summary = {"sent": 0, "skipped": 0, "failed": 0}
    smtp = None
    outdir = "dashboards"
    if dry_run:
        os.makedirs(outdir, exist_ok=True)
    try:
        for n, u in enumerate(users, 1):
            tag = f"[{n}/{len(users)}] {mask_email(u['email'])}"
            if not u["positions"]:
                print(f"{tag}: no positions, skipped.")
                summary["skipped"] += 1
                continue
            try:
                holdings = [get_holding(p) for p in u["positions"]]
                page, pl, plp = render(holdings, trending, now, u.get("name"))
                subject = f"Portfolio Desk: unrealized P/L {signed_usd(pl, 0)} ({pct(plp)})"
                if dry_run:
                    with open(os.path.join(outdir, f"user{n}.html"), "w", encoding="utf-8") as f:
                        f.write(page)
                    print(f"{tag}: dry run, wrote {outdir}/user{n}.html")
                    summary["skipped"] += 1
                    continue
                if smtp is None:
                    smtp = open_smtp()
                try:
                    send_email(subject, page, to=u["email"], smtp=smtp)
                except smtplib.SMTPServerDisconnected:      # connection dropped mid-run: reconnect once
                    smtp = open_smtp()
                    send_email(subject, page, to=u["email"], smtp=smtp)
                print(f"{tag}: sent.")      # no figures in the log: Actions logs of a public repo are public
                summary["sent"] += 1
                time.sleep(1)
            except MailError:
                raise                       # a mail-setup problem affects everyone: stop and report it
            except Exception as exc:
                print(f"{tag}: FAILED, {type(exc).__name__}: {str(exc)[:120]}", file=sys.stderr)
                summary["failed"] += 1
    finally:
        if smtp is not None:
            try:
                smtp.quit()
            except Exception:
                pass
    print(f"Done: {summary['sent']} sent, {summary['skipped']} skipped, {summary['failed']} failed.")
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--portfolio", default="portfolio.csv")
    ap.add_argument("--source", choices=["auto", "mongo", "csv"], default="auto")
    ap.add_argument("--only", help="MongoDB mode: send only to this email address")
    ap.add_argument("--force", action="store_true", help="ignore the send window")
    ap.add_argument("--dry-run", action="store_true", help="write the dashboards and skip the email")
    args = ap.parse_args()
    # A run started by hand from the GitHub Actions tab always sends.
    force = args.force or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    try:
        result = run(args.portfolio, force, args.dry_run, args.source, args.only)
    except MailError as exc:
        sys.exit(str(exc))
    if isinstance(result, dict) and result["failed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
