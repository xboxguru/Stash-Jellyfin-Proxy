"""Image tags change when the artwork changes, so clients drop stale covers."""
from core.jellyfin_mapper import format_jellyfin_item, generate_image_tag, stash_image_version
from tests.conftest import make_scene


def test_stash_image_version():
    assert stash_image_version("http://stash/performer/3/image?t=1670898362") == "1670898362"
    assert stash_image_version("http://stash/studio/11/image?foo=1&t=99") == "99"
    assert stash_image_version("http://stash/studio/11/image") is None
    assert stash_image_version(None) is None


def test_tag_without_version_is_unchanged():
    # Existing tags (no version) stay byte-identical, so clients don't refetch everything on upgrade.
    import hashlib
    assert generate_image_tag("scene", "7", 3) == hashlib.md5(b"scene-7-v3").hexdigest()


def test_scene_tag_follows_updated_at():
    a = make_scene(scene_id="7"); a["updated_at"] = "2026-01-01T00:00:00Z"
    b = make_scene(scene_id="7"); b["updated_at"] = "2026-02-01T00:00:00Z"
    ta = format_jellyfin_item(a)["ImageTags"]["Primary"]
    tb = format_jellyfin_item(b)["ImageTags"]["Primary"]
    assert ta != tb
    assert format_jellyfin_item(a)["ImageTags"]["Primary"] == ta      # stable for the same version


def test_performer_and_studio_tags_follow_image_timestamp():
    a = make_scene(scene_id="7")
    a["performers"] = [{"id": "3", "name": "P", "image_path": "http://s/performer/3/image?t=1"}]
    a["studio"] = {"id": "11", "name": "S", "image_path": "http://s/studio/11/image?t=1"}
    b = make_scene(scene_id="7")
    b["performers"] = [{"id": "3", "name": "P", "image_path": "http://s/performer/3/image?t=2"}]
    b["studio"] = {"id": "11", "name": "S", "image_path": "http://s/studio/11/image?t=2"}
    ia, ib = format_jellyfin_item(a), format_jellyfin_item(b)
    assert ia["People"][0]["PrimaryImageTag"] != ib["People"][0]["PrimaryImageTag"]
    assert ia["Studios"][0]["PrimaryImageTag"] != ib["Studios"][0]["PrimaryImageTag"]
