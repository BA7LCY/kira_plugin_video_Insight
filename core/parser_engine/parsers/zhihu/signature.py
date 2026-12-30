"""Build Zhihu ``x-zse-93`` / ``x-zse-96`` request headers in pure Python."""

import hashlib
import secrets

_ZSE_VERSION = "101_3_3.0"
_ALPHABET = "6fpLRqJO8M/c3jnYxFkUVC4ZIG12SiH=5v0mXDazWBTsuw7QetbKdoPyAl+hN9rgE"
_ROUND_KEYS = (
    1170614578,
    1024848638,
    1413669199,
    3951632832,
    3528873006,
    2921909214,
    4151847688,
    3997739139,
    1933479194,
    3323781115,
    3888513386,
    460404854,
    3747539722,
    2403641034,
    2615871395,
    2119585428,
    2265697227,
    2035090028,
    2773447226,
    4289380121,
    4217216195,
    2200601443,
    3051914490,
    1579901135,
    1321810770,
    456816404,
    2903323407,
    4065664991,
    330002838,
    3506006750,
    363569021,
    2347096187,
)
_S_BOX = bytes.fromhex(
    "14dff507f802c2d15706e3fdf080de5b"
    "ed097d9de65dfccd5a4f90c79fc5baa7"
    "27259cc6262a2ba8d9990f6750bd47bf"
    "6154f75f24450e230cab1c72b29456b6"
    "20539e6d16ff5eee97554d7cfe12041a"
    "7bb0e8c183ac8f8e961e0a92a23ee0da"
    "c4e501c0d51b6e38e7b48a6bf2bb3678"
    "132c75e4d7cb35effb7f510b8560cc84"
    "29734937f99366307a916a764abe1d10"
    "ae05b1813f71631fa14cf622d30d3c44"
    "cfa0416f52a543a9e13970f49b33ecc8"
    "e93a3d2f6489b9401146eaa3db6caaa6"
    "3b95346918d44ead2d0074e27788ce87"
    "afc3195c79d07e8b034b8d158262f128"
    "9a42b831b52ef35865b7081748bc68b3"
    "d286fac9a459d8cadc32dd988c21ebd6"
)
_FIXED = bytes((48, 53, 57, 48, 53, 51, 102, 55, 100, 49, 53, 101, 48, 49, 100, 55))


def _rotate_left(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (32 - shift))) & 0xFFFFFFFF


def _transform(value: int) -> int:
    data = (value & 0xFFFFFFFF).to_bytes(4, "big")
    result = int.from_bytes(bytes(_S_BOX[byte] for byte in data), "big")
    return (
        result
        ^ _rotate_left(result, 2)
        ^ _rotate_left(result, 10)
        ^ _rotate_left(result, 18)
        ^ _rotate_left(result, 24)
    )


def _encrypt_block(block: bytes) -> bytes:
    words = [0] * 36
    words[:4] = [int.from_bytes(block[i : i + 4], "big") for i in range(0, 16, 4)]
    for index in range(32):
        words[index + 4] = (
            words[index]
            ^ _transform(
                words[index + 1]
                ^ words[index + 2]
                ^ words[index + 3]
                ^ _ROUND_KEYS[index]
            )
        )
    return b"".join(words[index].to_bytes(4, "big") for index in (35, 34, 33, 32))


def _encode(value: int) -> str:
    return "".join(_ALPHABET[(value >> shift) & 63] for shift in (0, 6, 12, 18))


def _preprocess(md5_text: str) -> bytes:
    data = bytearray((secrets.randbelow(127), 0))
    data += md5_text.encode("ascii")
    data += bytes((14,)) * 15
    head = _encrypt_block(
        bytes(data[index] ^ _FIXED[index] ^ 42 for index in range(16))
    )
    output = bytearray(head)
    seed = head
    rest = data[16:48]
    for offset in range(0, len(rest), 16):
        block = bytes(rest[offset + index] ^ seed[index] for index in range(16))
        seed = _encrypt_block(block)
        output += seed
    return bytes(output)


def build_zse_headers(request_uri: str, d_c0: str) -> dict[str, str]:
    """Build signed Zhihu API headers for one request URI.

    Args:
        request_uri: Path plus query string, e.g. ``/api/v4/search_v3?q=x``.
        d_c0: Raw ``d_c0`` cookie value from the same request's Cookie header.

    Returns:
        Headers containing the static ``x-zse-93`` version and ``x-zse-96`` value.
    """
    digest = hashlib.md5(
        f"{_ZSE_VERSION}+{request_uri}+{d_c0}".encode()
    ).hexdigest()
    processed = _preprocess(digest)
    result = []
    current = 0
    for index in range(len(processed)):
        value = processed[len(processed) - index - 1]
        value ^= (58 >> (8 * (index % 4))) & 0xFF
        current |= value << (8 * (index % 3))
        if index % 3 == 2:
            result.append(_encode(current))
            current = 0
    return {"x-zse-93": _ZSE_VERSION, "x-zse-96": "2.0_" + "".join(result)}
