"""
Mesma lógica de criptografia AES-256-GCM do Node.js (lib/social/tokens.ts).
Formato: iv_hex:tag_hex:ciphertext_hex
"""
import hashlib
import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _derive_key(raw_key: str) -> bytes:
    return hashlib.sha256(raw_key.encode()).digest()


def encrypt(plaintext: str, raw_key: str) -> str:
    key = _derive_key(raw_key)
    iv  = os.urandom(16)
    aesgcm = AESGCM(key)
    # AESGCM.encrypt retorna ciphertext + tag (tag nos últimos 16 bytes)
    ct_with_tag = aesgcm.encrypt(iv, plaintext.encode(), None)
    ct  = ct_with_tag[:-16]
    tag = ct_with_tag[-16:]
    return f"{iv.hex()}:{tag.hex()}:{ct.hex()}"


def decrypt(ciphertext: str, raw_key: str) -> str:
    key = _derive_key(raw_key)
    parts = ciphertext.split(":")
    if len(parts) != 3:
        raise ValueError("Formato de ciphertext inválido.")
    iv_hex, tag_hex, enc_hex = parts
    iv  = bytes.fromhex(iv_hex)
    tag = bytes.fromhex(tag_hex)
    enc = bytes.fromhex(enc_hex)
    aesgcm = AESGCM(key)
    return aesgcm.decrypt(iv, enc + tag, None).decode()
