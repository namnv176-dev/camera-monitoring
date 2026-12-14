import uuid

from app.media.logfmt import redact_url, source_ref


def test_redact_url_hides_only_the_password():
    assert redact_url("rtsp://admin:s3cr%40t@10.0.0.5:554/stream1") == "rtsp://admin:***@10.0.0.5:554/stream1"
    assert redact_url("rtsp://admin@10.0.0.5/stream1") == "rtsp://admin@10.0.0.5/stream1"
    assert redact_url("rtsp://127.0.0.1:8554/door") == "rtsp://127.0.0.1:8554/door"


def test_redact_url_handles_ipv6_and_at_signs_in_the_password():
    assert redact_url("rtsp://u:p@ss@[fe80::1]:554/s") == "rtsp://u:***@[fe80::1]:554/s"


def test_redact_url_never_echoes_an_unparseable_url():
    assert redact_url("rtsp://u:pw@[bad") == "<unparseable url>"


def test_source_ref_is_greppable_by_path_and_url():
    sid = uuid.UUID(int=1)
    ref = source_ref(sid, "door", "rtsp://u:pw@cam/door")
    assert ref == f"path=door url=rtsp://u:***@cam/door source={sid}"
    assert source_ref(sid, None, None) == f"path=- url=- source={sid}"
