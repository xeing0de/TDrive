import io
import subprocess
from pathlib import Path

import imageio_ffmpeg
from PIL import Image, ImageOps


def create_preview(path: Path, mime: str) -> bytes:
    try:
        source = path
        if mime.startswith("video/"):
            frame = subprocess.run(
                [imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-v", "error",
                 "-protocol_whitelist", "file,pipe", "-i", str(path), "-map", "0:v:0",
                 "-vf", "scale=320:240:force_original_aspect_ratio=decrease",
                 "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1"],
                capture_output=True, check=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            source = io.BytesIO(frame.stdout)
        elif not mime.startswith("image/"):
            return b""
        with Image.open(source) as original:
            original.draft("RGB", (320, 240))
            image = ImageOps.exif_transpose(original)
            image.thumbnail((320, 240))
            result = io.BytesIO()
            image.convert("RGB").save(result, format="WEBP", quality=72, method=2)
            return result.getvalue()
    except (OSError, ValueError, RuntimeError, Image.DecompressionBombError, subprocess.SubprocessError):
        return b""
