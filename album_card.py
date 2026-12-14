"""Shared album queries and byte-backed message cards."""

from __future__ import annotations

import asyncio
import io
import random
from statistics import median

from astrbot.api import logger
from astrbot.api.event import MessageChain
import astrbot.api.message_components as Comp
from PIL import Image, ImageOps


async def fetch_album_detail(plugin, album_id: str):
    option = plugin._build_option(plugin.data_dir / "query-cache")
    async with option.new_jm_async_client(max_clients=3) as client:
        return await client.get_album_detail(album_id)


async def fetch_album_cover(plugin, album_id: str, cache_dir=None) -> bytes:
    import jmcomic

    option = plugin._build_option(cache_dir or plugin.data_dir / "query-cache")
    async with option.new_jm_async_client(max_clients=1) as client:
        url = jmcomic.JmcomicText.get_album_cover_url(album_id)
        response = await client.get_jm_image(url)
        return bytes(response.content)


def validate_cover(content: bytes):
    if not content or len(content) > 10 * 1024 * 1024:
        raise ValueError("封面为空或超过 10 MB")
    with Image.open(io.BytesIO(content)) as image:
        image.verify()


def preview_chapter(album) -> str:
    chapters = [
        str(episode[0])
        for episode in getattr(album, "episode_list", None) or ()
        if isinstance(episode, (tuple, list))
        and episode
        and str(episode[0]).isascii()
        and str(episode[0]).isdigit()
    ]
    return random.choice(chapters) if chapters else ""


async def _fetch_pages(plugin, chapter_id: str):
    option = plugin._build_option(plugin.data_dir / "query-cache")
    async with option.new_jm_async_client(max_clients=3) as client:
        photo = await client.get_photo_detail(chapter_id, fetch_album=False)
        # Avoid the usual cover and end credits when there are enough pages.
        count = len(photo)
        pool = range(1, count - 1) if count >= 5 else range(1, count)
        indices = sorted(random.sample(pool, min(3, len(pool))))

        async def fetch(index):
            try:
                page = photo.create_image_detail(index)
                async with plugin.preview_slots:
                    response = await asyncio.wait_for(
                        client.get_jm_image(page.download_url), timeout=12
                    )
                if len(response.content) > 10 * 1024 * 1024:
                    raise ValueError("内页超过 10 MB")
                return page, response.content
            except Exception as exc:
                logger.warning(
                    f"JMComic 章节 {chapter_id} 第 {index + 1} 页获取失败: {exc}"
                )
                return None

        return await asyncio.gather(*(fetch(index) for index in indices))


def _thumbnail(content: bytes, page=None) -> Image.Image:
    with Image.open(io.BytesIO(content)) as source:
        if source.width * source.height > 16_000_000:
            raise ValueError("预览图片像素过多")
        if page is not None and not page.is_gif:
            from jmcomic import JmImageTool

            strips = JmImageTool.get_num_by_detail(page)
            if strips:
                # Pillow infers the output format from the stream's filename.
                with io.BytesIO() as decoded:
                    decoded.name = "preview.bmp"
                    JmImageTool.decode_and_save(strips, source, decoded)
                    with Image.open(decoded) as image:
                        return ImageOps.contain(
                            image, (720, 1200), Image.Resampling.LANCZOS
                        )
        return ImageOps.contain(
            source.convert("RGB"), (720, 1200), Image.Resampling.LANCZOS
        )


def _render_preview(cover: bytes, pages) -> bytes:
    tiles = [_thumbnail(cover)]
    for result in pages:
        if result is None:
            continue
        page, content = result
        try:
            tiles.append(_thumbnail(content, page))
        except Exception as exc:
            logger.warning(f"JMComic 内页解码失败: {exc}")
    if len(tiles) == 1:
        return cover

    columns = 2 if len(tiles) == 4 else len(tiles)
    rows = len(tiles) // columns
    width, gap = 720, 10
    height = round(width * median(tile.height / tile.width for tile in tiles))
    height = max(480, min(height, 1200))
    canvas = Image.new(
        "RGB", (columns * (width + gap) + gap, rows * (height + gap) + gap), "#f5f4f0"
    )
    for index, tile in enumerate(tiles):
        tile.thumbnail((width, height), Image.Resampling.LANCZOS)
        x = gap + index % columns * (width + gap) + (width - tile.width) // 2
        y = gap + index // columns * (height + gap) + (height - tile.height) // 2
        canvas.paste(tile, (x, y))
    output = io.BytesIO()
    canvas.save(output, "JPEG", quality=90)
    return output.getvalue()


async def album_preview(plugin, chapter_id: str, cover: bytes) -> bytes:
    if not chapter_id:
        return cover
    try:
        pages = await asyncio.wait_for(_fetch_pages(plugin, chapter_id), timeout=20)
        return await asyncio.to_thread(_render_preview, cover, pages)
    except Exception as exc:
        logger.warning(f"JMComic 章节 {chapter_id} 预览暂不可用，保留封面: {exc}")
        return cover


def album_message(
    album_id: str,
    title: str,
    tags: list[str],
    cover: bytes | None,
    prefix: str = "",
) -> MessageChain:
    text = (
        f"{prefix}标题: {title}\n"
        f"ID: JM{album_id}\n"
        f"标签: {'、'.join(tags) if tags else '暂无标签'}\n"
        f"下载: /jm下载 {album_id}"
    )
    return image_message(text, cover)


def image_message(text: str, cover: bytes | None) -> MessageChain:
    components = []
    if cover is not None:
        components.append(Comp.Image.fromBytes(cover))
    else:
        text += "\n封面暂不可用"
    components.append(Comp.Plain(text=text))
    return MessageChain(chain=components)
