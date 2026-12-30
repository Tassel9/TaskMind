"""Short-lived local converter. stdin is a file, stdout is UTF-8 text."""

from __future__ import annotations

import asyncio
import re
import sys
from collections.abc import Iterator
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile

_MAX_CHARS = 160_000
_TRUNCATED = "（已截断，完整内容请查阅原件。）"


def _pdf(data: bytes) -> Iterator[str]:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        return
    for number, page in enumerate(reader.pages, 1):
        if number > 100:
            yield _TRUNCATED
            break
        text = page.extract_text().strip()
        if text:
            yield f"第 {number} 页\n{text}"


def _office(data: bytes, suffix: str) -> Iterator[str]:
    parts = {
        ".docx": r"word/document\.xml",
        ".pptx": r"ppt/slides/slide\d+\.xml",
        ".xlsx": r"xl/worksheets/sheet\d+\.xml",
    }
    budget = 16 * 1024 * 1024
    with ZipFile(BytesIO(data)) as archive:

        def read(part: str) -> ElementTree.Element:
            nonlocal budget
            budget -= archive.getinfo(part).file_size
            if budget < 0:
                raise ValueError("oversized XML")
            xml = archive.read(part).decode("utf-8-sig")
            if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
                raise ValueError("invalid document XML")
            return ElementTree.fromstring(xml)

        names = archive.namelist()
        shared: list[str] = []
        if suffix == ".xlsx" and "xl/sharedStrings.xml" in names:
            shared = ["".join(item.itertext()) for item in read("xl/sharedStrings.xml")]
        parts_in_order = sorted(
            (name for name in names if re.fullmatch(parts[suffix], name)),
            key=lambda name: (len(name), name),
        )
        for name in parts_in_order:
            root = read(name)
            if suffix != ".xlsx":
                for paragraph in root.iterfind(".//{*}p"):
                    yield "".join(
                        node.text or "" for node in paragraph.iterfind(".//{*}t")
                    )
                continue
            for row in root.iterfind(".//{*}row"):
                cells = []
                for cell in row.iterfind("{*}c"):
                    value = cell.findtext("{*}v", "")
                    if cell.get("t") == "s":
                        value = shared[int(value)]
                    elif cell.get("t") == "inlineStr":
                        value = "".join(cell.itertext())
                    cells.append(f"{cell.get('r', '')}={value}")
                yield "\t".join(cells)


async def _image(data: bytes) -> str:
    from PIL import Image, ImageOps
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return ""
    with Image.open(
        BytesIO(data), formats=["PNG", "JPEG", "GIF", "WEBP", "BMP", "TIFF"]
    ) as image:
        if image.width * image.height > 24_000_000:
            return ""
        image.thumbnail((3200, 3200))
        rgba = ImageOps.exif_transpose(image).convert("RGBA")
        grayscale = Image.new("L", rgba.size, 255)
        grayscale.paste(rgba, mask=rgba.getchannel("A"))
        writer = DataWriter()
        writer.write_bytes(grayscale.tobytes())
        with SoftwareBitmap.create_copy_from_buffer(
            writer.detach_buffer(), BitmapPixelFormat.GRAY8, *grayscale.size
        ) as bitmap:
            result = await engine.recognize_async(bitmap)
            text = "\n".join(line.text for line in result.lines).strip()
            return f"图片文字识别结果（可能有误）\n{text}" if text else ""


def _extract(data: bytes, suffix: str) -> Iterator[str]:
    if suffix == ".pdf":
        yield from _pdf(data)
    elif suffix in {".docx", ".pptx", ".xlsx"}:
        yield from _office(data, suffix)
    else:
        yield asyncio.run(_image(data))


if __name__ == "__main__":
    remaining = _MAX_CHARS
    for block in _extract(sys.stdin.buffer.read(), sys.argv[1]):
        if not block.strip():
            continue
        if len(block) >= remaining:
            block = block[:remaining] + "\n" + _TRUNCATED
        sys.stdout.buffer.write((block + "\n").encode("utf-8", "replace"))
        remaining -= len(block) + 1
        if remaining <= 0:
            break
