import asyncio
import json

import pytest
from pydantic import ValidationError

from auto_ocr import voice

NOTE = {"id": "3f1c9a52-8d1e-4b7a-9c3e-2a6f0b1d4e77", "version": 1, "notification_platform": "whatsapp",
        "recipient": {"to": "+919830600932"}, "text": "Boiler Temp Log mein nayi entry aayi hai."}


class Message:
    def __init__(self, body: dict):
        self.body = json.dumps(body).encode()
        self.headers = {}
        self.result = None

    async def ack(self):
        self.result = "ack"

    async def nack(self, requeue: bool):
        self.result = f"nack requeue={requeue}"


def test_envelope():
    assert voice.Envelope.model_validate(NOTE).recipient.to == "919830600932"
    assert voice.Envelope.model_validate({**NOTE, "recipient": {"to": "120363431318894759@g.us"}})
    for bad in ({**NOTE, "type": "voice"}, {**NOTE, "recipient": {"to": "98306"}}, {**NOTE, "text": "  "},
                {**NOTE, "notification_platform": "telegram"}):
        with pytest.raises(ValidationError):
            voice.Envelope.model_validate(bad)


@pytest.fixture
def sent(monkeypatch):
    calls = []

    async def speak(text):
        return b"mp3:" + text.encode()

    async def send(http, to, mp3):
        calls.append((to, mp3))
        return "WA-ID"

    monkeypatch.setattr(voice, "speak", speak)
    monkeypatch.setattr(voice, "send", send)
    monkeypatch.setattr(voice, "RETRY_PAUSE", 0)
    return calls


def test_good_message_is_spoken_sent_and_acked(sent, caplog):
    m = Message(NOTE)
    with caplog.at_level("INFO", logger="voice"):
        asyncio.run(voice.handle(m, None))
    assert m.result == "ack" and sent == [("919830600932", b"mp3:Boiler Temp Log mein nayi entry aayi hai.")]
    assert "received 3f1c9a52" in caplog.text and "WhatsApp id WA-ID" in caplog.text


def test_bad_message_is_dropped(sent):
    m = Message({**NOTE, "extra": 1})
    asyncio.run(voice.handle(m, None))
    assert m.result == "ack" and sent == []


def test_failed_send_goes_back_to_the_queue(sent, monkeypatch):
    async def broken(http, to, mp3):
        raise RuntimeError("Evolution down")

    monkeypatch.setattr(voice, "send", broken)
    m = Message(NOTE)
    asyncio.run(voice.handle(m, None))
    assert m.result == "nack requeue=True"
