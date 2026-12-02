#!/usr/bin/env python3
"""Portfolio Desk mailer: builds the stock dashboard and emails it once a day.

Runs on GitHub Actions after the US close.

Sections: unrealized P/L from portfolio.csv, positions, news and analyst
ratings per holding, and the most active stocks.

Quotes come from Yahoo Finance through yfinance, so they are delayed and each
one is labelled with its own date.

Usage:
    python dashboard_mailer.py            # send if it is after the close on a weekday
    python dashboard_mailer.py --force    # build and send now
    python dashboard_mailer.py --dry-run  # write dashboard.html, send nothing
"""
import argparse
import csv
import datetime as dt
import html
import os
import smtplib
import socket
import ssl
import sys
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
                bb_pos=(last - lowb) / (up - lowb) * 100 if up > lowb else None)


def get_holding(pos):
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


def render(holdings, trending, now):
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

    rows = "<tr>" + th("Holding", True) + th("Shares") + th("Avg cost") + th("Last") + th("Day") + th("Value") + th("P/L") + th("Return") + "</tr>"
    for h in holdings:
        if h["price"] is None:
            rows += ("<tr>" + td(f'<b>{esc(h["ticker"])}</b>', True) + td(f'{h["shares"]:g}') + td(usd(h["avg_cost"]))
                     + td(f'no quote ({esc(h["error"])})', False, f"color:{C['warn']}") + td("") + td("") + td("") + td("") + "</tr>")
            continue
        day = pct(h["change"]) if h["change"] is not None else "-"
        rows += ("<tr>"
                 + td(f'<b>{esc(h["ticker"])}</b><br><span style="color:{C["muted"]};font-size:11px">{esc(h["name"])}</span>', True)
                 + td(f'{h["shares"]:g}', False, MONO) + td(usd(h["avg_cost"]), False, MONO)
                 + td(f'{usd(h["price"])}<br><span style="color:{C["muted"]};font-size:11px">{esc(h["as_of"])}</span>', False, MONO)
                 + td(day, False, MONO + f"color:{color(h['change'] or 0)}")
                 + td(usd(h["value"]), False, MONO)
                 + td(signed_usd(h["pl"]), False, MONO + f"color:{color(h['pl'])}")
                 + td(pct(h["plp"]), False, MONO + f"color:{color(h['plp'])}") + "</tr>")
    positions = (f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{rows}</table>'
                 f'<div style="{FONT}font-size:11px;color:{C["muted"]};margin-top:8px">Prices are daily bars from Yahoo Finance; '
                 f'the date under each price is the bar it comes from.</div>')

    def vs(px, ref):
        return f'{(px / ref - 1) * 100:+.1f}%' if ref else "n/a"

    SIG = {"trough_rising": ("Trough, rising", C["gain"]), "peak_falling": ("Peak, falling", C["loss"]),
           "none": ("No turn", C["muted"])}
    tr = ("<tr>" + th("Holding", True) + th("Signal", True) + th("Peak") + th("Trough") + th("Peak to trough")
          + th("Off trough") + th("vs SMA 50") + th("vs SMA 200") + th("EMA 20/50") + th("Bollinger %B") + "</tr>")
    for h in holdings:
        a = h.get("turn")
        if not a:
            tr += "<tr>" + td(f'<b>{esc(h["ticker"])}</b>', True) + td("not enough history", True, f"color:{C['muted']}") + "</tr>"
            continue
        lab, col = SIG[a["signal"]]
        cross = "n/a" if a["ema50"] is None else ("20 above 50" if a["ema20"] > a["ema50"] else "20 below 50")
        bpos = f'{a["bb_pos"]:.0f}%' if a["bb_pos"] is not None else "n/a"
        tr += ("<tr>" + td(f'<b>{esc(h["ticker"])}</b>', True)
               + td(f'<b style="color:{col}">{lab}</b>', True)
               + td(f'{usd(a["peak"])}<br><span style="color:{C["muted"]};font-size:11px">{a["peak_date"]}</span>', False, MONO)
               + td(f'{usd(a["trough"])}<br><span style="color:{C["muted"]};font-size:11px">{a["trough_date"]}</span>', False, MONO)
               + td(pct(a["drop"]), False, MONO + f"color:{C['loss']}")
               + td(pct(a["bounce"]), False, MONO + f"color:{color(a['bounce'])}")
               + td(vs(a["last"], a["sma50"]), False, MONO) + td(vs(a["last"], a["sma200"]), False, MONO)
               + td(cross, False, MONO) + td(bpos, False, MONO) + "</tr>")
    turning = (f'<table width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse">{tr}</table>'
               f'<div style="{FONT}font-size:11px;color:{C["muted"]};margin-top:8px">Peak is the highest close in the last {LOOKBACK} sessions. '
               f'Peak, falling: close at least {FALL_PCT:g}% under the peak with under {RISE_PCT:g}% bounce off the low. '
               f'Trough, rising: low set in the last {FRESH_LOW} sessions, at least {DEEP_PCT:g}% under the peak, and a bounce of {RISE_PCT:g}% or more. '
               f'Bollinger %B: 0% is the lower band, 100% the upper. A screen of price action, not advice.</div>')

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
            f'<div style="{FONT}font-size:12px;color:{C["muted"]}">Daily update · {stamp}</div>'
            + section("Unrealized P/L", kpi)
            + section("Positions", positions)
            + section("Turning points: peaks falling, troughs rising", turning)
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


def send_email(subject, html_body):
    need = ["SMTP_HOST", "SMTP_USER", "SMTP_PASS", "MAIL_TO"]
    missing = [k for k in need if not clean_env(k)]
    if missing:
        sys.exit(f"Missing secrets: {', '.join(missing)}")
    host, host_port = clean_host(clean_env("SMTP_HOST"))
    port = int(clean_env("SMTP_PORT") or host_port or 465)
    user = clean_env("SMTP_USER")
    password = clean_env("SMTP_PASS")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = clean_env("MAIL_FROM") or user
    msg["To"] = clean_env("MAIL_TO")
    msg.set_content("This email needs an HTML-capable mail client.")
    msg.add_alternative(html_body, subtype="html")
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, context=ctx, timeout=60) as s:
                s.login(user, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=60) as s:
                s.starttls(context=ctx)
                s.login(user, password)
                s.send_message(msg)
    except socket.gaierror:
        sys.exit(f"Cannot find the mail server {host!r} (port {port}). Check the SMTP_HOST secret: "
                 "it should be just a name such as smtp.gmail.com, with no spaces, quotes or https://.")
    except smtplib.SMTPAuthenticationError:
        sys.exit("The mail server rejected the login. For Gmail, SMTP_PASS must be a 16-character "
                 "app password and SMTP_USER your full address.")


def run(portfolio="portfolio.csv", force=False, dry_run=False):
    """Build the dashboard and email it. Returns the HTML, or None if skipped.

    Importable from a notebook: dashboard_mailer.run(force=True, dry_run=True).
    """
    now = dt.datetime.now(NY)
    if not force and not in_send_window(now):
        print(f"{now:%a %H:%M %Z}: outside the daily send window (16:00-16:45 ET, weekdays), nothing to send.")
        return None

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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--portfolio", default="portfolio.csv")
    ap.add_argument("--force", action="store_true", help="ignore the send window")
    ap.add_argument("--dry-run", action="store_true", help="write dashboard.html and skip the email")
    args = ap.parse_args()
    # A run started by hand from the GitHub Actions tab always sends.
    force = args.force or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    run(args.portfolio, force, args.dry_run)


if __name__ == "__main__":
    main()
