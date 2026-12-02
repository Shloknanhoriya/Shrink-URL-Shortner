"""Sequential Base62 code generation with concurrency-safe unique IDs."""

from app.config import get_settings


_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_BASE = len(_ALPHABET)  # 62


def encode_base62(n: int) -> str:
    """Encode a positive integer to Base62 string."""
    if n == 0:
        return _ALPHABET[0]
    chars = []
    while n > 0:
        n, rem = divmod(n, _BASE)
        chars.append(_ALPHABET[rem])
    return "".join(reversed(chars))


def decode_base62(s: str) -> int:
    """Decode a Base62 string to integer."""
    n = 0
    for ch in s:
        n = n * _BASE + _ALPHABET.index(ch)
    return n


async def generate_code(conn) -> str:
    """
    Generate a unique sequential code using PostgreSQL sequence.
    Returns a 7-character Base62 code that cannot collide with legacy 6-char codes.
    """
    settings = get_settings()
    while True:
        # Get next ID from sequence
        row = await conn.fetchrow("SELECT nextval('link_id_seq') AS id")
        code = encode_base62(row["id"])
        # Pad to 7 characters if needed (shouldn't be needed after sequence_start)
        if len(code) < settings.new_code_length:
            code = _ALPHABET[0] * (settings.new_code_length - len(code)) + code
        # Try to insert - use RETURNING to check if insert succeeded
        result = await conn.fetchrow(
            "INSERT INTO links (code, url, clicks, created_at) VALUES ($1, '', 0, NOW()) ON CONFLICT DO NOTHING RETURNING code",
            code,
        )
        if result:
            return result["code"]
        # If no result, there was a conflict, loop to next ID


async def reserve_code(conn, code: str) -> bool:
    """
    Try to reserve a custom alias code.
    Returns True if reserved successfully, False if already taken.
    """
    result = await conn.fetchrow(
        "INSERT INTO links (code, url, clicks, created_at) VALUES ($1, '', 0, NOW()) ON CONFLICT DO NOTHING RETURNING code",
        code,
    )
    return result is not None


def is_legacy_code(code: str) -> bool:
    """Check if code is a legacy 6-character random code."""
    settings = get_settings()
    return len(code) == settings.legacy_code_length and all(c in _ALPHABET for c in code)