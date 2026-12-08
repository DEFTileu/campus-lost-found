import asyncio
import re
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from PIL import Image, ImageOps

from ..config import Settings
from ..contracts import PhotoStore


class InvalidPhoto(ValueError):
    pass


def valid_photo_key(key: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{32}", key) is not None


class _PhotoStore:
    def __init__(self, directory: Path):
        self.directory = directory

    async def put(self, data: bytes) -> str:
        return await asyncio.to_thread(self._write, data)

    def _write(self, data: bytes) -> str:
        with BytesIO() as encoded:
            try:
                with Image.open(BytesIO(data)) as image:
                    ImageOps.exif_transpose(image, in_place=True)
                    image.thumbnail((1600, 1600))
                    with image.convert("RGB") as jpeg:
                        jpeg.info.clear()
                        jpeg.save(encoded, format="JPEG")
            except (OSError, Image.DecompressionBombError) as exc:
                raise InvalidPhoto("The photo could not be decoded.") from exc

            self.directory.mkdir(parents=True, exist_ok=True)
            key = uuid4().hex
            with NamedTemporaryFile(dir=self.directory, delete=False) as file:
                temp = Path(file.name)
                try:
                    file.write(encoded.getbuffer())
                    file.close()
                    temp.replace(self.directory / f"{key}.jpg")
                finally:
                    temp.unlink(missing_ok=True)
        return key

    async def get(self, key: str) -> bytes:
        if not valid_photo_key(key):
            raise ValueError("Invalid photo key.")
        return await asyncio.to_thread((self.directory / f"{key}.jpg").read_bytes)


def make_photo_store(settings: Settings) -> PhotoStore:
    return _PhotoStore(settings.photo_dir)
