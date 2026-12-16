"""
2.1 photos (PR 5: photo_storage.py, photos.py, /api/photos*): R2 EU-only
config, image cleaning (1280 px, no EXIF/GPS/comments), upload limits, who can
open a photo, report → Telegram with Remove photo, attach/detach and the 24 h
purge, account deletion with a retry queue. A fake storage stands in for R2.
"""

import io
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from PIL import Image

from tests.test_friend_challenges import act, call, db, done, started, w  # noqa: F401 (fixtures)

import photo_storage
import photos
import server
import telegram_notifications

ACCOUNT = "0123456789abcdef0123456789abcdef"
GOOD_ENV = {"R2_ACCOUNT_ID": ACCOUNT, "R2_ACCESS_KEY_ID": "AKIDEXAMPLE", "R2_SECRET_ACCESS_KEY": "s3cr3t-example",
            "R2_BUCKET": "greenhabit-photos-dev", "R2_JURISDICTION": "eu"}


class FakeStorage:
    bucket = "greenhabit-photos-test"

    def __init__(self):
        self.objects = {}
        self.fail = False

    def put(self, key, data, content_type):
        if self.fail:
            raise ConnectionError("r2 down")
        self.objects[key] = (data, content_type)

    def delete(self, key):
        if self.fail:
            raise ConnectionError("r2 down")
        self.objects.pop(key, None)

    def presign_get(self, key, expires_in):
        return f"https://fake.eu.example/{key}?X-Amz-Expires={expires_in}"


@pytest.fixture
def store():
    fake = FakeStorage()
    photo_storage.set_storage(fake)
    return fake


def jpeg(size=(3000, 2000), exif=None, comment=None, color=(30, 160, 60)) -> bytes:
    out = io.BytesIO()
    kwargs = {"quality": 90}
    if exif is not None:
        kwargs["exif"] = exif
    if comment is not None:
        kwargs["comment"] = comment
    Image.new("RGB", size, color).save(out, "JPEG", **kwargs)
    return out.getvalue()


def gps_exif(orientation=None):
    exif = Image.Exif()
    exif[0x010F] = "PhoneMaker"                         # Make
    if orientation:
        exif[0x0112] = orientation
    exif[0x8825] = {1: "N", 2: (50.0, 5.0, 0.0), 3: "E", 4: (14.0, 25.0, 0.0)}   # GPS
    return exif


def upload(w, who="ana", data=None, content_type="image/jpeg"):
    return call(w, who, "post", "/photos", files={"photo": ("p.jpg", data or jpeg(), content_type)})


def completed_with_photo(w, a="ana", b="ben", confirm=True):
    fc_id = started(w, a, b)
    photo_id = upload(w, a).json()["photoId"]
    assert act(w, a, fc_id, "complete", json={"photoId": photo_id}).status_code == 200
    if confirm:
        assert act(w, b, fc_id, "confirm").status_code == 200
    return fc_id, photo_id


# ======================== CONFIG ========================

def test_config_builds_the_eu_endpoint():
    config, why = photo_storage.config_from_env(GOOD_ENV)
    assert why == ""
    assert config.endpoint == f"https://{ACCOUNT}.eu.r2.cloudflarestorage.com"
    assert "s3cr3t" not in repr(config) and "AKID" not in repr(config)


@pytest.mark.parametrize("change, reason", [
    ({"R2_BUCKET": ""}, "missing R2_BUCKET"),
    ({"R2_ACCESS_KEY_ID": "  ", "R2_SECRET_ACCESS_KEY": None}, "missing R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY"),
    ({"R2_JURISDICTION": ""}, "missing R2_JURISDICTION"),
    ({"R2_JURISDICTION": "fedramp"}, "R2_JURISDICTION must be 'eu'"),
    ({"R2_JURISDICTION": "EU"}, "R2_JURISDICTION must be 'eu'"),
    ({"R2_JURISDICTION": "default"}, "R2_JURISDICTION must be 'eu'"),
    ({"R2_ACCOUNT_ID": "evil.example.com/"}, "R2_ACCOUNT_ID is not a 32-character hex id"),
    ({"R2_BUCKET": "Bad_Bucket"}, "R2_BUCKET is not a valid bucket name"),
])
def test_anything_but_a_complete_eu_config_leaves_photos_off(change, reason):
    env = {k: v for k, v in {**GOOD_ENV, **change}.items() if v is not None}
    config, why = photo_storage.config_from_env(env)
    assert config is None and why == reason
    assert "s3cr3t" not in why and "AKID" not in why


def test_real_client_signs_links_for_the_eu_endpoint():
    """boto3 presigning is computed locally: no network."""
    config, _ = photo_storage.config_from_env(GOOD_ENV)
    url = urlparse(photo_storage.R2Storage(config).presign_get("photos/abc.jpg", 600))
    query = parse_qs(url.query)
    assert url.scheme == "https" and url.netloc == f"{ACCOUNT}.eu.r2.cloudflarestorage.com"
    assert url.path == "/greenhabit-photos-dev/photos/abc.jpg"
    assert query["X-Amz-Expires"] == ["600"]
    assert "/auto/s3/aws4_request" in query["X-Amz-Credential"][0]
    assert "s3cr3t-example" not in url.geturl()


def test_startup_line_names_the_bucket_never_a_key(monkeypatch):
    for name, value in GOOD_ENV.items():
        monkeypatch.setenv(name, value)
    photo_storage.reset()
    assert photo_storage.describe() == "R2: on (eu, greenhabit-photos-dev)"
    monkeypatch.setenv("R2_JURISDICTION", "us")
    photo_storage.reset()
    line = photo_storage.describe()
    assert line == "R2: off (R2_JURISDICTION must be 'eu')"
    assert "s3cr3t" not in line and "AKID" not in line


# ======================== IMAGE ========================

def test_photo_is_resized_turned_upright_and_stripped():
    data, width, height = photos.prepare(jpeg((3000, 2000), exif=gps_exif(orientation=6), comment=b"home address"))
    assert (width, height) == (853, 1280)                        # orientation 6: portrait
    img = Image.open(io.BytesIO(data))
    assert img.format == "JPEG" and img.size == (853, 1280)
    assert len(img.getexif()) == 0
    assert "exif" not in img.info and "comment" not in img.info and "xmp" not in img.info
    assert b"PhoneMaker" not in data and b"home address" not in data


def test_small_photo_keeps_its_size():
    _, width, height = photos.prepare(jpeg((800, 600)))
    assert (width, height) == (800, 600)


def test_only_real_jpegs_are_accepted():
    png = io.BytesIO()
    Image.new("RGB", (10, 10)).save(png, "PNG")
    with pytest.raises(photos.ChallengeError) as e:
        photos.prepare(png.getvalue())
    assert (e.value.status_code, e.value.code) == (415, "not_jpeg")
    with pytest.raises(photos.ChallengeError) as e:
        photos.prepare(b"\xff\xd8\xff" + b"garbage" * 100)
    assert (e.value.status_code, e.value.code) == (422, "bad_image")
    with pytest.raises(photos.ChallengeError) as e:
        photos.prepare(b"\xff\xd8\xff" + b"0" * photos.MAX_UPLOAD_BYTES)
    assert (e.value.status_code, e.value.code) == (413, "too_large")


def test_decompression_bombs_are_refused(monkeypatch):
    monkeypatch.setattr(photos, "MAX_PIXELS", 100 * 100)
    with pytest.raises(photos.ChallengeError) as e:
        photos.prepare(jpeg((200, 200)))
    assert e.value.code == "bad_image"


# ======================== UPLOAD ========================

def test_upload_stores_a_clean_jpeg_under_a_random_key(w, store):
    response = upload(w, data=jpeg(exif=gps_exif()))
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"photoId", "width", "height"} and body["width"] == 1280
    doc = w["db"].photos.find_one({"id": body["photoId"]})
    assert doc["ownerId"] == w["ana"] and doc["friendChallengeId"] is None and doc["unattachedSince"]
    assert w["ana"] not in doc["key"] and doc["key"] == f"photos/{body['photoId']}.jpg"
    data, content_type = store.objects[doc["key"]]
    assert content_type == "image/jpeg" and b"PhoneMaker" not in data and doc["bytes"] == len(data)


def test_upload_answers_503_when_photos_are_off(w):
    response = upload(w)
    assert response.status_code == 503 and response.json()["code"] == "photos_off"
    assert w["db"].photos.count_documents({}) == 0


class FakeClientError(Exception):
    """The shape of botocore's ClientError."""

    def __init__(self, code, status, message):
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message},
                         "ResponseMetadata": {"HTTPStatusCode": status}}


def test_failure_names_r2s_error_code_but_never_the_message():
    error = FakeClientError("InvalidAccessKeyId", 403, "The key AKIDEXAMPLE does not exist")
    assert photo_storage.failure(error) == "FakeClientError InvalidAccessKeyId (HTTP 403)"
    assert photo_storage.failure(FakeClientError("SignatureDoesNotMatch", 403, "x")).endswith(
        "SignatureDoesNotMatch (HTTP 403)")
    assert photo_storage.failure(ConnectionError("r2 down")) == "ConnectionError"
    odd = photo_storage.failure(FakeClientError("AKIDEXAMPLE s3cr3t-example", None, "x"))
    assert odd == "FakeClientError (unreadable code)" and "s3cr3t" not in odd


def test_failure_with_botocores_own_client_error():
    botocore = pytest.importorskip("botocore.exceptions")
    error = botocore.ClientError({"Error": {"Code": "AccessDenied", "Message": "AKIDEXAMPLE denied"},
                                  "ResponseMetadata": {"HTTPStatusCode": 403}}, "PutObject")
    assert photo_storage.failure(error) == "ClientError AccessDenied (HTTP 403)"


def test_upload_failure_logs_the_code_without_key_material(w, store, capsys):
    def put(key, data, content_type):
        raise FakeClientError("InvalidAccessKeyId", 403, "The key AKIDEXAMPLE does not exist")
    store.put = put
    assert upload(w).status_code == 502
    out = capsys.readouterr().out
    assert "R2 upload failed: FakeClientError InvalidAccessKeyId (HTTP 403)" in out
    assert "AKIDEXAMPLE" not in out


def test_upload_errors(w, store):
    assert upload(w, data=b"not an image").status_code == 415
    store.fail = True
    response = upload(w)
    assert response.status_code == 502 and response.json()["code"] == "storage_error"
    assert w["db"].photos.count_documents({}) == 0


def test_too_large_upload_is_413(w, store):
    response = upload(w, data=b"\xff\xd8\xff" + b"0" * (photos.MAX_UPLOAD_BYTES + 10))
    assert response.status_code == 413 and response.json()["code"] == "too_large"


def test_an_oversized_body_is_refused_before_it_is_parsed(w, store, monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("the body must not be processed")

    monkeypatch.setattr(photos, "prepare", never)
    response = upload(w, data=b"\xff\xd8\xff" + b"0" * (3 * 1024 * 1024))
    assert response.status_code == 413 and response.json()["code"] == "too_large"


def test_upload_needs_the_photo_field(w, store):
    response = call(w, "ana", "post", "/photos", files={"picture": ("p.jpg", jpeg(), "image/jpeg")})
    assert response.status_code == 422
    assert call(w, "ana", "post", "/photos", data={"photo": "text"}).status_code == 422


def test_daily_upload_limit(w, store, monkeypatch):
    monkeypatch.setattr(photos, "DAILY_UPLOADS", 2)
    assert upload(w).status_code == 201 and upload(w).status_code == 201
    response = upload(w)
    assert response.status_code == 429 and response.json()["code"] == "limit"


# ======================== VIEW ========================

def test_owner_and_partner_can_open_nobody_else(w, store):
    fc_id, photo_id = completed_with_photo(w, confirm=False)
    for who in ("ana", "ben"):
        response = call(w, who, "get", f"/photos/{photo_id}")
        assert response.status_code == 200, (who, response.text)
        assert response.json()["url"].endswith("X-Amz-Expires=600") and response.json()["expiresAt"].endswith("Z")
    for who in ("cem", "dan", "eve"):
        assert call(w, who, "get", f"/photos/{photo_id}").status_code == 404, who
    assert call(w, "ana", "get", "/photos/nope").status_code == 404


def test_photo_appears_in_the_friend_challenge_for_both(w, store):
    fc_id, photo_id = completed_with_photo(w)
    for who in ("ana", "ben"):
        items = call(w, who, "get", "/me/friend-challenges?status=completed").json()["items"]
        photo = items[0]["completion"]["photo"]
        assert photo["id"] == photo_id and photo["url"].startswith("https://") and photo["expiresAt"]


def test_an_unattached_photo_is_the_owners_only(w, store):
    started(w)
    photo_id = upload(w, "ana").json()["photoId"]
    assert call(w, "ana", "get", f"/photos/{photo_id}").status_code == 200
    assert call(w, "ben", "get", f"/photos/{photo_id}").status_code == 404


def test_a_block_hides_the_photo(w, store):
    fc_id, photo_id = completed_with_photo(w)
    assert call(w, "ben", "post", "/social/block", json={"blockedUserId": w["ana"]}).status_code == 200
    assert call(w, "ben", "get", f"/photos/{photo_id}").status_code == 404
    items = call(w, "ben", "get", "/me/friend-challenges?status=completed").json()["items"]
    assert all(i["completion"]["photo"] is None for i in items)
    assert call(w, "ana", "get", f"/photos/{photo_id}").status_code == 200          # still the owner's


def test_a_banned_owners_photo_is_hidden(w, store):
    fc_id, photo_id = completed_with_photo(w)
    w["db"].users.update_one({"userId": w["ana"]}, {"$set": {"isBanned": True}})
    assert call(w, "ben", "get", f"/photos/{photo_id}").status_code == 404


def test_view_answers_503_when_photos_are_off(w, store):
    fc_id, photo_id = completed_with_photo(w)
    photo_storage.set_storage(None)
    assert call(w, "ben", "get", f"/photos/{photo_id}").json()["code"] == "photos_off"
    items = call(w, "ben", "get", "/me/friend-challenges?status=completed").json()["items"]
    assert items[0]["completion"]["photo"] == {"id": photo_id, "url": None, "expiresAt": None}


# ======================== ATTACH / DETACH / PURGE ========================

def test_a_photo_belongs_to_one_attempt(w, store):
    fc_id, photo_id = completed_with_photo(w)
    other = started(w, "ana", "dan")
    response = act(w, "ana", other, "complete", json={"photoId": photo_id})
    assert response.status_code == 422
    assert w["db"].photos.find_one({"id": photo_id})["friendChallengeId"] == fc_id


@pytest.mark.parametrize("how", ["reject", "cancel", "expire"])
def test_a_photo_whose_completion_is_gone_is_detached_and_purged(w, store, how):
    fc_id, photo_id = completed_with_photo(w, confirm=False)
    if how == "reject":
        assert act(w, "ben", fc_id, "reject-completion").status_code == 200
    elif how == "cancel":
        assert act(w, "ben", fc_id, "cancel").status_code == 200
    else:
        w["db"].friend_challenges.update_one({"id": fc_id}, {"$set": {
            "completion.confirmExpiresAt": datetime.utcnow() - timedelta(seconds=1)}})
        assert call(w, "ana", "get", "/me/friend-challenges").status_code == 200
    doc = w["db"].photos.find_one({"id": photo_id})
    assert doc["friendChallengeId"] is None and doc["unattachedSince"]
    assert call(w, "ben", "get", f"/photos/{photo_id}").status_code == 404
    assert photos.housekeeping(w["db"])["removed"] == 0                       # not yet 24 h
    assert photos.housekeeping(w["db"], datetime.utcnow() + timedelta(hours=25))["removed"] == 1
    assert w["db"].photos.count_documents({}) == 0 and store.objects == {}


def test_a_rejected_photo_can_be_sent_again(w, store):
    fc_id, photo_id = completed_with_photo(w, confirm=False)
    assert act(w, "ben", fc_id, "reject-completion").status_code == 200
    assert act(w, "ana", fc_id, "complete", json={"photoId": photo_id}).status_code == 200
    doc = w["db"].photos.find_one({"id": photo_id})
    assert doc["friendChallengeId"] == fc_id and doc["unattachedSince"] is None


def test_attached_photos_are_never_purged(w, store):
    completed_with_photo(w)
    assert photos.housekeeping(w["db"], datetime.utcnow() + timedelta(days=30))["removed"] == 0
    assert len(store.objects) == 1


def test_upload_runs_the_purge(w, store):
    old = upload(w).json()["photoId"]
    w["db"].photos.update_one({"id": old}, {"$set": {"unattachedSince": datetime.utcnow() - timedelta(hours=25)}})
    upload(w)
    assert w["db"].photos.find_one({"id": old}) is None and len(store.objects) == 1


# ======================== REPORT ========================

@pytest.fixture
def telegram(monkeypatch):
    sent = []

    async def record(*args):
        sent.append(args)
        return {"success": True}

    monkeypatch.setattr(telegram_notifications, "send_photo_report_notification", record)
    return sent


def test_partner_reports_a_photo(w, store, telegram):
    fc_id, photo_id = completed_with_photo(w)
    response = call(w, "ben", "post", f"/photos/{photo_id}/report", json={"reason": "inappropriate_content"})
    assert response.status_code == 200, response.text
    report = w["db"].reports.find_one({"contentType": "photo"})
    assert report["reporterId"] == w["ben"] and report["reportedUserId"] == w["ana"]
    assert report["photoId"] == photo_id and report["friendChallengeId"] == fc_id and report["status"] == "pending"
    report_id, reporter, owner, sent_photo, reason, url = telegram[0]
    assert (reporter, owner, sent_photo, reason) == (w["ben"], w["ana"], photo_id, "inappropriate_content")
    assert report_id == str(report["_id"]) and url.endswith(f"X-Amz-Expires={24 * 3600}")
    # The reporter stops seeing it; the owner still does.
    assert call(w, "ben", "get", f"/photos/{photo_id}").status_code == 404
    items = call(w, "ben", "get", "/me/friend-challenges?status=completed").json()["items"]
    assert items[0]["completion"]["photo"] is None
    assert call(w, "ana", "get", f"/photos/{photo_id}").status_code == 200


def test_reporting_again_sends_nothing_new(w, store, telegram):
    fc_id, photo_id = completed_with_photo(w)
    first = call(w, "ben", "post", f"/photos/{photo_id}/report", json={"reason": "spam"})
    second = call(w, "ben", "post", f"/photos/{photo_id}/report", json={"reason": "spam"})
    assert first.status_code == 200 and second.status_code == 404           # already hidden for ben
    assert len(telegram) == 1 and w["db"].reports.count_documents({}) == 1


def test_report_rules(w, store, telegram):
    fc_id, photo_id = completed_with_photo(w)
    assert call(w, "ana", "post", f"/photos/{photo_id}/report", json={"reason": "spam"}).status_code == 400
    assert call(w, "cem", "post", f"/photos/{photo_id}/report", json={"reason": "spam"}).status_code == 404
    assert call(w, "ben", "post", f"/photos/{photo_id}/report", json={"reason": "*bold* [x](y)"}).status_code == 422
    assert call(w, "ben", "post", f"/photos/{photo_id}/report", json={}).status_code == 422
    assert telegram == []


def test_report_message_has_view_remove_and_ban(monkeypatch):
    sent = {}

    async def capture(message, buttons):
        sent.update(message=message, buttons=buttons)
        return {"success": True}

    monkeypatch.setattr(telegram_notifications, "send_message_with_buttons", capture)
    import asyncio
    asyncio.run(telegram_notifications.send_photo_report_notification(
        "r1", "rep", "own", "abc123", "spam", "https://fake.eu.example/photos/abc123.jpg"))
    flat = [b for row in sent["buttons"] for b in row]
    assert {"text": "🖼 View photo", "url": "https://fake.eu.example/photos/abc123.jpg"} in flat
    assert {"text": "🗑 Remove photo", "callback_data": "rmphoto_abc123"} in flat
    assert {"text": "🚫 Ban User", "callback_data": "ban_own"} in flat
    assert all(len(b.get("callback_data", "").encode()) <= 64 for b in flat)
    assert "abc123" in sent["message"] and "own" in sent["message"]


def test_every_telegram_message_has_link_previews_off(monkeypatch):
    """Telegram never fetches or caches a linked page or a reported photo."""
    import asyncio
    sent = []

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"result": {"message_id": 1}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            sent.append((url.rsplit("/", 1)[-1], json))
            return FakeResponse()

    monkeypatch.setattr(telegram_notifications, "TELEGRAM_TOKEN", "test-token")
    monkeypatch.setattr(telegram_notifications, "TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(telegram_notifications.httpx, "AsyncClient", FakeClient)
    asyncio.run(telegram_notifications.send_telegram_message("plain"))
    asyncio.run(telegram_notifications.send_photo_report_notification(
        "r1", "rep", "own", "abc123", "spam", "https://fake.eu.example/photos/abc123.jpg"))
    asyncio.run(telegram_notifications.send_ugc_report_notification("rep", "own", "profile", "spam", "r2"))
    asyncio.run(telegram_notifications.edit_message_text("1", 5, "done", buttons=[]))
    assert [method for method, _ in sent] == ["sendMessage", "sendMessage", "sendMessage", "editMessageText"]
    assert all(payload["link_preview_options"] == {"is_disabled": True} for _, payload in sent)


# ======================== MODERATION (Telegram Remove photo) ========================

SECRET = "s3cret-token_ABC"
ADMIN = "424242"


def test_remove_photo_button(w, store, monkeypatch):
    fc_id, photo_id = completed_with_photo(w)
    monkeypatch.setattr(server, "TELEGRAM_CHAT_ID", ADMIN)
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", SECRET)

    async def noop(*args, **kwargs):
        return {"ok": True}

    monkeypatch.setattr(telegram_notifications, "answer_callback_query", noop)
    monkeypatch.setattr(telegram_notifications, "edit_message_text", noop)
    update = {"callback_query": {"id": "cb1", "from": {"id": int(ADMIN)}, "data": f"rmphoto_{photo_id}",
                                 "message": {"message_id": 1, "chat": {"id": int(ADMIN)}}}}
    headers = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
    response = w["client"].post("/api/telegram/webhook", json=update, headers=headers)
    assert response.json() == {"ok": True, "action": "photo_removed"}
    assert w["db"].photos.count_documents({}) == 0 and store.objects == {}
    assert w["db"].friend_challenges.find_one({"id": fc_id})["completion"]["photoId"] is None
    assert call(w, "ben", "get", f"/photos/{photo_id}").status_code == 404
    again = w["client"].post("/api/telegram/webhook", json=update, headers=headers)
    assert again.json()["action"] == "photo_not_found"
    # Without the secret nothing happens.
    assert w["client"].post("/api/telegram/webhook", json=update).status_code == 403


# ======================== ACCOUNT DELETION ========================

def test_account_deletion_deletes_the_photos(w, store):
    fc_id, photo_id = completed_with_photo(w)
    loose = upload(w, "ana").json()["photoId"]
    dans = completed_with_photo(w, "dan", "ana")[1]          # dan's photo stays
    assert photos.delete_user(w["db"], w["ana"]) == 2
    assert w["db"].photos.find_one({"id": photo_id}) is None and w["db"].photos.find_one({"id": loose}) is None
    assert list(store.objects) == [f"photos/{dans}.jpg"]
    assert w["db"].friend_challenges.find_one({"id": fc_id})["completion"]["photoId"] is None


def test_full_account_deletion_includes_photos(w, store, monkeypatch):
    completed_with_photo(w)
    monkeypatch.setattr(server, "get_db", lambda: w["db"])
    server._perform_full_deletion(w["ana"])
    assert w["db"].photos.count_documents({}) == 0 and store.objects == {}


def test_failed_r2_deletes_are_queued_and_retried(w, store):
    fc_id, photo_id = completed_with_photo(w)
    store.fail = True
    assert photos.delete_user(w["db"], w["ana"]) == 1
    assert w["db"].photos.count_documents({}) == 0
    assert w["db"].photo_purge.count_documents({"key": f"photos/{photo_id}.jpg"}) == 1
    assert photos.housekeeping(w["db"])["retried"] == 0                       # still down
    store.fail = False
    assert photos.housekeeping(w["db"])["retried"] == 1
    assert w["db"].photo_purge.count_documents({}) == 0 and store.objects == {}


def test_deletion_while_photos_are_off_is_queued(w, store):
    completed_with_photo(w)
    photo_storage.set_storage(None)
    photos.delete_user(w["db"], w["ana"])
    assert w["db"].photo_purge.count_documents({}) == 1
    photo_storage.set_storage(store)
    assert photos.housekeeping(w["db"])["retried"] == 1 and store.objects == {}
