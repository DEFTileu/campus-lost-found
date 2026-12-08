import hmac
import json
from io import BytesIO
from time import time
from urllib.parse import urlencode

import pytest
from PIL import Image

from lostfound.config import Settings
from lostfound.core.auth import verify_init_data
from lostfound.core.photos import InvalidPhoto, make_photo_store
from lostfound.domain import Actor

BOT_TOKEN = "12345:campus-test"


def init_data(tg_id=10, *, issued=None, username="student", language_code="kk"):
    values = {
        "auth_date": str(int(time()) if issued is None else issued),
        "query_id": "fixed-query",
        "signature": "included-in-bot-hmac",
        "user": json.dumps({"id": tg_id, "username": username, "language_code": language_code}),
    }
    message = "\n".join(f"{k}={v}" for k, v in sorted(values.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), "sha256").digest()
    return urlencode({**values, "hash": hmac.new(secret, message.encode(), "sha256").hexdigest()})


def test_verify_valid_and_tampered_init_data():
    signed = init_data()
    assert verify_init_data(signed, BOT_TOKEN) == Actor(
        tg_id=10, username="student", language_code="kk",
    )
    with pytest.raises(ValueError, match="signature"):
        verify_init_data(signed.replace("student", "somebody"), BOT_TOKEN)
    with pytest.raises(ValueError, match="signature"):
        verify_init_data(signed, "12345:different")
    with pytest.raises(ValueError, match="Malformed"):
        verify_init_data(signed + "&user=%7B%7D", BOT_TOKEN)


@pytest.mark.parametrize("offset", [-86_401, 120])
def test_verify_rejects_auth_dates_outside_window(offset):
    with pytest.raises(ValueError, match="24-hour"):
        verify_init_data(init_data(issued=int(time()) + offset), BOT_TOKEN)


async def test_photo_store_rotates_and_strips_exif(tmp_path):
    store = make_photo_store(Settings(photo_dir=tmp_path))
    with BytesIO() as source, Image.new("RGB", (2000, 1000), "blue") as image:
        exif = image.getexif()
        exif[274] = 6
        exif[315] = "Private photographer name"
        image.save(source, format="JPEG", exif=exif, comment=b"private comment")
        key = await store.put(source.getvalue())
    assert len(key) == 32
    assert int(key, 16) >= 0
    data = await store.get(key)
    assert list(tmp_path.iterdir()) == [tmp_path / f"{key}.jpg"]
    with Image.open(BytesIO(data)) as image:
        assert image.format == "JPEG"
        assert image.size == (800, 1600)
        assert not image.getexif()
        assert "comment" not in image.info
    for invalid in ("../../private", "/tmp/photo.jpg", f"{key}.jpg", "g" * 32):
        with pytest.raises(ValueError, match="Invalid photo key"):
            await store.get(invalid)
    with pytest.raises(FileNotFoundError):
        await store.get("0" * 32)


async def test_photo_store_rejects_invalid_bytes_without_writing(tmp_path):
    store = make_photo_store(Settings(photo_dir=tmp_path))
    with pytest.raises(InvalidPhoto, match="decoded"):
        await store.put(b"invalid image")
    assert list(tmp_path.iterdir()) == []
