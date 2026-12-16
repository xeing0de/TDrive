"""Build the native TDrive application, create an AppImage or a Windows installer."""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tomllib
from urllib.request import urlopen
import venv

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "build"
DIST = ROOT / "dist"
APP = WORK / "app" / "TDrive"
WINDOWS = sys.platform == "win32"
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


def run(*args, **kwargs):
    subprocess.run(args, cwd=ROOT, check=True, **kwargs)


def make_icons():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (512, 512))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((8, 8, 503, 503), radius=114, fill="#212228")
    for y, color in [(300, "#e07f37"), (228, "#ffa45c"), (156, "#ffcb8c")]:
        draw.polygon([(76, y), (256, y - 90), (436, y), (256, y + 90)], fill=color)
        if y != 300:
            draw.line([(76, y + 10), (256, y + 100), (436, y + 10)],
                      fill="#212228", width=18, joint="curve")
    image.save(WORK / "TDrive.png")
    image.save(WORK / "TDrive.ico", sizes=[(i, i) for i in (16, 24, 32, 48, 64, 128, 256)])


def appimage_tool(repo, filename):
    # The upstream continuous release changes. Verify the download against its release metadata.
    path = WORK / filename
    with urlopen(f"https://api.github.com/repos/AppImage/{repo}/releases/tags/continuous", timeout=30) as response:
        asset = next(a for a in json.load(response)["assets"] if a["name"] == filename)
    if not path.exists() or digest(path) != asset["digest"]:
        with urlopen(asset["browser_download_url"], timeout=90) as response, path.open("wb") as target:
            shutil.copyfileobj(response, target)
    if digest(path) != asset["digest"]:
        raise SystemExit(f"SHA-256 mismatch: {filename}")
    path.chmod(0o755)
    return path


def digest(path):
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def package_linux():
    tool = appimage_tool("appimagetool", "appimagetool-x86_64.AppImage")
    runtime = appimage_tool("type2-runtime", "runtime-x86_64")
    shutil.copy2(WORK / "TDrive.png", APP)
    shutil.copy2(ROOT / "bundle" / "TDrive.desktop", APP)
    (APP / "AppRun").symlink_to("TDrive")
    output = WORK / "TDrive.AppImage"
    run(tool, "--appimage-extract-and-run", "--runtime-file", runtime, APP, output,
        env=dict(os.environ, ARCH="x86_64", VERSION=PROJECT["version"]))
    output.chmod(0o755)
    run(output, "--appimage-extract-and-run", "--smoke-test", timeout=120)
    return output


def inno_setup():
    compiler = shutil.which("ISCC.exe")
    if compiler:
        return compiler
    for folder in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        if folder not in os.environ:
            continue
        base = Path(os.environ[folder])
        if folder == "LOCALAPPDATA":
            base /= "Programs"
        candidate = base / "Inno Setup 6" / "ISCC.exe"
        if candidate.is_file():
            return candidate
    raise SystemExit("Install Inno Setup 6.3+ to build TDrive-Setup.exe.")


def build():
    if not WINDOWS and not sys.platform.startswith("linux"):
        raise SystemExit("Supported build hosts: Windows and Linux")
    if platform.machine().lower() not in ("amd64", "x86_64"):
        raise SystemExit("TDrive packages require an x86_64 build host.")
    if WINDOWS:
        compiler = inno_setup()
    python = WORK / "venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
    if Path(sys.prefix).resolve() != python.parent.parent.resolve():
        if not python.is_file():
            venv.create(python.parent.parent, with_pip=True)
        run(python, "-m", "pip", "install", "--disable-pip-version-check",
            *PROJECT["dependencies"], "pyinstaller>=6.17,<7")
        run(python, ROOT / "build.py", *sys.argv[1:])
        return

    make_icons()
    run(python, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
        "--onedir", "--noupx", "--name", "TDrive",
        *(["--icon", WORK / "TDrive.ico"] if WINDOWS else []),
        "--specpath", WORK, "--workpath", WORK / "pyinstaller", "--distpath", APP.parent,
        "--paths", ROOT, "--hidden-import", "imageio_ffmpeg.binaries",
        "--hidden-import", "_cffi_backend",
        ROOT / "bundle" / "launcher.py",
        env=dict(os.environ, PYINSTALLER_CONFIG_DIR=str(WORK / "cache")))
    shutil.copy2(ROOT / "LICENSE", APP / "LICENSE.txt")
    if WINDOWS:
        run(APP / "TDrive.exe", "--smoke-test", timeout=90)
        run(compiler, "/Qp", f"/DAppVersion={PROJECT['version']}", "/FTDrive-Setup", ROOT / "bundle" / "windows.iss")
        output = WORK / "TDrive-Setup.exe"
    else:
        output = package_linux()
    DIST.mkdir(exist_ok=True)
    target = output.replace(DIST / output.name)
    print(target, digest(target))


if __name__ == "__main__":
    build()
