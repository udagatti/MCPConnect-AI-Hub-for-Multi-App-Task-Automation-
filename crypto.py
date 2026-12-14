"""Encryption at rest (Fernet = AES-128-CBC + HMAC) for addresses, trips, pending actions and audit details.
Needs the `cryptography` package; without it the app still runs, unencrypted, and says so in the UI."""
import os

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:                                   # pragma: no cover
    Fernet = None


class Cipher:
    PREFIX = "enc:"

    def __init__(self, keyfile):
        if Fernet is None:
            raise RuntimeError("cryptography not installed")
        try:
            key = open(keyfile, "rb").read().strip()
        except OSError:
            key = Fernet.generate_key()
            with open(keyfile, "wb") as f:
                f.write(key)
            try:
                os.chmod(keyfile, 0o600)
            except OSError:
                pass
        self.f = Fernet(key)

    def enc(self, s: str) -> str:
        return self.PREFIX + self.f.encrypt(s.encode()).decode()

    def dec(self, s):
        if not isinstance(s, str) or not s.startswith(self.PREFIX):
            return s                                    # legacy plaintext rows still readable
        try:
            return self.f.decrypt(s[len(self.PREFIX):].encode()).decode()
        except InvalidToken:
            return "[unreadable: wrong key]"


def make_cipher(keyfile):
    try:
        return Cipher(keyfile)
    except Exception:
        return None
