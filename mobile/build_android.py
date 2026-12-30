"""Build the private Android shell with public, hash-checked command-line tools on Windows."""
from __future__ import annotations

import argparse
import hashlib
import os
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent / "android"
sys.path.insert(0, str(SOURCE.parents[1]))
from era.mobile import identity, network, routes, tailnet, updates  # noqa: E402

GOOGLE = "https://dl.google.com/dl/android/maven2/com/android/tools/"
JDK = "jdk-17.0.21.1+2"
TOOLS = {
    "okhttp-3.14.9.jar": ("https://repo.maven.apache.org/maven2/com/squareup/okhttp3/okhttp/3.14.9/okhttp-3.14.9.jar",
                          "2570fab55515cbf881d7a4ceef49fc515490bc027057e666776a2832465aeca0"),
    "okio-1.17.2.jar": ("https://repo.maven.apache.org/maven2/com/squareup/okio/okio/1.17.2/okio-1.17.2.jar",
                        "f80ce42d2ffac47ad4c47e1d6f980d604d247ceb1a886705cf4581ab0c9fe2b8"),
    "jdk.zip": ("https://github.com/adoptium/temurin17-binaries/releases/download/"
                "jdk-17.0.21.1%2B2/OpenJDK17U-jdk_x64_windows_hotspot_17.0.21.1_2.zip",
                "eafba0944f777abdc74d5aad16049c9b5a1275b6ce99e2939ba9f7f3e6f08c87"),
    "aapt.jar": (GOOGLE + "build/aapt2/8.8.2-12006047/aapt2-8.8.2-12006047-windows.jar",
                 "8894041225d8701b60d7785e1353b6b5b94c8a1bed22616b96e0f636a9983bb3"),
    "r8.jar": (GOOGLE + "r8/8.8.34/r8-8.8.34.jar",
               "84f28f3934f983af27939460e6b7b5e617530bcf8d61d9f72bb035b6819ec900"),
    "apksig.jar": (GOOGLE + "build/apksig/8.8.2/apksig-8.8.2.jar",
                   "c070ed1394629d74641aa0906f60b2ffa1ee77e6366a1f93437f59717b1aeb89"),
    # Platform classes and resources for compilation only, never included in the APK.
    "android.jar": ("https://repo.maven.apache.org/maven2/org/robolectric/android-all/"
                    "14-robolectric-10818077/android-all-14-robolectric-10818077.jar",
                    "6be2218c6a53fe3c57bc22ebdc723edcb7270a8a6f187545708aa5c0ed813977"),
}


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(folder, offline):
    folder.mkdir(parents=True, exist_ok=True)
    for name, (url, expected) in TOOLS.items():
        path = folder / name
        if not path.exists() and not offline:
            print("Получаю", name, flush=True)
            temp = path.with_suffix(".part")
            with urllib.request.urlopen(url, timeout=120) as response, temp.open("wb") as output:
                shutil.copyfileobj(response, output)
            if sha(temp) != expected:
                raise ValueError("Неверная контрольная сумма " + name)
            temp.replace(path)
        if sha(path) != expected:
            raise ValueError("Проверь " + name)
    with zipfile.ZipFile(folder / "aapt.jar") as archive:
        archive.extract("aapt2.exe", folder)
    if not (folder / JDK / "bin/java.exe").is_file():
        with zipfile.ZipFile(folder / "jdk.zip") as archive:
            archive.extractall(folder)


def unsigned(directory):
    with zipfile.ZipFile(directory / "linked.apk") as src, zipfile.ZipFile(directory / "unsigned.apk", "w") as out:
        for name in src.namelist() + ["classes.dex"]:
            data = (directory / name).read_bytes() if name == "classes.dex" else src.read(name)
            item = zipfile.ZipInfo(name)
            offset = out.fp.tell() + 30 + len(name.encode())
            pad = (-offset) % 4
            if pad:
                item.extra = struct.pack("<HH", 0xFFFF, pad) + bytes(pad)
            out.writestr(item, data)


def build(folder, wifi, tail=None):
    dest = identity.package()
    dest.parent.mkdir(parents=True, exist_ok=True)
    java = folder / JDK / "bin/java.exe"
    javac = java.with_name("javac.exe")
    aapt = folder / "aapt2.exe"
    lib = folder / "android.jar"
    deps = [folder / "okhttp-3.14.9.jar", folder / "okio-1.17.2.jar"]
    sig = folder / "apksig.jar"
    cert = identity.anchor()
    with tempfile.TemporaryDirectory(dir=identity.directory()) as tmp:
        work = Path(tmp)

        def run(*cmd, data=None):
            subprocess.run(list(map(str, cmd)), input=data, cwd=work, check=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)

        shutil.copytree(SOURCE / "res", work / "res")
        (work / "res/raw").mkdir(exist_ok=True)
        (work / "res/raw/era_pc.der").write_bytes(cert)
        (work / "Home.java").write_text(
            'package local.era.companion; final class Home {'
            f'static final String IP="{wifi.ip if wifi else ""}";'
            f'static final String TAIL="{tail.ip if tail else ""}"; static final int PORT={network.PORT};' + '}',
            encoding="ascii")
        run(aapt, "compile", "--dir", "res", "-o", "compiled.zip")
        run(aapt, "link", "--manifest", SOURCE / "AndroidManifest.xml", "-I", lib,
            "--min-sdk-version", 26, "--target-sdk-version", 35, "-o", "linked.apk", "compiled.zip")
        run(javac, "-encoding", "UTF-8", "--release", 8,
            "-cp", os.pathsep.join(map(str, [lib, *deps])), "-d", "classes",
            SOURCE / "MainActivity.java", SOURCE / "CaptureService.java", SOURCE / "AudioStore.java",
            SOURCE / "Transport.java", SOURCE / "ConversationService.java",
            SOURCE / "ConversationState.java", SOURCE / "ConversationAudio.java",
            SOURCE / "Adts.java", SOURCE / "Documents.java", SOURCE / "Transfer.java",
            SOURCE / "Gallery.java", "Home.java")
        run(java, "-Xmx512m", "-cp", folder / "r8.jar", "com.android.tools.r8.D8",
            "--min-api", 26, "--lib", lib, "--release", "--output", ".",
            *deps, *sorted((work / "classes").rglob("*.class")))
        unsigned(work)
        run(javac, "-encoding", "UTF-8", "-cp", sig, "-d", "sign", SOURCE / "Sign.java")
        password = secrets.token_hex(32).encode()
        run(java, "-cp", os.pathsep.join(["sign", str(sig)]), "Sign", "unsigned.apk", "signed.apk",
            data=password + identity.apk_credentials(password))
        with zipfile.ZipFile(work / "signed.apk") as apk:
            if (apk.read("res/raw/era_pc.der") != cert or "classes.dex" not in apk.namelist()
                    or any(name.endswith((".p12", ".dpapi", ".key", ".pem")) for name in apk.namelist())):
                raise RuntimeError("Проверка содержимого APK не пройдена")
            for item in apk.infolist():
                if item.compress_type == zipfile.ZIP_STORED:
                    apk.fp.seek(item.header_offset + 26)
                    names, extra = struct.unpack("<HH", apk.fp.read(4))
                    if (item.header_offset + 30 + names + extra) % 4:
                        raise RuntimeError("Неверное выравнивание " + item.filename)
        updates.record(work / "signed.apk", SOURCE / "AndroidManifest.xml", cert)
        (work / "signed.apk").replace(dest)
        routes.remember(tail)
    print("Готово:", dest, "\nSHA-256:", sha(dest))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", type=Path, default=identity.directory().parents[1] / "cache" / "mobile-build")
    parser.add_argument("--offline", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tailscale", action="store_true", help="Bind to this PC's current personal Tailscale network")
    mode.add_argument("--wifi-only", action="store_true", help="Remove Tailscale on next mobile server restart")
    args = parser.parse_args()
    selected = routes.detect_wifi()
    binding = routes.enrolled()
    tail = None
    if args.tailscale or (binding and not args.wifi_only):
        tail = tailnet.detect()
        if not tail or (not args.tailscale and tail.binding != binding):
            parser.error("Проверь Tailscale. Для смены сети укажи --tailscale, для отключения --wifi-only.")
    if not selected and not tail:
        parser.error("Нужен частный Wi-Fi Windows или подключение с --tailscale.")
    prepare(args.tools.resolve(), args.offline)
    build(args.tools.resolve(), selected, tail)
