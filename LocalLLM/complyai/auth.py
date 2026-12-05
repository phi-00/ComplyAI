"""Authentication and authorisation for editing stored data.

Model (user decision 2026-12-04): there is no login wall. Reading the data (documents, matrix, findings,
chat) is open to everyone -- a "guest". Editing requires an **admin**: the app's "Admin access" button asks
for an admin login, the server issues a short-lived token, and every write endpoint checks that token before
it changes the database. Logging out, or the token expiring, drops back to read-only.

Passwords are never stored or transmitted in a reversible form. Each password is turned into a one-way,
salted, slow **hash**: Argon2id when argon2-cffi is installed (the current best practice), else stdlib
`hashlib.scrypt` (also OWASP-approved, no extra dependency). The stored string is self-describing -- it
starts with "$argon2id$" or "scrypt$" -- so verification needs no configuration and both schemes can
coexist while accounts are migrated. The channel that carries the password to the server should be HTTPS on
a real deployment; on localhost it never leaves the machine.

Login tokens are random 256-bit strings (`secrets.token_urlsafe`). Only their SHA-256 hash is stored, so a
read of the `sessions` table cannot be replayed as a live login. A token carries the role it was issued with.
"""
import base64
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta

from . import config, store

try:  # preferred: Argon2id
    from argon2 import PasswordHasher
    from argon2.exceptions import InvalidHashError, VerifyMismatchError
    _PH = PasswordHasher()  # argon2-cffi defaults follow the OWASP recommendation
except Exception:  # pragma: no cover - only when argon2-cffi is absent
    _PH = None

    class VerifyMismatchError(Exception):
        pass

    class InvalidHashError(Exception):
        pass

ROLES = ("admin", "guest")


# --- password hashing ------------------------------------------------------------------------------------
def hash_password(password: str, scheme: str | None = None) -> str:
    """One-way hash of a password. Returns a self-describing string ("$argon2id$..." or "scrypt$...")."""
    if not password:
        raise ValueError("password must not be empty")
    scheme = (scheme or config.AUTH_SCHEME).lower()
    if scheme == "argon2" and _PH is not None:
        return _PH.hash(password)
    return _scrypt_hash(password)


def verify_password(password: str, stored: str) -> bool:
    """True if `password` matches the stored hash. Dispatches on the hash's own prefix."""
    if not stored:
        return False
    try:
        if stored.startswith("$argon2"):
            if _PH is None:  # pragma: no cover - argon2 hash but library gone
                return False
            _PH.verify(stored, password)
            return True
        if stored.startswith("scrypt$"):
            return _scrypt_verify(password, stored)
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False
    except Exception:  # pragma: no cover - defensive: any unexpected hash problem is a failed login
        return False
    return False


def needs_rehash(stored: str) -> bool:
    """True if the stored hash was made with weaker parameters than the current preferred scheme."""
    if config.AUTH_SCHEME.lower() == "argon2" and _PH is not None:
        if not stored.startswith("$argon2"):
            return True
        try:
            return _PH.check_needs_rehash(stored)
        except Exception:  # pragma: no cover
            return False
    return not stored.startswith("scrypt$")


# stdlib scrypt fallback: "scrypt$<n>$<r>$<p>$<salt_b64>$<hash_b64>"
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P, _SCRYPT_LEN = 2 ** 15, 8, 1, 32
# scrypt's working set is ~128*N*r bytes (~32 MB here); OpenSSL's default maxmem (32 MiB) is just too small, so set it
_SCRYPT_MAXMEM = 128 * _SCRYPT_N * _SCRYPT_R * 2


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def _scrypt_hash(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
                        dklen=_SCRYPT_LEN, maxmem=_SCRYPT_MAXMEM)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(dk)}"


def _scrypt_verify(password: str, stored: str) -> bool:
    _, n, r, p, salt_b64, hash_b64 = stored.split("$")
    salt, expected = base64.b64decode(salt_b64), base64.b64decode(hash_b64)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p),
                        dklen=len(expected), maxmem=128 * int(n) * int(r) * 2)
    return hmac.compare_digest(dk, expected)  # constant-time


# --- user accounts ---------------------------------------------------------------------------------------
def create_user(st: store.Store, username: str, password: str, role: str = "admin") -> None:
    username = _clean_username(username)
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    if st.one("SELECT 1 FROM users WHERE username=?", (username,)):
        raise ValueError(f"user {username!r} already exists")
    st.insert("users", username=username, role=role, pw_hash=hash_password(password),
              created_at=store.now())
    st.commit()


def set_password(st: store.Store, username: str, password: str) -> None:
    username = _clean_username(username)
    if not st.one("SELECT 1 FROM users WHERE username=?", (username,)):
        raise ValueError(f"no such user {username!r}")
    st.db.execute("UPDATE users SET pw_hash=? WHERE username=?", (hash_password(password), username))
    st.commit()


def set_role(st: store.Store, username: str, role: str) -> None:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    st.db.execute("UPDATE users SET role=? WHERE username=?", (role, _clean_username(username)))
    st.commit()


def delete_user(st: store.Store, username: str) -> None:
    username = _clean_username(username)
    st.db.execute("DELETE FROM users WHERE username=?", (username,))
    st.db.execute("DELETE FROM sessions WHERE username=?", (username,))
    st.commit()


def list_users(st: store.Store):
    return st.q("SELECT username, role, created_at, last_login FROM users ORDER BY username")


def _clean_username(username: str) -> str:
    username = (username or "").strip().lower()
    if not username:
        raise ValueError("username must not be empty")
    return username


# --- login and tokens ------------------------------------------------------------------------------------
def verify_login(st: store.Store, username: str, password: str) -> str | None:
    """Check a username/password. Returns the user's role on success, else None. Transparently upgrades the
    stored hash if it was made with weaker parameters."""
    row = st.one("SELECT username, role, pw_hash FROM users WHERE username=?", (_clean_username(username),))
    if not row or not verify_password(password, row["pw_hash"]):
        return None
    if needs_rehash(row["pw_hash"]):
        st.db.execute("UPDATE users SET pw_hash=? WHERE username=?",
                      (hash_password(password), row["username"]))
    st.db.execute("UPDATE users SET last_login=? WHERE username=?", (store.now(), row["username"]))
    st.commit()
    return row["role"]


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token(st: store.Store, username: str, role: str, ttl_hours: int | None = None) -> str:
    """Create a login token for a user and store only its hash. Returns the clear token (shown once)."""
    token = secrets.token_urlsafe(32)
    ttl = config.TOKEN_TTL_HOURS if ttl_hours is None else ttl_hours
    expires = datetime.now() + timedelta(hours=ttl)
    st.insert("sessions", token_hash=_token_hash(token), username=_clean_username(username), role=role,
              created_at=store.now(), expires_at=expires.isoformat(timespec="seconds"))
    st.commit()
    return token


def check_token(st: store.Store, token: str) -> dict | None:
    """Return {"username", "role"} for a valid, unexpired token, else None. Prunes expired tokens."""
    if not token:
        return None
    row = st.one("SELECT username, role, expires_at FROM sessions WHERE token_hash=?", (_token_hash(token),))
    if not row:
        return None
    if row["expires_at"] and row["expires_at"] < store.now():
        revoke_token(st, token)
        return None
    return {"username": row["username"], "role": row["role"]}


def revoke_token(st: store.Store, token: str) -> None:
    st.db.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
    st.commit()


def prune_expired(st: store.Store) -> int:
    cur = st.db.execute("DELETE FROM sessions WHERE expires_at < ?", (store.now(),))
    st.commit()
    return cur.rowcount


def login(st: store.Store, username: str, password: str) -> dict | None:
    """Verify a login and, on success, issue a token. Returns {"token", "username", "role"} or None."""
    role = verify_login(st, username, password)
    if role is None:
        return None
    return {"token": issue_token(st, username, role), "username": _clean_username(username), "role": role}


# --- authorisation ---------------------------------------------------------------------------------------
def require_admin(st: store.Store, token: str) -> dict:
    """Return the admin's session dict, or raise PermissionError. Use to gate every write endpoint."""
    sess = check_token(st, token)
    if sess is None:
        raise PermissionError("not signed in")
    if sess["role"] != "admin":
        raise PermissionError("admin role required")
    return sess


def is_admin(st: store.Store, token: str) -> bool:
    try:
        require_admin(st, token)
        return True
    except PermissionError:
        return False


# --- audit -----------------------------------------------------------------------------------------------
def record_edit(st: store.Store, username: str, tbl: str, row_id: int, field: str,
                old_value, new_value) -> None:
    """Append one row to the edits audit trail. Call from every edit helper."""
    st.insert("edits", created_at=store.now(), username=username, tbl=tbl, row_id=row_id, field=field,
              old_value="" if old_value is None else str(old_value),
              new_value="" if new_value is None else str(new_value))
    st.commit()
