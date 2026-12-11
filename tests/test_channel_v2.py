import pytest

from ingest.channel import build_id, release_tag


def test_channel_tags_are_disjoint_and_local_builds_cannot_promote():
    local = build_id("a" * 40)
    with pytest.raises(ValueError):
        release_tag(local)
    for kind in ("preview", "candidate", "stable"):
        name = release_tag(build_id("a" * 40, 31, 2), kind)
        assert name.startswith("reference-v2-")
    with pytest.raises(ValueError):
        release_tag("20260231T120000Z-aaaaaaaaaaaa-r1-a1")
