"""Scenario 38 — a RingCentral Video meeting (no Google Meet link) joined by phone dial-in.

* the bot accepts an internal organizer's RingCentral Video invite only while phone dial-in is
  on; it dials the invite's number and keys the meeting ID, the participant-ID skip and the
  phone password (RingCentral Video templates), then follows the normal phone pipeline;
* with phone dial-in off the same invite is skipped (NO_CONFERENCE);
* the meeting ID and password never reach logs, job payloads or the database.
"""

from __future__ import annotations

from datetime import timedelta

from .support.flows import explain, invite
from .test_37_phone_ringcentral import _agent_finishes, _harness

MEETING_ID = "148302957"
PASSWORD = "60417283"
RCV_INVITE = f"""<p>Hi there, please join my meeting.</p>
<p>Join video meeting: <a href="https://v.ringcentral.com/join/{MEETING_ID}?pw=x">
https://v.ringcentral.com/join/{MEETING_ID}?pw=x</a></p>
<p>Meeting ID: {MEETING_ID[:3]} {MEETING_ID[3:6]} {MEETING_ID[6:]}<br>Password: {PASSWORD}</p>
<p>One tap to join audio only from a smartphone: +16504191505,,{MEETING_ID}# United States</p>
<p>Or dial: +1 (650) 419-1505 United States</p>"""


async def test_ringcentral_video_meeting_dialed_and_summarized(make_harness):
    h = await _harness(make_harness)
    ev = await invite(h, sync=False, with_meet=False, description=RCV_INVITE)
    await h.sync_calendar()
    assert h.state(ev) == "SCHEDULED", explain(h, ev)

    h.clock.set(ev.start + timedelta(minutes=2))
    await h.reconcile()
    dials = h.pub.dials()
    assert len(dials) == 1, explain(h, ev)
    msg = dials[0]
    assert msg["to"] == "+16504191505"
    assert msg["send_digits"] == f"wwwwwwww{MEETING_ID}#wwwwww#wwwwww{PASSWORD}#"
    assert h.state(ev) == "IN_PROGRESS"

    h.clock.set(ev.end + timedelta(minutes=1))
    await _agent_finishes(h, msg["call_id"])
    await h.advance(minutes=2)
    row = h.inst(ev)
    assert row["state"] == "PENDING_REVIEW", explain(h, ev)
    assert [r["source"] for r in h.db.transcripts(row["id"])] == ["PHONE_STT"]

    for secret in (MEETING_ID, PASSWORD):
        assert secret not in h.logs.dump(), "RingCentral Video entry secret in logs"
        assert secret not in h.db.all_text(), "RingCentral Video entry secret stored"


async def test_ringcentral_video_skipped_when_phone_dial_in_off(make_harness):
    h = await _harness(make_harness, phone_dialin_enabled=False)
    ev = await invite(h, with_meet=False, description=RCV_INVITE)
    row = h.inst(ev)
    assert row["state"] == "SKIPPED", explain(h, ev)
    assert row["skip_reason"] == "NO_CONFERENCE"
    assert h.pub.dials() == []
