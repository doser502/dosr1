#!/usr/bin/env python3
"""Cyber Palace auto-poster.

Runs once per invocation (GitHub Actions runs it every hour):
  * posts new RSS/Atom items to each study channel's webhook
  * posts morning/evening azkar, a Quran ayah with tafsir, and a Friday reminder

Webhook URLs come from the WEBHOOKS_JSON environment variable (a GitHub secret),
never from the repository. Standard library only.
"""
import email.utils
import html
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
STATE_FILE = ROOT / "state.json"
DRY_RUN = os.environ.get("DRY_RUN") == "1"
UA = "CyberPalaceBot/1.0 (+Discord community feed)"
FOOTER = {"text": "Cyber Palace • dosr"}

# --------------------------------------------------------------------------- helpers

def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def post_webhook(url, payload):
    payload.setdefault("username", CONFIG.get("username", "dosr"))
    payload["allowed_mentions"] = {"parse": []}  # never ping anyone
    if DRY_RUN:
        print("DRY_RUN →", json.dumps(payload, ensure_ascii=False)[:600])
        return True
    data = json.dumps(payload).encode()
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=25):
                time.sleep(1.2)  # stay well under webhook rate limits
                return True
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                time.sleep(retry + 0.5)
                continue
            print(f"webhook error {e.code}: {e.read()[:200]!r}", file=sys.stderr)
            return False
        except Exception as e:  # network hiccup
            print(f"webhook exception: {e}", file=sys.stderr)
            time.sleep(2)
    return False


def clean(text, limit):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(html.unescape(text))
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def parse_date(s):
    if not s:
        return None
    try:
        return email.utils.parsedate_to_datetime(s).astimezone(timezone.utc)
    except Exception:
        pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def parse_feed(raw):
    """Return list of dicts: id, title, link, summary, date (newest first as in feed)."""
    root = ET.fromstring(raw)
    items = []
    atom = "{http://www.w3.org/2005/Atom}"
    if root.tag.endswith("rss") or root.find("channel") is not None:
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            guid = (it.findtext("guid") or link or title).strip()
            summary = it.findtext("description") or ""
            date = parse_date(it.findtext("pubDate"))
            items.append({"id": guid, "title": title, "link": link, "summary": summary, "date": date})
    else:
        for e in root.iter(atom + "entry"):
            title = (e.findtext(atom + "title") or "").strip()
            link_el = e.find(atom + "link[@rel='alternate']")
            if link_el is None:
                link_el = e.find(atom + "link")
            link = link_el.get("href", "") if link_el is not None else ""
            guid = (e.findtext(atom + "id") or link or title).strip()
            summary = e.findtext(atom + "summary") or e.findtext(atom + "content") or ""
            date = parse_date(e.findtext(atom + "published") or e.findtext(atom + "updated"))
            items.append({"id": guid, "title": title, "link": link, "summary": summary, "date": date})
    return items


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"seen": {}, "azkar": {}}


def save_state(state):
    # keep the seen-list per feed bounded
    for k, v in state["seen"].items():
        state["seen"][k] = v[-300:]
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")

# --------------------------------------------------------------------------- feeds

def run_feeds(webhooks, state):
    max_new = CONFIG.get("max_new_per_feed", 3)
    for key, ch in CONFIG["channels"].items():
        url = webhooks.get(key)
        if not url:
            print(f"[skip] no webhook for channel '{key}'")
            continue
        for feed in ch["feeds"]:
            fkey = f"{key}|{feed['url']}"
            try:
                items = parse_feed(http_get(feed["url"]))
            except Exception as e:
                print(f"[feed error] {feed['name']}: {e}", file=sys.stderr)
                continue
            inc = [w.lower() for w in feed.get("include", [])]
            if inc:
                items = [i for i in items if any(w in (i["title"] + " " + i["summary"]).lower() for w in inc)]
            first_run = fkey not in state["seen"]
            seen = set(state["seen"].get(fkey, []))
            new = [i for i in items if i["id"] not in seen]
            # first time we see a feed: post only its newest item, mark the rest as seen
            to_post = new[:1] if first_run else new[:max_new]
            for it in reversed(to_post):  # oldest first so the channel reads in order
                embed = {
                    "title": clean(it["title"], 250) or feed["name"],
                    "url": it["link"] or None,
                    "description": clean(it["summary"], 350),
                    "color": ch["color"],
                    "author": {"name": "📰 " + feed["name"]},
                    "footer": FOOTER,
                }
                if it["date"]:
                    embed["timestamp"] = it["date"].isoformat()
                if post_webhook(url, {"embeds": [embed]}):
                    seen.add(it["id"])
            for it in new:  # everything currently in the feed counts as seen after a run
                seen.add(it["id"])
            state["seen"][fkey] = list(seen)
            print(f"[ok] {key} ← {feed['name']}: posted {len(to_post)}")

# --------------------------------------------------------------------------- azkar & Quran

QURAN_API = "https://api.alquran.cloud/v1"


def quran_text(ref, edition="quran-uthmani"):
    data = json.loads(http_get(f"{QURAN_API}/{ref}/{edition}"))["data"]
    if "ayahs" in data:  # whole surah
        return " ".join(a["text"] for a in data["ayahs"]), data
    return data["text"], data


MORNING_DUAS = """\
🌅 **أَصْبَحْنَا وَأَصْبَحَ الْمُلْكُ لِلَّهِ**، وَالْحَمْدُ لِلَّهِ، لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ وَهُوَ عَلَى كُلِّ شَيْءٍ قَدِيرٌ، رَبِّ أَسْأَلُكَ خَيْرَ مَا فِي هَذَا الْيَوْمِ وَخَيْرَ مَا بَعْدَهُ، وَأَعُوذُ بِكَ مِنْ شَرِّ مَا فِي هَذَا الْيَوْمِ وَشَرِّ مَا بَعْدَهُ، رَبِّ أَعُوذُ بِكَ مِنَ الْكَسَلِ وَسُوءِ الْكِبَرِ، رَبِّ أَعُوذُ بِكَ مِنْ عَذَابٍ فِي النَّارِ وَعَذَابٍ فِي الْقَبْرِ.

🤲 **اللَّهُمَّ بِكَ أَصْبَحْنَا**، وَبِكَ أَمْسَيْنَا، وَبِكَ نَحْيَا، وَبِكَ نَمُوتُ، وَإِلَيْكَ النُّشُورُ.

💎 **سيد الاستغفار:** اللَّهُمَّ أَنْتَ رَبِّي لَا إِلَهَ إِلَّا أَنْتَ، خَلَقْتَنِي وَأَنَا عَبْدُكَ، وَأَنَا عَلَى عَهْدِكَ وَوَعْدِكَ مَا اسْتَطَعْتُ، أَعُوذُ بِكَ مِنْ شَرِّ مَا صَنَعْتُ، أَبُوءُ لَكَ بِنِعْمَتِكَ عَلَيَّ، وَأَبُوءُ بِذَنْبِي فَاغْفِرْ لِي، فَإِنَّهُ لَا يَغْفِرُ الذُّنُوبَ إِلَّا أَنْتَ.

🛡️ **بِسْمِ اللَّهِ الَّذِي لَا يَضُرُّ مَعَ اسْمِهِ شَيْءٌ فِي الْأَرْضِ وَلَا فِي السَّمَاءِ وَهُوَ السَّمِيعُ الْعَلِيمُ** – ٣ مرات

😊 **رَضِيتُ بِاللَّهِ رَبًّا، وَبِالْإِسْلَامِ دِينًا، وَبِمُحَمَّدٍ ﷺ نَبِيًّا** – ٣ مرات

🕋 **حَسْبِيَ اللَّهُ لَا إِلَهَ إِلَّا هُوَ عَلَيْهِ تَوَكَّلْتُ وَهُوَ رَبُّ الْعَرْشِ الْعَظِيمِ** – ٧ مرات

📿 **سُبْحَانَ اللَّهِ وَبِحَمْدِهِ** – ١٠٠ مرة"""

EVENING_DUAS = """\
🌙 **أَمْسَيْنَا وَأَمْسَى الْمُلْكُ لِلَّهِ**، وَالْحَمْدُ لِلَّهِ، لَا إِلَهَ إِلَّا اللَّهُ وَحْدَهُ لَا شَرِيكَ لَهُ، لَهُ الْمُلْكُ وَلَهُ الْحَمْدُ وَهُوَ عَلَى كُلِّ شَيْءٍ قَدِيرٌ، رَبِّ أَسْأَلُكَ خَيْرَ مَا فِي هَذِهِ اللَّيْلَةِ وَخَيْرَ مَا بَعْدَهَا، وَأَعُوذُ بِكَ مِنْ شَرِّ مَا فِي هَذِهِ اللَّيْلَةِ وَشَرِّ مَا بَعْدَهَا، رَبِّ أَعُوذُ بِكَ مِنَ الْكَسَلِ وَسُوءِ الْكِبَرِ، رَبِّ أَعُوذُ بِكَ مِنْ عَذَابٍ فِي النَّارِ وَعَذَابٍ فِي الْقَبْرِ.

🤲 **اللَّهُمَّ بِكَ أَمْسَيْنَا**، وَبِكَ أَصْبَحْنَا، وَبِكَ نَحْيَا، وَبِكَ نَمُوتُ، وَإِلَيْكَ الْمَصِيرُ.

💎 **سيد الاستغفار:** اللَّهُمَّ أَنْتَ رَبِّي لَا إِلَهَ إِلَّا أَنْتَ، خَلَقْتَنِي وَأَنَا عَبْدُكَ، وَأَنَا عَلَى عَهْدِكَ وَوَعْدِكَ مَا اسْتَطَعْتُ، أَعُوذُ بِكَ مِنْ شَرِّ مَا صَنَعْتُ، أَبُوءُ لَكَ بِنِعْمَتِكَ عَلَيَّ، وَأَبُوءُ بِذَنْبِي فَاغْفِرْ لِي، فَإِنَّهُ لَا يَغْفِرُ الذُّنُوبَ إِلَّا أَنْتَ.

🛡️ **أَعُوذُ بِكَلِمَاتِ اللَّهِ التَّامَّاتِ مِنْ شَرِّ مَا خَلَقَ** – ٣ مرات

🛡️ **بِسْمِ اللَّهِ الَّذِي لَا يَضُرُّ مَعَ اسْمِهِ شَيْءٌ فِي الْأَرْضِ وَلَا فِي السَّمَاءِ وَهُوَ السَّمِيعُ الْعَلِيمُ** – ٣ مرات

😊 **رَضِيتُ بِاللَّهِ رَبًّا، وَبِالْإِسْلَامِ دِينًا، وَبِمُحَمَّدٍ ﷺ نَبِيًّا** – ٣ مرات

📿 **سُبْحَانَ اللَّهِ وَبِحَمْدِهِ** – ١٠٠ مرة"""


def quran_block():
    kursi, _ = quran_text("ayah/2:255")
    ikhlas, _ = quran_text("surah/112")
    falaq, _ = quran_text("surah/113")
    nas, _ = quran_text("surah/114")
    return (f"**﴿آية الكرسي﴾** – مرة واحدة\n{kursi}\n\n"
            f"**﴿الإخلاص﴾ – ٣ مرات**\n{ikhlas}\n\n"
            f"**﴿الفلق﴾ – ٣ مرات**\n{falaq}\n\n"
            f"**﴿الناس﴾ – ٣ مرات**\n{nas}")


def post_azkar(url, kind, color):
    title = "🌅 أذكار الصباح" if kind == "morning" else "🌙 أذكار المساء"
    duas = MORNING_DUAS if kind == "morning" else EVENING_DUAS
    embeds = []
    try:
        embeds.append({"title": title, "description": quran_block()[:4000], "color": color})
    except Exception as e:
        print(f"[quran api error] {e}", file=sys.stderr)
        embeds.append({"title": title, "description": "اقرأ: آية الكرسي، والإخلاص والمعوذتين ٣ مرات.", "color": color})
    embeds.append({"description": duas[:4000], "color": color, "footer": FOOTER})
    return post_webhook(url, {"embeds": embeds})


def post_ayah(url, color):
    n = random.randint(1, 6236)
    data = json.loads(http_get(f"{QURAN_API}/ayah/{n}/editions/quran-uthmani,ar.muyassar"))["data"]
    ayah, tafsir = data[0], data[1]
    surah = ayah["surah"]["name"]
    desc = f"**﴿{ayah['text']}﴾**\n\n📖 **التفسير الميسر:**\n{tafsir['text']}"
    embed = {"title": f"📖 آية وتفسير – {surah} ({ayah['numberInSurah']})",
             "description": desc[:4000], "color": color, "footer": FOOTER}
    return post_webhook(url, {"embeds": [embed]})


def post_friday(url, color):
    desc = ("🕌 **جمعة مباركة يا أهل Cyber Palace!**\n\n"
            "📖 لا تنسون قراءة **سورة الكهف** اليوم.\n"
            "🤲 وأكثروا من **الصلاة على النبي ﷺ**: اللَّهُمَّ صَلِّ وَسَلِّمْ عَلَى نَبِيِّنَا مُحَمَّدٍ.\n"
            "⏳ واغتنموا ساعة الإجابة آخر ساعة من يوم الجمعة بالدعاء.")
    return post_webhook(url, {"embeds": [{"title": "🕌 يوم الجمعة", "description": desc, "color": color, "footer": FOOTER}]})


def run_azkar(webhooks, state):
    cfg = CONFIG["azkar"]
    url = webhooks.get(cfg["channel"])
    if not url:
        print("[skip] no azkar webhook")
        return
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    done = state.setdefault("azkar", {})
    color = cfg["color"]

    def due(job, hour):
        # fire once per day, at or after the target hour (Actions can run late)
        return now.hour >= hour and done.get(job) != today

    jobs = []
    if due("morning", cfg["morning_utc_hour"]) and now.hour < cfg["evening_utc_hour"]:
        jobs.append(("morning", lambda: post_azkar(url, "morning", color)))
    if due("evening", cfg["evening_utc_hour"]):
        jobs.append(("evening", lambda: post_azkar(url, "evening", color)))
    for i, h in enumerate(cfg["ayah_utc_hours"]):
        nxt = cfg["ayah_utc_hours"][i + 1] if i + 1 < len(cfg["ayah_utc_hours"]) else 24
        if due(f"ayah{i}", h) and now.hour < nxt:
            jobs.append((f"ayah{i}", lambda: post_ayah(url, color)))
    if now.weekday() == 4 and due("friday", cfg["friday_utc_hour"]):
        jobs.append(("friday", lambda: post_friday(url, color)))

    for job, fn in jobs:
        try:
            if fn():
                done[job] = today
                print(f"[ok] azkar job {job}")
        except Exception as e:
            print(f"[azkar error] {job}: {e}", file=sys.stderr)


# --------------------------------------------------------------------------- weekly challenge

CHALLENGES = [
    ("🐧 Linux", "OverTheWire Bandit – المستويات 0 إلى 5", "https://overthewire.org/wargames/bandit/", "سطر الأوامر، قراءة الملفات المخفية والغريبة"),
    ("🕸️ Web", "PortSwigger – SQL injection في WHERE clause", "https://portswigger.net/web-security/sql-injection/lab-retrieve-hidden-data", "أول لاب SQLi، مجاني بعد التسجيل"),
    ("🔍 Forensics", "picoCTF – General Skills و Forensics (Easy)", "https://play.picoctf.org/practice", "اختر أي 3 تحديات Forensics مستوى Easy"),
    ("🎯 Pentest", "TryHackMe – Blue", "https://tryhackme.com/room/blue", "استغلال EternalBlue على ويندوز"),
    ("🐧 Linux", "OverTheWire Bandit – المستويات 6 إلى 12", "https://overthewire.org/wargames/bandit/", "find و grep و الضغط وفك الضغط"),
    ("🕸️ Web", "PortSwigger – Reflected XSS بدون ترميز", "https://portswigger.net/web-security/cross-site-scripting/reflected/lab-html-context-nothing-encoded", "أول لاب XSS"),
    ("🔐 Crypto", "CryptoHack – Introduction & General", "https://cryptohack.org/courses/", "XOR، Base64 وأساسيات التشفير"),
    ("🛡️ Blue Team", "TryHackMe – Wireshark: The Basics", "https://tryhackme.com/room/wiresharkthebasics", "تحليل الحزم وفلترة الترافيك"),
    ("🎯 Pentest", "TryHackMe – Vulnversity", "https://tryhackme.com/room/vulnversity", "استطلاع، رفع ملفات، وتصعيد صلاحيات"),
    ("🕸️ Web", "PortSwigger – Path traversal (simple case)", "https://portswigger.net/web-security/file-path-traversal/lab-simple", "قراءة ملفات السيرفر"),
    ("🔎 OSINT", "TryHackMe – OhSINTed", "https://tryhackme.com/room/ohsint", "جمع المعلومات من صورة واحدة"),
    ("🛡️ Blue Team", "TryHackMe – Splunk: Basics", "https://tryhackme.com/room/splunk101", "البحث في السجلات واكتشاف الهجمات"),
    ("🐍 Python", "picoCTF – تحديات Reverse Engineering سهلة", "https://play.picoctf.org/practice", "حل 2 تحديات Reverse بسكربت بايثون"),
    ("🎯 Pentest", "TryHackMe – Kenobi", "https://tryhackme.com/room/kenobi", "Samba و ProFTPd وتصعيد عبر PATH"),
    ("🕸️ Web", "PortSwigger – OS command injection (simple case)", "https://portswigger.net/web-security/os-command-injection/lab-simple", "تنفيذ أوامر على السيرفر"),
    ("🦠 Malware", "TryHackMe – Intro to Malware Analysis", "https://tryhackme.com/room/intromalwareanalysis", "تحليل ثابت وديناميكي أساسي"),
    ("🐧 Linux", "OverTheWire Bandit – المستويات 13 إلى 20", "https://overthewire.org/wargames/bandit/", "SSH keys، الشبكات، و setuid"),
    ("🎯 Pentest", "TryHackMe – Steel Mountain", "https://tryhackme.com/room/steelmountain", "ويندوز، Metasploit، و PowerUp"),
    ("🛡️ Blue Team", "TryHackMe – MITRE", "https://tryhackme.com/room/mitre", "إطار ATT&CK وربط التقنيات"),
    ("🕸️ Web", "PortSwigger – Username enumeration via different responses", "https://portswigger.net/web-security/authentication/password-based/lab-username-enumeration-via-different-responses", "هجمات المصادقة مع Burp Intruder"),
]


def run_weekly_challenge(webhooks, state):
    cfg = CONFIG.get("weekly_challenge")
    if not cfg:
        return
    url = webhooks.get(cfg["channel"])
    if not url:
        print("[skip] no weekly challenge webhook")
        return
    now = datetime.now(timezone.utc)
    year, week, _ = now.isocalendar()
    key = f"{year}-W{week}"
    if now.weekday() != cfg.get("weekday", 0) or now.hour < cfg.get("utc_hour", 15):
        return
    if state.get("challenge_week") == key:
        return
    cat, title, link, hint = CHALLENGES[(year * 53 + week) % len(CHALLENGES)]
    desc = (f"**{cat}**\n\n🎯 **التحدي:** [{title}]({link})\n💡 **عن وش:** {hint}\n\n"
            "📌 **القوانين:**\n• حل التحدي خلال الأسبوع\n"
            "• شارك طريقتك (بدون الفلاق مباشرة) في هذا الروم، واستخدم ||سبويلر|| لأي حل\n"
            "• أول 3 يحلونه ويشرحون الطريقة لهم تقدير من الإدارة 🏆\n\nبالتوفيق يا أبطال! 🚀")
    embed = {"title": f"🚩 تحدي الأسبوع – {key}", "url": link, "description": desc,
             "color": cfg.get("color", 15158332), "footer": FOOTER}
    if post_webhook(url, {"embeds": [embed]}):
        state["challenge_week"] = key
        print(f"[ok] weekly challenge {key}: {title}")

# --------------------------------------------------------------------------- main

def main():
    raw = os.environ.get("WEBHOOKS_JSON", "")
    if not raw:
        sys.exit("WEBHOOKS_JSON is not set")
    webhooks = json.loads(raw)
    state = load_state()
    # news/articles go out once a day (the workflow still runs hourly for azkar)
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    if os.environ.get("FORCE_FEEDS") == "1" or (
            now.hour >= CONFIG.get("feeds_utc_hour", 6) and state.get("feeds_day") != today):
        run_feeds(webhooks, state)
        state["feeds_day"] = today
    else:
        print("[feeds] already posted today / not time yet")
    run_azkar(webhooks, state)
    try:
        run_weekly_challenge(webhooks, state)
    except Exception as e:
        print(f"[challenge error] {e}", file=sys.stderr)
    save_state(state)


if __name__ == "__main__":
    main()
