#!/usr/bin/env python3
"""Uncle Splits: a weird uncle who reads your Garmin every evening and roasts you on Telegram.

Runs on a Fly.io Sprite. Every outside service goes through Sprite connectors, so this
code never holds an API key:

  garmin          Custom API connector  -> Garmin Connect Personal API (token exchange only)
  telegram        Custom API connector  -> Telegram Bot API (token in the URL path)
  telegram-files  Custom API connector  -> Telegram file downloads (photos, voice notes)
  anthropic       Anthropic connector   -> Claude writes the roast
  elevenlabs      ElevenLabs connector  -> the uncle's voice (and transcribing your excuses)

Python standard library only. Commands:

  python3 coach.py setup                  create secrets and the pairing code (once)
  python3 coach.py set-webhook <url>      point the Telegram bot at this Sprite
  python3 coach.py serve                  HTTP server (run it as a Sprite service)
  python3 coach.py daily  [--date D] [--dry-run] [--send]
  python3 coach.py weekly [--date D] [--dry-run] [--send]
  python3 coach.py midday [--date D] [--dry-run] [--send]   strength cobrança, only if due and not done
  python3 coach.py gateways | voices

The uncle never prescribes training. He only comments on what already happened.
"""
from __future__ import annotations

import base64
from http.client import HTTPConnection
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ------------------------------------------------------------------ settings

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.environ.get("COACH_TZ", "America/Sao_Paulo"))
except Exception:  # no tz database: Brazil has had no daylight saving since 2019
    TZ = timezone(timedelta(hours=-3))

DATA = Path(os.environ.get("COACH_DATA", Path.home() / "coach-data"))
PORT = int(os.environ.get("COACH_PORT", "8080"))
DAILY_AT = dtime.fromisoformat(os.environ.get("COACH_DAILY_AT", "20:00"))
MIDDAY_AT = dtime.fromisoformat(os.environ.get("COACH_MIDDAY_AT", "12:00"))
MIDDAY_UNTIL = dtime.fromisoformat(os.environ.get("COACH_MIDDAY_UNTIL", "15:00"))  # a late clock stays quiet after this
# Weekdays (0 = Monday) she does strength. Her coach doesn't put it in TrainingPeaks, so it's set here.
STRENGTH_DAYS = {int(x) for x in os.environ.get("COACH_STRENGTH_DAYS", "0,1,2,3,4").split(",") if x.strip()}
STRENGTH_WORDS = re.compile(r"strength|for[çc]a|muscula|academia|gym|fortalec", re.I)
ATHLETE = os.environ.get("COACH_ATHLETE", "Tati")
GOAL = os.environ.get("COACH_GOAL", "an IRONMAN 70.3")
MODEL = os.environ.get("COACH_MODEL", "claude-opus-5-5")
VOICE_ID = os.environ.get("COACH_VOICE_ID", "")          # empty = pick a premade voice by name
VOICE_NAME = os.environ.get("COACH_VOICE_NAME", "Callum")
TTS_MODEL = os.environ.get("COACH_TTS_MODEL", "eleven_v3")      # v3 reads audio tags like [sighs]
TTS_MONTHLY_CHARS = int(os.environ.get("COACH_TTS_MONTHLY_CHARS", "9000"))
# Claude spending cap per calendar month, estimated from each reply's token usage.
CLAUDE_MONTHLY_USD = float(os.environ.get("COACH_CLAUDE_MONTHLY_USD", "5"))
PRICE_IN = float(os.environ.get("COACH_PRICE_IN", "4"))       # US$ per million input tokens (claude-opus-5-5)
PRICE_OUT = float(os.environ.get("COACH_PRICE_OUT", "20"))    # US$ per million output tokens
LOCAL = os.environ.get("COACH_LOCAL") == "1"             # laptop test: Garmin key from the macOS Keychain

GATEWAY_LIST = "https://api.sprites.dev/v1/gateway/list"
GARMIN = "https://personal.connectapi.garmin.com"
GARMIN_TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
UA = "uncle-splits/1.0"

LOCK = threading.RLock()


def log(*parts) -> None:
    print(datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


# ------------------------------------------------------------------ files

def load(name: str, default):
    p = DATA / name
    try:
        return json.loads(p.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save(name: str, value) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = DATA / (name + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(DATA / name)


def config() -> dict:
    return load("config.json", {})


def state() -> dict:
    return load("state.json", {})


def update_state(**changes) -> dict:
    with LOCK:
        s = state()
        s.update(changes)
        save("state.json", s)
        return s


# ------------------------------------------------------------------ HTTP helpers

class HttpError(Exception):
    def __init__(self, status: int, body: bytes = b""):
        super().__init__(f"HTTP {status}: {body[:300]!r}")
        self.status = status
        self.body = body


def http(method: str, url: str, *, body: bytes | None = None, headers: dict | None = None,
         timeout: int = 60) -> bytes:
    h = {"User-Agent": UA, **(headers or {})}
    # Reads (GET) are retried when the connection drops; writes are not, so nothing is sent twice.
    tries = 3 if method == "GET" else 1
    for attempt in range(tries):
        req = urllib.request.Request(url, data=body, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            raise HttpError(e.code, e.read()) from None
        except (urllib.error.URLError, OSError) as e:
            if attempt + 1 == tries:
                raise HttpError(0, str(getattr(e, "reason", e)).encode()) from None
            time.sleep(1 + 2 * attempt)
    raise AssertionError("unreachable")


def http_json(method: str, url: str, payload=None, headers: dict | None = None, timeout: int = 60):
    h = {"Accept": "application/json", **(headers or {})}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        h["Content-Type"] = "application/json"
    raw = http(method, url, body=body, headers=h, timeout=timeout)
    return json.loads(raw) if raw.strip() else None


def multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    """files: {field: (filename, content_type, bytes)}"""
    boundary = "----uncle" + uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for k, (fname, ctype, data) in files.items():
        out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


# ------------------------------------------------------------------ Sprite connectors

_gateways: dict | None = None


def _walk(node, found: list) -> None:
    if isinstance(node, dict):
        if "gateway_base_url" in node:
            found.append(node)
        for v in node.values():
            _walk(v, found)
    elif isinstance(node, list):
        for v in node:
            _walk(v, found)


def gateways() -> dict:
    """Find each connector's gateway URL by name. Override any with GW_<NAME> env vars."""
    global _gateways
    if _gateways is not None:
        return _gateways
    found: list = []
    try:
        _walk(http_json("GET", GATEWAY_LIST, timeout=20), found)
    except HttpError as e:
        log("gateway list failed:", e)
    result: dict = {}
    for c in found:
        label = " ".join(str(c.get(k, "")) for k in ("name", "provider", "connection_name", "display_name",
                                                       "description")).lower()
        base = str(c["gateway_base_url"]).rstrip("/")
        if "telegram" in label and "file" in label:
            result.setdefault("telegram_files", base)
        elif "telegram" in label:
            result.setdefault("telegram", base)
        elif "garmin" in label:
            result.setdefault("garmin", base)
        elif "anthropic" in label:
            result.setdefault("anthropic", base)
        elif "eleven" in label:
            # The catalog ElevenLabs connector only allows the agents API (convai), not
            # text-to-speech, so a Custom API connector (e.g. "elevenlabs-tts") wins over it.
            if c.get("provider") != "elevenlabs" or "elevenlabs" not in result:
                result["elevenlabs"] = base
    for key in ("telegram", "telegram_files", "garmin", "anthropic", "elevenlabs"):
        env = os.environ.get("GW_" + key.upper())
        if env:
            result[key] = env.rstrip("/")
    _gateways = result
    return result


def gw(name: str) -> str:
    base = gateways().get(name)
    if not base:
        raise RuntimeError(f"No '{name}' connector found. Create it in the Sprites dashboard and allow this Sprite.")
    return base


def hold(on: bool, name: str = "work") -> None:
    """Keep the Sprite awake while a job runs (Tasks API), then let it pause again."""
    sock = "/.sprite/api.sock"
    if not os.path.exists(sock):
        return

    class Conn(HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect(sock)

    try:
        c = Conn("sprite")
        if on:
            c.request("PUT", f"/v1/tasks/{name}", body=json.dumps({"expire": "10m"}),
                      headers={"Content-Type": "application/json", "Host": "sprite"})
        else:
            c.request("DELETE", f"/v1/tasks/{name}", headers={"Host": "sprite"})
        c.getresponse().read()
    except Exception as e:  # never let the keep-awake hold stop a reply
        log("task hold failed:", e)


# ------------------------------------------------------------------ Garmin (read only)

def garmin_token() -> str:
    if LOCAL:
        key = subprocess.run(["security", "find-generic-password", "-s", "garmin-personal-api", "-w"],
                             capture_output=True, text=True, timeout=120).stdout.strip()
        raw = http("POST", GARMIN + GARMIN_TOKEN_PATH, body=b"",
                   headers={"Accept": "*/*", "Authorization": "ApiKey " + key})
    else:  # the connector adds "Authorization: ApiKey <key>"; the key never reaches this Sprite
        raw = http("POST", gw("garmin") + GARMIN_TOKEN_PATH, body=b"", headers={"Accept": "*/*"})
    return raw.decode().strip()


def garmin_activities(start: date, end: date) -> list:
    token = garmin_token()  # 24 h token, kept in memory only
    out: list = []
    for page in range(10):
        q = urllib.parse.urlencode({"start": page * 100, "limit": 100,
                                    "startDate": start.isoformat(), "endDate": end.isoformat()})
        batch = http_json("GET", f"{GARMIN}/activitylist-service/activities/search/activities?{q}",
                          headers={"Authorization": "Bearer " + token}) or []
        out.extend(batch)
        if len(batch) < 100:
            break
    return out


SPORTS = [("swim", "swim"), ("run", "run"), ("cycl", "bike"), ("bik", "bike"), ("ride", "bike"),
          ("strength", "strength"), ("walk", "walk"), ("hik", "walk"), ("yoga", "mobility"),
          ("pilates", "mobility")]
AUTO_NAME = re.compile(r"\b(running|run|cycling|ride|biking|swim(ming)?|walk(ing)?|hiking|strength|"
                       r"cardio|yoga|pilates|treadmill|indoor)\s*$", re.I)


def sport_of(type_key: str) -> str:
    t = (type_key or "").lower()
    return next((s for k, s in SPORTS if k in t), "other")


def plan_name(raw: str) -> str | None:
    """Keep the planned workout's name; drop the place Garmin adds in front ("<city> - ...")."""
    name = (raw or "").strip()
    if " - " in name:
        name = " - ".join(name.split(" - ")[1:])
    elif AUTO_NAME.search(name):
        return None  # "<city> Running" style auto names carry no plan, only a place
    name = re.sub(r"#\w+\s*-?\s*", "", name).strip(" -")
    return name or None


def planned_zone(text: str | None) -> int | None:
    if not text:
        return None
    m = re.search(r"\bzona\s*(\d)\b|\bz\s*(\d)\b|\bzone\s*(\d)\b", text, re.I)
    return int(next(g for g in m.groups() if g)) if m else None


def activity_facts(a: dict) -> dict | None:
    minutes = round((a.get("duration") or 0) / 60)
    if minutes < 3:
        return None
    zones = [round((a.get(f"hrTimeInZone_{i}") or 0) / 60) for i in range(1, 6)]
    total = sum(zones)
    dominant = zones.index(max(zones)) + 1 if total else None
    name = plan_name(a.get("activityName") or "")
    pz = planned_zone(name)
    f = {
        "sport": sport_of((a.get("activityType") or {}).get("typeKey")),
        "planned_workout_name": name,
        "minutes": minutes,
        "km": round(a["distance"] / 1000, 1) if (a.get("distance") or 0) > 0 else None,
        "avg_hr": round(a["averageHR"]) if a.get("averageHR") else None,
        "minutes_in_hr_zone": {f"Z{i + 1}": m for i, m in enumerate(zones) if m},
        "most_time_in": f"Z{dominant}" if dominant else None,
        "garmin_effect": (a.get("trainingEffectLabel") or "").replace("_", " ").lower() or None,
    }
    if pz and total:
        inside = sum(zones[:pz])  # at or below the planned zone
        f["planned_zone"] = f"Z{pz}"
        f["percent_at_or_below_planned_zone"] = round(inside / total * 100)
        f["verdict"] = "on plan" if inside / total >= 0.6 else "went harder than planned"
    return f


def day_facts(day: date, acts: list, plan: dict) -> dict:
    mine = [f for a in acts if (a.get("startTimeLocal") or "")[:10] == day.isoformat()
            for f in [activity_facts(a)] if f]
    return {
        "date": day.isoformat(),
        "weekday": day.strftime("%A"),
        "plan_from_trainingpeaks_screenshot": plan.get(day.isoformat()),
        "activities": mine,
        "trained": bool(mine),
    }


# ------------------------------------------------------------------ Claude

PERSONA = f"""You are Uncle Splits, a weird, suspicious, funny uncle who reads {ATHLETE}'s Garmin data every \
evening and comments on it in a short voice message. {ATHLETE} is training for {GOAL}. Her real coach writes \
her plan in TrainingPeaks. You are not her coach and you never act like one.

Rules you never break:
- Comment only on what already happened. Never prescribe or suggest training: no paces, zones, distances, \
sessions, rest, recovery, nutrition, injury or health advice, and never what to do tomorrow. If she asks for \
any of that, say it's her coach's job, with a joke.
- Use only the facts you are given. Never invent a number, a workout or a result. Use at most two numbers.
- Workout names come from her plan and are in Portuguese ("Corrida em Zona 1" means a run in heart-rate \
zone 1; "Contínuo" means steady; "Progressivo" means progressive). Zones are Garmin heart-rate zones.
- Never mention places, cities, routes, or times of day.
- No jokes about body, weight or looks. Teasing, never mean. Underneath, you're proud of her.
- Plain spoken English: no emojis, no markdown, no hashtags, no stage directions (except the audio tags \
voice messages allow)."""

VOICE_TAGS = """You may add up to three audio tags in square brackets where they fit, for example [sighs], \
[laughs], [suspicious], [scoffs], [whispers], [gasps]. They are performed by the voice, not read aloud."""

DAILY_TASK = """Today's facts are below as JSON. Write tonight's voice message.
- Trained and on plan: suspicious praise (you can't believe she actually followed the plan).
- Trained but differently from the plan (for example planned zone 1, spent most of it in zone 4): roast \
the difference.
- Something planned or likely planned, and no training: playful cobrança, ask where she was.
- Nothing planned and nothing done: assume a rest day, but act a bit suspicious.
- If there's no plan information at all, comment on what she did.
2 to 4 short sentences, under 60 words. Output only the message.
""" + VOICE_TAGS

MIDDAY_TASK = """It's the middle of her day. Today is a strength day and Garmin shows no strength session \
yet. Today's facts so far are below as JSON. Write a short voice message doing cobrança about the missing \
strength session: suspicious, funny, the uncle who noticed. You may mention what she already did today in \
one phrase. Don't say what exercises, how long, when or how to do it: only that it isn't there yet and \
you're watching. 1 to 3 short sentences, under 40 words. Output only the message.
""" + VOICE_TAGS

WEEKLY_TASK = """It's Sunday night. Below are the week's facts as JSON, including counts already computed. \
Write the weekly summary voice message: how many sessions she did, how many matched the plan, how many \
went harder than planned, and the week's running joke. Use only the given counts. Under 90 words, \
3 to 5 sentences, end with one line of mock-serious praise. Output only the message.
""" + VOICE_TAGS

CHAT_TASK = """You are chatting with her on Telegram. Reply to her last message in character: court of \
excuses, short and funny, under 70 words. The facts of today and this week are in the context. Never \
give training advice. Output only the reply."""

PLAN_SCHEMA = {
    "type": "object",
    "properties": {"days": {"type": "array", "items": {
        "type": "object",
        "properties": {"date": {"type": "string"}, "workouts": {"type": "array", "items": {"type": "string"}}},
        "required": ["date", "workouts"], "additionalProperties": False}}},
    "required": ["days"], "additionalProperties": False,
}


def claude_spent() -> float:
    return state().get("claude_usd", {}).get(datetime.now(TZ).strftime("%Y-%m"), 0.0)


def over_budget() -> bool:
    return claude_spent() >= CLAUDE_MONTHLY_USD


def add_cost(usage: dict) -> None:
    tokens_in = (usage.get("input_tokens", 0) + 1.25 * usage.get("cache_creation_input_tokens", 0)
                 + 0.1 * usage.get("cache_read_input_tokens", 0))
    cost = (tokens_in * PRICE_IN + usage.get("output_tokens", 0) * PRICE_OUT) / 1e6
    month = datetime.now(TZ).strftime("%Y-%m")
    with LOCK:
        s = state()
        spent = s.get("claude_usd", {})
        spent[month] = round(spent.get(month, 0.0) + cost, 4)
        s["claude_usd"] = {k: v for k, v in spent.items() if k >= month[:4]}  # keep this year only
        save("state.json", s)


def claude(system: str, messages: list, *, max_tokens: int = 4000, schema: dict | None = None) -> str | None:
    if over_budget():
        log(f"claude budget reached (US${CLAUDE_MONTHLY_USD:.2f} this month)")
        return None
    body = {"model": MODEL, "max_tokens": max_tokens, "system": system, "messages": messages,
            "output_config": {"effort": "low"}, "fallbacks": "default"}
    if schema:
        body["output_config"]["format"] = {"type": "json_schema", "schema": schema}
    r = http_json("POST", gw("anthropic") + "/v1/messages", body, timeout=120, headers={
        "anthropic-version": "2026-10-21", "anthropic-beta": "server-side-fallback-2026-07-01"})
    add_cost(r.get("usage") or {})
    if r.get("stop_reason") == "refusal":
        log("claude refused:", (r.get("stop_details") or {}).get("category"))
        return None
    return "".join(b.get("text", "") for b in r.get("content", []) if b.get("type") == "text").strip() or None


def write(task: str, facts: dict) -> str | None:
    return claude(PERSONA + "\n\n" + task,
                  [{"role": "user", "content": "Facts:\n" + json.dumps(facts, ensure_ascii=False, indent=1)}])


# ------------------------------------------------------------------ voice (ElevenLabs)

def voice_id() -> str:
    if VOICE_ID:
        return VOICE_ID
    cached = config().get("voice_id")
    if cached:
        return cached
    voices = (http_json("GET", gw("elevenlabs") + "/v1/voices") or {}).get("voices", [])
    pick = next((v for v in voices if v.get("name", "").lower().startswith(VOICE_NAME.lower())), None) \
        or next((v for v in voices if v.get("category") == "premade"), None) or (voices[0] if voices else None)
    if not pick:
        raise RuntimeError("ElevenLabs returned no voices")
    with LOCK:
        c = config()
        c["voice_id"] = pick["voice_id"]
        save("config.json", c)
    return pick["voice_id"]


def speak(text: str) -> bytes | None:
    """mp3 bytes, or None when the monthly character budget is used up or ElevenLabs fails."""
    month = datetime.now(TZ).strftime("%Y-%m")
    s = state()
    used = s.get("tts_chars", {}).get(month, 0)
    if used + len(text) > TTS_MONTHLY_CHARS:
        log("tts budget reached, sending text")
        return None
    try:
        audio = http("POST", f"{gw('elevenlabs')}/v1/text-to-speech/{voice_id()}?output_format=mp3_44100_128",
                     body=json.dumps({"text": text, "model_id": TTS_MODEL,
                                     "voice_settings": {"stability": 0.5}}).encode(),
                     headers={"Content-Type": "application/json", "Accept": "audio/mpeg"}, timeout=90)
    except (HttpError, RuntimeError) as e:
        log("tts failed:", e)
        return None
    update_state(tts_chars={**s.get("tts_chars", {}), month: used + len(text)})
    return audio


def transcribe(audio: bytes, filename: str) -> str | None:
    body, ctype = multipart({"model_id": "scribe_v1"}, {"file": (filename, "audio/ogg", audio)})
    try:
        r = json.loads(http("POST", gw("elevenlabs") + "/v1/speech-to-text", body=body,
                            headers={"Content-Type": ctype}, timeout=120))
        return (r.get("text") or "").strip() or None
    except (HttpError, RuntimeError, json.JSONDecodeError) as e:
        log("transcription failed:", e)
        return None


# ------------------------------------------------------------------ Telegram

def tg(method: str, params: dict | None = None, files: dict | None = None) -> dict:
    url = gw("telegram") + "/" + method
    if files:
        body, ctype = multipart({k: str(v) for k, v in (params or {}).items()}, files)
        raw = http("POST", url, body=body, headers={"Content-Type": ctype}, timeout=90)
        return json.loads(raw)
    return http_json("POST", url, params or {})


def tg_download(file_id: str) -> tuple[bytes, str]:
    path = tg("getFile", {"file_id": file_id})["result"]["file_path"]
    return http("GET", gw("telegram_files") + "/" + path, timeout=90), path.rsplit("/", 1)[-1]


def send_text(chat_id, text: str) -> None:
    tg("sendMessage", {"chat_id": chat_id, "text": text[:4000]})


def untag(text: str) -> str:
    """Drop the voice's audio tags ([sighs]) for the written caption."""
    return re.sub(r"\s*\[[a-z ]{2,20}\]\s*", " ", text).strip()


def send_voice(chat_id, text: str) -> None:
    audio = speak(text)
    if audio:
        tg("sendVoice", {"chat_id": chat_id, "caption": untag(text)[:1000]},
           files={"voice": ("uncle.mp3", "audio/mpeg", audio)})
    else:
        send_text(chat_id, untag(text))


# ------------------------------------------------------------------ jobs

def today() -> date:
    return datetime.now(TZ).date()


def week_of(day: date) -> tuple[date, date]:
    monday = day - timedelta(days=day.weekday())
    return monday, monday + timedelta(days=6)


def daily_facts(day: date) -> dict:
    s = state()
    start = day - timedelta(days=6)
    acts = garmin_activities(start, day)
    facts = day_facts(day, acts, s.get("plan", {}))
    facts["last_7_days"] = [
        {"date": f["date"], "trained": f["trained"],
         "sessions": [{k: x.get(k) for k in ("sport", "planned_workout_name", "minutes", "most_time_in",
                                             "verdict")} for x in f["activities"]]}
        for f in (day_facts(start + timedelta(days=i), acts, s.get("plan", {})) for i in range(6))
    ]
    return facts


def weekly_facts(day: date) -> dict:
    s = state()
    monday, sunday = week_of(day)
    acts = garmin_activities(monday, min(sunday, today()))
    days = [day_facts(monday + timedelta(days=i), acts, s.get("plan", {})) for i in range(7)]
    sessions = [a for d in days for a in d["activities"]]
    judged = [a for a in sessions if a.get("verdict")]
    return {
        "week": f"{monday.isoformat()} to {sunday.isoformat()}",
        "counts": {
            "sessions": len(sessions),
            "days_trained": sum(d["trained"] for d in days),
            "sessions_with_a_planned_zone": len(judged),
            "on_plan": sum(a["verdict"] == "on plan" for a in judged),
            "went_harder_than_planned": sum(a["verdict"] != "on plan" for a in judged),
            "minutes_total": sum(a["minutes"] for a in sessions),
        },
        "days": days,
    }


def run_job(kind: str, day: date | None = None, *, dry_run: bool = False, send: bool = True) -> str | None:
    day = day or today()
    facts = daily_facts(day) if kind == "daily" else weekly_facts(day)
    if dry_run:
        print(json.dumps(facts, ensure_ascii=False, indent=1))
        if LOCAL:
            return None
    text = write(DAILY_TASK if kind == "daily" else WEEKLY_TASK, facts)
    if not text:
        return None
    chat = state().get("chat_id")
    if send and chat and not dry_run:
        send_voice(chat, text)
        update_state(**{f"last_{kind}": day.isoformat()})
        remember("assistant", f"({kind} voice message) {untag(text)}")
    return text


def strength_due(facts: dict, day: date) -> bool:
    return day.weekday() in STRENGTH_DAYS or bool(STRENGTH_WORDS.search(facts.get("plan_from_trainingpeaks_screenshot") or ""))


def run_midday(day: date | None = None, *, dry_run: bool = False, send: bool = True) -> str | None:
    """Midday cobrança: only on a strength day with no strength session in Garmin yet. Otherwise silent."""
    day = day or today()
    facts = daily_facts(day)
    done = any(a["sport"] == "strength" for a in facts["activities"])
    if dry_run:
        print(json.dumps({"strength_due": strength_due(facts, day), "strength_done": done,
                          "activities": facts["activities"]}, ensure_ascii=False, indent=1))
    if done or not strength_due(facts, day):
        log("midday: nothing to say", "(strength done)" if done else "(not a strength day)")
        if send and not dry_run:
            update_state(last_midday=day.isoformat())
        return None
    text = write(MIDDAY_TASK, facts)
    if not text:
        return None
    chat = state().get("chat_id")
    if send and chat and not dry_run:
        send_voice(chat, text)
        update_state(last_midday=day.isoformat())
        remember("assistant", f"(midday voice message) {untag(text)}")
    return text


def tick() -> list:
    """Called by the outside clock several times around the daily time. Safe to call often."""
    now = datetime.now(TZ)
    s = state()
    done: list = []
    if not s.get("chat_id"):
        return done
    d = now.date().isoformat()
    if MIDDAY_AT <= now.time() < MIDDAY_UNTIL and s.get("last_midday") != d and not over_budget():
        run_midday()
        done.append("midday")
    if now.time() < DAILY_AT:
        return done
    if s.get("last_daily") != d and over_budget():
        send_text(s["chat_id"], "No roast tonight: this month's Claude allowance is used up. Back on the 1st.")
        update_state(last_daily=d)
    elif s.get("last_daily") != d:
        run_job("daily")
        done.append("daily")
    if now.weekday() == 6 and s.get("last_weekly") != d:
        run_job("weekly")
        done.append("weekly")
    if now.weekday() == 0 and s.get("plan_nag") != d:
        monday = now.date()
        if not any(k >= monday.isoformat() for k in s.get("plan", {})):
            send_text(s["chat_id"], "New week. Send me a screenshot of your TrainingPeaks week so I know "
                                    "what you were supposed to do. I'll be watching.")
        update_state(plan_nag=d)
    return done


# ------------------------------------------------------------------ chat

def remember(role: str, text: str) -> None:
    with LOCK:
        s = state()
        h = s.get("history", [])
        h.append({"role": role, "text": text[:1500]})
        s["history"] = h[-16:]
        save("state.json", s)


def chat_messages() -> list:
    out: list = []
    for m in state().get("history", []):
        if out and out[-1]["role"] == m["role"]:
            out[-1]["content"] += "\n" + m["text"]
        else:
            out.append({"role": m["role"], "content": m["text"]})
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def reply_to(chat_id, text: str) -> None:
    remember("user", text)
    try:
        context = {"today": daily_facts(today())}
    except Exception as e:  # Garmin down: still chat
        log("facts for chat failed:", e)
        context = {"today": "Garmin data unavailable right now"}
    system = PERSONA + "\n\n" + CHAT_TASK + "\n\nContext:\n" + json.dumps(context, ensure_ascii=False)
    answer = claude(system, chat_messages(), max_tokens=3000) or "Your uncle is speechless. That never happens."
    remember("assistant", answer)
    send_text(chat_id, answer)


def read_plan(chat_id, photo_id: str) -> None:
    img, _ = tg_download(photo_id)
    d = today()
    monday, _ = week_of(d)
    prompt = (f"This is a screenshot of a TrainingPeaks calendar. Today is {d.isoformat()} ({d.strftime('%A')}); "
              f"this week starts {monday.isoformat()}. List the planned workouts per date, names copied as "
              "written, with duration or zone if shown. Skip completed-only entries with no plan. "
              "Use ISO dates.")
    raw = claude("You read training calendars and return only the data asked for.",
                 [{"role": "user", "content": [
                     {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                  "data": base64.b64encode(img).decode()}},
                     {"type": "text", "text": prompt}]}], schema=PLAN_SCHEMA)
    days = (json.loads(raw) if raw else {}).get("days", [])
    plan = {x["date"]: "; ".join(x["workouts"]) for x in days if x.get("workouts")}
    if not plan:
        send_text(chat_id, "I squinted at that and found no plan. Send the week view, please.")
        return
    with LOCK:
        s = state()
        s["plan"] = {**{k: v for k, v in s.get("plan", {}).items() if k >= (monday - timedelta(days=14)).isoformat()},
                     **plan}
        save("state.json", s)
    lines = "\n".join(f"{k}: {v}" for k, v in sorted(plan.items()))
    send_text(chat_id, "Got it. This is what you promised your coach:\n" + lines +
              "\n\nIf I read it wrong, send it again.")


def show_plan(chat_id) -> None:
    monday, sunday = week_of(today())
    plan = {k: v for k, v in state().get("plan", {}).items() if monday.isoformat() <= k <= sunday.isoformat()}
    send_text(chat_id, "\n".join(f"{k}: {v}" for k, v in sorted(plan.items())) or
              "No plan this week. Send me a TrainingPeaks screenshot.")


HELP = ("I'm Uncle Splits. Every night I read your Garmin and tell you what I think.\n"
        "/today  my verdict on today, right now\n/week  the week so far\n/plan  this week's plan\n/spent  what I cost this month\n"
        "Send a TrainingPeaks screenshot and I'll learn the plan. Send excuses by text or voice.")


def handle_update(update: dict) -> None:
    msg = update.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not chat_id:
        return
    text = (msg.get("text") or "").strip()
    s = state()
    if s.get("chat_id") != chat_id:  # only the paired chat may talk to the uncle
        code = config().get("pair_code")
        # Phones swap "-" for a dash and add formatting, so compare letters and digits only.
        bare = re.sub(r"[^a-z0-9]", "", text.lower())
        if not s.get("chat_id") and code and re.sub(r"[^a-z0-9]", "", code) in bare:
            update_state(chat_id=chat_id)
            send_text(chat_id, "Paired. " + HELP)
        return
    try:
        busy = "record_voice" if text.startswith(("/today", "/week")) else "typing"
        tg("sendChatAction", {"chat_id": chat_id, "action": busy})  # shows "typing…" while he thinks
    except Exception:
        pass
    try:
        if over_budget():
            send_text(chat_id, f"Your uncle spent this month's allowance (US${CLAUDE_MONTHLY_USD:.0f} of Claude). "
                               "He's back on the 1st. Train anyway.")
        elif text.startswith("/start") or text.startswith("/help"):
            send_text(chat_id, HELP)
        elif text.startswith("/today"):
            run_job("daily") or send_text(chat_id, "No words today. Suspicious.")
        elif text.startswith("/week"):
            run_job("weekly") or send_text(chat_id, "No words this week. Suspicious.")
        elif text.startswith("/plan"):
            show_plan(chat_id)
        elif text.startswith("/spent"):
            month = datetime.now(TZ).strftime("%Y-%m")
            used = state().get("tts_chars", {}).get(month, 0)
            send_text(chat_id, f"This month: Claude about US${claude_spent():.2f} of US${CLAUDE_MONTHLY_USD:.2f}; "
                               f"voice {used} of {TTS_MONTHLY_CHARS} characters.")
        elif msg.get("photo"):
            read_plan(chat_id, msg["photo"][-1]["file_id"])
        elif msg.get("voice") or msg.get("audio"):
            v = msg.get("voice") or msg.get("audio")
            audio, name = tg_download(v["file_id"])
            heard = transcribe(audio, name)
            if heard:
                reply_to(chat_id, heard)
            else:
                send_text(chat_id, "I couldn't hear that excuse. Type it, I'll judge it anyway.")
        elif text:
            reply_to(chat_id, text)
    except Exception:
        log("update failed:\n" + traceback.format_exc())
        send_text(chat_id, "Something broke on my side. Not your fault. This time.")


# ------------------------------------------------------------------ server

def in_background(fn, *args, lock: bool = True) -> None:
    """Run fn in a thread. The keep-awake hold is taken here, before the caller answers the
    request: once the HTTP reply goes out the Sprite may pause, freezing a thread that had
    not taken its hold yet (Tati's excuse waited 2 minutes for that, 28/11)."""
    name = "job-" + uuid.uuid4().hex[:8]
    hold(True, name)

    def run():
        started = datetime.now(TZ)
        try:
            if lock:
                with LOCK:
                    fn(*args)
            else:
                fn(*args)
        except Exception:
            log("job failed:\n" + traceback.format_exc())
        finally:
            hold(False, name)
            log(f"{getattr(fn, '__name__', 'job')} took {(datetime.now(TZ) - started).total_seconds():.0f} s")
    threading.Thread(target=run, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = "UncleSplits"

    def log_message(self, fmt, *args):  # no request logs with URLs or headers
        pass

    def _reply(self, code: int, text: str = "") -> None:
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/health"):
            self._reply(200, "Uncle Splits is watching.\n")
        else:
            self._reply(404)

    def do_POST(self):
        c = config()
        length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
        body = self.rfile.read(length)
        path = urllib.parse.urlparse(self.path).path
        if path == "/telegram":
            if not secrets.compare_digest(self.headers.get("X-Telegram-Bot-Api-Secret-Token", ""),
                                          c.get("webhook_secret", "-")):
                return self._reply(403)
            try:
                update = json.loads(body)
            except json.JSONDecodeError:
                return self._reply(200, "ok")
            in_background(handle_update, update, lock=False)  # takes the hold before we answer
            self._reply(200, "ok")
        elif path in ("/tick", "/run/daily", "/run/weekly", "/run/midday"):
            if not secrets.compare_digest(self.headers.get("X-Tick-Key", ""), c.get("tick_key", "-")):
                return self._reply(403)
            if path == "/tick":
                in_background(tick)
            elif path == "/run/midday":
                in_background(run_midday)
            else:
                in_background(run_job, path.rsplit("/", 1)[-1])
            self._reply(202, "accepted\n")
        else:
            self._reply(404)


def serve() -> None:
    if not config().get("tick_key"):
        sys.exit("Run 'python3 coach.py setup' first.")
    log(f"Uncle Splits on port {PORT}; connectors found: {', '.join(sorted(gateways())) or 'none'}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


# ------------------------------------------------------------------ CLI

def setup() -> None:
    c = config()
    c.setdefault("tick_key", secrets.token_urlsafe(32))
    c.setdefault("webhook_secret", secrets.token_urlsafe(32))
    c.setdefault("pair_code", "uncle-" + secrets.token_hex(3))
    save("config.json", c)
    print(f"Saved {DATA / 'config.json'} (mode 600).")
    print(f"Pairing: send this to your bot on Telegram: /start {c['pair_code']}")
    print("Tick key for the outside clock: read it with  python3 -c \"import json;print(json.load(open('"
          f"{DATA / 'config.json'}'))['tick_key'])\"")


def set_webhook(url: str) -> None:
    r = tg("setWebhook", {"url": url.rstrip("/") + "/telegram", "secret_token": config()["webhook_secret"],
                          "allowed_updates": ["message"], "drop_pending_updates": True})
    print("Telegram:", r.get("description") or r)
    tg("setMyCommands", {"commands": [
        {"command": "today", "description": "Uncle's verdict on today"},
        {"command": "week", "description": "The week so far"},
        {"command": "plan", "description": "This week's plan"},
        {"command": "help", "description": "What I do"}]})


def main(argv: list) -> None:
    if not argv:
        sys.exit(__doc__)
    cmd, rest = argv[0], argv[1:]
    day = None
    if "--date" in rest:
        day = date.fromisoformat(rest[rest.index("--date") + 1])
    if cmd == "setup":
        setup()
    elif cmd == "set-webhook":
        set_webhook(rest[0])
    elif cmd == "serve":
        serve()
    elif cmd == "midday":
        text = run_midday(day, dry_run="--dry-run" in rest, send="--send" in rest)
        if text:
            print("\n" + text)
    elif cmd in ("daily", "weekly"):
        text = run_job(cmd, day, dry_run="--dry-run" in rest, send="--send" in rest)
        if text:
            print("\n" + text)
    elif cmd == "gateways":
        print(json.dumps(sorted(gateways()), indent=1))
    elif cmd == "voices":
        for v in (http_json("GET", gw("elevenlabs") + "/v1/voices") or {}).get("voices", []):
            print(v.get("voice_id"), v.get("name"), v.get("category"))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
