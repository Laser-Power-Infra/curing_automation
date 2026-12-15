import pytest
from fastapi.testclient import TestClient

from auto_ocr import webhook

GROUP = "120363431318894759@g.us"
HOURS = "120363041942137931@g.us"
UIC = "120363045012663865@g.us"


def event(message_id="ABC123", group=GROUP, kind="imageMessage", name="messages.upsert"):
    return {
        "event": name,
        "data": {
            "key": {"remoteJid": group, "id": message_id},
            "messageType": kind,
            "messageTimestamp": 1795242263,
            "message": {"base64": "aGk="},
        },
    }


@pytest.fixture
def post(monkeypatch):
    handled = []
    monkeypatch.setenv("WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("WHATSAPP_GROUP_ID", GROUP)
    monkeypatch.setenv("HOURS_GROUP_ID", HOURS)
    monkeypatch.setenv("UIC_GROUP_ID", UIC)
    monkeypatch.setattr(webhook, "handle", lambda data: handled.append(data["key"]["id"]))
    monkeypatch.setattr(webhook, "seen", set())
    monkeypatch.setattr(webhook.log, "handlers", [])  # keep test events out of the real log file
    client = TestClient(webhook.app)

    def send(body, secret="s3cret"):
        reply = client.post("/whatsapp", json=body, headers={"x-webhook-secret": secret})
        return reply.status_code, reply.json().get("status"), handled

    return send


def test_only_a_photo_from_our_group_is_read_and_only_once(post):
    assert post(event(), secret="wrong")[0] == 401
    assert post(event(group="999@g.us"))[1] == "ignored"
    assert post(event(kind="conversation"))[1] == "ignored"
    assert post(event(name="messages.update"))[1] == "ignored"
    assert post({"junk": 1})[1] == "ignored"
    assert post(event())[1] == "accepted"
    assert post(event()) == (200, "duplicate", ["ABC123"])
    assert post(event("HOUR1", group=HOURS))[1] == "accepted"
    assert post(event("UIC1", group=UIC))[1] == "accepted"


def test_reminder_every_two_hours():
    from datetime import datetime
    at = lambda d, h, m: datetime(2026, 11, d, h, m, tzinfo=webhook.IST)
    assert webhook.next_reminder(at(28, 13, 40)) == at(28, 14, 0)
    assert webhook.next_reminder(at(28, 14, 0)) == at(28, 16, 0)
    assert webhook.next_reminder(at(28, 23, 10)) == at(29, 0, 0)


def test_a_one_to_one_text_goes_to_the_dashboard(post, monkeypatch):
    sent = []
    monkeypatch.setattr(webhook, "forward_reply", lambda e: sent.append(e["data"]["key"]["id"]))
    text = lambda jid, mine=False: {"event": "messages.upsert", "data": {"key": {"remoteJid": jid, "id": "T1", "fromMe": mine}, "message": {"conversation": "Quotation sent"}}}
    assert post(text("919830600932@s.whatsapp.net"))[1] == "forwarded"
    assert post(text(GROUP))[1] == "ignored"
    assert post(text("919830600932@s.whatsapp.net", mine=True))[1] == "ignored"
    assert post(event(kind="conversation"))[1] == "ignored"
    assert sent == ["T1"]
