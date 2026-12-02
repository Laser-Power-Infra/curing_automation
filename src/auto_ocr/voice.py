"""Reads WhatsApp notifications from the RabbitMQ queue "notifications" and sends each text to its
recipient as a WhatsApp voice note, always in the same voice. Runs as its own container
(voice-notifier in docker-compose.yml), independent of the photo receiver.

Run:  uv run python -m auto_ocr.voice
Message:  {"id": "<uuid4>", "version": 1, "notification_platform": "whatsapp",
           "recipient": {"to": "919830600932"}, "text": "Boiler Temp Log mein nayi entry aayi hai. ..."}
"""

import asyncio
import base64
import logging
import re
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

import aio_pika
import edge_tts
import httpx
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, field_validator

from .config import setting

VOICE = "hi-IN-SwaraNeural"  # Hindi, female; picked by ear on 2-Dec-26. Change the voice here only.
RATE = "+0%"  # speaking speed, e.g. "-10%" is slower
QUEUE = "notifications"  # already exists (quorum, x-delivery-limit 20): opened, never re-declared
RETRY_PAUSE = 5  # seconds before a failed message goes back to the queue
SETTINGS = ("RABBITMQ_URL", "EVOLUTION_URL", "EVOLUTION_API_KEY", "EVOLUTION_INSTANCE")

log = logging.getLogger("voice")


# The message format, the same as notification-service/notifier/envelope.py (WhatsApp part).
def _not_blank(v: str) -> str:
    if not v.strip():
        raise ValueError("text must not be blank")
    return v


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Recipient(_Strict):
    to: str

    @field_validator("to")
    @classmethod
    def _check_to(cls, v: str) -> str:
        if not re.fullmatch(r"\+?\d{8,15}|\d+@g\.us", v):
            raise ValueError("to must be a group id like 1203...@g.us or a phone number with country code, digits only")
        return v.removeprefix("+")


class Envelope(_Strict):
    id: UUID
    version: Literal[1]
    notification_platform: Literal["whatsapp"]
    recipient: Recipient
    text: Annotated[str, Field(min_length=1, max_length=65536), AfterValidator(_not_blank)]


async def speak(text: str) -> bytes:
    """The text as MP3 speech in VOICE."""
    audio = bytearray()
    async for chunk in edge_tts.Communicate(text, VOICE, rate=RATE).stream():
        if chunk["type"] == "audio":
            audio += chunk["data"]
    if not audio:
        raise RuntimeError("the voice service returned no audio")
    return bytes(audio)


async def send(http: httpx.AsyncClient, to: str, mp3: bytes) -> None:
    """Send the audio as a voice note (mic icon); Evolution converts it to WhatsApp's format."""
    url = f"{setting('EVOLUTION_URL').rstrip('/')}/message/sendWhatsAppAudio/{quote(setting('EVOLUTION_INSTANCE'), safe='')}"
    reply = await http.post(url, headers={"apikey": setting("EVOLUTION_API_KEY")},
                            json={"number": to, "audio": base64.b64encode(mp3).decode(), "encoding": True})
    reply.raise_for_status()


async def handle(message, http: httpx.AsyncClient) -> None:
    """One queue message: a bad one is dropped (acked), a failed send goes back to the queue."""
    try:
        note = Envelope.model_validate_json(message.body)
    except ValidationError as e:
        log.warning("dropped: not a valid WhatsApp notification: %s",
                    [f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()][:3])
        await message.ack()
        return
    try:
        await send(http, note.recipient.to, await speak(note.text))
    except Exception:
        log.exception("failed %s, back to the queue in %d s", note.id, RETRY_PAUSE)
        await asyncio.sleep(RETRY_PAUSE)
        await message.nack(requeue=True)  # the queue drops it after 20 deliveries
        return
    log.info("sent %s to %s", note.id, note.recipient.to)
    await message.ack()


async def main() -> None:
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)s %(message)s")
    missing = [name for name in SETTINGS if not setting(name)]
    if missing:
        raise SystemExit(f"settings missing in .env: {', '.join(missing)}")
    async with httpx.AsyncClient(timeout=60) as http:
        connection = await aio_pika.connect_robust(setting("RABBITMQ_URL"))
        async with connection:
            channel = await connection.channel()
            await channel.set_qos(prefetch_count=1)
            queue = await channel.get_queue(QUEUE)  # passive: fails if it doesn't exist, never changes it
            log.info("listening on %r, voice %s", QUEUE, VOICE)
            async with queue.iterator() as messages:
                async for message in messages:
                    await handle(message, http)


if __name__ == "__main__":
    asyncio.run(main())
