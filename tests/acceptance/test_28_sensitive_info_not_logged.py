"""Scenario 28 — sensitive information is excluded from logs.

A full run (including a transient Gmail failure and a Chat delivery) with every logger at
DEBUG. All log records (message, args, extras, exception text) and stdout/stderr are scanned.
Acceptance criteria — none of these appear anywhere in logs:
* transcript text, AI prompt/output text (summary content), e-mail bodies;
* OAuth access/refresh tokens, client secret, channel token, OIDC bearer tokens.
Also: audit rows never contain transcript text.
"""

from __future__ import annotations

import logging

from .support.doubles import CHANNEL_TOKEN, SIM_CLIENT_SECRET, SIM_REFRESH_TOKEN
from .support.flows import approve_and_deliver, explain, invite, to_summary
from .support.people import ATTENDEE_1, CHAT_SPACE, ORGANIZER

TRANSCRIPT_SECRET = "ZEBRA-TRANSCRIPT-7731 the patient Robin Example has a knee injury"


async def test_no_sensitive_data_in_logs(make_harness, capfd):
    h = await make_harness("PILOT", chat_space_allowlist=[CHAT_SPACE], log_level="DEBUG",
                           chat_opt_in=True)
    h.sim.chat_spaces[CHAT_SPACE] = [ORGANIZER]  # organizer-only policy: all members authorized
    logging.getLogger().setLevel(logging.DEBUG)
    ev = await invite(h, attendees=[ATTENDEE_1])
    lines = [(ORGANIZER, "Opening the synthetic review CANARY-LOGS."),
             (ATTENDEE_1, TRANSCRIPT_SECRET),
             (ATTENDEE_1, "I will send the exercise plan by Friday.")]
    await to_summary(h, ev, lines)
    h.sim.fault("gmail.messages.send", 500, times=1)
    await approve_and_deliver(h, ev)
    for _ in range(6):
        if h.state(ev) == "COMPLETED":
            break
        await h.advance(minutes=15)
    assert h.state(ev) == "COMPLETED", explain(h, ev)
    assert h.sim.sent_emails, "no e-mail sent — scan would be vacuous"
    body = h.sim.sent_emails[0].text
    assert "SUMMARY-MARKER" in body

    out, err = capfd.readouterr()
    haystack = h.logs.dump() + "\n" + out + "\n" + err
    assert len(h.logs.records) > 20, "suspiciously few log records captured"

    access_tokens = [t for t in h.sim.access_tokens]
    forbidden = {
        "transcript text": "ZEBRA-TRANSCRIPT-7731",
        "transcript PHI": "Robin Example",
        "transcript line": "exercise plan by Friday",
        "summary/AI output": "SUMMARY-MARKER",
        "refresh token": SIM_REFRESH_TOKEN,
        "client secret": SIM_CLIENT_SECRET,
        "channel token": CHANNEL_TOKEN,
        "oidc bearer": "sim-oidc-token",
    }
    for i, tok in enumerate(access_tokens):
        forbidden[f"access token #{i}"] = tok
    leaks = {k: v for k, v in forbidden.items() if v in haystack}
    assert not leaks, f"sensitive values found in logs: {sorted(leaks)}"
    # e-mail body fragments (beyond markers): any 40-char window of the plain-text body
    chunks = [body[i:i + 40] for i in range(0, max(len(body) - 40, 1), 40)
              if len(body[i:i + 40].strip()) == 40]
    leaked_body = [c for c in chunks if c in haystack]
    assert not leaked_body, f"e-mail body fragments logged: {leaked_body[:3]}"

    assert "ZEBRA-TRANSCRIPT" not in repr(h.db.audit()), "transcript text in audit rows"
