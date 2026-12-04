import asyncio
from types import SimpleNamespace

import discord

from advent_bot.bot import send_images


def test_send_images_splits_on_payload_too_large(tmp_path):
    paths = []
    for i in range(5):
        p = tmp_path / f"{i}.png"
        p.write_bytes(b"x")
        paths.append(str(p))
    sent: list[tuple[str | None, int]] = []

    async def send(content: str | None = None, files: list[discord.File] | None = None) -> None:
        files = files or []
        if len(files) > 2:  # pretend Discord accepts at most 2 of these images per message
            too_large = SimpleNamespace(status=413, reason="Too Large")
            raise discord.HTTPException(too_large, "")  # type: ignore[arg-type]
        sent.append((content, len(files)))

    asyncio.run(send_images(send, "Case 4", paths))
    # 5 -> 2 + 3 -> 2 + (1 + 2); the text is only on the first message, no image lost.
    assert sent == [("Case 4", 2), (None, 1), (None, 2)]
