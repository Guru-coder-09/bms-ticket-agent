#!/usr/bin/env python3
"""
BookMyShow Ticket Availability Monitor Agent
--------------------------------------------
Monitors specific flagship screens (ALLU Cinemas Screen 1 Dolby Cinema &
Prasads Multiplex Screen 6 PCX) on BookMyShow continuously, bypassing WAF
challenges via TLS fingerprint emulation, and triggers escalating Telegram
"scream" alerts until acknowledged.
"""

import os
import sys
import time
import json
import argparse
import datetime
from pathlib import Path
from curl_cffi import requests

# Base paths
BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "last_state.json"
ENV_PATH = BASE_DIR / ".env"


def load_env_file():
    """Loads key=value pairs from .env if not already present in os.environ."""
    if not ENV_PATH.exists():
        return
    try:
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k and not os.environ.get(k):
                    os.environ[k] = v
    except Exception:
        pass


def load_config():
    if not CONFIG_PATH.exists():
        print(f"[!] Error: config.json not found at {CONFIG_PATH}")
        sys.exit(1)
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    if STATE_PATH.exists():
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            return {}
    return {}


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def play_local_alarm(enabled=True):
    """Plays an audible siren on Windows when running locally (not in CI)."""
    if not enabled or os.environ.get("CI") or sys.platform != "win32":
        return
    try:
        import winsound
        for _ in range(4):
            winsound.Beep(1400, 220)
            winsound.Beep(950, 220)
    except Exception:
        pass


def send_telegram_alert(token, chat_id, message, booking_url=None, button_text="🎟 Open BookMyShow & Book Now"):
    """Sends a high-priority push notification via Telegram Bot API."""
    if not token or not chat_id:
        print("[*] Telegram credentials not configured. Skipping Telegram notification.")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
        "disable_notification": False,
    }

    if booking_url:
        payload["reply_markup"] = {
            "inline_keyboard": [
                [
                    {"text": button_text, "url": booking_url}
                ]
            ]
        }

    try:
        res = requests.post(url, json=payload, timeout=10)
        if res.status_code == 200:
            print("[+] Telegram alert delivered successfully.")
            return True
        else:
            print(f"[-] Telegram error: HTTP {res.status_code} - {res.text}")
            return False
    except Exception as e:
        print(f"[-] Telegram request failed: {e}")
        return False


def poll_telegram_ack(token, chat_id, state):
    """
    Checks Telegram getUpdates for any reply from the user in chat_id.
    Returns the latest user message Unix timestamp (int) if any arrived, else None.
    """
    if not token or not chat_id:
        return None

    offset = state.get("_telegram_offset", 0)
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    params = {"timeout": 0}
    if offset:
        params["offset"] = offset

    latest_user_epoch = None
    max_update_id = offset - 1 if offset else 0
    try:
        res = requests.get(url, params=params, timeout=10)
        if res.status_code != 200:
            return None
        data = res.json()
        if not data.get("ok"):
            return None
        for upd in data.get("result", []):
            uid = upd.get("update_id", 0)
            if uid > max_update_id:
                max_update_id = uid
            msg = upd.get("message") or upd.get("edited_message") or {}
            msg_chat_id = str(msg.get("chat", {}).get("id", ""))
            is_bot = msg.get("from", {}).get("is_bot", False)
            if msg_chat_id == str(chat_id) and not is_bot:
                msg_date = int(msg.get("date", 0))
                if latest_user_epoch is None or msg_date > latest_user_epoch:
                    latest_user_epoch = msg_date
        if max_update_id >= offset:
            state["_telegram_offset"] = max_update_id + 1
    except Exception as e:
        print(f"[-] Telegram getUpdates failed: {e}")
    return latest_user_epoch


def send_discord_alert(webhook_url, message, booking_url=None):
    """Sends a formatted push notification via Discord Webhook."""
    if not webhook_url:
        return False

    content = message
    if booking_url:
        content += f"\n\n**Direct Link:** {booking_url}"

    payload = {"content": content}
    try:
        res = requests.post(webhook_url, json=payload, timeout=10)
        return res.status_code in (200, 204)
    except Exception as e:
        print(f"[-] Discord request failed: {e}")
        return False


def send_scream_burst(
    full_message,
    short_label,
    booking_url,
    alert_settings,
    is_repeat=False,
    round_num=1,
    max_rounds=15,
):
    """
    Dispatches a rapid multi-ping burst to Telegram (+ Discord / local alarm)
    so the user's phone rings repeatedly until acknowledged.
    """
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    discord_webhook = os.environ.get("DISCORD_WEBHOOK_URL")

    burst_count = int(alert_settings.get("scream_burst_count", 4))
    if is_repeat:
        burst_count = min(3, burst_count)
    burst_delay = float(alert_settings.get("scream_burst_delay_seconds", 2))
    local_alarm = bool(alert_settings.get("local_pc_alarm", True))

    play_local_alarm(local_alarm)

    tg_sent = False
    if tg_token and tg_chat_id:
        header_prefix = (
            f"🔔🚨 <b>[UNACKNOWLEDGED REMINDER {round_num}/{max_rounds}]</b>\n\n"
            if is_repeat
            else ""
        )
        ack_footer = "\n\n🔕 <i>Reply <b>ok</b> or <b>/ack</b> here to silence the alarm.</i>"
        first_msg = header_prefix + full_message + ack_footer
        tg_sent = send_telegram_alert(
            tg_token,
            tg_chat_id,
            first_msg,
            booking_url=booking_url,
            button_text="🎟 BOOK NOW ON BOOKMYSHOW",
        )
        for i in range(2, burst_count + 1):
            time.sleep(burst_delay)
            ping_msg = (
                f"🚨🚨 <b>[PING {i}/{burst_count}] WAKE UP &amp; BOOK!</b>\n"
                f"⚡ <b>{short_label}</b>\n"
                f"Reply <b>ok</b> or <b>/ack</b> to stop alarms."
            )
            send_telegram_alert(
                tg_token,
                tg_chat_id,
                ping_msg,
                booking_url=booking_url,
                button_text="🎟 BOOK NOW",
            )

    dc_sent = send_discord_alert(discord_webhook, full_message, booking_url)

    if not tg_sent and not dc_sent:
        print("\n" + "=" * 50)
        print("SCREAM ALERT (No external webhook configured):")
        print(full_message)
        if booking_url:
            print(f"Booking URL: {booking_url}")
        print("=" * 50 + "\n")


def notify(message, booking_url=None):
    """Single notification helper (used by test-notify and confirmations)."""
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    discord_webhook = os.environ.get("DISCORD_WEBHOOK_URL")

    tg_sent = send_telegram_alert(tg_token, tg_chat_id, message, booking_url)
    dc_sent = send_discord_alert(discord_webhook, message, booking_url)

    if not tg_sent and not dc_sent:
        print("\n" + "=" * 50)
        print("ALERT (No external webhook configured):")
        print(message)
        if booking_url:
            print(f"Booking URL: {booking_url}")
        print("=" * 50 + "\n")


def fetch_venue_showtimes(venue_code, venue_slug, date_code):
    """
    Fetches the BookMyShow showtimes page using Chrome TLS impersonation
    to avoid Cloudflare/Akamai bot challenge blocks.
    """
    url = f"https://in.bookmyshow.com/buytickets/{venue_slug}/cinema-hyd-{venue_code}-MT/{date_code}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    try:
        r = requests.get(url, headers=headers, impersonate="chrome", timeout=15)
        if r.status_code != 200:
            return {"error": f"HTTP {r.status_code}", "url": url}

        idx = r.text.find("window.__INITIAL_STATE__")
        if idx == -1:
            return {"error": "INITIAL_STATE not found", "url": url}

        sub = r.text[idx + len("window.__INITIAL_STATE__ ="):].strip()
        obj, _ = json.JSONDecoder().raw_decode(sub)

        queries = obj.get("venueShowtimesFunctionalApi", {}).get("queries", {})
        events_found = []
        for qk, qv in queries.items():
            if "getShowtimesByVenue" in qk:
                data = qv.get("data", {})
                event_list = data.get("showDetailsTransformed", {}).get("Event", [])
                for ev in event_list:
                    title = ev.get("EventTitle", "")
                    for child in ev.get("ChildEvents", []):
                        dim = child.get("EventDimension", "")
                        child_name = child.get("EventName", "")
                        shows = []
                        for st in child.get("ShowTimes", []):
                            avail_status = str(st.get("AvailStatus", "0"))
                            # BMS statuses: 0 = not open / sold out, 1 = available, 2/3/4 = filling fast / bestseller
                            is_open = avail_status not in ("0", "")

                            shows.append({
                                "time": st.get("ShowTime", ""),
                                "screen": st.get("ScreenName", ""),
                                "attr": st.get("Attributes", ""),
                                "avail_status": avail_status,
                                "is_open": is_open,
                                "categories": [
                                    {
                                        "name": cat.get("PriceDesc"),
                                        "price": cat.get("CurPrice"),
                                        "avail": str(cat.get("AvailStatus", "0"))
                                    }
                                    for cat in st.get("Categories", [])
                                ]
                            })

                        events_found.append({
                            "movie": title,
                            "name": child_name,
                            "dimension": dim,
                            "shows": shows
                        })

        return {"url": url, "events": events_found}
    except Exception as e:
        return {"error": str(e), "url": url}


def show_matches_venue_target(venue, child_name, dim, show):
    """
    Filters shows down to the exact target screen configured for the venue
    (e.g., ALLU Screen 1 Dolby Cinema or Prasads Screen 6 PCX).
    """
    match_kws = [k.lower() for k in venue.get("screen_match_keywords", [])]
    exclude_kws = [k.lower() for k in venue.get("exclude_keywords", [])]

    screen_text = (show.get("screen") or "").lower()
    attr_text = (show.get("attr") or "").lower()
    screen_and_attr = f"{screen_text} {attr_text}"

    if any(ex in screen_and_attr for ex in exclude_kws):
        return False

    if not match_kws:
        return True

    combined = f"{screen_text} {attr_text} {(child_name or '').lower()} {(dim or '').lower()}"
    return any(kw in combined for kw in match_kws)


def format_human_date(date_code):
    try:
        dt = datetime.datetime.strptime(date_code, "%Y%m%d")
        return dt.strftime("%A, %d %B %Y")
    except Exception:
        return date_code


def check_tickets(config):
    """
    Scans BookMyShow for target screens, triggers multi-ping scream alerts on
    openings/new listings, and keeps screaming every repeat interval until
    acknowledged via Telegram reply or sold out.
    """
    movie_name = config["movie"]["name"].lower()
    target_dates = config.get("target_dates", [])
    venues = config.get("venues", [])
    alert_settings = config.get("alert_settings", {})
    repeat_interval = int(alert_settings.get("repeat_interval_seconds", 120))
    max_repeat_alerts = int(alert_settings.get("max_repeat_alerts", 15))

    current_state = load_state()
    active_alarms = current_state.setdefault("_active_alarms", {})

    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    # 1. Check Telegram for user acknowledgment of any active screaming alarm
    latest_user_epoch = poll_telegram_ack(tg_token, tg_chat_id, current_state)
    newly_acked = False
    if latest_user_epoch is not None:
        for sk, alarm in active_alarms.items():
            if not alarm.get("acknowledged") and latest_user_epoch >= alarm.get("triggered_at_epoch", 0):
                alarm["acknowledged"] = True
                newly_acked = True
    if newly_acked:
        print("[✓] User acknowledged active alarm via Telegram. Silencing repeat screams.")
        send_telegram_alert(
            tg_token,
            tg_chat_id,
            "✅ <b>Alarm silenced!</b> Still watching <b>ALLU Screen 1 (Dolby)</b> &amp; <b>Prasads Screen 6 (PCX)</b> for any new openings or drops.",
        )

    new_alerts = []
    repeat_alerts = []

    now_dt = datetime.datetime.now()
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    now_epoch = int(time.time())
    print(f"\n[{now_str}] Starting BookMyShow Screen-Targeted Scan...")

    for venue in venues:
        v_name = venue["name"]
        v_code = venue["code"]
        v_slug = venue["slug"]
        pref_screen = venue.get("preferred_screen", "Target Screen")

        print(f"\n-> Checking Venue: {v_name} ({v_code}) | Target: {pref_screen}")

        for date_code in target_dates:
            res = fetch_venue_showtimes(v_code, v_slug, date_code)
            if "error" in res:
                print(f"   [!] Date {date_code}: Error fetching ({res['error']})")
                continue

            events = res.get("events", [])
            matching_events = [e for e in events if movie_name in e.get("movie", "").lower()]

            if not matching_events:
                print(f"   [-] Date {date_code}: '{config['movie']['name']}' not listed yet.")
                continue

            human_date = format_human_date(date_code)
            any_target_shows_on_date = False

            for ev in matching_events:
                dim = ev.get("dimension", "")
                child_name = ev.get("name", "")
                all_shows = ev.get("shows", [])

                target_shows = [
                    s for s in all_shows
                    if show_matches_venue_target(venue, child_name, dim, s)
                ]
                if not target_shows:
                    continue

                any_target_shows_on_date = True
                open_shows = [s for s in target_shows if s["is_open"]]
                open_times = sorted(f"{s['time']}|{s['screen']}" for s in open_shows)

                state_key = f"{v_code}_{date_code}_{child_name}"
                last_status = current_state.get(state_key, {})
                last_open_count = last_status.get("open_count", 0)
                last_total_shows = last_status.get("total_shows", 0)
                last_open_times = set(last_status.get("open_times", []))

                print(f"   [+] Date {date_code} | {child_name} ({pref_screen})")
                print(f"       Target Shows: {len(target_shows)} | Open for Booking: {len(open_shows)}")

                newly_opened_times = set(open_times) - last_open_times
                tickets_just_opened = len(open_shows) > 0 and (
                    len(newly_opened_times) > 0 or len(open_shows) > last_open_count
                )
                new_screen_added = (state_key not in current_state) and len(target_shows) > 0
                new_shows_added = (state_key in current_state) and len(target_shows) > last_total_shows

                show_lines = []
                for s in target_shows:
                    status_emoji = "🟢 OPEN" if s["is_open"] else "🔴 LOCKED / SOLD OUT"
                    attr_part = f" ({s['attr']})" if s.get("attr") else ""
                    show_lines.append(f"  • <b>{s['time']}</b> - {s['screen']}{attr_part} → {status_emoji}")
                shows_text = "\n".join(show_lines)

                if len(open_shows) > 0:
                    header_title = "🚨🚨 <b>TICKETS OPEN NOW! BOOK FAST!</b> 🚨🚨"
                else:
                    header_title = "📢🚨 <b>TARGET SCREEN LISTED ON BMS!</b> 🚨📢"

                msg = (
                    f"{header_title}\n\n"
                    f"🎬 <b>Movie:</b> {config['movie']['name']}\n"
                    f"🏛 <b>Cinema:</b> {v_name}\n"
                    f"🔊 <b>Target Screen:</b> {pref_screen}\n"
                    f"📅 <b>Date:</b> {human_date}\n"
                    f"🎞 <b>Format:</b> {child_name}\n\n"
                    f"⏰ <b>Showtimes:</b>\n{shows_text}\n\n"
                    f"⚡ <i>Grab seats immediately!</i>"
                )
                short_label = f"{v_name} — {pref_screen} ({human_date})"

                if tickets_just_opened or new_screen_added or new_shows_added:
                    new_alerts.append({
                        "state_key": state_key,
                        "message": msg,
                        "short_label": short_label,
                        "url": res["url"],
                        "has_open": len(open_shows) > 0,
                    })
                elif len(open_shows) > 0:
                    # Check if an unacknowledged alarm needs a persistent re-scream
                    alarm = active_alarms.get(state_key)
                    if (
                        alarm
                        and not alarm.get("acknowledged")
                        and (now_epoch - alarm.get("last_ping_epoch", 0)) >= repeat_interval
                        and alarm.get("ping_count", 1) < max_repeat_alerts
                    ):
                        alarm["ping_count"] = alarm.get("ping_count", 1) + 1
                        alarm["last_ping_epoch"] = now_epoch
                        repeat_alerts.append({
                            "message": msg,
                            "short_label": short_label,
                            "url": res["url"],
                            "round_num": alarm["ping_count"],
                            "max_rounds": max_repeat_alerts,
                        })
                else:
                    # Tickets sold out / closed again -> clear active alarm so next open screams fresh
                    if state_key in active_alarms:
                        del active_alarms[state_key]

                current_state[state_key] = {
                    "total_shows": len(target_shows),
                    "open_count": len(open_shows),
                    "open_times": open_times,
                    "last_checked": now_str,
                }

            if not any_target_shows_on_date:
                print(f"   [-] Date {date_code}: Movie listed, but '{pref_screen}' not scheduled yet.")

    # Trigger fresh scream bursts
    if new_alerts:
        print(f"\n[⚡] Triggering {len(new_alerts)} SCREAM alert(s)...")
        for alert in new_alerts:
            send_scream_burst(
                alert["message"],
                alert["short_label"],
                alert["url"],
                alert_settings,
                is_repeat=False,
            )
            if alert["has_open"]:
                active_alarms[alert["state_key"]] = {
                    "triggered_at_epoch": now_epoch,
                    "last_ping_epoch": now_epoch,
                    "ping_count": 1,
                    "acknowledged": False,
                }

    # Trigger repeat screams for unacknowledged open tickets
    if repeat_alerts:
        print(f"\n[🔔] Re-screaming {len(repeat_alerts)} unacknowledged alert(s)...")
        for ralert in repeat_alerts:
            send_scream_burst(
                ralert["message"],
                ralert["short_label"],
                ralert["url"],
                alert_settings,
                is_repeat=True,
                round_num=ralert["round_num"],
                max_rounds=ralert["max_rounds"],
            )

    if not new_alerts and not repeat_alerts:
        print("\n[✓] Check completed. No newly opened target shows or unacknowledged alarms.")

    save_state(current_state)


def send_test_message(config):
    print("[*] Dispatching test scream alert to verify communication channels...")
    venues_summary = "\n".join(
        f"  • <b>{v['name']}</b> → <code>{v.get('preferred_screen', 'Any')}</code>"
        for v in config.get("venues", [])
    )
    sample_url = f"https://in.bookmyshow.com/buytickets/{config['venues'][0]['slug']}/cinema-hyd-{config['venues'][0]['code']}-MT/{config['target_dates'][0]}"
    msg = (
        "🤖🚨 <b>BMS Scream Alert Armed &amp; Live</b>\n\n"
        f"🎬 <b>Movie:</b> {config['movie']['name']}\n"
        f"🎯 <b>Targets:</b>\n{venues_summary}\n"
        f"📅 <b>Dates:</b> {', '.join(config.get('target_dates', []))}\n\n"
        "🔊 <b>Scream Mode:</b> Multi-ping burst + repeats every 2 min until you reply <b>ok</b> or <b>/ack</b>!"
    )
    notify(msg, sample_url)


def main():
    load_env_file()
    parser = argparse.ArgumentParser(description="BookMyShow Ticket Monitor Agent")
    parser.add_argument("--once", action="store_true", help="Run once and exit (default)")
    parser.add_argument("--repeat", type=int, default=1, help="Number of check cycles to run before exiting (useful for high-frequency cloud crons)")
    parser.add_argument("--delay", type=int, default=60, help="Delay in seconds between repeated cycles (default: 60)")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in a loop indefinitely")
    parser.add_argument("--interval", type=int, default=1, help="Check interval in minutes for daemon mode (default: 1)")
    parser.add_argument("--test-notify", action="store_true", help="Send a test notification to verify setup")
    args = parser.parse_args()

    config = load_config()

    if args.test_notify:
        send_test_message(config)
        return

    if args.daemon:
        interval_secs = args.interval * 60
        print(f"[*] Starting BMS Agent in daemon mode. Checking every {args.interval} minute(s)...")
        while True:
            try:
                check_tickets(config)
            except Exception as e:
                print(f"[!] Unexpected error in scan cycle: {e}")
            print(f"[*] Sleeping for {args.interval} minute(s). Next run at {(datetime.datetime.now() + datetime.timedelta(seconds=interval_secs)).strftime('%H:%M:%S')}...")
            time.sleep(interval_secs)
    elif args.repeat > 1:
        print(f"[*] Running batch check: {args.repeat} checks with {args.delay}s delay between checks...")
        for i in range(args.repeat):
            print(f"\n--- [Cycle {i+1}/{args.repeat}] ---")
            try:
                check_tickets(config)
            except Exception as e:
                print(f"[!] Unexpected error in check cycle: {e}")
            if i < args.repeat - 1:
                print(f"[*] Waiting {args.delay}s before next check...")
                time.sleep(args.delay)
    else:
        check_tickets(config)


if __name__ == "__main__":
    main()
