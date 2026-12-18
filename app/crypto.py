"""AES-GCM 加解密，用于加密 OCI PEM 与 SMTP 密码。"""
import os
import base64

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class Crypto:
    def __init__(self, key: bytes):
        if len(key) != 32:
            raise ValueError("AES-GCM 主密钥必须为 32 字节")
        self._aes = AESGCM(key)

    def encrypt(self, plaintext: str) -> str:
        if plaintext is None:
            return ""
        nonce = os.urandom(12)
        ciphertext = self._aes.encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.b64encode(nonce + ciphertext).decode("ascii")

    def decrypt(self, token: str) -> str:
        if not token:
            return ""
        raw = base64.b64decode(token)
        nonce, ciphertext = raw[:12], raw[12:]
        return self._aes.decrypt(nonce, ciphertext, None).decode("utf-8")
