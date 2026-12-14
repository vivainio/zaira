"""Short-lived WSL credentials in the Linux kernel keyring."""

import ctypes
import errno
import os
from functools import lru_cache

DEFAULT_TTL = 3600
_THREAD_KEYRING = -1
_USER_KEYRING = -4
_OWNER_PERMISSIONS = 0x003F0000
_KEY_TYPE = b"user"
_MISSING = {
    getattr(errno, name, None) for name in ("ENOKEY", "EKEYEXPIRED", "EKEYREVOKED")
}


@lru_cache(maxsize=1)
def _load_keyutils() -> ctypes.CDLL | None:
    try:
        lib = ctypes.CDLL("libkeyutils.so.1", use_errno=True)
    except OSError:
        return None
    lib.add_key.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_int,
    ]
    lib.keyctl_search.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_int,
    ]
    lib.keyctl_read.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
    lib.keyctl_read.restype = ctypes.c_long
    return lib


def _keyutils() -> ctypes.CDLL:
    lib = _load_keyutils()
    if lib is None:
        raise OSError("Linux credential caching requires libkeyutils.so.1")
    return lib


def _checked(result: int) -> int:
    if result == -1:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return result


def _description(target: str) -> bytes:
    return f"zaira:credential-cache:{target}".encode()


def _find(lib: ctypes.CDLL, target: str) -> int:
    return _checked(
        lib.keyctl_search(_USER_KEYRING, _KEY_TYPE, _description(target), 0)
    )


def get(target: str) -> str | None:
    """Return a live cached secret, falling back when the cache is unavailable."""
    try:
        lib = _keyutils()
        key = _find(lib, target)
        size = _checked(lib.keyctl_read(key, None, 0))
        buffer = ctypes.create_string_buffer(size)
        length = _checked(lib.keyctl_read(key, buffer, size))
        if length <= size:
            return buffer.raw[:length].decode()
    except (OSError, UnicodeDecodeError):
        return None
    return None


def store(target: str, secret: str, ttl: int) -> None:
    """Set expiry before publishing the entry to the per-user keyring."""
    if ttl <= 0:
        raise ValueError("Cache lifetime must be positive")
    lib = _keyutils()
    payload = secret.encode()
    key = _checked(
        lib.add_key(
            _KEY_TYPE, _description(target), payload, len(payload), _THREAD_KEYRING
        )
    )
    try:
        _checked(lib.keyctl_setperm(key, _OWNER_PERMISSIONS))
        _checked(lib.keyctl_set_timeout(key, ttl))
        _checked(lib.keyctl_link(key, _USER_KEYRING))
    finally:
        _checked(lib.keyctl_unlink(key, _THREAD_KEYRING))


def clear(target: str) -> None:
    """Remove a cached entry if present."""
    lib = _keyutils()
    try:
        _checked(lib.keyctl_unlink(_find(lib, target), _USER_KEYRING))
    except OSError as exc:
        if exc.errno is None or exc.errno not in _MISSING:
            raise
