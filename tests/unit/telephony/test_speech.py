"""Speech-to-Text batch adapter: request bodies, operation parsing, diarized segments."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from app.core.exceptions import TranscriptUnavailable
from app.integrations.google_common.client import GoogleApiClient
from app.integrations.telephony.mock import synthetic_stt_result
from app.integrations.telephony.speech import (
    GoogleSpeechTranscriber,
    parse_gs_uri,
    segments_from_result,
    speech_host,
)

BUCKET = "orca-ai-test-transcripts"
OP = "projects/orca-ai-test/locations/us/operations/123abc"
STT = "https://us-speech.googleapis.com/v2"


class _Token:
    async def get_access_token(self) -> str:
        return "synthetic-access-token"


def _speech(http: httpx.AsyncClient, **kw: object) -> GoogleSpeechTranscriber:
    api = GoogleApiClient(http, _Token(), max_retries=0)
    return GoogleSpeechTranscriber(api, project="orca-ai-test", location="us", model="chirp_3",
                                   language_codes=["en-US"], bucket=BUCKET, **kw)  # type: ignore[arg-type]


@respx.mock
async def test_submit_uploads_audio_and_starts_diarized_batch_job():
    upload = respx.post(f"https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o").mock(
        return_value=httpx.Response(200, json={"name": "x"}))
    batch = respx.post(
        f"{STT}/projects/orca-ai-test/locations/us/recognizers/_:batchRecognize").mock(
        return_value=httpx.Response(200, json={"name": OP}))
    async with httpx.AsyncClient() as http:
        job = await _speech(http).submit(object_name="iid/RE1.mp3", audio=b"ID3",
                                         content_type="audio/mpeg")
    assert job.operation_name == OP
    assert job.audio_uri == f"gs://{BUCKET}/audio/iid/RE1.mp3"
    up = upload.calls.last.request
    assert up.url.params["uploadType"] == "media"
    assert up.url.params["name"] == "audio/iid/RE1.mp3"
    assert up.content == b"ID3"
    assert up.headers["Content-Type"] == "audio/mpeg"
    body = json.loads(batch.calls.last.request.content)
    assert body["files"] == [{"uri": job.audio_uri}]
    assert body["config"]["model"] == "chirp_3"
    assert body["config"]["features"]["diarizationConfig"] == {"minSpeakerCount": 1,
                                                                "maxSpeakerCount": 10}
    assert body["recognitionOutputConfig"]["gcsOutputConfig"]["uri"] == (
        f"gs://{BUCKET}/stt/iid/RE1.mp3/")


async def test_object_names_and_foreign_buckets_rejected():
    async with httpx.AsyncClient() as http:
        s = _speech(http)
        with pytest.raises(ValueError, match="invalid object name"):
            await s.submit(object_name="../escape", audio=b"", content_type="audio/mpeg")
        with pytest.raises(ValueError, match="outside"):
            await s.delete("gs://someone-elses-bucket/stt/x.json")
        with pytest.raises(ValueError, match="outside"):
            await s.load_segments("gs://someone-elses-bucket/x.json", started_at=None)


@respx.mock
@pytest.mark.parametrize(("payload", "done", "uri", "error"), [
    ({"name": OP}, False, None, None),
    ({"name": OP, "done": True, "response": {"results": {
        "gs://b/a.mp3": {"cloudStorageResult": {"uri": f"gs://{BUCKET}/stt/r.json"}}}}},
     True, f"gs://{BUCKET}/stt/r.json", None),
    ({"name": OP, "done": True, "response": {"results": {
        "gs://b/a.mp3": {"uri": f"gs://{BUCKET}/stt/legacy.json"}}}},
     True, f"gs://{BUCKET}/stt/legacy.json", None),
    ({"name": OP, "done": True, "error": {"code": 3, "message": "bad audio"}},
     True, None, "operation_error_3"),
    ({"name": OP, "done": True, "response": {"results": {
        "gs://b/a.mp3": {"error": {"code": 7, "message": "denied"}}}}},
     True, None, "file_error_7"),
])
async def test_poll_parses_operation_states(payload, done, uri, error):
    respx.get(f"{STT}/{OP}").mock(return_value=httpx.Response(200, json=payload))
    async with httpx.AsyncClient() as http:
        status = await _speech(http).poll(OP)
    assert (status.done, status.result_uri, status.error) == (done, uri, error)


@respx.mock
async def test_load_segments_and_missing_result():
    name = "stt%2Fr.json"
    respx.get(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{name}").mock(
        return_value=httpx.Response(200, json=synthetic_stt_result()))
    respx.get(f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/stt%2Fgone.json").mock(
        return_value=httpx.Response(404, json={}))
    async with httpx.AsyncClient() as http:
        s = _speech(http)
        segs = await s.load_segments(f"gs://{BUCKET}/stt/r.json", started_at=None)
        assert segs[0].speaker == "Speaker 1"
        with pytest.raises(TranscriptUnavailable):
            await s.load_segments(f"gs://{BUCKET}/stt/gone.json", started_at=None)


def test_segments_group_consecutive_words_by_speaker_with_offsets():
    start = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)
    data = {"results": [
        {"alternatives": [{"transcript": "hello there general update", "words": [
            {"word": "hello", "startOffset": "1.0s", "endOffset": "1.4s", "speakerLabel": "1"},
            {"word": "there", "startOffset": "1.5s", "endOffset": "1.9s", "speakerLabel": "1"},
            {"word": "general", "startOffset": {"seconds": "3", "nanos": 500000000},
             "endOffset": "4s", "speakerLabel": "2"},
            {"word": "update.", "startOffset": "4.1s", "endOffset": "4.6s",
             "speakerLabel": "2"}]}]},
        {"alternatives": [{"transcript": "no diarization here"}], "resultEndOffset": "9s"},
        {"alternatives": []},
        "garbage",
    ]}
    segs = segments_from_result(data, started_at=start)
    assert [(s.ref, s.speaker, s.text) for s in segs] == [
        ("T0001", "Speaker 1", "hello there"),
        ("T0002", "Speaker 2", "general update."),
        ("T0003", None, "no diarization here")]
    assert segs[0].start_time == start + timedelta(seconds=1)
    assert segs[1].start_time == start + timedelta(seconds=3.5)
    assert segs[1].end_time == start + timedelta(seconds=4.6)
    assert segs[2].start_time is None


def test_long_monologue_split_and_helpers():
    words = [{"word": f"w{i}", "speakerLabel": "1"} for i in range(250)]
    segs = segments_from_result({"results": [{"alternatives": [{"words": words}]}]},
                                started_at=None)
    assert len(segs) == 3
    assert all(s.speaker == "Speaker 1" for s in segs)
    assert parse_gs_uri("gs://my-bucket/a/b.json") == ("my-bucket", "a/b.json")
    with pytest.raises(ValueError):
        parse_gs_uri("https://storage.googleapis.com/x")
    assert speech_host("global") == "https://speech.googleapis.com"
    assert speech_host("eu") == "https://eu-speech.googleapis.com"
