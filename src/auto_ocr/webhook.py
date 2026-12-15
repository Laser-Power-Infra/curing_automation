"""Receives WhatsApp messages from Evolution and reads every photo posted in our groups:
the curing group (WHATSAPP_GROUP_ID) and the hour meter groups (HOURS_GROUP_ID, UIC_GROUP_ID).

Run:       uv run python -m uvicorn auto_ocr.webhook:app --host 0.0.0.0 --port 6027
Register:  uv run python -m auto_ocr.webhook --register   (once: tells Evolution to call us)
Catch up:  uv run python -m auto_ocr.webhook --catch-up 2026-11-23 [--dry-run] [--group curing|hours|uic]
           (enters that day's group photos again; rows already in the sheet are left alone)
"""

import asyncio
import base64
import hmac
import json
import logging
import re
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request

from . import hours, read_photo, rules, sheet
from .config import setting

IST = timezone(timedelta(hours=5, minutes=30))
PHOTOS = Path("photos")  # every received photo, results.jsonl and auto_ocr.log
PORT = 6027
PHOTOS.mkdir(exist_ok=True)

# Every event is logged twice: to the console (docker logs) and to photos/auto_ocr.log (kept on disk).
log = logging.getLogger("auto_ocr")
if not log.handlers:
    line = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    line.converter = lambda *_: datetime.now(IST).timetuple()  # India time, whatever the server clock says
    for handler in (logging.StreamHandler(), RotatingFileHandler(PHOTOS / "auto_ocr.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")):
        handler.setFormatter(line)
        log.addHandler(handler)
    log.setLevel(logging.INFO)


def _evolution(method: str, path: str, **kwargs) -> httpx.Response:
    url = f"{setting('EVOLUTION_URL', 'http://127.0.0.1:6026').rstrip('/')}/{path}/{quote(setting('EVOLUTION_INSTANCE'), safe='')}"
    return httpx.request(method, url, headers={"apikey": setting("EVOLUTION_API_KEY")}, timeout=30, **kwargs)


def _groups() -> dict[str, str]:
    """WhatsApp group id -> which flow reads its photos."""
    found = {setting("WHATSAPP_GROUP_ID"): "curing", setting("HOURS_GROUP_ID"): "hours", setting("UIC_GROUP_ID"): "uic"}
    return {group: name for group, name in found.items() if group}


LABEL = {"curing": "CURING", "hours": "HOUR METER", "uic": "UIC FORKLIFT"}  # shown at the start of every log line


def _label(group: str | None) -> str:
    return LABEL.get(_groups().get(group), "OTHER")


def group_photo(event: object) -> dict | None:
    """The Evolution message data if this event is a photo posted in one of our groups, else None."""
    data = event.get("data") if isinstance(event, dict) else None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, dict) or event.get("event") != "messages.upsert":
        return None
    if key.get("remoteJid") not in _groups() or data.get("messageType") != "imageMessage":
        return None
    return data if key.get("id") and str(data.get("messageTimestamp", "")).isdigit() else None


def direct_text(event: object) -> bool:
    """A text someone sent to this WhatsApp one-to-one (not a group, not our own): may be an enquiry follow-up reply."""
    data = event.get("data") if isinstance(event, dict) else None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, dict) or event.get("event") != "messages.upsert" or key.get("fromMe"):
        return False
    message = data.get("message") or {}
    text = message.get("conversation") or (message.get("extendedTextMessage") or {}).get("text")
    return not str(key.get("remoteJid", "")).endswith("@g.us") and bool(str(text or "").strip())


def forward_reply(event: dict) -> None:
    """Send the message on to the armouring dashboard, which matches it to the enquiry it asked that phone about (user, 15-Dec-26)."""
    url, secret = setting("DASHBOARD_INBOUND_URL"), setting("DASHBOARD_JOB_SECRET")
    if not url or not secret:
        log.warning("[REPLY] not sent to the dashboard: DASHBOARD_INBOUND_URL / DASHBOARD_JOB_SECRET missing in .env")
        return
    try:
        reply = httpx.post(url, json=event, headers={"Authorization": f"Bearer {secret}"}, timeout=60)
        out = reply.json() if reply.headers.get("content-type", "").startswith("application/json") else {}
        log.info("[REPLY] sent to the dashboard: %s matched=%s docket=%s verdict=%s",
                 reply.status_code, out.get("matched"), out.get("docket"), out.get("verdict"))
    except Exception:  # a failed forward must leave a trace; the photo flow is not touched
        log.exception("[REPLY] FAILED to send to the dashboard")


def _messages(group: str, start: datetime, end: datetime) -> list[dict]:
    """Every message Evolution has stored for `group` between start and end (aware datetimes)."""
    where = {"key": {"remoteJid": group}, "messageTimestamp": {"gte": start.isoformat(), "lte": end.isoformat()}}
    records, page, pages = [], 1, 1
    while page <= pages:
        reply = _evolution("POST", "chat/findMessages", json={"where": where, "page": page, "offset": 100})
        reply.raise_for_status()
        found = reply.json()["messages"]
        records += found["records"]
        pages, page = found.get("pages") or 1, page + 1
    return records


def _log(record: dict) -> None:
    with open(PHOTOS / "results.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def handle(data: dict, dry_run: bool = False) -> None:
    """Save the photo, read it, enter it in the sheet, log it. Runs after the webhook has answered."""
    message_id = re.sub(r"\W", "", data["key"]["id"])  # goes into a file name
    flow = _label(data["key"]["remoteJid"])
    tag = f"[{flow}] {message_id}"
    taken_at = datetime.fromtimestamp(int(data["messageTimestamp"]), IST).replace(tzinfo=None)
    # participantAlt is the phone-number JID when WhatsApp addresses the sender by a hidden LID.
    sender = {"name": data.get("pushName"), "number": data["key"].get("participantAlt") or data["key"].get("participant")}
    step = "get the photo"
    try:
        image = (data.get("message") or {}).get("base64")
        if not image:  # the webhook was registered without base64: ask Evolution for the file
            log.info("%s: no image in the event, asking Evolution for it", tag)
            reply = _evolution("POST", "chat/getBase64FromMediaMessage", json={"message": {"key": data["key"]}})
            reply.raise_for_status()
            image = reply.json()["base64"]
        path = PHOTOS / f"{taken_at:%Y-%m-%d_%H%M%S}_{message_id}.jpeg"
        path.write_bytes(base64.b64decode(image))
        log.info("%s: photo saved as %s (%d bytes), sent %s by %s %s",
                 tag, path.name, path.stat().st_size, taken_at, sender["name"], sender["number"])

        tab = rules.HOURS_SHEETS.get(_groups().get(data["key"]["remoteJid"]))
        hour_meter = tab is not None
        if hour_meter:
            step = "find the text sent with the photo"
            sent = int(data["messageTimestamp"])
            time.sleep(max(0, sent + rules.TEXT_WINDOW - time.time()))  # a follow-up text may still be on its way
            nearby = _messages(data["key"]["remoteJid"], datetime.fromtimestamp(sent - rules.TEXT_WINDOW, IST),
                               datetime.fromtimestamp(sent + rules.TEXT_WINDOW, IST))
            text = hours.text_for(data, nearby)
            log.info("%s: text sent with the photo: %r", tag, text)

        step = "read the photo"
        result = hours.read(path, text, tab) if hour_meter else read_photo(path, taken_at)
        log.info("%s: read as %s, rows=%s, uncertain=%s%s", tag, result["kind"], json.dumps(result.get("rows", []), ensure_ascii=False),
                 result["uncertain"], f", error={result['error']}" if "error" in result else "")

        step = "enter it in the sheet"
        entry = hours.write(result, taken_at.date(), dry_run) if hour_meter else sheet.write(result, sender["number"], dry_run)
        for c in entry["sheet_changes"]:
            log.info("%s: %s %s row %d, %s = %s", tag, "would fill" if dry_run else "filled", c["sheet"], c["row"], c["column"], c["value"])
        if not entry["sheet_changes"]:
            log.info("%s: nothing to fill in the sheet", tag)
        for note in entry["notes"]:
            log.warning("%s: %s", tag, note)
        _log({"flow": flow, "sender": sender, "time": taken_at.isoformat(), **result, **entry})
    except Exception as e:  # a failed photo must leave a trace, not vanish
        log.exception("%s: FAILED to %s", tag, step)
        _log({"flow": flow, "sender": sender, "time": taken_at.isoformat(), "message_id": message_id, "error": f"{step}: {type(e).__name__}: {e}"})


# Evolution can deliver the same message twice; ids of saved photos survive a restart.
seen = {p.stem.rsplit("_", 1)[-1] for p in PHOTOS.glob("*.jpeg")}
REQUIRED = ("EVOLUTION_API_KEY", "EVOLUTION_INSTANCE", "WHATSAPP_GROUP_ID", "WEBHOOK_SECRET",
            "GOOGLE_SERVICE_ACCOUNT_EMAIL", "GOOGLE_PRIVATE_KEY")


def next_reminder(now: datetime) -> datetime:
    """The next whole hour that is a multiple of REMINDER_EVERY (12 am, 2 am, ...)."""
    every = rules.REMINDER_EVERY
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=every - now.hour % every)


async def remind() -> None:
    """Post the reminder in the curing group at every next_reminder time, until the receiver stops."""
    while True:
        now = datetime.now(IST)
        await asyncio.sleep((next_reminder(now) - now).total_seconds())
        try:
            reply = await asyncio.to_thread(_evolution, "POST", "message/sendText",
                                            json={"number": setting("WHATSAPP_GROUP_ID"), "text": rules.REMINDER_TEXT})
            reply.raise_for_status()
            log.info("[CURING] reminder sent: %r", rules.REMINDER_TEXT)
        except Exception:  # one failed send must not stop the later ones
            log.exception("[CURING] reminder FAILED to send")


@asynccontextmanager
async def lifespan(_: FastAPI):
    missing = [name for name in REQUIRED if not setting(name)] + (
        [] if setting("CLAUDE_API_KEY") or setting("ANTHROPIC_API_KEY") else ["CLAUDE_API_KEY"])
    log.info("receiver started: groups=%s, evolution=%s, %d photo(s) already handled",
             {LABEL[name]: group for group, name in _groups().items()},
             setting("EVOLUTION_URL", "http://127.0.0.1:6026"), len(seen))
    if missing:
        log.error("settings missing in .env: %s", ", ".join(missing))
    reminder = asyncio.create_task(remind())
    yield
    reminder.cancel()
    log.info("receiver stopped")


app = FastAPI(title="auto-ocr WhatsApp receiver", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "photos_handled": len(seen)}


@app.post("/whatsapp")
async def whatsapp(request: Request, tasks: BackgroundTasks, x_webhook_secret: str = Header("")) -> dict:
    secret = setting("WEBHOOK_SECRET")
    if not secret or not hmac.compare_digest(x_webhook_secret, secret):
        log.warning("call rejected: wrong or missing webhook secret (from %s)", request.client.host if request.client else "?")
        raise HTTPException(401, "bad webhook secret")
    event = await request.json()
    data = group_photo(event)
    if data is None and direct_text(event):
        tasks.add_task(forward_reply, event)
        return {"status": "forwarded"}
    if data is None:
        # Other chats are private: log only that something came, never who or what.
        inner = event.get("data") if isinstance(event, dict) and isinstance(event.get("data"), dict) else {}
        log.info("[%s] ignored: event=%s type=%s", _label((inner.get("key") or {}).get("remoteJid")),
                 event.get("event") if isinstance(event, dict) else "?", inner.get("messageType"))
        return {"status": "ignored"}
    message_id = re.sub(r"\W", "", data["key"]["id"])
    tag = f"[{_label(data['key']['remoteJid'])}] {message_id}"
    if message_id in seen:
        log.info("%s: duplicate delivery, skipped", tag)
        return {"status": "duplicate"}
    seen.add(message_id)
    log.info("%s: photo accepted", tag)
    tasks.add_task(handle, data)
    return {"status": "accepted"}


def register() -> None:
    """Tell Evolution to call this receiver on every new message, then show what it stored."""
    # host.docker.internal: Evolution runs in Docker, this receiver runs on the PC itself.
    url = setting("WEBHOOK_URL", f"http://host.docker.internal:{PORT}/whatsapp")
    webhook = {
        "enabled": True,
        "url": url,
        "headers": {"x-webhook-secret": setting("WEBHOOK_SECRET")},
        "byEvents": False,
        "base64": True,
        "events": ["MESSAGES_UPSERT"],
    }
    reply = _evolution("POST", "webhook/set", json={"webhook": webhook})
    print("set:", reply.status_code, "url:", url)
    found = _evolution("GET", "webhook/find").json()
    if isinstance(found, dict):
        found.pop("headers", None)  # holds the secret
    print("stored:", json.dumps(found, indent=2))


def catch_up(day: str, dry_run: bool, only: str | None = None) -> None:
    """Handle every photo Evolution has stored for our groups on `day` (YYYY-MM-DD, India time)."""
    start = datetime.fromisoformat(f"{day}T00:00:00+05:30")
    for group, name in _groups().items():
        if only and only != name:
            continue
        records = _messages(group, start, start + timedelta(days=1, seconds=-1))
        photos = sorted((r for r in records if r.get("messageType") == "imageMessage"), key=lambda r: int(r["messageTimestamp"]))
        print(f"{len(photos)} photo(s) on {day} in the {name} group")
        for record in photos:
            handle(record, dry_run)
            print((PHOTOS / "results.jsonl").read_text(encoding="utf-8").splitlines()[-1])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:] == ["--register"]:
        register()
    elif sys.argv[1:2] == ["--catch-up"] and len(sys.argv) > 2:
        group = sys.argv[sys.argv.index("--group") + 1] if "--group" in sys.argv else None
        catch_up(sys.argv[2], "--dry-run" in sys.argv, group)
    else:
        print(__doc__)


