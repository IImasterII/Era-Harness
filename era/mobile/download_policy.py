"""A delivered file is an attachment. Only a small known subset has a preview."""
from __future__ import annotations

import re
from pathlib import PureWindowsPath

from era import job_results

# Disallow executables, installers, shortcuts, credentials and live app data.
# Other types (including projects, archives and source files) can be saved as
# bytes. Never render active content in the authenticated phone WebView.
_BLOCK = frozenset("""
exe dll scr com msi msp mst msix msixbundle appx appxbundle apk apks xapk aab ipa jar dex
lnk url scf website library-ms search-ms appref-ms application reg cpl hta pif gadget chm
cmd bat ps1 ps1xml psd1 psm1 vbs vbe jse wsh wsf wsc sct inf sys drv osax ocx
pem key pfx p12 p8 p7b cer crt der ppk jks keystore gpg asc ovpn kdb kdbx env
sql db db3 sqlite sqlite3 mdb journal session bak dump dmp cache tmp part crdownload
""".split())
_PRIVATE = re.compile(
    r"(?:^|[._ -])(?:passwords?|tokens?|secrets?|credentials?|api[ _-]?keys?|"
    r"private[ _-]?key|passphrases?|cookies?|wallet|keychain|auth|oauth|id_rsa|id_ed25519|"
    r"парол[ьи]|секреты?|ключи)(?:[._ -]|$)", re.I)
_SETTINGS = {"project.json", "config.json", "config.yml", "config.toml", "settings.json",
             "settings.yaml", "settings.yml", "login data", "web data", "local state", "history",
             "credentials", "user data", "appdata", "windows", "programdata", "program files",
             "program files (x86)", "system volume information", "recovery"}


def available(name):
    """Apply to each component, even when the extension of the leaf is safe."""
    path = PureWindowsPath(name)
    return bool(path.parts and all(
        not job_results.excluded(part) and part.casefold() not in _SETTINGS
        and not _PRIVATE.search(part) and not part.lower().endswith(".gen.json")
        and not any(s[1:].casefold() in _BLOCK for s in PureWindowsPath(part).suffixes)
        for part in path.parts))
