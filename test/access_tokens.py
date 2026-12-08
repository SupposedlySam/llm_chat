"""Cloudflare Access tokens, signed here with a throwaway RSA key.

Both hubs verify these exactly as they verify a real one: the Python hub with
its own RS256 arithmetic, the Worker with WebCrypto. Only the key is fake, and
`certs()` is the JWKS a test hands to the hub in place of the team's.

Stdlib only. The key is generated from a fixed seed, so it is the same key on
every run and costs one prime search per process.
"""
import base64
import hashlib
import json
import random

# PKCS#1 v1.5 DigestInfo prefix for SHA-256 (RFC 8017 §9.2, note 1). Written
# out here rather than read from the hub, so a hub whose own copy were wrong
# would fail to verify these.
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")

TEAM = "team.cloudflareaccess.com"
AUD = "AUD1"


def _probable_prime(bits, rng):
    while True:
        n = rng.getrandbits(bits) | (1 << bits - 1) | 1
        if all(n % p for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)) and \
                all(pow(rng.randrange(2, n - 1), n - 1, n) == 1
                    for _ in range(20)):
            return n


def _keypair(bits=2048, seed=7):
    rng = random.Random(seed)
    e = 65537
    while True:
        p, q = _probable_prime(bits // 2, rng), _probable_prime(bits // 2, rng)
        phi = (p - 1) * (q - 1)
        if p != q and phi % e:
            return p * q, e, pow(e, -1, phi)


KEY = _keypair()


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def certs(kid="k1", key=KEY):
    """The JWKS a hub fetches from the team's /cdn-cgi/access/certs."""
    n, e, _ = key
    return {"keys": [{"kid": kid, "kty": "RSA", "alg": "RS256",
                      "n": b64(n.to_bytes((n.bit_length() + 7) // 8, "big")),
                      "e": b64(e.to_bytes(3, "big"))}]}


def token(claims, alg="RS256", kid="k1", key=KEY):
    n, _, d = key
    head = b64(json.dumps({"alg": alg, "kid": kid}).encode())
    body = b64(json.dumps(claims).encode())
    k = (n.bit_length() + 7) // 8
    digest = SHA256_PREFIX + hashlib.sha256(
        ("%s.%s" % (head, body)).encode()).digest()
    em = b"\x00\x01" + b"\xff" * (k - len(digest) - 3) + b"\x00" + digest
    sig = pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")
    return "%s.%s.%s" % (head, body, b64(sig))


def claims(now, **over):
    """A service token's claims for this team and audience, valid a minute."""
    c = {"aud": [AUD], "iss": "https://" + TEAM, "exp": now + 60,
         "common_name": "abc.access"}
    c.update(over)
    return c
