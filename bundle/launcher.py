"""Entry point for the standalone application."""
import os
import sys
from pathlib import Path


def smoke_test():
    """Exercise the packaged Qt plugins, codecs and crypto without contacting Telegram."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ.pop("IMAGEIO_FFMPEG_EXE", None)
    import subprocess
    from tempfile import TemporaryDirectory

    import cryptg
    import imageio_ffmpeg
    import msgpack
    import zstandard
    from PySide6.QtWidgets import QApplication, QMainWindow
    from PIL import Image

    from tdrive import crypto
    from tdrive.preview import create_preview
    from tdrive.views import symbol
    from tdrive.window import DriveWindow

    app = QApplication(["TDrive"])
    if not issubclass(DriveWindow, QMainWindow) or symbol("brand", "#ffb974").isNull():
        raise RuntimeError("Qt failed to initialize")
    key = crypto.new_key()
    sealed = crypto.seal(key, {"ok": True}, b"build")
    if not crypto.unseal(key, sealed, b"build")["ok"]:
        raise RuntimeError("Crypto self-test failed")
    ffmpeg = Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve()
    if not ffmpeg.is_relative_to(Path(sys._MEIPASS).resolve()):
        raise RuntimeError("Missing bundled FFmpeg")
    with TemporaryDirectory() as tmp:
        source = Path(tmp) / "preview.png"
        Image.new("RGB", (32, 32), "orange").save(source)
        video = source.with_suffix(".mp4")
        subprocess.run([str(ffmpeg), "-v", "error", "-i", str(source), "-frames:v", "1",
                        "-c:v", "mpeg4", str(video)], check=True, timeout=30)
        if not create_preview(video, "video/mp4"):
            raise RuntimeError("Video thumbnail self-test failed")
    app.quit()


if __name__ == "__main__":
    if sys.argv[1:] == ["--smoke-test"]:
        smoke_test()
    else:
        from tdrive.app import main
        raise SystemExit(main())
