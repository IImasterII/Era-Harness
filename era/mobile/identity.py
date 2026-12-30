"""Local identity for one PC. Only the public trust anchor goes into the APK."""
from __future__ import annotations

import ipaddress
import os
import secrets
import ssl
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from era import config


def directory() -> Path:
    path = Path(config.STATE_DIR) / "mobile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def package() -> Path:
    """The shareable file stays apart from device sessions and protected private keys."""
    return Path(config.DATA_DIR) / "phone" / "Era-Android.apk"


def belongs_here() -> bool:
    if not (directory() / "wifi.dpapi").is_file() or not package().is_file():
        return False
    try:
        with zipfile.ZipFile(package()) as apk:
            return apk.read("res/raw/era_pc.der") == anchor()
    except (zipfile.BadZipFile, KeyError, OSError):
        return False


def _secret(tag, make) -> bytes:
    import win32crypt

    dst = directory() / (tag + ".dpapi")
    if not dst.exists():
        data = win32crypt.CryptProtectData(make(), "Era Wi-Fi", None, None, None, 1)
        with tempfile.NamedTemporaryFile(dir=dst.parent, delete=False) as f:
            f.write(data)
        try:
            os.rename(f.name, dst)  # Windows refuses to replace another creator's key
        except FileExistsError:
            Path(f.name).unlink()
    return win32crypt.CryptUnprotectData(dst.read_bytes(), None, None, None, 1)[1]


def _cert(public, title: str, days: int):
    now = datetime.now(timezone.utc)
    return (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, title)]))
            .serial_number(x509.random_serial_number()).public_key(public)
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=days))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), False))


def _create(signing=False):
    key = (rsa.generate_private_key(public_exponent=65537, key_size=3072) if signing
           else ec.generate_private_key(ec.SECP256R1()))
    label = "Era Mobile" if signing else "Era private Wi-Fi " + secrets.token_hex(5)
    cert = (_cert(key.public_key(), label, 10950 if signing else 3650)
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)]))
            .add_extension(x509.BasicConstraints(ca=not signing, path_length=None if signing else 0), True)
            .add_extension(x509.KeyUsage(True, False, False, False, False,
                                         not signing, not signing, False, False), True)
            .sign(key, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(b"era", key, cert, None, ser.NoEncryption())


def _authority():
    return pkcs12.load_key_and_certificates(_secret("wifi", _create), None)[:2]


def anchor() -> bytes:
    return _authority()[1].public_bytes(ser.Encoding.DER)


def apk_credentials(password: bytes) -> bytes:
    raw = _secret("installer", lambda: _create(signing=True))
    key, cert, _ = pkcs12.load_key_and_certificates(raw, None)
    return pkcs12.serialize_key_and_certificates(
        b"era", key, cert, None, ser.BestAvailableEncryption(password))


def context(ip: str) -> ssl.SSLContext:
    key, root = _authority()
    leaf = ec.generate_private_key(ec.SECP256R1())
    cert = (_cert(leaf.public_key(), "Era", 90)
            .issuer_name(root.subject)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address(ip))]), False)
            .sign(key, hashes.SHA256()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    password = secrets.token_bytes(32).hex().encode()
    with tempfile.TemporaryDirectory(dir=directory()) as tmp:
        path = Path(tmp) / "tls.pem"
        path.write_bytes(cert.public_bytes(ser.Encoding.PEM) + leaf.private_bytes(
            ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.BestAvailableEncryption(password)))
        ctx.load_cert_chain(path, password=password)
    return ctx
