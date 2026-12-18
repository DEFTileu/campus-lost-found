from lostfound.archive import EMBED, ask


async def test_empty_index_needs_no_model():
    assert await ask(None, {"model": EMBED, "docs": []}, "Where?") is None
