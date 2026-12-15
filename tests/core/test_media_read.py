"""Read through the local and handle-confined paths. No network or provider."""

import base64
import io
import struct
import sys
import wave
from fractions import Fraction
from functools import partial

import pytest
from fluid.tools.builtins import read
from fluid.tools.registry import ToolCtx

from app.core import media_read
from app.core.attachment_read import read_attachment
from app.core.confined_files import upload


def _ctx(root, *, audio=True):
    return ToolCtx(
        cwd=str(root),
        extra={"read_media": partial(media_read.read_media, include_audio=audio)},
    )


@pytest.fixture
def movie():
    """Two seconds of changing grey frames and stereo sound at twice the output rate."""
    av = pytest.importorskip("av")
    buf = io.BytesIO()
    with av.open(buf, "w", format="mp4") as out:
        video = out.add_stream("mpeg4", rate=8)
        video.width, video.height, video.pix_fmt = 64, 48, "yuv420p"
        audio = out.add_stream("aac", rate=48_000)
        audio.layout = "stereo"
        for i in range(16):
            frame = av.VideoFrame(64, 48, "yuv420p")
            for plane, value in zip(frame.planes, (30 + 12 * i, 128, 128), strict=True):
                plane.update(bytes([value]) * plane.buffer_size)
            frame.pts = i
            frame.time_base = Fraction(1, 8)
            out.mux(video.encode(frame))
            sound = av.AudioFrame(format="s16", layout="stereo", samples=6000)
            sound.sample_rate = 48_000
            sound.pts = i * sound.samples
            sound.time_base = Fraction(1, sound.sample_rate)
            tone = (
                struct.pack("<hh", 4000, 4000) * 24
                + struct.pack("<hh", -4000, -4000) * 24
            )
            sound.planes[0].update(tone * 125)
            out.mux(audio.encode(sound))
        out.mux(video.encode())
        out.mux(audio.encode())
    return buf.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("attachment", [False, True])
async def test_read_timed_video_and_audio(tmp_path, movie, attachment):
    import av

    root = tmp_path.resolve()
    path = upload(root, "clips", "test.mp4", movie)
    ctx = _ctx(root)
    args = {"file_path": str(path), "start_seconds": 0.5, "duration_seconds": 1}
    if attachment:
        out = await read_attachment(
            {**args, "file_path": "clips/test.mp4"}, ctx, root=root
        )
    else:
        out = await read.handler(args, ctx)
    assert not out.is_error, out.text
    assert "Duration: 2.000s" in out.text
    assert "0.500s, 0.750s, 1.000s, 1.250s" in out.text
    assert "Audio: 0.500–1.500s" in out.text
    assert "start_seconds=1.5" in out.text
    assert not ctx.read_files and not ctx.read_windows
    brightness = []
    for image in out.images:
        assert image.media_type == "image/jpeg"
        with av.open(io.BytesIO(base64.b64decode(image.data)), format="mjpeg") as jpg:
            brightness.append(bytes(next(jpg.decode(video=0)).planes[0])[0])
    assert len(set(brightness)) == 4 and brightness == sorted(brightness)
    (audio,) = out.audio
    assert audio.sample_rate == 24_000
    samples = struct.unpack("<24000h", base64.b64decode(audio.data))
    assert min(samples) < -1000 and max(samples) > 1000
    assert len(out.text) < 256 and "base64" not in out.text


@pytest.mark.asyncio
async def test_image_only_model_and_final_window(tmp_path, movie):
    path = tmp_path / "video.MP4"
    path.write_bytes(movie)
    out = await read.handler(
        {"file_path": path.name, "start_seconds": 1.5}, _ctx(tmp_path, audio=False)
    )
    assert not out.is_error, out.text
    assert "Audio omitted" in out.text and len(out.images) == 4
    assert "1.500–2.000s" in out.text and "End of media" in out.text
    assert "Next:" not in out.text
    past = await read.handler(
        {"file_path": path.name, "start_seconds": 2}, _ctx(tmp_path)
    )
    assert past.is_error and "duration" in past.text


@pytest.mark.asyncio
async def test_audio_only_max_length_and_exact_samples(tmp_path):
    pytest.importorskip("av")
    path = tmp_path / "audio.wav"
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, 24_000, 0, "NONE", ""))
        out.writeframes(struct.pack("<h", -321) * 24_000 * 12)
        out.writeframes(struct.pack("<h", 567) * 24_000)
    args = {"file_path": path.name}
    first = await read.handler(args, _ctx(tmp_path))
    assert not first.is_error and "start_seconds=12" in first.text, first.text
    assert not first.images
    data = base64.b64decode(first.audio[0].data)
    assert len(data) == 12 * 24_000 * 2 and struct.unpack("<h", data[-2:])[0] == -321
    last = await read.handler({**args, "start_seconds": 12}, _ctx(tmp_path))
    assert not last.is_error and "End of media" in last.text, last.text
    data = base64.b64decode(last.audio[0].data)
    assert len(data) == 24_000 * 2 and struct.unpack("<h", data[:2])[0] == 567
    unsupported = await read.handler(args, _ctx(tmp_path, audio=False))
    assert unsupported.is_error and "cannot receive audio" in unsupported.text


@pytest.mark.asyncio
async def test_media_upload_stays_confined(tmp_path):
    root = tmp_path.resolve() / "uploads"
    root.mkdir()
    outside = tmp_path / "elsewhere.mp4"
    outside.write_bytes(b"not an attachment")
    link = root / "alias.mp4"
    link.hardlink_to(outside)
    ctx = ToolCtx(
        extra={"read_media": lambda *_: pytest.fail("opened unapproved media")}
    )
    for path in (link, outside):
        out = await read_attachment({"file_path": str(path)}, ctx, root=root)
        assert out.is_error and "Attachment unavailable" in out.text


@pytest.mark.asyncio
async def test_unavailable_decoder_and_remote_path(tmp_path, monkeypatch):
    path = tmp_path / "media.mp4"
    path.write_bytes(b"synthetic")
    args = {"file_path": str(path)}
    disabled = await read.handler(args, ToolCtx())
    assert disabled.is_error and "unavailable" in disabled.text
    monkeypatch.setitem(sys.modules, "av", None)
    missing = await read.handler(args, _ctx(tmp_path))
    assert missing.is_error and "PyAV" in missing.text
    remote = await read.handler(
        {"file_path": "https://example.invalid/movie.mp4"}, _ctx(tmp_path)
    )
    assert remote.is_error and "local media" in remote.text


@pytest.mark.parametrize(
    "start,length", [(-1, 1), (0, 0), (1, 13), (float("nan"), 3), (0, True)]
)
def test_invalid_windows_do_not_decode(start, length):
    result = media_read.read_media(
        io.BytesIO(),
        ".mp4",
        {
            "start_seconds": start,
            "duration_seconds": length,
        },
        include_audio=True,
    )
    assert result.is_error and "duration_seconds" in result.text


def test_read_budget_counts_repeated_reads(monkeypatch):
    monkeypatch.setattr(media_read, "_MAX_BYTES", 4)
    source = media_read._Input(io.BytesIO(b"abcdef"))
    assert source.read(3) == b"abc"
    source.seek(0)
    with pytest.raises(media_read._ClipError, match="budget exceeded"):
        source.read(2)


def test_renamed_playlist_cannot_select_another_demuxer(monkeypatch):
    av = pytest.importorskip("av")
    original = av.open
    seen = []

    def check_open(source, **kwargs):
        seen.append((kwargs["format"], kwargs["options"]["protocol_whitelist"]))
        assert not hasattr(source, "name")
        with pytest.raises(media_read._ClipError):
            kwargs["io_open"]("other.mp4", 0, {})
        return original(source, **kwargs)

    monkeypatch.setattr(av, "open", check_open)
    fake = io.BytesIO(b"#EXTM3U\n#EXTINF:12,\nother.mp4\n")
    out = media_read.read_media(fake, ".mp4", {}, include_audio=True)
    assert seen == [("mov", "none")]
    assert out.is_error and "other.mp4" not in out.text
