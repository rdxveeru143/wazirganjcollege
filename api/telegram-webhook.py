#!/usr/bin/env python3
"""Telegram webhook for @WCU_Assistantbot (Wazirganj College Updates).

Vercel Serverless Function (Python, stdlib only — no dependencies).
Replaces the polling bot (group-bot.py), which died on every VM
replacement because its systemd unit lives in ephemeral /etc.

- Telegram POSTs updates to /api/telegram-webhook; this answers them
  with the same knowledge base and routing as the polling bot.
- Token comes from the TELEGRAM_GROUP_BOT_TOKEN env var (never in repo).
- Optional shared secret: if TELEGRAM_WEBHOOK_SECRET is set, Telegram
  must send it as X-Telegram-Bot-Api-Secret-Token, else 403.
- GET returns a health JSON (no token needed) for monitoring.
- AI TONE (Gemini, all replies): every college answer is rephrased by
  Gemini in a natural AI tone — but the FACTS always come from the canned
  answer, and a fact check rejects any rephrase that drops or changes a
  date, fee, link or number (then the canned text is sent as-is).
  Link-only answers (teacher number) and refusals (roll/password) are
  never rephrased. Questions the rules cannot answer go to Gemini
  grounded ONLY on the live website's notices + past Q&A (fetched at
  runtime); ungrounded -> NAHI_PATA -> NO REPLY (bot stays silent;
  25 Nov 2026, Veeru: "Ye band kr do" — the old A_FALLBACK 'koi
  suchna nahi aayi' reply is OFF). No key
  (GEMINI_API_KEY) = no AI, canned behaviour unchanged.
- Replies ONLY in the discussion group (GROUP_CHAT_ID). Never in
  private chats or other groups. Same rules as the polling bot:
  short formal Devanagari Hindi, only what was asked, no link previews,
  teacher numbers = group-message link only, never private data.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler

TOKEN = os.environ.get("TELEGRAM_GROUP_BOT_TOKEN", "")
WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
GROUP_CHAT_ID = int(os.environ.get("GROUP_CHAT_ID", "-1002003808705"))
API = "https://api.telegram.org/bot" + TOKEN

AI_SYSTEM = (
    "You answer students' questions about Wazirganj College (Magadh "
    "University) in the Wazirganj College Updates discussion group. "
    "RULES (strict): answer ONLY from the NOTICES given below — never "
    "from general knowledge, never invent dates, fees, links or numbers. "
    "Reply in short formal Devanagari Hindi (1-3 lines), English terms "
    "in Latin script (Exam Form, Admit Card, Last Date). Say ONLY what "
    "was asked, no extra information, no join/channel links. If the "
    "question asks for a sir/teacher/principal phone number, reply ONLY "
    "with this line: 'Sir/Teacher के number इस message में दिए गए हैं: "
    "https://t.me/c/2003808705/20695'. Never give a magadhonline link or "
    "a Telegram link. The Exam Form link, if asked, is only "
    "wazirganjcollege.vercel.app. If the notices do not contain the "
    "answer, reply with exactly: NAHI_PATA"
)

PHONE_RE = re.compile(r"[6-9]\d{9}")

WEBSITE = "wazirganjcollege.vercel.app"
WA_CHANNEL = "https://whatsapp.com/channel/0029VbAOPnRFsn0gSrR6By2Q"


def tg(method, payload):
    """Call one Bot API method. Returns True on ok. Never logs the token."""
    if not TOKEN:
        print("telegram-webhook: no TELEGRAM_GROUP_BOT_TOKEN set")
        return False
    try:
        req = urllib.request.Request(
            API + "/" + method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8")).get("ok", False)
    except Exception as e:  # noqa: BLE001 - log type only, never body/URL
        print("telegram-webhook: %s failed: %s" % (method, type(e).__name__))
        return False


def send_message(chat_id, text, reply_to=None, markup=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if reply_to:
        payload["reply_to_message_id"] = reply_to
    if markup:
        payload["reply_markup"] = markup
    return tg("sendMessage", payload)


def edit_message(chat_id, message_id, text, markup=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "disable_web_page_preview": True,
    }
    if markup:
        payload["reply_markup"] = markup
    return tg("editMessageText", payload)


def answer_callback(callback_query_id):
    return tg("answerCallbackQuery",
              {"callback_query_id": callback_query_id})


def fetch_notices():
    """Newest notices from the live website (grounding for the AI)."""
    try:
        req = urllib.request.Request(
            "https://wazirganjcollege.vercel.app/", method="GET")
        with urllib.request.urlopen(req, timeout=6) as r:
            html = r.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        print("telegram-webhook: site fetch failed: %s" % type(e).__name__)
        return []
    i = html.find("const UPDATES = ")
    if i == -1:
        return []
    try:
        updates, _ = json.JSONDecoder().raw_decode(
            html, i + len("const UPDATES = "))
    except Exception:  # noqa: BLE001
        return []
    lines = []
    for n in updates[:25]:
        line = "- %s | %s" % (n.get("title", ""), n.get("summary", ""))
        if n.get("lastDate"):
            line += " | Last Date: %s" % n.get("lastDate")
        lines.append(line)
    return lines


def ai_answer(question):
    """Gemini fallback for college questions the rules cannot answer.
    Returns a grounded short answer, or None (caller falls back)."""
    if not GEMINI_API_KEY:
        return None
    notices = fetch_notices()
    if not notices:
        return None
    parts = ["NOTICES:\n" + "\n".join(notices)]
    past = past_qa_lines()
    if past:
        parts.append("PAST Q&A (how similar questions were answered):\n"
                     + "\n".join(past))
    parts.append("QUESTION: " + question)
    text = gemini_text(AI_SYSTEM, "\n\n".join(parts))
    if not text or text == "NAHI_PATA" or len(text) > 600:
        return None
    if PHONE_RE.search(text):
        return None
    return text


REPHRASE_SYSTEM = (
    "Rephrase the FACT below in a natural, friendly AI-assistant tone, "
    "in short formal Devanagari Hindi (1-3 lines), English terms in "
    "Latin script (Exam Form, Admit Card, Last Date). Keep EVERY date, "
    "fee, amount, link, name and number EXACTLY as in the FACT — do not "
    "change, drop or add any of them, do not add extra information. "
    "Reply with the rephrased text only."
)

FACT_RE = re.compile(
    r"\d{2}/\d{2}/\d{4}|Rs\.\s*\d+|https?://\S+|"
    r"\b[\w-]+\.(?:gov\.in|vercel\.app|in|com)\b")


def fact_tokens(text):
    """Dates, fees, links and domains that must survive a rephrase."""
    return [t.rstrip(".,)") for t in FACT_RE.findall(text)]


def facts_preserved(fact, text):
    return all(tok in text for tok in fact_tokens(fact))


def should_rephrase(answer):
    """Never rephrase link-only answers, and never rephrase holiday
    answers (04/12/2026): the MU तिथि पत्र disclaimer must survive
    verbatim in every holiday reply, and a rephrase could drop it."""
    if "http" in answer:
        return False
    if "तिथि पत्र 2026 पर आधारित है" in answer:
        return False
    return True


def gemini_text(system, prompt):
    """One Gemini call. Returns the reply text, or None on any failure.
    Fast-fail (6s): a slow AI call must never delay the reply — the
    caller sends the canned fact instead, so the bot always answers."""
    if not GEMINI_API_KEY:
        return None
    body = json.dumps({
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 300},
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            "https://generativelanguage.googleapis.com/v1beta/models/"
            + GEMINI_MODEL + ":generateContent",
            data=body,
            headers={"Content-Type": "application/json",
                     "x-goog-api-key": GEMINI_API_KEY},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=6) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001 - never log key/URL/body
        print("telegram-webhook: gemini call failed: %s" % type(e).__name__)
        return None
    try:
        return data["candidates"][0]["content"]["parts"][0]["text"].strip()
    except (KeyError, IndexError, TypeError):
        return None


_REPHRASE_CACHE = {}


def ai_rephrase(question, fact):
    """Rephrase a canned fact in AI tone. Falls back to the fact itself.
    A validated rephrase is cached per fact, so repeat questions (the
    same last-date questions all day) answer instantly and use no
    extra Gemini quota."""
    if not should_rephrase(fact):
        return fact
    hit = _REPHRASE_CACHE.get(fact)
    if hit is not None:
        return hit
    text = gemini_text(
        REPHRASE_SYSTEM,
        "QUESTION: " + question + "\n\nFACT: " + fact)
    if not text or len(text) > 600:
        return fact
    if PHONE_RE.search(text):
        return fact
    if not facts_preserved(fact, text):
        return fact
    if len(_REPHRASE_CACHE) < 200:
        _REPHRASE_CACHE[fact] = text
    return text


def past_qa_lines():
    """Past Q&A pairs (from sample questions) — the bot's
    memory of how questions were answered before. Auto-train input."""
    lines = []
    for q in PAST_QA_QUESTIONS:
        a = find_answer(q)
        if a and a is not A_FALLBACK:
            lines.append("Q: %s | A: %s" % (q, a))
    return lines


def final_answer(question, canned):
    """The reply to send: canned fact in AI tone, or the AI-grounded
    answer for questions the rules cannot answer. Returns None when
    nothing is known — the bot then stays SILENT (25 Nov 2026, Veeru's
    word: "Ye band kr do" — the old A_FALLBACK 'koi suchna nahi aayi'
    reply is OFF; no reply is better than that reply)."""
    if canned is None:
        return None
    if canned == A_FALLBACK:
        ai = ai_answer(question)
        return ai if ai else None
    return ai_rephrase(question, canned)


def tg_result(method, payload):
    """Call one Bot API method, return its result dict, or None."""
    if not TOKEN:
        return None
    try:
        req = urllib.request.Request(
            API + "/" + method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8")).get("result")
    except Exception as e:  # noqa: BLE001 - log type only, never body/URL
        print("telegram-webhook: %s failed: %s" % (method, type(e).__name__))
        return None


def is_admin(user_id):
    """True if the user is the group's creator or an administrator."""
    if not user_id:
        return False
    member = tg_result("getChatMember",
                       {"chat_id": GROUP_CHAT_ID, "user_id": user_id})
    return bool(member) and member.get("status") in (
        "creator", "administrator")


# /stop pause (21 Nov 2026, Veeru's word). In-memory ONLY by design —
# there is no durable store for the pause; a Vercel cold start ends
# it early. (Pin rights were granted 04/12/2026, but the pause is
# not stored via pin.)
# Best-effort 5 minutes; the group stays active, so the warm instance
# normally carries the full pause.
PAUSED_UNTIL = 0.0
PAUSE_SECONDS = 300


def is_paused():
    return time.time() < PAUSED_UNTIL


def handle_admin_command(msg):
    """Admin-only commands /stop, /text and /react. Returns True if the message
    was one of them (handled or silently ignored), else False.

    /stop — stops the bot's replies for 5 minutes; sends one
    confirmation, then silence. /stop again restarts the 5 minutes.
    /text — only when an admin replies to (tags) a message with
    "/text <message>": the bot sends that message as its own reply to
    the tagged message, then deletes the admin's /text message (so
    students see only the bot's reply).
    /react — only when an admin replies to (tags) a message with
    "/react <emoji>": the bot adds that emoji reaction to the tagged
    message, then deletes the admin's /react message (so students see
    only the reaction). All three admin-only; anyone else is silently
    ignored.
    """
    global PAUSED_UNTIL
    chat = msg.get("chat", {})
    sender = msg.get("from", {})
    text = msg.get("text") or ""
    cmd = text.strip().split()[0].lower() if text.strip() else ""
    if cmd not in ("/stop", "/stop@wcu_assistantbot",
                   "/text", "/text@wcu_assistantbot",
                   "/react", "/react@wcu_assistantbot"):
        return False
    if not is_admin(sender.get("id")):
        return True
    if cmd in ("/stop", "/stop@wcu_assistantbot"):
        PAUSED_UNTIL = time.time() + PAUSE_SECONDS
        until_ist = time.strftime("%H:%M",
                                  time.gmtime(PAUSED_UNTIL + 19800))
        send_message(chat["id"],
                     "⏸️ Bot 5 minute ke liye band hai — %s IST tak "
                     "koi jawab nahi dega।" % until_ist,
                     reply_to=msg.get("message_id"))
        print("telegram-webhook: paused by admin until %s IST" % until_ist)
        return True
    if cmd in ("/react", "/react@wcu_assistantbot"):
        target = msg.get("reply_to_message") or {}
        parts = text.strip().split(None, 1)
        emoji = parts[1].strip() if len(parts) > 1 else ""
        if not target or not emoji:
            return True
        emoji = emoji.split()[0]
        ok = tg("setMessageReaction", {
            "chat_id": chat["id"],
            "message_id": target.get("message_id"),
            "reaction": [{"type": "emoji", "emoji": emoji}],
        })
        if ok:
            tg("deleteMessage", {"chat_id": chat["id"],
                                 "message_id": msg.get("message_id")})
            print("telegram-webhook: reacted %s to msg %s; command deleted"
                  % (emoji, target.get("message_id")))
        return True
    target = msg.get("reply_to_message") or {}
    parts = text.strip().split(None, 1)
    body = parts[1].strip() if len(parts) > 1 else ""
    if not target or not body:
        return True
    ok = send_message(chat["id"], body,
                      reply_to=target.get("message_id"))
    if ok:
        tg("deleteMessage", {"chat_id": chat["id"],
                             "message_id": msg.get("message_id")})
        print("telegram-webhook: relayed /text to msg %s; command deleted"
              % target.get("message_id"))
    return True


def send_menu(chat_id, reply_to=None):
    # Dates computed fresh from the A_* constants + holiday table.
    # Pinned menu (04/12/2026, Veeru's word): the /menu reply carries
    # one inline button, "Join on WhatsApp" (MENU_KEYBOARD, defined in
    # the extracted KB next to menu_text). No other reply gets a button.
    return send_message(chat_id, menu_text(), reply_to=reply_to,
                        markup=MENU_KEYBOARD)


def handle_callback(cq):
    # No panels anymore — but messages already sent keep their buttons.
    # Any tap on one retires that message to the menu text.
    sender = cq.get("from", {})
    if sender.get("is_bot"):
        return
    msg = cq.get("message") or {}
    chat = msg.get("chat", {})
    if chat.get("id") != GROUP_CHAT_ID:
        return
    answer_callback(cq["id"])
    edit_message(chat["id"], msg.get("message_id"), menu_text())


def handle_message(msg):
    chat = msg.get("chat", {})
    if chat.get("type") not in ("group", "supergroup"):
        return
    if chat.get("id") != GROUP_CHAT_ID:
        return
    # Channel posts auto-forwarded to the group (sender_chat = channel,
    # is_automatic_forward) must NEVER get a reply — Veeru's rule.
    if msg.get("is_automatic_forward"):
        return
    if msg.get("sender_chat", {}).get("type") == "channel":
        return
    sender = msg.get("from", {})
    if sender.get("is_bot"):
        return
    text = msg.get("text")
    if not text:
        return
    cmd = text.strip().split()[0].lower() if text.strip() else ""
    # Admin commands work even while paused; everything else stops
    # while the bot is paused.
    if handle_admin_command(msg):
        return
    if is_paused():
        return
    if cmd in ("/menu", "/menu@wcu_assistantbot"):
        send_menu(chat["id"], reply_to=msg.get("message_id"))
        return
    canned = find_answer(text)
    answer = final_answer(text, canned)
    if answer is None:
        # Feature 1: log college questions the bot could not answer
        # (banned silent topics excluded). No reply. On Vercel the
        # file is ephemeral, so log_unanswered also prints to the log.
        if _should_log_unanswered(text, canned):
            log_unanswered(text)
        return
    send_message(chat["id"], answer, reply_to=msg.get("message_id"))
    print("telegram-webhook: replied to msg %s: %r"
          % (msg.get("message_id"), text[:60]))


A_TEACHER_NUMBER = (
    "Sir/Teacher के number इस message में दिए गए हैं: "
    "https://t.me/c/2003808705/20695"
)

A_SEM7 = (
    "Session 2023-27 (Sem-VII) के Exam Form का Link अभी Activate नहीं हुआ "
    "है और अभी तक कोई Last Date भी जारी नहीं हुई है। जब Link Activate "
    "होगा, तब Channel पर Notification डाल दिया जाएगा।"
)
# NOTE: A_SEM7 me koi date NAHI hai (jaan-bujhkar) — 02/12/2026 ko channel
# post (Telegram 2210, Veeru's word) ke anusar Sem-VII ka form link abhi
# activate NAHI hua hai, koi Last Date jaari nahi hui hai. Pehle CEO/1119
# ke anusar "portal khula hai" likha tha — ab woh GALAT hai, isliye badla
# gaya. Isliye sync-bot.py is constant ko skip karega (date-count
# mismatch -> UNVERIFIED) — link activate hote hi date daalni hai.

A_SEM5 = (
    "Session 2024-28 (Sem-V) के Exam Form की Last Date 08/12/2026 है (विस्तारित, Memo CEO/1153/2026)।"
)

A_SEM3_FORM = (
    "Session 2025-29 (Sem-III) के Exam Form का Portal 23/11/2026 को दोपहर 3:00 बजे बंद हो गया है। अब form नहीं भरा जा सकता।"
)

A_PROGRAMME = (
    "Sem-III (Session 2025-29) का Exam Programme 26/11/2026 से 02/12/2026 तक है। Details: https://t.me/Wazirganj_Collegeinfo/2179"
)

# Sem-VII programme (channel post 2200 + website /exam).
# REVISED 25 Nov 2026 (Memo CEO/1137/2026, dated 25/11/2026): theory moved
# from 26/11-30/11 to 19/12-23/12/2026; practicals from 18/11-23/11 to
# 12/12-17/12/2026. Old programme was Memo CEO/971/2026 (post 2054).
A_PROGRAMME_VII = (
    "Sem-VII (Session 2023-27) का Revised Exam Programme 19/12/2026 से 23/12/2026 तक है — 19/12 MJC-13, 21/12 MJC-14, 22/12 MJC-15, 23/12 MIC-9। Practical Exam 12/12/2026 से 17/12/2026 तक है। Details: https://t.me/Wazirganj_Collegeinfo/2200"
)

# Sem-V programme (channel post 2209 + website /exam).
# REVISED 01 Dec 2026 (Memo CEO/1145/2026, dated 01/12/2026): theory moved
# from 10/12-15/12 to 12/12-17/12/2026; practicals from 01/12-07/12 to
# 04/12-10/12/2026. Old programme was Memo CEO/969/2026 (post 2123).
A_PROGRAMME_V = (
    "Sem-V (Session 2024-28) का Revised Exam Programme 12/12/2026 से 17/12/2026 तक है — 12/12 MJC-8, 14/12 MJC-9, 15/12 MIC-5, 16/12 MIC-6, 17/12 Internship। Practical Exam 04/12/2026 से 10/12/2026 तक है। Details: https://t.me/Wazirganj_Collegeinfo/2209"
)

# Sem-V Internship exam (added 01/12/2026, Veeru's word "aur add bhi"):
# 4 credit, 100 marks, 120 hours; exam 17/12/2026 (revised programme).
A_INTERNSHIP = (
    "Sem-V (Session 2024-28) का Internship Exam 17/12/2026 को है। Internship 4 credit, 100 marks, 120 hours का है। Details: https://wazirganjcollege.vercel.app/internship"
)

A_FEE = "Exam Form की fee Rs. 800 है (सभी sessions और semesters के लिए)।"

A_PAYMENT = (
    "अगर payment नहीं कट रहा है, तो college ने अभी आपका Form Validate नहीं किया है। College के Validate करते ही payment कटने लगेगा। धैर्य रखें।"
)

A_EXSTUDENT = (
    "हाँ। Session 2023-27 के students Sem-V का Exam Form Ex-Student के रूप में भर सकते हैं। Session 2024-28 और 2023-27 के Ex-Student Sem-III का Exam Form भी भर सकते हैं।"
)

A_PMS = (
    "PMS Scholarship 2026-27 का portal 12/11/2026 से 30/11/2026 तक खुला था। Ab portal band ho gaya hai। BC-EBC: pmsonline.bihar.gov.in, SC-ST: scstpmsonline.bihar.gov.in। Defective application हो तो 15 दिन के अंदर सुधार करें (अधिकतम 3 बार)। Aadhaar Seeding ज़रूर check करें।"
)

A_ADMISSION_LASTDATE = (
    "Admission की कोई fixed Last Date घोषित नहीं है। जब तक Magadh "
    "University की ओर से Exam Fee जमा करने की सूचना नहीं आती, तब तक कई "
    "मामलों में Admission चलता रहता है — फिर भी जितनी जल्दी हो सके अपना "
    "Admission करा लें। यह जानकारी official notification पर नहीं, अनुभव "
    "पर आधारित है। पूरी जानकारी: https://t.me/Wazirganj_Collegeinfo/2097"
)

A_ADMISSION = (
    "Admission के लिए चाहिए: Offer Letter, Aadhaar Card, Photo, 10th/12th Marksheet, TC, Caste Certificate, APAAR ID, Bank Passbook, माता-पिता का Aadhaar। Details: https://wazirganjcollege.vercel.app/admission"
)

A_BACK = (
    "अगर आपने सारे paper और practical दिए थे, फिर भी marksheet में ABSENT या Back in Paper लिखा है, तो तुरंत college से संपर्क करें।"
)

A_SPECIAL = (
    "जिन students का exam छूट गया है, उनका Special Exam लिया जाता है। Special Exam की date के लिए college से संपर्क करें।"
)

A_DEADLINES = (
    "Exam Form की Last Dates: Sem-III (2025-29) — 23/11/2026 (Portal बंद हो गया है), Sem-V (2024-28) — 08/12/2026, Sem-VII (2023-27) — Link अभी Activate नहीं हुआ है, कोई Last Date जारी नहीं हुई है। Sem-I (2026-30) की कोई Last Date अभी घोषित नहीं है। PMS Scholarship — 30/11/2026 (portal band ho gaya hai)।"
)
# NOTE: A_DEADLINES me Sem-VII ki koi date NAHI hai (link activate nahi
# hua hai, koi date jaari nahi hui — 02/12/2026 channel post) — isliye
# sync-bot.py is constant ko skip karega (date-count mismatch ->
# UNVERIFIED). Link activate hote hi date daalni hai.

A_FORM_GENERIC = (
    "Sem-V (Session 2024-28) के Exam Form की Last Date 08/12/2026 है, Sem-III (Session 2025-29) का Portal 23/11/2026 को दोपहर 3:00 बजे बंद हो गया है (अब form नहीं भरा जा सकता), और Sem-VII (Session 2023-27) का Link अभी Activate नहीं हुआ है (koi Last Date jaari nahi hui hai)।"
)
# NOTE: A_FORM_GENERIC me bhi Sem-VII ki koi date NAHI hai (link activate
# nahi hua hai, koi date jaari nahi hui — 02/12/2026 channel post) —
# sync-bot.py ise bhi skip karega jab tak university ki nayi notice nahi
# aati; tab date wapas daalni hai.

# NEW (21 Nov 2026, intent-first fix): "form kaise bharen" ka jawab — pehle
# ye sawaal session ki last date me kho jata tha. Sirf itna hi kehte hain
# jo pakka pata hai: form ONLINE bhara jata hai. (Veeru's word, 21 Nov:
# exam form ki documents list mange to specific page ka link de do —
# isliye yahan /exam-form ka link hai. Login format isme NAHI hai — bot
# password wale sawalon ko refuse karta hai, aur Veeru ne login format
# dene ki confirmation abhi nahi di hai.)
A_FORM_HOW = (
    "Exam Form ONLINE bhara jata hai। Form के लिए documents की list: https://wazirganjcollege.vercel.app/exam-form"
)

A_FALLBACK = (
    "इस विषय में अभी तक college से कोई सूचना नहीं आई है। जैसे ही सूचना आएगी, channel पर बता दिया जाएगा — कृपया wait करें।"
)

# NOTE (04/12/2026, sync-bot): A_RESULT me koi date NAHI hai (koi result /
# merit list abhi jaari hi nahi hui) — isliye sync-bot.py is constant ko
# skip karega; isme date daalni hi nahi hai jab tak university ki notice
# na aaye.
A_RESULT = (
    "अभी तक कोई Result या Merit List जारी नहीं हुई है। जैसे ही जारी "
    "होगी, Channel पर बता दिया जाएगा — कृपया Channel देखते रहें।"
)

# ---------------------------------------------------------------------------
# 5-feature update (04/12/2026, Veeru: "All kr do", chhutti wala favourite).
# Everything in this block lives between the build-webhook.py extraction
# markers (A_TEACHER_NUMBER .. def send_menu), so the Vercel webhook
# gets the same helpers. Imports are repeated here on purpose: the
# webhook file has no datetime import of its own.
# ---------------------------------------------------------------------------
from datetime import date as _kb_date, datetime as _kb_datetime, timedelta as _kb_timedelta, timezone as _kb_timezone

IST = _kb_timezone(_kb_timedelta(hours=5, minutes=30))
_DDMMYYYY_RE = re.compile(r"(\d{2})/(\d{2})/(\d{4})")
_RANGE_RE = re.compile(r"(\d{2}/\d{2}/\d{4}) से (\d{2}/\d{2}/\d{4}) तक")
_HINDI_WEEKDAYS = ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार",
                    "शुक्रवार", "शनिवार", "रविवार"]


def _today_ist(today=None):
    """IST date for 'today'. `today` (a date) is only for offline tests."""
    if today is not None:
        return today
    return _kb_datetime.now(IST).date()


def _parse_ddmmyyyy(s):
    d, m, y = (int(x) for x in s.split("/"))
    return _kb_date(y, m, d)


def _first_date_in(text):
    m = _DDMMYYYY_RE.search(text)
    return m.group(0) if m else None


def _range_in(text):
    """(start, end) DD/MM/YYYY strings of 'X se Y tak' in a programme text."""
    m = _RANGE_RE.search(text)
    return (m.group(1), m.group(2)) if m else (None, None)


def _fmt_d(d):
    return d.strftime("%d/%m/%Y")


def _countdown_suffix(target, today=None):
    """Days-remaining suffix for a last date, or None if the date passed.

    Never a negative countdown: a passed date returns None and the
    caller says the date has passed / portal is closed instead."""
    diff = (target - _today_ist(today)).days
    if diff > 1:
        return " — आज से %d दिन बचे हैं।" % diff
    if diff == 1:
        return " — आज से 1 दिन बचा है।"
    if diff == 0:
        return " — आज आखिरी दिन है।"
    return None


def _with_countdown(base, target_str, today=None):
    """Append the countdown to a single-date answer. A passed date gets
    'Last Date निकल गई है' — never a negative number. An answer that
    already says the portal is closed is returned unchanged."""
    target = _parse_ddmmyyyy(target_str)
    suffix = _countdown_suffix(target, today)
    if suffix is not None:
        return base.rstrip("।") + suffix
    if "बंद हो गया" in base or "बंद हो गया है" in base:
        return base
    return base.rstrip("।") + "। Last Date निकल गई है — अब form नहीं भरा जा सकता।"


def _sem5_countdown_line(today=None):
    """One countdown line for the only still-open form date (Sem-V,
    08/12/2026, parsed out of A_SEM5 so it cannot drift from it)."""
    target = _parse_ddmmyyyy(_first_date_in(A_SEM5))
    suffix = _countdown_suffix(target, today)
    if suffix is not None:
        return ("Sem-V के Exam Form की Last Date %s है%s"
                % (_first_date_in(A_SEM5), suffix))
    return "Sem-V के Exam Form की Last Date निकल गई है।"


def _deadlines_with_countdown(today=None):
    # A_DEADLINES keeps its exact dates; only the Sem-V countdown line
    # is appended. PMS stays "band ho gaya hai" with no countdown.
    return A_DEADLINES + "\n" + _sem5_countdown_line(today)


def _form_generic_with_countdown(today=None):
    return A_FORM_GENERIC + "\n" + _sem5_countdown_line(today)


# --- Holiday table: Magadh University तिथि पत्र 2026 (mu-holidays-2026.md).
# Source is the printed MU calendar, NOT the website — sync-bot.py does
# NOT touch this table (it only syncs exam-form/programme/PMS dates).
# Sunday is a weekly holiday (calendar note 2). ---
HOLIDAY_DISCLAIMER = (
    "यह जानकारी Magadh University के तिथि पत्र 2026 पर आधारित है, "
    "college प्रशासन की ओर से छुट्टी की कोई notification जारी नहीं होती।"
)


def _holiday_table():
    table = {}

    def one(d, m, name):
        table[_kb_date(2026, m, d)] = name

    def rng(d1, d2, m, name):
        for d in range(d1, d2 + 1):
            table[_kb_date(2026, m, d)] = name

    one(1, 1, "नव वर्ष")
    one(14, 1, "मकर संक्रांति")
    one(23, 1, "बसंत पंचमी")
    one(24, 1, "कर्पूरी ठाकुर जयंती")
    one(26, 1, "गणतंत्र दिवस")
    one(1, 2, "संत रविदास जयंती")
    one(4, 2, "शब-ए-बरात")
    one(15, 2, "महाशिवरात्रि")
    rng(2, 4, 3, "होलिका दहन / होली")
    one(21, 3, "ईद-उल-फितर (ईद)")
    one(22, 3, "बिहार दिवस")
    one(26, 3, "सम्राट अशोक जयंती")
    one(27, 3, "राम नवमी")
    one(31, 3, "महावीर जयंती")
    one(3, 4, "गुड फ्राइडे")
    one(14, 4, "भीमराव अम्बेडकर जयंती")
    one(23, 4, "वीर कुँवर जयंती")
    one(25, 4, "जानकी नवमी")
    one(1, 5, "मई दिवस / बुद्ध पूर्णिमा")
    rng(28, 29, 5, "ईद-उल-जोहा (बकरीद)")
    rng(26, 27, 6, "मुहर्रम")
    one(29, 6, "कबीर जयंती")
    one(4, 8, "चेहल्लुम")
    one(15, 8, "स्वतंत्रता दिवस")
    one(24, 8, "अंतिम श्रावणी सोमवार")
    one(26, 8, "हजरत मोहम्मद साहब का जन्म दिवस")
    one(28, 8, "रक्षाबंधन")
    one(4, 9, "श्री कृष्ण जन्माष्टमी")
    one(17, 9, "विश्वकर्मा पूजा")
    one(25, 9, "अनन्त चतुर्दशी")
    one(2, 10, "महात्मा गांधी जयंती / लाल बहादुर शास्त्री जयंती")
    one(11, 10, "दुर्गापूजा कलश स्थापन / जय प्रकाश नारायण जयंती")
    rng(17, 21, 10, "दुर्गा पूजा")
    rng(8, 16, 11, "दीपावली / चित्रगुप्त पूजा / भाईदूज / छठ पूजा")
    one(24, 11, "गुरु नानक जयंती / कार्तिक पूर्णिमा")
    one(3, 12, "डॉ. राजेन्द्र प्रसाद जयंती")
    one(25, 12, "क्रिसमस अवकाश")
    rng(26, 31, 12, "शीतकालीन अवकाश")
    return table


HOLIDAYS_2026 = _holiday_table()

_EN_MONTHS = {"january": 1, "february": 2, "march": 3, "april": 4,
              "may": 5, "june": 6, "july": 7, "august": 8,
              "september": 9, "october": 10, "november": 11,
              "december": 12}
_HI_MONTHS = {"जनवरी": 1, "फरवरी": 2, "मार्च": 3, "अप्रैल": 4,
              "मई": 5, "जून": 6, "जुलाई": 7, "अगस्त": 8,
              "सितम्बर": 9, "सितंबर": 9, "अक्टूबर": 10,
              "नवम्बर": 11, "नवंबर": 11, "दिसम्बर": 12, "दिसंबर": 12}

_NAMED_HOLIDAY_KW = {
    "christmas": "क्रिसमस", "क्रिसमस": "क्रिसमस",
    "diwali": "दीपावली", "दीवाली": "दीपावली", "दीपावली": "दीपावली",
    "holi": "होली", "होली": "होली",
    "chhath": "छठ", "छठ": "छठ",
    "durga": "दुर्गा पूजा", "दुर्गा": "दुर्गा पूजा",
    "eid": "ईद", "ईद": "ईद",
    "gandhi": "गांधी", "गांधी": "गांधी",
    "janmashtami": "जन्माष्टमी", "जन्माष्टमी": "जन्माष्टमी",
    "raksha": "रक्षाबंधन", "रक्षा": "रक्षाबंधन",
    "independence": "स्वतंत्रता", "स्वतंत्रता": "स्वतंत्रता",
    "republic": "गणतंत्र", "गणतंत्र": "गणतंत्र",
    "winter": "शीतकालीन", "शीतकालीन": "शीतकालीन",
    "rajendra": "राजेन्द्र", "राजेन्द्र": "राजेन्द्र",
    "ram navami": "राम नवमी", "राम नवमी": "राम नवमी",
    "shivratri": "महाशिवरात्रि", "शिवरात्रि": "महाशिवरात्रि",
}


def _parse_date_mention(t):
    """A date named in the question: '25 December', '26/12/2026',
    '3 दिसम्बर'. Returns a date or None. Year defaults to 2026."""
    m = re.search(r"(\d{1,2})\s*/\s*(\d{1,2})(?:\s*/\s*(\d{4}))?", t)
    if m:
        year = int(m.group(3)) if m.group(3) else 2026
        try:
            return _kb_date(year, int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})\s+([a-z]+)", t)
    if m and m.group(2) in _EN_MONTHS:
        try:
            return _kb_date(2026, _EN_MONTHS[m.group(2)], int(m.group(1)))
        except ValueError:
            return None
    for name, month in _HI_MONTHS.items():
        m = re.search(r"(\d{1,2})\s+" + name, t)
        if m:
            try:
                return _kb_date(2026, month, int(m.group(1)))
            except ValueError:
                return None
    return None


def _named_holiday_in(t):
    """Name fragment of a holiday named in the question, or None."""
    for kw, frag in _NAMED_HOLIDAY_KW.items():
        if kw in t:
            return frag
    return None


def _holiday_on(d):
    """(is_holiday, name): MU table hit, else Sunday = weekly holiday."""
    name = HOLIDAYS_2026.get(d)
    if name:
        return True, name
    if d.weekday() == 6:
        return True, "रविवार (साप्ताहिक अवकाश)"
    return False, None


def _next_holiday(from_date):
    """Next MU-table holiday on/after from_date (Sundays excluded —
    the 'next holiday' students mean is a calendar holiday)."""
    for d in sorted(HOLIDAYS_2026):
        if d >= from_date:
            return d, HOLIDAYS_2026[d]
    return None, None


def _holiday_range(d):
    """(start, end) of the multi-day holiday containing d, else (d, d)."""
    name = HOLIDAYS_2026.get(d)
    if not name:
        return d, d
    start, end = d, d
    while HOLIDAYS_2026.get(start - _kb_timedelta(days=1)) == name:
        start -= _kb_timedelta(days=1)
    while HOLIDAYS_2026.get(end + _kb_timedelta(days=1)) == name:
        end += _kb_timedelta(days=1)
    return start, end


def _holiday_answer(text, today=None):
    """Answer a holiday question. EVERY return carries the disclaimer.
    (a) named date, (b) aaj/kal, (c) next holiday / named holiday."""
    t = text.lower()
    today = _today_ist(today)
    mentioned = _parse_date_mention(t)
    if mentioned is not None:
        if mentioned.year != 2026:
            return ("इस तारीख की छुट्टी के बारे में Magadh University के "
                    "तिथि पत्र 2026 में कोई जानकारी नहीं है। "
                    + HOLIDAY_DISCLAIMER)
        is_hol, name = _holiday_on(mentioned)
        wd = _HINDI_WEEKDAYS[mentioned.weekday()]
        if is_hol:
            return ("हाँ, %s (%s) को %s की छुट्टी है। "
                    % (_fmt_d(mentioned), wd, name) + HOLIDAY_DISCLAIMER)
        nxt, nxt_name = _next_holiday(mentioned + _kb_timedelta(days=1))
        if nxt is not None:
            return ("नहीं, %s (%s) को छुट्टी नहीं है। अगली छुट्टी: %s, %s। "
                    % (_fmt_d(mentioned), wd, nxt_name, _fmt_d(nxt))
                    + HOLIDAY_DISCLAIMER)
        return ("नहीं, %s (%s) को छुट्टी नहीं है। "
                % (_fmt_d(mentioned), wd) + HOLIDAY_DISCLAIMER)
    if "kal" in t or "कल" in t:
        target = today + _kb_timedelta(days=1)
        is_hol, name = _holiday_on(target)
        wd = _HINDI_WEEKDAYS[target.weekday()]
        if is_hol:
            return ("हाँ, कल %s (%s) को %s की छुट्टी है। "
                    % (_fmt_d(target), wd, name) + HOLIDAY_DISCLAIMER)
        nxt, nxt_name = _next_holiday(target + _kb_timedelta(days=1))
        if nxt is not None:
            return ("नहीं, कल %s (%s) को छुट्टी नहीं है। अगली छुट्टी: %s, %s। "
                    % (_fmt_d(target), wd, nxt_name, _fmt_d(nxt))
                    + HOLIDAY_DISCLAIMER)
        return ("नहीं, कल %s (%s) को छुट्टी नहीं है। "
                % (_fmt_d(target), wd) + HOLIDAY_DISCLAIMER)
    if "aaj" in t or "आज" in t:
        is_hol, name = _holiday_on(today)
        wd = _HINDI_WEEKDAYS[today.weekday()]
        if is_hol:
            return ("हाँ, आज %s (%s) को %s की छुट्टी है। "
                    % (_fmt_d(today), wd, name) + HOLIDAY_DISCLAIMER)
        nxt, nxt_name = _next_holiday(today + _kb_timedelta(days=1))
        if nxt is not None:
            return ("नहीं, आज %s (%s) को छुट्टी नहीं है। अगली छुट्टी: %s, %s। "
                    % (_fmt_d(today), wd, nxt_name, _fmt_d(nxt))
                    + HOLIDAY_DISCLAIMER)
        return ("नहीं, आज %s (%s) को छुट्टी नहीं है। "
                % (_fmt_d(today), wd) + HOLIDAY_DISCLAIMER)
    frag = _named_holiday_in(t)
    if frag is not None:
        for d in sorted(HOLIDAYS_2026):
            if frag in HOLIDAYS_2026[d]:
                start, end = _holiday_range(d)
                if start == end:
                    when = _fmt_d(d)
                else:
                    when = "%s से %s तक" % (_fmt_d(start), _fmt_d(end))
                if d < today:
                    return ("%s %s को थी। " % (HOLIDAYS_2026[d], when)
                            + HOLIDAY_DISCLAIMER)
                return ("%s %s है। " % (HOLIDAYS_2026[d], when)
                        + HOLIDAY_DISCLAIMER)
    nxt, nxt_name = _next_holiday(today)
    if nxt is not None:
        start, end = _holiday_range(nxt)
        if start == end:
            when = _fmt_d(nxt)
        else:
            when = "%s से %s तक" % (_fmt_d(start), _fmt_d(end))
        return ("अगली छुट्टी: %s, %s है। " % (nxt_name, when)
                + HOLIDAY_DISCLAIMER)
    return ("इस साल की छुट्टियों की सूची में अब कोई छुट्टी बाकी नहीं है। "
            + HOLIDAY_DISCLAIMER)


# --- Pinned /menu (04/12/2026, Veeru's word). ---
# TOP = direct bullet lines of the current important notifications,
# each with its Telegram channel post link. BOTTOM = IST date line.
# No JOIN_TEXT here ("bas itna aur kuch nahi"). The WhatsApp button is
# an inline keyboard on the message, not text in it. Veeru's explicit
# word overrides the old "no inline panels" rule for the menu ONLY.
CHANNEL_POST_URL = "https://t.me/wazirganj_collegeinfo/%d"
WHATSAPP_CHANNEL_URL = (
    "https://whatsapp.com/channel/0029VbAOPnRFsn0gSrR6By2Q")
MENU_KEYBOARD = {"inline_keyboard": [[{"text": "Join on WhatsApp",
                                       "url": WHATSAPP_CHANNEL_URL}]]}

# Channel post message IDs for the menu bullets, verified 04/12/2026
# against the public channel page (t.me/s/wazirganj_collegeinfo) and
# the A_* constants, which cite the same posts:
#   sem5_form: 2214 — Sem-V Exam Form last-date reminder, 04/12/2026
#     (newest post on the channel page: image post, 04/12 10:03 IST,
#     right after 2213 of 03/12; matches the reminder's posting time)
#   programme_v: 2209 — Revised Exam Programme Sem-V, 01/12/2026
#   programme_vii: 2200 — Revised Exam Programme Sem-VII, 25/11/2026
# Christmas (25/12/2026) has NO channel post yet, so its bullet stays
# link-less. NEVER guess an ID — a missing post means no link.
MENU_POST_IDS = {
    "sem5_form": 2214,
    "programme_v": 2209,
    "programme_vii": 2200,
}


def _menu_link(key):
    """Channel post link line for a menu bullet, or '' when there is
    no post for it yet (never an invented link)."""
    msg_id = MENU_POST_IDS.get(key)
    if msg_id is None:
        return ""
    return "\n" + CHANNEL_POST_URL % msg_id


def _starts_in_suffix(start, end, today=None):
    """Short countdown for an exam/holiday starting on `start`:
    '(आज से शुरू)', '(कल से शुरू)', '(N दिन में शुरू)' — or
    '(चल रहा है)' while it runs. Never negative."""
    today = _today_ist(today)
    if start <= today <= end:
        return " (चल रहा है)"
    diff = (start - today).days
    if diff == 0:
        return " (आज से शुरू)"
    if diff == 1:
        return " (कल से शुरू)"
    if diff > 1:
        return " (%d दिन में शुरू)" % diff
    return ""


def menu_text(today=None):
    """Pinned /menu message: notification bullets with channel links,
    then the IST date line. Dates are parsed out of the A_* constants
    so they cannot drift from the bot's answers. The Sem-V form bullet
    reuses _countdown_suffix; exam bullets get a starts-in countdown.
    JOIN_TEXT is NOT part of the menu anymore — the WhatsApp link lives
    only in the inline button (MENU_KEYBOARD). NO holiday bullet
    (Veeru 04/12/2026: holiday posts are not fixed — college issues no
    notice and official work continues — so the menu never declares a
    holiday; the bot answers holiday questions only when asked, from
    the MU calendar). The daily edit cron regenerates this text fresh,
    so the date line and countdowns stay current."""
    today = _today_ist(today)
    sem5_date = _first_date_in(A_SEM5)
    v_start, v_end = _range_in(A_PROGRAMME_V)
    vii_start, vii_end = _range_in(A_PROGRAMME_VII)
    weekday = _HINDI_WEEKDAYS[today.weekday()]
    form_target = _parse_ddmmyyyy(sem5_date)
    form_suffix = _countdown_suffix(form_target, today)
    if form_suffix is not None:
        form_line = ("• Sem-V Exam Form Last Date: %s%s"
                     % (sem5_date, form_suffix))
    else:
        form_line = ("• Sem-V Exam Form Last Date: %s — Last Date निकल गई है।"
                     % sem5_date)
    lines = [
        form_line + _menu_link("sem5_form"),
        ("• Sem-V Theory Exam: %s–%s%s"
         % (v_start, v_end,
            _starts_in_suffix(_parse_ddmmyyyy(v_start),
                              _parse_ddmmyyyy(v_end), today)))
        + _menu_link("programme_v"),
        ("• Sem-VII Theory Exam: %s–%s%s"
         % (vii_start, vii_end,
            _starts_in_suffix(_parse_ddmmyyyy(vii_start),
                              _parse_ddmmyyyy(vii_end), today)))
        + _menu_link("programme_vii"),
    ]
    lines.append("")
    lines.append("📅 %s, %s" % (weekday, _fmt_d(today)))
    return "\n".join(lines)


# --- Feature 1: unanswered-questions log (04/12/2026). ---
# Banned / removed topics the bot stays silent on — never logged as
# "unanswered" (there is deliberately no answer for them).
_BANNED_SILENT_KW = ["admit", "एडमिट", "pmw", "roll", "रोल",
                     "password", "पासवर्ड", "user id", "userid",
                     "user-id", "office", "कार्यालय"]


def _is_banned_silent(t):
    return any(k in t for k in _BANNED_SILENT_KW)


def _is_college_question(t):
    return any(k in t for k in COLLEGE_KEYWORDS)


def _normalise_question(text):
    return re.sub(r"\s+", " ", text.strip().lower())


def log_unanswered(text, today=None):
    """Append a college question the bot could not answer to
    group-bot-unanswered.txt (IST date-time + question), de-duplicated
    per day per normalised question. File write is best-effort (the
    Vercel webhook's filesystem is ephemeral — there it also prints to
    the log, which is the durable record). Returns True if logged."""
    today = _today_ist(today)
    norm = _normalise_question(text)
    if not norm:
        return False
    try:
        base = BASE_DIR
    except NameError:
        try:
            base = os.path.dirname(os.path.abspath(__file__))
        except NameError:
            base = "/tmp"
    path = os.path.join(base, "group-bot-unanswered.txt")
    stamp = _kb_datetime.now(IST).strftime("%Y-%m-%d %H:%M")
    try:
        existing = ""
        try:
            with open(path, "r", encoding="utf-8") as f:
                existing = f.read()
        except FileNotFoundError:
            pass
        for line in existing.splitlines():
            parts = line.split(" | ", 1)
            if len(parts) == 2 and parts[0].startswith(str(today)):
                if _normalise_question(parts[1]) == norm:
                    return False
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s IST | %s\n" % (stamp, text.strip()))
    except OSError:
        pass
    try:
        print("group-bot unanswered: %s" % text.strip())
    except Exception:
        pass
    return True


def _should_log_unanswered(text, answer):
    """Feature 1 trigger: a college question whose answer is A_FALLBACK,
    or None while still being a college question — excluding banned
    silent topics (admit/roll/password/PMW/office)."""
    t = text.lower()
    if _is_banned_silent(t):
        return False
    if answer is A_FALLBACK:
        return True
    if answer is None and _is_college_question(t):
        return True
    return False

# ---------------------------------------------------------------------------
# NO PANELS (21 Nov 2026, Veeru's word: "Panel htake sare" — nobody uses
# the Menu button). There are no inline keyboards anymore: /menu sends a
# plain text message, "Join On WhatsApp" with the WhatsApp channel link.
# The bot only answers typed questions now.
# ---------------------------------------------------------------------------

JOIN_TEXT = (
    "Wazirganj College Updates\n\n"
    "Join On WhatsApp 👇\n"
    "https://whatsapp.com/channel/0029VbAOPnRFsn0gSrR6By2Q\n\n"
    "🌐 Website: https://wazirganjcollege.vercel.app\n\n"
    "Managed by @veeruverma"
)

# Sample questions (routed through find_answer) — past Q&A memory for the
# webhook's AI grounding. Replaces the old CALLBACK_QUESTIONS, which died
# with the panels.
PAST_QA_QUESTIONS = [
    "exam form ki last date kya hai",
    "sem 3 ka exam programme",
    "exam form ki fee kitni hai",
    "pms scholarship ki last date kya hai",
    "admission ke liye documents kya chahiye",
    "admission ki last date kya hai",
    "sir ka number chahiye",
    "saari last dates batao",
    "internship exam kab hai",
    "sem 5 form ki last date kya hai",
    "result kab aayega",
    "merit list kab aayegi",
    "kal chhutti hai?",
    "aaj chhutti hai?",
    "25 December ko chhutti hai?",
    "26 December se chhutti hai?",
    "agli chhutti kab hai?",
]

# Intent keyword groups (21 Nov 2026 intent-first fix). find_answer checks
# the INTENT of the question first (admit? fee? payment? programme?) and
# only then applies the session — the old first-match RULES list let a
# session word ("Sem-V") hijack any question into a last-date answer.
# NOTE (01/12/2026): ADMIT_KW was REMOVED — Sem-III exam over (02/12/2026),
# admit-card answer stale; bot stays silent on admit-card questions.
# Re-add ADMIT_KW + A_ADMIT when Sem-V/VII admit cards are issued.
FEE_KW = ["fee", "fees", "फीस", "शुल्क"]
PAYMENT_KW = ["payment", "पेमेंट", "भुगतान", "deduct", "kat gaya",
              "कट गया", "kat nahi", "कट नहीं", "pay nahi", "payment nahi"]
# Payment is "not deducted" only with a negative word; "payment kat gaya"
# (it WAS deducted) is a different question — it must NOT get the
# "payment nahi kat raha" answer.
PAYMENT_NEG_KW = ["nahi", "नहीं", "nhi", "nahin", "fail", "failed",
                  "atka", "अटका", "ruka", "रुका"]
LASTDATE_KW = ["last date", "लास्ट डेट", "अंतिम तिथि", "deadline",
               "kab tak", "कब तक", "antim", "अंतिम", "aakhri", "आखिरी",
               "band kab", "बंद कब"]
FORM_KW = ["exam form", "परीक्षा फॉर्म", "examform", "form bhar",
           "फॉर्म भर", "form kaise", "form kab"]
HOW_KW = ["kaise", "कैसे", "how", "tarika", "तरीका", "steps", "process",
          "प्रक्रिया"]
BACK_KW = ["back in paper", "back paper", "backpaper", "बैक"]

SESSION_7 = ["2023-27", "2023 27", "23-27", "23 27", "sem-vii", "sem vii", "sem-7", "sem 7",
             "sem7", "semester 7", "vii", "7th sem", "7th semester"]
SESSION_5 = ["2024-28", "2024 28", "24-28", "24 28", "sem-v", "sem v", "sem-5", "sem 5",
             "sem5", "semester 5", "5th sem", "5th semester"]
SESSION_3 = ["2025-29", "2025 29", "25-29", "25 29", "sem-iii", "sem iii", "sem-3", "sem 3",
             "sem3", "semester 3", "3rd sem", "3rd semester"]
# Sem-I (2026-30): newest session. No exam-form / programme / admit-card
# fact is known for it yet — those questions fall through to the AI
# fallback instead of borrowing another session's fact. ("sem i" is
# deliberately NOT listed: it is a substring of "sem iii".)
SESSION_1 = ["2026-30", "2026 30", "26-30", "26 30", "sem-1", "sem 1",
             "sem1", "semester 1", "1st sem", "1st semester"]
PROGRAMME_KW = ["programme", "program", "कार्यक्रम", "date sheet",
                "datesheet", "time table", "टाइम टेबल", "परीक्षा तिथि",
                "exam date"]
INTERNSHIP_KW = ["internship", "इंटर्नशिप"]
RESULT_KW = ["result", "रिजल्ट", "merit", "मेरिट"]
# Holiday intent (04/12/2026): "chhutti"/"holiday" words, or the
# "college band" / "kal band" / "aaj band" phrases. Bare "band" alone
# does NOT trigger it — "portal band ho gaya?" is a form question,
# not a holiday question.
HOLIDAY_KW = ["chhutti", "छुट्टी", "chutti", "holiday", "हॉलीडे",
              "college band", "कॉलेज बंद", "kal band", "कल बंद",
              "aaj band", "आज बंद", "kal chhutti", "कल छुट्टी",
              "aaj chhutti", "आज छुट्टी", "agli chhutti", "अगली छुट्टी",
              "chhutti kab", "छुट्टी कब"]

# Broad college-question keywords: if none of these match, the message is
# not a college question at all — ignore it silently.
# NOTE (01/12/2026): "admit"/"एडमिट" REMOVED (Sem-III exam over, admit-card
# answer stale — bot stays silent on admit-card questions; re-add when
# Sem-V/VII admit cards are issued). "pmw" REMOVED (Veeru: band kro).
COLLEGE_KEYWORDS = [
    "exam", "परीक्षा", "form", "फॉर्म", "college", "कॉलेज", "session",
    "सत्र", "sem", "सेमेस्टर", "result", "रिजल्ट", "marksheet", "मार्कशीट",
    "practical", "प्रैक्टिकल", "internal", "इंटरनल", "attendance",
    "उपस्थिति", "university", "विश्वविद्यालय", "magadh", "मगध", "notice",
    "सूचना", "update", "अपडेट", "last date", "तिथि", "programme",
    "कार्यक्रम", "pms", "scholarship", "छात्रवृत्ति",
    "back", "बैक", "fee", "फीस", "payment", "भुगतान",
    "कार्यालय", "admission", "नामांकन", "document", "दस्तावेज", "roll",
    "रोल", "pending", "पेंडिंग", "special", "विशेष",
    "chhutti", "छुट्टी", "chutti", "holiday", "band", "बंद",
    "internship", "इंटर्नशिप",
]


CHANGE_KW = ["aage", "आगे", "badha", "बढ़ा", "badal", "बदल", "postpone",
             "shift", "change", "jagah", "जगह", "pehle", "पहले",
             "nayi date", "नयी डेट", "naya", "नया"]
# Revised Theory start dates (old -> new): Sem-V 10/12 -> 12/12/2026
# (Memo CEO/1145/2026); Sem-VII 26/11 -> 19/12/2026 (Memo
# CEO/1137/2026). Only these two pairs are unambiguous (practical
# dates overlap), so anything else falls through to the AI fallback.
_REVISED_STARTS = {(10, 12): "V", (26, 19): "VII"}


def _revised_programme(t):
    """Programme when a date-change question names the old and new
    Theory start days but no session: e.g. '10 ki jagah 12 se' ->
    Sem-V. Returns 'V', 'VII' or None. Needs BOTH the change
    language AND one of the two known old->new day pairs."""
    if not any(k in t for k in CHANGE_KW):
        return None
    nums = set(int(n) for n in re.findall(r"\d+", t))
    for pair, sem in _REVISED_STARTS.items():
        if set(pair) <= nums:
            return sem
    return None


def _session_of(t):
    """Which session the question names: 7, 5, 3, 1, or None. Sem-VII is
    checked first because "sem vii" contains "sem v" as a substring, and
    Sem-III before Sem-I because "sem iii" contains "sem i"."""
    if any(k in t for k in SESSION_7):
        return 7
    if any(k in t for k in SESSION_5):
        return 5
    if any(k in t for k in SESSION_3):
        return 3
    if any(k in t for k in SESSION_1):
        return 1
    return None


def _session_form_answer(session, today=None):
    """Exam-form answer for one named session, or None. Sem-V gets the
    days-remaining countdown (Feature 2); Sem-III's portal is already
    closed (its answer says so, no countdown); Sem-VII has no date."""
    if session == 7:
        return A_SEM7
    if session == 5:
        return _with_countdown(A_SEM5, _first_date_in(A_SEM5), today)
    if session == 3:
        return A_SEM3_FORM
    return None


def find_answer(text, today=None):
    """Return the answer for a message, or None if it is not a college question.

    INTENT FIRST (21 Nov 2026 fix): the question's intent is decided
    before its session. A session word must never hijack a fee / payment /
    admit-card / programme question into a last-date answer. Where the
    knowledge base only knows one session's fact (admit card is
    Sem-III-only), a Sem-V / Sem-VII question returns A_FALLBACK so the
    webhook's Gemini fallback can try the live website notices instead of
    answering with the wrong session's fact. Programme is per-session:
    Sem-III (link), Sem-VII (dates + link), Sem-V (dates + link —
    revised programme, Memo CEO/1145/2026, 01/12/2026); no session
    named + a date change naming old/new Theory start days -> the
    matching revised programme, else AI fallback (never a guessed
    session). `today` (a date) is only for offline tests; live calls use
    the real IST date.
    """
    t = text.lower()
    session = _session_of(t)
    # 0. REMOVED TOPICS (01/12/2026, Veeru's word — "band kro"): admit card,
    # roll number / password, PMW. The bot stays silent on these — return
    # None so the AI fallback never sees them either (it might otherwise
    # answer from an old notice). "pending" alone is NOT guarded (it also
    # appears in payment questions, handled at step 8).
    if any(k in t for k in ["admit", "एडमिट", "pmw", "roll", "रोल",
                            "password", "पासवर्ड", "user id", "userid",
                            "user-id"]):
        return None
    # 0b. Holiday (04/12/2026, Feature 5 — Veeru's favourite): MU
    # तिथि पत्र 2026 se jawab, har jawab me disclaimer. Bare "band"
    # alone does not trigger this — "portal band?" is a form question.
    # A named date ("25 December ko chhutti?") or a named holiday
    # ("Christmas kab hai?") with a chhutti/kab word triggers it too.
    if any(k in t for k in HOLIDAY_KW):
        return _holiday_answer(text, today)
    if _parse_date_mention(t) is not None and any(
            k in t for k in ["chhutti", "छुट्टी", "chutti", "holiday",
                            "band", "बंद"]):
        return _holiday_answer(text, today)
    if _named_holiday_in(t) is not None and any(
            k in t for k in ["kab", "कब", "chhutti", "छुट्टी",
                            "holiday", "date", "तारीख"]):
        return _holiday_answer(text, today)
    # 1. Private data (roll number / password) REMOVED (01/12/2026, Veeru's
    # word: "band kro ise"). The bot no longer answers roll/password
    # questions at all — it stays silent instead of refusing. It never
    # had roll numbers/passwords, so nothing can leak; the AI fallback
    # has no such facts to ground on either.
    # 2. Teacher/sir number: give ONLY the link to the group message
    # that lists the numbers (Veeru's word: "ye link hi de dena").
    # The numbers themselves are never stored in the bot.
    _num = ("number" in t or "नंबर" in t or "no." in t
            or "contact" in t or "संपर्क" in t)
    _teacher = any(k in t for k in ["sir", "teacher", "principal",
                                    "madam", "professor", "सर", "शिक्षक",
                                    "प्राचार्य", "अध्यापक", "मैडम"])
    if _num and _teacher:
        return A_TEACHER_NUMBER
    # 3. Admission last date (Veeru's post 2097, 18 Nov 2026): no fixed
    # last date is announced. Word-level match (not exact phrases) so
    # Devanagari "लास्ट डेट" and other phrasings work too; but an
    # "exam form" question that merely mentions admission must NOT match.
    _adm = "admission" in t or "एडमिशन" in t
    _ld = any(k in t for k in LASTDATE_KW)
    _examform = any(k in t for k in FORM_KW)
    if _adm and _ld and not _examform:
        return A_ADMISSION_LASTDATE
    # 4. Last date (any topic): PMS -> its own window; a named session ->
    # that session's last date; otherwise all last dates.
    if _ld:
        if any(k in t for k in ["pms", "scholarship", "छात्रवृत्ति",
                                "छात्रवृति", "scholar"]):
            return A_PMS
        ans = _session_form_answer(session, today)
        if ans is not None:
            return ans
        if session == 1:
            # Sem-I (2026-30): no exam-form date announced yet — AI tries
            # the live notices instead of listing other sessions' dates.
            return A_FALLBACK
        return _deadlines_with_countdown(today)
    # 5. Admit Card REMOVED (01/12/2026, Veeru's word: Sem-III exam over
    # 02/12/2026, admit card no longer relevant). Admit-card questions
    # fall through to silent (no "admit" keyword anymore). Re-add when
    # Sem-V/VII admit cards are issued — with that session's dates.
    # 6. Programme: per session. Sem-VII -> dates + channel link;
    # Sem-V -> dates + channel link (revised programme, Memo CEO/1145/2026).
    # Sem-I -> fallback. No session named: a date-change question
    # naming the old/new Theory start days -> the matching revised
    # programme (01/12/2026 fix: "10 ki jagah 12 se" used to get the
    # Sem-III answer); anything else -> fallback (AI tries the live
    # notices) instead of guessing Sem-III — the old default assumed
    # Sem-III was the only posted programme, but Sem-V and Sem-VII
    # both have posted revised programmes now.
    if any(k in t for k in PROGRAMME_KW):
        if session == 7:
            return A_PROGRAMME_VII
        if session == 5:
            return A_PROGRAMME_V
        if session == 3:
            return A_PROGRAMME
        if session == 1:
            return A_FALLBACK
        rev = _revised_programme(t)
        if rev == "V":
            return A_PROGRAMME_V
        if rev == "VII":
            return A_PROGRAMME_VII
        return A_FALLBACK
    # 7. Fee: Rs. 800 for ALL sessions/semesters (Veeru's word, 21 Nov 2026).
    if any(k in t for k in FEE_KW):
        return A_FEE
    # 8. Payment: "nahi kat raha" -> validate-wait answer; "kat gaya" or
    # any other payment question -> fallback (AI), never the opposite answer.
    if any(k in t for k in PAYMENT_KW):
        if any(k in t for k in PAYMENT_NEG_KW):
            return A_PAYMENT
        return A_FALLBACK
    # 9. Ex-Student.
    if any(k in t for k in ["ex-student", "ex student", "exstudent",
                            "एक्स-स्टूडेंट"]):
        return A_EXSTUDENT
    # 10. PMS Scholarship.
    if any(k in t for k in ["pms", "scholarship", "छात्रवृत्ति",
                            "छात्रवृति", "scholar"]):
        return A_PMS
    # 11. Back paper: the canned answer is ONLY for "marksheet me ABSENT /
    # Back likha hai". A back-paper FORM / date question goes to the AI.
    # Bare "back" counts too when the marksheet context is there.
    _back = (any(k in t for k in BACK_KW) or "back" in t or "बैक" in t)
    if _back:
        if any(k in t for k in ["marksheet", "मार्कशीट", "absent",
                                "likha", "लिखा"]):
            return A_BACK
        if any(k in t for k in BACK_KW):
            return A_FALLBACK
    # 11b. Result / Merit List (04/12/2026, Feature 4): AFTER the
    # marksheet-Back check above, so "marksheet me Back likha hai"
    # still gets A_BACK. No result or merit list has been announced —
    # never invent a date, link or list.
    if any(k in t for k in RESULT_KW):
        return A_RESULT
    # 12. Special Exam. Students misspell "chhoot" as "chhut", "chut",
    # "chuut" (01/12/2026, Veeru's word) — all variants included.
    # Bare "chut" alone is NOT a keyword (vulgar word); only the
    # exam phrases ("exam chut", "chut gaya") match.
    if any(k in t for k in ["special exam", "विशेष परीक्षा", "exam chhoot",
                            "exam chhut", "exam chut", "exam chuut",
                            "missed exam", "chhoot gaya", "chhut gaya",
                            "chut gaya", "chuut gaya", "छूट गया"]):
        return A_SPECIAL
    # 13. PMW / Pending result REMOVED (01/12/2026, Veeru's word:
    # "band kro ise"). PMW questions fall through to silent.
    # 13b. Internship (added 01/12/2026, Veeru's word "aur add bhi").
    if any(k in t for k in INTERNSHIP_KW):
        return A_INTERNSHIP
    # 14. Office timing REMOVED (01/12/2026, Veeru's word: the office-hours
    # notice was only valid till its date, now not needed). Office
    # questions fall through to the AI/silent path — the bot never states
    # office hours and never implies the exam form is filled at college
    # (exam form is online only).
    # 15. Admission documents — must not hijack a question that merely
    # mentions admission while asking about the exam form / last dates.
    if _adm and not _examform and not _ld:
        return A_ADMISSION
    # 16. How to fill the exam form (online; steps + link on the website).
    if any(k in t for k in HOW_KW) and _examform:
        return A_FORM_HOW
    # 17. Exam form, generic: named session -> its answer, else all sessions.
    if _examform:
        ans = _session_form_answer(session, today)
        if ans is not None:
            return ans
        if session == 1:
            return A_FALLBACK
        return _form_generic_with_countdown(today)
    if any(k in t for k in COLLEGE_KEYWORDS):
        return A_FALLBACK
    return None


class handler(BaseHTTPRequestHandler):
    def _json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 - Vercel handler name
        self._json(200, {"ok": True,
                         "service": "wazirganj-group-bot-webhook"})

    def do_POST(self):  # noqa: N802 - Vercel handler name
        if WEBHOOK_SECRET:
            if self.headers.get("X-Telegram-Bot-Api-Secret-Token") \
                    != WEBHOOK_SECRET:
                self._json(403, {"ok": False, "error": "bad secret"})
                return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            update = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:  # noqa: BLE001
            self._json(400, {"ok": False, "error": "bad json"})
            return
        # Answer Telegram immediately, then do the work: the AI fallback
        # can take seconds, and a slow 200 makes Telegram retry the
        # update (duplicate replies). The handler still runs to completion
        # after the response is flushed.
        self._json(200, {"ok": True})
        try:
            if update.get("callback_query"):
                handle_callback(update["callback_query"])
            elif update.get("message"):
                handle_message(update["message"])
        except Exception as e:  # noqa: BLE001 - never fail the webhook
            print("telegram-webhook: handler error: %s" % type(e).__name__)

    def log_message(self, *args):  # keep Vercel logs clean
        pass
