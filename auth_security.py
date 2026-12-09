"""Console credential envelopes (JWE) and bounded, atomic request throttling.

HTTPS is still mandatory outside loopback development. Keys, challenges and
limits belong to this single-process HTTP server and expire on restart; multiple
workers would need shared challenge/limit storage before deployment.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def unb64url(value: str) -> bytes:
    if not isinstance(value, str) or not value or len(value) > 12_000:
        raise ValueError("invalid encoding")
    decoded = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if b64url(decoded) != value:
        raise ValueError("noncanonical encoding")
    return decoded


class AttemptLimiter:
    """Reserve attempts before expensive work; rejected traffic cannot grow a bucket."""

    def __init__(self, capacity=20_000, clock=time.monotonic):
        self.capacity, self.clock = capacity, clock
        self.lock = threading.Lock()
        self.buckets = {}
        self.next_sweep = 0.0

    def allow(self, *rules) -> bool:
        # rules: (scope, identity, limit, window_seconds). Never retain identifiers.
        now = self.clock()
        with self.lock:
            if now >= self.next_sweep:
                self.buckets = {key: item for key, item in self.buckets.items() if item[0] > now}
                self.next_sweep = now + 30
            pending = {}
            for scope, identity, limit, window in rules:
                key = (scope, hashlib.sha256(str(identity).encode("utf-8")).digest())
                _, times = self.buckets.get(key, (0, ()))
                times = tuple(stamp for stamp in times if stamp > now - window)
                if len(times) >= limit:
                    return False
                pending[key] = (now + window, times + (now,))
            if len(self.buckets.keys() | pending.keys()) > self.capacity:
                return False
            self.buckets.update(pending)
            return True


class CredentialEnvelopes:
    TTL_SECONDS = 90
    MAX_PENDING = 4096
    ERROR = "安全凭据无效或已过期，请重新提交"

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.private_key = None
        self.pending = {}

    def issue(self, purpose: str, binding: str) -> dict:
        with self.lock:
            now = self.clock()
            self.pending = {key: item for key, item in self.pending.items() if item[0] > now}
            if len(self.pending) >= self.MAX_PENDING:
                raise ValueError("安全登录请求繁忙，请稍后再试")
            if self.private_key is None:
                self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
            numbers = self.private_key.public_key().public_numbers()
            challenge = secrets.token_urlsafe(32)
            self.pending[challenge] = (now + self.TTL_SECONDS, purpose, binding)
        return {
            "challenge": challenge, "expiresIn": self.TTL_SECONDS,
            "publicKey": {"kty": "RSA", "alg": "RSA-OAEP-256", "ext": True, "key_ops": ["encrypt"],
                          "n": b64url(numbers.n.to_bytes(384, "big")),
                          "e": b64url(numbers.e.to_bytes(3, "big"))},
        }

    def open(self, envelope: object, purpose: str, binding: str) -> dict:
        """Accept only JWE Compact RSA-OAEP-256/A256GCM, one use per challenge."""
        try:
            if not isinstance(envelope, str) or len(envelope) > 12_000:
                raise ValueError()
            protected, encrypted_key, iv, ciphertext, tag = envelope.split(".")
            header = json.loads(unb64url(protected))
            if not isinstance(header, dict) or set(header) != {"alg", "enc", "kid"}:
                raise ValueError()
            challenge = header["kid"]
            if (header["alg"] != "RSA-OAEP-256" or header["enc"] != "A256GCM"
                    or not isinstance(challenge, str) or len(challenge) != 43):
                raise ValueError()
            with self.lock:
                entry = self.pending.get(challenge)
                if not entry or entry[0] <= self.clock() or entry[1:] != (purpose, binding):
                    raise ValueError()
                # Burn before decrypting, including invalid ciphertext; concurrent
                # requests cannot both authenticate with the same envelope.
                del self.pending[challenge]
                private_key = self.private_key
            encrypted_key, iv, ciphertext, tag = map(unb64url, (encrypted_key, iv, ciphertext, tag))
            if len(encrypted_key) != 384 or len(iv) != 12 or len(tag) != 16:
                raise ValueError()
            key = private_key.decrypt(encrypted_key, padding.OAEP(
                mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
            if len(key) != 32:
                raise ValueError()
            payload = json.loads(AESGCM(key).decrypt(iv, ciphertext + tag, protected.encode("ascii")))
            if not isinstance(payload, dict):
                raise ValueError()
            return payload
        except (ValueError, TypeError, UnicodeError, InvalidTag):
            raise ValueError(self.ERROR) from None
