"""Passwordless email login + annotator (admin) authentication.

Security model (see the design plan):
- Users log in with an emailed single-use, short-TTL **magic link**; an account is
  created on first login. No passwords.
- Annotators (email in SERVICE_ANNOT_EMAILS) get the 'annotator' role and MUST
  additionally pass **TOTP** (authenticator app) before their admin authority
  (access to any session) is granted (auth_session.totp_ok).
- The login session is **server-side** (auth_session row), addressed by an opaque
  high-entropy id in an httpOnly + SameSite cookie (Secure in production), so it is
  revocable (logout / expiry / account disable). A per-session **CSRF token** must
  accompany every state-changing request (custom header).
- The legacy anonymous capability-URL flow (?token=) is untouched; login is additive.

This module exposes the /api/auth/* blueprint plus helpers reused by app.py for
authorization (`current_auth`, `require_csrf`, `authorize_session`, `record_admin_access`).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import tempfile
import zipfile
from datetime import datetime, timedelta

import pyotp
import qrcode
import redis
from cryptography.fernet import Fernet, InvalidToken
from flask import Blueprint, jsonify, request, send_file
from io import BytesIO
from sqlalchemy import func, select, update

from core.models import (
    AdminAccessAudit,
    AppUser,
    AuthSession,
    Communication,
    HelpAttachment,
    LoginChallenge,
    Session,
)
from core.filenames import UnsafeFileName
from core.helpdesk import (
    HELP_ATTACH_MAX_FILES,
    HELP_ATTACH_MAX_REQUEST,
    AttachmentTooLarge,
    attachment_expiry,
    format_attachment_notice,
    help_attachment_dir,
    human_bytes,
    remove_dir,
    save_attachment,
    validate_attachment_name,
)
from core.site_config import (
    AUTH_SECRET,
    SERVICE_ANNOT_EMAILS,
    SERVICE_HELP_EMAIL,
    SERVICE_HOST,
    SERVICE_LEVEL,
    WORKSPACE_BASE_PATH,
)

auth_bp = Blueprint('auth', __name__)

# --- tunables ---------------------------------------------------------------- #
LOGIN_LINK_TTL = timedelta(minutes=15)      # magic-link / login-code validity
LOGIN_CODE_DIGITS = 6                       # emailed code, typed on the requesting device
LOGIN_CODE_MAX_ATTEMPTS = 5                 # wrong guesses per challenge, then it is burnt
SESSION_IDLE = timedelta(hours=8)           # inactivity timeout
SESSION_ABSOLUTE = timedelta(days=7)        # hard cap regardless of activity
COOKIE_NAME = 'bmrbx_auth'
CSRF_HEADER = 'X-CSRF-Token'
TOTP_ISSUER = 'bmrb_extract'
# Rate limits: (max, window seconds) keyed in Redis.
RL_REQUEST_LOGIN_IP = (20, 3600)
RL_REQUEST_LOGIN_EMAIL = (5, 3600)
RL_VERIFY_IP = (30, 3600)
# Kept separate from RL_VERIFY_IP: a typed code costs several attempts per login.
# These are flood guards; the real control on one login is LOGIN_CODE_MAX_ATTEMPTS.
RL_VERIFY_CODE_IP = (60, 3600)
# Site-wide ceiling, so guessing codes for many accounts from many addresses stays
# hopeless. High enough that one client (capped above) cannot exhaust it alone.
RL_VERIFY_CODE_ALL = (600, 3600)
RL_TOTP_SESSION = (8, 900)                  # TOTP attempts per login session

_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
# Shape of a pending handle, validated before it reaches a query.
_PENDING_ID_RE = re.compile(r'^[A-Za-z0-9_-]{16,64}$')

# Annotator allowlist (normalized).
ANNOT_EMAILS = {e.strip().lower() for e in (SERVICE_ANNOT_EMAILS or '').split(',') if e.strip()}

# --- module state (set by init_auth) ---------------------------------------- #
_session_factory = None   # async_sessionmaker
_send_email = None        # app.py's _send_email(to, subject, content) -> status str
_redis = None


def init_auth(app, session_factory, send_email):
    """Wire the blueprint: DB session factory + app's mailer (injected to avoid a
    circular import) + a Redis client for rate limiting."""
    global _session_factory, _send_email, _redis
    _session_factory = session_factory
    _send_email = send_email
    # Synchronous on purpose: Flask runs each async view in a fresh event loop,
    # and an asyncio client's pooled connections stay bound to the loop that
    # opened them ("Event loop is closed" on the next request). The calls are a
    # sub-millisecond round-trip to the local Redis, so blocking is harmless.
    _redis = redis.Redis(
        host=os.environ.get('AUTH_REDIS_HOST', 'redis'),
        port=int(os.environ.get('AUTH_REDIS_PORT', '6379')),
        db=int(os.environ.get('AUTH_REDIS_DB', '1')),
        decode_responses=True,
        socket_connect_timeout=1,
        socket_timeout=1,
    )
    app.register_blueprint(auth_bp)


# --- crypto / helpers -------------------------------------------------------- #

def _fernet() -> Fernet:
    """Fernet keyed from AUTH_SECRET (for encrypting TOTP secrets at rest)."""
    key = base64.urlsafe_b64encode(hashlib.sha256(AUTH_SECRET.encode()).digest())
    return Fernet(key)


def _encrypt(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode()).decode()


def _decrypt(ciphertext: str) -> str:
    return _fernet().decrypt(ciphertext.encode()).decode()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_login_code() -> str:
    """Uniform one-time code for the cross-device login path. randbelow avoids the
    modulo bias of randrange-on-a-power-of-ten, and the zero pad keeps leading
    zeros so every code is exactly LOGIN_CODE_DIGITS long."""
    return f'{secrets.randbelow(10 ** LOGIN_CODE_DIGITS):0{LOGIN_CODE_DIGITS}d}'


def _hash_code(pending_id: str, code: str) -> str:
    """Keyed hash of an emailed login code, bound to its pending handle.

    HMAC rather than the bare SHA-256 used for token_hash: a 6-digit code has only
    10**6 preimages, so a plain digest in a database dump would be reversible by
    inspection. Mixing in the handle also stops one digest being replayed against
    a different pending login."""
    return hmac.new(AUTH_SECRET.encode(), f'{pending_id}:{code}'.encode(),
                    hashlib.sha256).hexdigest()


def _norm_email(email: str) -> str:
    return (email or '').strip().lower()


def _now() -> datetime:
    return datetime.now()  # naive, matches the TIMESTAMP columns used elsewhere


def _secure_cookie() -> bool:
    # Secure in production; relaxed in development so it works without HTTPS.
    return SERVICE_LEVEL == 'production'


async def _rate_ok(key: str, limit: int, window: int) -> bool:
    """Redis fixed-window counter. Fails OPEN if Redis is unavailable (single-use
    short-TTL tokens + TOTP remain the primary controls).

    INCR and EXPIRE go in one MULTI/EXEC, and EXPIRE NX arms the window on
    whichever call finds the key without a TTL — so a counter can never be left
    immortal (which would lock the limit shut for good)."""
    if _redis is None:
        return True
    try:
        pipe = _redis.pipeline(transaction=True)
        pipe.incr(key)
        pipe.expire(key, window, nx=True)
        n, _ = pipe.execute()
        return n <= limit
    except Exception:  # noqa: BLE001 — availability over strictness
        return True


def _set_cookie(resp, sid: str):
    resp.set_cookie(
        COOKIE_NAME, sid, max_age=int(SESSION_ABSOLUTE.total_seconds()),
        httponly=True, secure=_secure_cookie(), samesite='Lax', path='/',
    )


def _clear_cookie(resp):
    resp.set_cookie(COOKIE_NAME, '', max_age=0, httponly=True,
                    secure=_secure_cookie(), samesite='Lax', path='/')


# --- shared auth resolution / CSRF (reused by app.py) ------------------------ #

async def current_auth(db):
    """Resolve the caller's login from the cookie. Returns (auth_session, app_user)
    or (None, None). Enforces revocation, absolute + idle expiry; refreshes
    last_seen_at. Does NOT enforce TOTP — callers check `totp_ok` for admin power."""
    sid = request.cookies.get(COOKIE_NAME)
    if not sid:
        return None, None
    row = (
        await db.execute(select(AuthSession).where(AuthSession.id == sid))
    ).scalar_one_or_none()
    if row is None or row.revoked:
        return None, None
    now = _now()
    if row.absolute_expiry < now or (row.last_seen_at and row.last_seen_at + SESSION_IDLE < now):
        return None, None
    user = (
        await db.execute(select(AppUser).where(AppUser.id == row.user_id))
    ).scalar_one_or_none()
    if user is None or user.disabled:
        return None, None
    await db.execute(update(AuthSession).where(AuthSession.id == sid).values(last_seen_at=now))
    await db.commit()
    return row, user


def csrf_valid(auth_session) -> bool:
    """Constant-time compare of the request's CSRF header to the session token."""
    if auth_session is None:
        return False
    sent = request.headers.get(CSRF_HEADER, '')
    return bool(sent) and hmac.compare_digest(sent, auth_session.csrf_token or '')


def is_admin(auth_session, user) -> bool:
    """Full annotator (admin) authority = annotator role AND TOTP satisfied."""
    return bool(user and user.role == 'annotator' and auth_session and auth_session.totp_ok)


async def record_admin_access(db, user, session_row, action: str):
    """Audit one annotator access to a session they do not own."""
    await db.execute(AdminAccessAudit.__table__.insert().values(
        annotator_id=user.id,
        session_token=session_row.token if session_row is not None else None,
        conversion_id=session_row.conversion_id if session_row is not None else None,
        action=action,
        client_ip=request.remote_addr,
    ))
    await db.commit()


async def session_by_token(db, token, action='access'):
    """Resolve a session for a token-scoped request. First match session.token
    (the normal capability — anonymous, owner, or anyone the token was shared
    with, unchanged). If that misses, and the caller is a logged-in annotator
    (TOTP-satisfied), match session.token_admin — the admin per-session handle —
    and audit it. Returns the Session row or None. Used by app.py's read
    endpoints to give annotators token_admin access without a shared secret."""
    row = (
        await db.execute(select(Session).where(Session.token == token))
    ).scalar_one_or_none()
    if row is not None:
        return row
    auth_session, user = await current_auth(db)
    if is_admin(auth_session, user):
        row = (
            await db.execute(select(Session).where(Session.token_admin == token))
        ).scalar_one_or_none()
        if row is not None:
            await record_admin_access(db, user, row, action)
            return row
    return None


async def authorize_session(db, session_row, auth_session, user, action='access'):
    """Authorization decision for a session-scoped request. Allow when:
      - the session is anonymous (user_id NULL) — legacy capability flow, or
      - the caller owns it, or
      - the caller is an admin annotator (audited).
    Returns True/False. (The caller must already have matched the session token.)"""
    if session_row is None:
        return False
    if session_row.user_id is None:
        return True
    if user is not None and str(session_row.user_id) == str(user.id):
        return True
    if is_admin(auth_session, user):
        await record_admin_access(db, user, session_row, action)
        return True
    return False


# --- endpoints --------------------------------------------------------------- #

@auth_bp.route('/api/auth/request_login', methods=['POST'])
async def request_login():
    """Email a single-use sign-in link *and* a single-use code, and hand the caller
    an opaque pending handle for the code.

    The two credentials back one challenge row, for the common case where the files
    live on a workstation but the mail is read on a phone: clicking the link signs
    in the device that opened the mail, while typing the code signs in the device
    that asked for it. Whichever is spent first consumes the challenge.

    Always returns a generic 200 (no account enumeration). Rate-limited per IP and
    per email."""
    body = request.get_json(silent=True) or {}
    email = _norm_email(body.get('email'))
    # Optional session the requester wants adopted once they authenticate — carried
    # with the challenge so it survives the login round-trip (even a magic link
    # opened on another device). Only acted on at verify, for an unowned session.
    claim_token = (body.get('claim_token') or '').strip() or None
    # Minted before any branch below and returned unconditionally — for a malformed
    # address and a rate-limited request too — so the response still says nothing
    # about the address.
    pending_id = secrets.token_urlsafe(24)
    generic = {
        'ok': True,
        'message': 'If that address can sign in, a login link has been sent.',
        'pending_id': pending_id,
        'expires_in': int(LOGIN_LINK_TTL.total_seconds()),
    }

    if not _EMAIL_RE.match(email):
        return generic, 200  # never reveal validity
    ip = request.remote_addr or 'unknown'
    if not await _rate_ok(f'auth:rl:reqip:{ip}', *RL_REQUEST_LOGIN_IP):
        return generic, 200
    if not await _rate_ok(f'auth:rl:reqemail:{email}', *RL_REQUEST_LOGIN_EMAIL):
        return generic, 200

    token = secrets.token_urlsafe(32)
    code = _new_login_code()
    async with _session_factory() as db:
        now = _now()
        # Supersede any still-live challenge for this address, so at most one
        # link/code pair is ever valid per account. Bounds online guessing, and
        # makes "Resend" mean "replace" rather than "add another guessable code".
        await db.execute(update(LoginChallenge).where(
            LoginChallenge.email == email,
            LoginChallenge.consumed_at.is_(None),
            LoginChallenge.expires_at > now,
        ).values(consumed_at=now))
        await db.execute(LoginChallenge.__table__.insert().values(
            email=email, token_hash=_hash_token(token), purpose='login',
            expires_at=now + LOGIN_LINK_TTL, claim_token=claim_token,
            pending_id=pending_id, code_hash=_hash_code(pending_id, code),
        ))
        await db.commit()

    # The handle rides along in the link so the landing page can tell the browser
    # that asked for it from a browser that merely opened the mail (see verify()).
    link = f'https://{SERVICE_HOST}/login/verify?c={token}&p={pending_id}'
    minutes = int(LOGIN_LINK_TTL.total_seconds() // 60)
    subject = 'bmrb_extract sign-in code'
    content = (
        'Signing in to bmrb_extract.\n\n'
        'READING THIS ON YOUR PHONE OR ANOTHER COMPUTER?\n'
        'Type this code into the browser tab where you started signing in:\n\n'
        f'    {code}\n\n'
        'READING THIS ON THE COMPUTER YOU STARTED FROM?\n'
        'Just open this link:\n\n'
        f'    {link}\n\n'
        f'The code and the link are both valid for {minutes} minutes and can be used\n'
        'once — using either one immediately cancels the other.\n\n'
        'If you did not request this, you can ignore this email.'
    )
    if _send_email is not None:
        _send_email(email, subject, content)
    return generic, 200


async def _establish_login(db, ch, now):
    """Consume a login challenge and establish the login session behind it.

    Shared by the two ways a challenge can be spent — the emailed link
    (/api/auth/verify) and the emailed code (/api/auth/verify_code) — so a
    cross-device login is indistinguishable from a same-device one, right down to
    totp_ok=False for annotators.

    Stamps consumed_at (single-use: this is what makes the link and the code two
    credentials over ONE challenge), resolves or creates the user and re-syncs
    their role, mints a brand-new auth_session (anti-fixation), and adopts
    ch.claim_token if it still points at an unowned session.

    Returns (sid, payload) on success, or (None, (body, status)) when the login
    must be refused — the caller returns that second element unchanged.
    """
    # Single-use: consume immediately.
    await db.execute(update(LoginChallenge).where(LoginChallenge.id == ch.id)
                     .values(consumed_at=now))

    email = _norm_email(ch.email)
    user = (
        await db.execute(select(AppUser).where(AppUser.email == email))
    ).scalar_one_or_none()
    role = 'annotator' if email in ANNOT_EMAILS else 'user'
    if user is None:
        await db.execute(AppUser.__table__.insert().values(email=email, role=role))
        user = (
            await db.execute(select(AppUser).where(AppUser.email == email))
        ).scalar_one()
    else:
        # Keep the role in sync with the current allowlist.
        if user.role != role:
            await db.execute(update(AppUser).where(AppUser.id == user.id).values(role=role))
            user.role = role
        if user.disabled:
            await db.commit()
            return None, ({'error': 'account disabled'}, 403)
    await db.execute(update(AppUser).where(AppUser.id == user.id).values(last_login_at=now))

    # Fresh login session (anti-fixation: brand-new id). Users are fully
    # authenticated immediately; annotators require the TOTP step next.
    sid = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(32)
    await db.execute(AuthSession.__table__.insert().values(
        id=sid, user_id=user.id, csrf_token=csrf,
        totp_ok=(role != 'annotator'),
        absolute_expiry=now + SESSION_ABSOLUTE,
        client_ip=request.remote_addr, user_agent=request.headers.get('User-Agent', ''),
    ))

    # Adopt the session the requester bound to this challenge (they held its
    # token when requesting the link). Survives the login round-trip / a link
    # opened on another device. Only an unowned, non-expired session is claimed.
    claimed_session = False
    if ch.claim_token:
        s = (
            await db.execute(select(Session).where(Session.token == ch.claim_token))
        ).scalar_one_or_none()
        if (s is not None and s.user_id is None
                and s.status != 'expired' and s.token_expiry >= now):
            await db.execute(update(Session).where(Session.token == ch.claim_token)
                             .values(user_id=user.id))
            claimed_session = True
    await db.commit()

    return sid, {
        'authenticated': True,
        'email': email,
        'role': role,
        'csrf_token': csrf,
        'totp_required': role == 'annotator',
        'totp_enrolled': bool(user.totp_enrolled),
        'claimed_session': claimed_session,
    }


@auth_bp.route('/api/auth/verify', methods=['POST'])
async def verify():
    """Consume a magic-link token, create/find the user, and issue a login session
    cookie. Annotators still need TOTP before admin authority (totp_ok stays False).

    Body: { c, cross_device? }. The landing page sets cross_device when it is not
    the browser that asked for the link (see request_login for the handle it
    matches on)."""
    ip = request.remote_addr or 'unknown'
    if not await _rate_ok(f'auth:rl:verifyip:{ip}', *RL_VERIFY_IP):
        return {'error': 'too many attempts, please retry later'}, 429

    body = request.get_json(silent=True) or {}
    token = body.get('c') or request.args.get('c') or ''
    cross_device = bool(body.get('cross_device'))
    if not token:
        return {'error': 'invalid or expired link'}, 400
    token_hash = _hash_token(token)

    async with _session_factory() as db:
        now = _now()
        ch = (
            await db.execute(
                select(LoginChallenge).where(
                    LoginChallenge.token_hash == token_hash,
                    LoginChallenge.consumed_at.is_(None),
                    LoginChallenge.expires_at > now,
                )
            )
        ).scalar_one_or_none()
        if ch is None:
            return {'error': 'invalid or expired link'}, 400
        # An annotator's second factor belongs on the device they started from, so
        # a login may not be completed on a device that merely opened the mail.
        # Decided from ANNOT_EMAILS — no DB lookup, and it works for an annotator
        # who has never logged in. The challenge is deliberately left unconsumed so
        # the emailed code still works where the user is actually sitting.
        if cross_device and _norm_email(ch.email) in ANNOT_EMAILS:
            return {'error': 'annotator_must_use_code'}, 403
        sid, payload = await _establish_login(db, ch, now)
        if sid is None:
            return payload
    resp = jsonify(payload)
    _set_cookie(resp, sid)
    return resp


@auth_bp.route('/api/auth/verify_code', methods=['POST'])
async def verify_code():
    """Consume the emailed code and issue the session cookie on THIS response.

    The cross-device path: the mail is read on a phone, but the cookie is minted
    for the workstation that asked for it — which is also what puts an annotator's
    TOTP prompt on the workstation rather than the phone.

    Body: { pending_id, code }. Every failure returns the same generic 400, so
    nothing distinguishes a bad handle from a bad code from a burnt one. The
    attempt cap in particular must not answer 429: a rate-limit response keyed to a
    handle would confirm the handle exists.

    Guessing budget: LOGIN_CODE_MAX_ATTEMPTS per challenge, and
    RL_REQUEST_LOGIN_EMAIL caps challenges at 5/hour/email, so at most ~25 guesses
    per hour against 10**LOGIN_CODE_DIGITS, on a code that dies in LOGIN_LINK_TTL.
    """
    invalid = ({'error': 'invalid or expired code'}, 400)
    ip = request.remote_addr or 'unknown'
    if (not await _rate_ok(f'auth:rl:verifycodeip:{ip}', *RL_VERIFY_CODE_IP)
            or not await _rate_ok('auth:rl:verifycodeall', *RL_VERIFY_CODE_ALL)):
        return {'error': 'too many attempts, please retry later'}, 429

    body = request.get_json(silent=True) or {}
    pending_id = (body.get('pending_id') or '').strip()
    code = re.sub(r'\D', '', body.get('code') or '')  # tolerate '123 456'
    if not _PENDING_ID_RE.match(pending_id) or len(code) != LOGIN_CODE_DIGITS:
        return invalid

    async with _session_factory() as db:
        now = _now()
        # Count the attempt atomically BEFORE comparing, so a race or an abandoned
        # request still burns a try.
        row = (
            await db.execute(
                update(LoginChallenge)
                .where(
                    LoginChallenge.pending_id == pending_id,
                    LoginChallenge.consumed_at.is_(None),
                    LoginChallenge.expires_at > now,
                )
                .values(attempts=LoginChallenge.attempts + 1)
                .returning(LoginChallenge.id, LoginChallenge.attempts,
                           LoginChallenge.code_hash)
            )
        ).first()
        await db.commit()
        if row is None:
            return invalid
        challenge_id, attempts, code_hash = row
        if attempts > LOGIN_CODE_MAX_ATTEMPTS:
            # Burn the challenge outright — the emailed link dies with it.
            await db.execute(update(LoginChallenge).where(LoginChallenge.id == challenge_id)
                             .values(consumed_at=now))
            await db.commit()
            return invalid
        if not hmac.compare_digest(code_hash or '', _hash_code(pending_id, code)):
            return invalid

        ch = (
            await db.execute(
                select(LoginChallenge).where(
                    LoginChallenge.id == challenge_id,
                    LoginChallenge.consumed_at.is_(None),
                    LoginChallenge.expires_at > now,
                )
            )
        ).scalar_one_or_none()
        if ch is None:  # link spent, or the challenge expired mid-flight
            return invalid
        sid, payload = await _establish_login(db, ch, now)
        if sid is None:
            return payload
    resp = jsonify(payload)
    _set_cookie(resp, sid)
    return resp


@auth_bp.route('/api/auth/me', methods=['GET'])
async def me():
    """Current auth state for the frontend."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'authenticated': False}, 200
        return {
            'authenticated': True,
            'email': user.email,
            'role': user.role,
            'csrf_token': auth_session.csrf_token,
            'totp_required': user.role == 'annotator' and not auth_session.totp_ok,
            'totp_enrolled': bool(user.totp_enrolled),
        }, 200


@auth_bp.route('/api/auth/totp/enroll', methods=['POST'])
async def totp_enroll():
    """Begin TOTP enrollment for an annotator who has not enrolled yet: generate a
    secret (stored encrypted, not yet active) and return the otpauth URI + QR PNG."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None or user.role != 'annotator':
            return {'error': 'not authorized'}, 403
        if not csrf_valid(auth_session):
            return {'error': 'invalid CSRF token'}, 403
        if user.totp_enrolled:
            return {'error': 'already enrolled'}, 409
        secret = pyotp.random_base32()
        await db.execute(update(AppUser).where(AppUser.id == user.id)
                         .values(totp_secret=_encrypt(secret)))
        await db.commit()
        uri = pyotp.TOTP(secret).provisioning_uri(name=user.email, issuer_name=TOTP_ISSUER)
    img = qrcode.make(uri)
    buf = BytesIO()
    img.save(buf, format='PNG')
    qr_data_uri = 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode()
    return {'otpauth_uri': uri, 'qr': qr_data_uri}, 200


@auth_bp.route('/api/auth/totp/verify', methods=['POST'])
async def totp_verify():
    """Verify a 6-digit TOTP code; on success mark the login session totp_ok (and
    finalize enrollment on first use). Rate-limited per session."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None or user.role != 'annotator' or auth_session is None:
            return {'error': 'not authorized'}, 403
        if not csrf_valid(auth_session):
            return {'error': 'invalid CSRF token'}, 403
        if not await _rate_ok(f'auth:rl:totp:{auth_session.id}', *RL_TOTP_SESSION):
            return {'error': 'too many attempts, please retry later'}, 429
        if not user.totp_secret:
            return {'error': 'not enrolled'}, 409
        code = str((request.get_json(silent=True) or {}).get('code', '')).strip()
        try:
            secret = _decrypt(user.totp_secret)
        except InvalidToken:
            return {'error': 'server misconfiguration'}, 500
        if not code or not pyotp.TOTP(secret).verify(code, valid_window=1):
            return {'error': 'invalid code'}, 401
        if not user.totp_enrolled:
            await db.execute(update(AppUser).where(AppUser.id == user.id)
                             .values(totp_enrolled=True))
        await db.execute(update(AuthSession).where(AuthSession.id == auth_session.id)
                         .values(totp_ok=True))
        await db.commit()
    return {'ok': True, 'role': 'annotator'}, 200


@auth_bp.route('/api/auth/logout', methods=['POST'])
async def logout():
    """Revoke the current login session and clear the cookie."""
    sid = request.cookies.get(COOKIE_NAME)
    if sid:
        async with _session_factory() as db:
            await db.execute(update(AuthSession).where(AuthSession.id == sid).values(revoked=True))
            await db.commit()
    resp = jsonify({'ok': True})
    _clear_cookie(resp)
    return resp


@auth_bp.route('/api/auth/claim_session', methods=['POST'])
async def claim_session():
    """Link the caller's account to a session they started anonymously.

    The caller must be logged in and possess the session's own capability `token`
    (proving they are the legitimate anonymous holder). Only an unowned, non-expired
    session can be claimed; a session already owned by someone else is never
    reassigned. Idempotent when the caller already owns it.

    Matches the real `token` only (never `token_admin`): claiming is the anonymous
    holder adopting their own session, not audited admin access."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'error': 'authentication required'}, 401
        if not csrf_valid(auth_session):
            return {'error': 'invalid CSRF token'}, 403
        token = (request.get_json(silent=True) or {}).get('token')
        if not token:
            return {'error': 'token is required'}, 400
        row = (
            await db.execute(select(Session).where(Session.token == token))
        ).scalar_one_or_none()
        if row is None:
            return {'error': 'session not found'}, 404
        if str(row.user_id or '') == str(user.id):
            return {'ok': True, 'already_owned': True}, 200
        if row.user_id is not None:
            return {'error': 'session already belongs to another account'}, 409
        if row.status == 'expired' or row.token_expiry < _now():
            return {'error': 'session has expired'}, 410
        await db.execute(update(Session).where(Session.token == token).values(user_id=user.id))
        await db.commit()
    return {'ok': True}, 200


def _session_view(row, *, admin=False):
    """Serialize a session for the listing. Own rows expose the token (to reopen);
    admin (scope=all) rows expose token_admin instead (the audited admin handle)."""
    view = {
        'conversion_id': row.conversion_id,
        'public_id': f'C_{row.conversion_id}' if row.conversion_id is not None else None,
        'status': row.status,
        'target_depsys': row.target_depsys,
        'created_at': row.created_at.isoformat() if row.created_at else None,
        'token_expiry': row.token_expiry.isoformat() if row.token_expiry else None,
        'approved': bool(row.approved),
        'downloaded': bool(row.downloaded),
    }
    view['token_admin' if admin else 'token'] = str(row.token_admin if admin else row.token)
    return view


@auth_bp.route('/api/sessions', methods=['GET'])
async def list_sessions():
    """List the caller's own sessions. An annotator may pass ?scope=all to list
    every session (audited) — each row carries token_admin for the audited admin
    open, not the user's token."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'error': 'authentication required'}, 401
        scope_all = request.args.get('scope') == 'all' and is_admin(auth_session, user)
        if scope_all:
            rows = (
                await db.execute(select(Session).order_by(Session.created_at.desc()).limit(500))
            ).scalars().all()
            await record_admin_access(db, user, None, 'list_all_sessions')
            return {'sessions': [_session_view(r, admin=True) for r in rows], 'scope': 'all'}, 200
        rows = (
            await db.execute(
                select(Session).where(Session.user_id == user.id).order_by(Session.created_at.desc())
            )
        ).scalars().all()
        return {'sessions': [_session_view(r) for r in rows], 'scope': 'own'}, 200


@auth_bp.route('/api/admin/workspace_zip', methods=['GET'])
async def admin_workspace_zip():
    """Annotator only: stream the whole conversion workspace
    (<WORKSPACE_BASE_PATH>/<conversion_id>/ — cache/ plus every run's
    input/output/log) as <conversion_id>_WHOLE.zip, for troubleshooting. A run's
    work/ is left out: during a run its driver scripts carry AUTH_SECRET.

    Requires the login cookie and TOTP-verified annotator authority; the ?token=
    capability URL is not accepted. Each download is audited. The zip is built in
    an anonymous temp file (not in memory) and removed when the response closes."""
    try:
        cid = int(request.args.get('conversion_id', ''))
    except ValueError:
        return {'error': 'conversion_id is required'}, 400
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'error': 'authentication required'}, 401
        if not is_admin(auth_session, user):
            return {'error': 'annotator authority required'}, 403
        session_row = (
            await db.execute(select(Session).where(Session.conversion_id == cid))
        ).scalar_one_or_none()
        if session_row is None:
            return {'error': 'session not found'}, 404
        base = os.path.realpath(WORKSPACE_BASE_PATH)
        root = os.path.realpath(os.path.join(base, str(cid)))
        if os.path.dirname(root) != base or not os.path.isdir(root):
            return {'error': 'workspace not available'}, 404
        await record_admin_access(db, user, session_row, 'workspace_zip')

    fh = tempfile.TemporaryFile()
    try:
        with zipfile.ZipFile(fh, 'w', zipfile.ZIP_DEFLATED) as zf:
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                if os.path.dirname(dirpath) == root and 'work' in dirnames:
                    dirnames.remove('work')  # <run_number>/work: holds AUTH_SECRET mid-run
                dirnames.sort()
                for name in sorted(filenames):
                    path = os.path.join(dirpath, name)
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    arcname = os.path.join(str(cid), os.path.relpath(path, root))
                    try:
                        zf.write(path, arcname=arcname)
                    except OSError:
                        continue  # vanished/unreadable mid-walk: best-effort
        fh.seek(0)
    except Exception:
        fh.close()
        raise
    resp = send_file(fh, mimetype='application/zip', as_attachment=True,
                     download_name=f'{cid}_WHOLE.zip', conditional=False)
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


async def _next_ordinal(db, conversion_id):
    n = (
        await db.execute(
            select(func.max(Communication.ordinal)).where(Communication.conversion_id == conversion_id)
        )
    ).scalar_one_or_none()
    return (n or 0) + 1


def _help_payload():
    """Body of a help-desk post: multipart (fields + 'files') when attachments are
    sent, JSON otherwise. Returns (fields, files, error_response_or_None).
    The size check runs before Werkzeug parses (and spools) the body."""
    if request.mimetype != 'multipart/form-data':
        return (request.get_json(silent=True) or {}), [], None
    if request.content_length is not None and request.content_length > HELP_ATTACH_MAX_REQUEST:
        return None, None, ({'error': f'attachments are limited to {HELP_ATTACH_MAX_FILES} files '
                                      f'of {human_bytes(HELP_ATTACH_MAX_REQUEST // HELP_ATTACH_MAX_FILES)} each'}, 413)
    # An empty <input type=file> still posts one part with an empty name; skip it.
    files = [f for f in request.files.getlist('files') if f and f.filename]
    if len(files) > HELP_ATTACH_MAX_FILES:
        return None, None, ({'error': f'at most {HELP_ATTACH_MAX_FILES} attachments per message'}, 400)
    for f in files:
        try:
            validate_attachment_name(f.filename)
        except UnsafeFileName:
            return None, None, ({'error': f'invalid attachment {f.filename!r}'}, 400)
    return request.form, files, None


async def _store_attachments(db, conversion_id, comm_ordinal, files, session_expiry):
    """Write the message's attachments to disk and insert their help_attachment
    rows (in the caller's transaction). Returns [(name, size, expires_at)] for the
    mail notice. On any failure the caller must roll back and remove_dir() the
    message directory."""
    if not files:
        return []
    dest = help_attachment_dir(conversion_id, comm_ordinal)
    expires_at = attachment_expiry(_now(), session_expiry)
    saved = []
    for n, f in enumerate(files, start=1):
        name = validate_attachment_name(f.filename)
        path, size, digest = save_attachment(f.stream, dest, n, name)
        await db.execute(HelpAttachment.__table__.insert().values(
            conversion_id=conversion_id, comm_ordinal=comm_ordinal, ordinal=n,
            original_name=name, stored_path=path, file_size=size, sha256=digest,
            uploaded_at=_now(), expires_at=expires_at,
        ))
        saved.append((name, size, expires_at))
    return saved


def _attachment_error(exc):
    if isinstance(exc, AttachmentTooLarge):
        return {'error': 'attachment exceeds the permitted size'}, 413
    return {'error': 'invalid attachment'}, 400


async def _attachments_by_message(db, conversion_ids):
    """{(conversion_id, comm_ordinal): [attachment view, ...]} for the threads."""
    ids = {c for c in conversion_ids if c is not None}
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(HelpAttachment)
            .where(HelpAttachment.conversion_id.in_(ids))
            .order_by(HelpAttachment.ordinal.asc())
        )
    ).scalars().all()
    now = _now()
    out = {}
    for a in rows:
        out.setdefault((a.conversion_id, a.comm_ordinal), []).append({
            'ordinal': a.ordinal,
            'name': a.original_name,
            'size': a.file_size,
            'expires_at': a.expires_at.isoformat() if a.expires_at else None,
            'expired': a.expired_at is not None or (a.expires_at is not None and a.expires_at < now),
        })
    return out


@auth_bp.route('/api/help/inquiry', methods=['POST'])
async def help_inquiry():
    """A logged-in user files a help-desk inquiry about one of their sessions
    (Terms #5). Logged as a communication row and emailed to the help address.
    Requires the session to have a conversion_id (i.e. it has been processed)."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'error': 'authentication required'}, 401
        if not csrf_valid(auth_session):
            return {'error': 'invalid CSRF token'}, 403
        body, files, err = _help_payload()
        if err is not None:
            return err
        token = body.get('token')
        subject = (body.get('subject') or '').strip()
        content = (body.get('content') or '').strip()
        if not token or not subject or not content:
            return {'error': 'token, subject and content are required'}, 400
        row = (
            await db.execute(select(Session).where(Session.token == token))
        ).scalar_one_or_none()
        if row is None:
            return {'error': 'session not found'}, 404
        # The inquiry must be about the caller's own session.
        if row.user_id is None or str(row.user_id) != str(user.id):
            return {'error': 'not authorized for this session'}, 403
        if row.conversion_id is None:
            return {'error': 'process the session before contacting support'}, 409
        ordinal = await _next_ordinal(db, row.conversion_id)
        await db.execute(Communication.__table__.insert().values(
            conversion_id=row.conversion_id, ordinal=ordinal,
            subject=subject, content=content, email_address=user.email,
            from_admin=False, is_help_desk=True,
        ))
        # Plain locals: a rollback expires `row`, and an async session cannot lazy-load.
        cid, msg_dir = row.conversion_id, help_attachment_dir(row.conversion_id, ordinal)
        try:
            saved = await _store_attachments(db, cid, ordinal, files, row.token_expiry)
        except (UnsafeFileName, AttachmentTooLarge) as exc:
            await db.rollback()
            remove_dir(msg_dir)
            return _attachment_error(exc)
        except Exception:
            await db.rollback()
            remove_dir(msg_dir)
            raise
        # The user is up to date with their own thread after posting.
        await db.execute(update(Session).where(Session.token == token)
                         .values(help_user_seen_at=_now()))
        try:
            await db.commit()
        except Exception:
            remove_dir(msg_dir)
            raise
    if _send_email is not None:
        _send_email(SERVICE_HELP_EMAIL, f'[Help desk] C_{cid}: {subject}',
                    f'From: {user.email}\nConversion: C_{cid}\n\n{content}'
                    + format_attachment_notice(saved, SERVICE_HOST))
    return {'ok': True}, 200


@auth_bp.route('/api/help/inquiries', methods=['GET'])
async def help_inquiries():
    """Annotator view: all help-desk threads (communication rows)."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if not is_admin(auth_session, user):
            return {'error': 'not authorized'}, 403
        rows = (
            await db.execute(
                select(Communication)
                .where(Communication.is_help_desk.is_(True))
                .order_by(Communication.conversion_id.desc(), Communication.ordinal.asc())
                .limit(1000)
            )
        ).scalars().all()
        atts = await _attachments_by_message(db, {r.conversion_id for r in rows})
        items = [_message_view(r, atts) for r in rows]
        # Per-thread addressed/resolved state, so the annotator page can split the
        # list into 'Needs reply' / 'Addressed' without a second round trip.
        states = await _help_thread_states(db)
        threads = [{'conversion_id': cid, 'public_id': f'C_{cid}', **st}
                   for cid, st in sorted(states.items(), reverse=True)]
        return {'inquiries': items, 'threads': threads}, 200


async def _help_thread_states(db):
    """Per-conversation help-desk state for the annotator views.

    'answered' is true while the newest message in the thread is an annotator
    reply; 'resolved' is true while session.help_resolved_at is no older than the
    newest user inquiry, so a fresh inquiry reopens a thread that was closed
    without a reply. A thread is addressed -- out of the annotator queue -- when
    either holds. Both /api/help/inquiries and /api/help/unread derive from this
    helper so the 'Needs reply' group and the topbar badge can never disagree.

    Returns {conversion_id: {answered, resolved, resolved_at}}."""
    rows = (
        await db.execute(
            select(
                Communication.conversion_id,
                Communication.ordinal,
                Communication.from_admin,
                Communication.sent_at,
            ).where(Communication.is_help_desk.is_(True))
        )
    ).all()
    latest = {}     # conversion_id -> (max ordinal, from_admin of that row)
    last_user = {}  # conversion_id -> sent_at of the newest user inquiry
    for cid, ordi, from_admin, sent_at in rows:
        if cid not in latest or ordi > latest[cid][0]:
            latest[cid] = (ordi, from_admin)
        if not from_admin and sent_at is not None and (
                cid not in last_user or sent_at > last_user[cid]):
            last_user[cid] = sent_at
    if not latest:
        return {}
    marks = dict(
        (
            await db.execute(
                select(Session.conversion_id, Session.help_resolved_at)
                .where(Session.conversion_id.in_(latest.keys()))
            )
        ).all()
    )
    states = {}
    for cid, (_, from_admin) in latest.items():
        at, asked = marks.get(cid), last_user.get(cid)
        states[cid] = {
            'answered': bool(from_admin),
            'resolved': at is not None and (asked is None or at >= asked),
            'resolved_at': at.isoformat() if at else None,
        }
    return states


def _message_view(r, attachments=None):
    """Serialize one help-desk communication row for the frontend.
    `attachments` is the map built by _attachments_by_message()."""
    return {
        'conversion_id': r.conversion_id,
        'public_id': f'C_{r.conversion_id}',
        'ordinal': r.ordinal,
        'subject': r.subject,
        'content': r.content,
        'email_address': r.email_address,
        'sent_at': r.sent_at.isoformat() if r.sent_at else None,
        'from_admin': bool(r.from_admin),
        'attachments': (attachments or {}).get((r.conversion_id, r.ordinal), []),
    }


@auth_bp.route('/api/help/thread', methods=['GET'])
async def help_thread():
    """Return the help-desk message thread (the caller's inquiries + annotator
    replies) for one of the caller's own sessions, newest first. Owner-only."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'error': 'authentication required'}, 401
        token = request.args.get('token')
        if not token:
            return {'error': 'token is required'}, 400
        row = (
            await db.execute(select(Session).where(Session.token == token))
        ).scalar_one_or_none()
        if row is None:
            return {'error': 'session not found'}, 404
        if row.user_id is None or str(row.user_id) != str(user.id):
            return {'error': 'not authorized for this session'}, 403
        if row.conversion_id is None:
            return {'messages': []}, 200
        rows = (
            await db.execute(
                select(Communication)
                .where(
                    Communication.conversion_id == row.conversion_id,
                    Communication.is_help_desk.is_(True),
                )
                .order_by(Communication.ordinal.desc())
            )
        ).scalars().all()
        atts = await _attachments_by_message(db, {row.conversion_id})
        # Opening the thread marks all replies seen (clears the new-reply badge).
        await db.execute(update(Session).where(Session.token == token)
                         .values(help_user_seen_at=_now()))
        await db.commit()
        return {'messages': [_message_view(r, atts) for r in rows]}, 200


@auth_bp.route('/api/help/unread', methods=['GET'])
async def help_unread():
    """Notification state for the bell badge + row highlighting (per site).

    - annotator: sessions whose latest help-desk message is a user inquiry with no
      reply after it and which no annotator has marked resolved (awaiting a reply
      on this site); i.e. exactly the 'Needs reply' group of the help-desk page.
    - user: own sessions with an annotator reply newer than help_user_seen_at.

    Returns {count, conversion_ids}. Anonymous callers get zeros (no error)."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'count': 0, 'conversion_ids': []}, 200

        if is_admin(auth_session, user):
            states = await _help_thread_states(db)
            ids = sorted(cid for cid, st in states.items()
                         if not st['answered'] and not st['resolved'])
            return {'count': len(ids), 'conversion_ids': ids}, 200

        # Regular user: own sessions with an unseen annotator reply.
        sessions = (
            await db.execute(
                select(Session.conversion_id, Session.help_user_seen_at).where(
                    Session.user_id == user.id, Session.conversion_id.isnot(None)
                )
            )
        ).all()
        ids = []
        for cid, seen_at in sessions:
            latest_reply = (
                await db.execute(
                    select(func.max(Communication.sent_at)).where(
                        Communication.conversion_id == cid,
                        Communication.is_help_desk.is_(True),
                        Communication.from_admin.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if latest_reply is not None and (seen_at is None or latest_reply > seen_at):
                ids.append(cid)
        return {'count': len(ids), 'conversion_ids': sorted(ids)}, 200


@auth_bp.route('/api/help/reply', methods=['POST'])
async def help_reply():
    """Annotator replies to an inquiry thread; logged and emailed to the user."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if not is_admin(auth_session, user):
            return {'error': 'not authorized'}, 403
        if not csrf_valid(auth_session):
            return {'error': 'invalid CSRF token'}, 403
        body, files, err = _help_payload()
        if err is not None:
            return err
        try:
            conversion_id = int(body.get('conversion_id') or 0)
        except (TypeError, ValueError):
            conversion_id = 0
        content = (body.get('content') or '').strip()
        subject = (body.get('subject') or 'Re: your bmrb_extract inquiry').strip()
        if not conversion_id or not content:
            return {'error': 'conversion_id and content are required'}, 400
        session_expiry = (
            await db.execute(select(Session.token_expiry).where(Session.conversion_id == conversion_id))
        ).scalar_one_or_none()
        if session_expiry is None:
            return {'error': 'session not found'}, 404
        # Recipient: the most recent user address recorded for this conversation.
        recipient = (
            await db.execute(
                select(Communication.email_address).where(
                    Communication.conversion_id == conversion_id,
                    Communication.is_help_desk.is_(True),
                    Communication.from_admin.is_(False),
                ).order_by(Communication.ordinal.desc()).limit(1)
            )
        ).scalar_one_or_none()
        ordinal = await _next_ordinal(db, conversion_id)
        await db.execute(Communication.__table__.insert().values(
            conversion_id=conversion_id, ordinal=ordinal,
            subject=subject, content=content,
            email_address=recipient or SERVICE_HELP_EMAIL,
            from_admin=True, is_help_desk=True,
        ))
        try:
            saved = await _store_attachments(db, conversion_id, ordinal, files, session_expiry)
        except (UnsafeFileName, AttachmentTooLarge) as exc:
            await db.rollback()
            remove_dir(help_attachment_dir(conversion_id, ordinal))
            return _attachment_error(exc)
        except Exception:
            await db.rollback()
            remove_dir(help_attachment_dir(conversion_id, ordinal))
            raise
        try:
            # record_admin_access commits, so the reply + attachment rows land with it.
            await record_admin_access(db, user, None, f'help_reply:C_{conversion_id}')
            await db.commit()
        except Exception:
            remove_dir(help_attachment_dir(conversion_id, ordinal))
            raise
    if _send_email is not None and recipient:
        _send_email(recipient, f'[bmrb_extract] {subject}',
                    f'{content}\n\n(Regarding C_{conversion_id})'
                    + format_attachment_notice(saved, SERVICE_HOST))
    return {'ok': True}, 200


@auth_bp.route('/api/help/attachment', methods=['GET'])
async def help_attachment():
    """Download one help-desk attachment. The only way to reach the file.

    Requires a login session (cookie): the session owner or a TOTP-verified
    annotator (audited). The ?token= capability URL is deliberately not
    accepted, so a link copied out of the page or a mail is useless on its own.
    Always served as an octet-stream download, never rendered inline."""
    try:
        cid = int(request.args.get('conversion_id', ''))
        comm = int(request.args.get('comm_ordinal', ''))
        n = int(request.args.get('ordinal', ''))
    except ValueError:
        return {'error': 'conversion_id, comm_ordinal and ordinal are required'}, 400
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if user is None:
            return {'error': 'authentication required'}, 401
        owner = (
            await db.execute(select(Session.user_id).where(Session.conversion_id == cid))
        ).first()
        if owner is None:
            return {'error': 'attachment not found'}, 404
        admin = is_admin(auth_session, user)
        if not admin and (owner[0] is None or str(owner[0]) != str(user.id)):
            return {'error': 'not authorized for this attachment'}, 403
        att = (
            await db.execute(select(HelpAttachment).where(
                HelpAttachment.conversion_id == cid,
                HelpAttachment.comm_ordinal == comm,
                HelpAttachment.ordinal == n,
            ))
        ).scalar_one_or_none()
        if att is None:
            return {'error': 'attachment not found'}, 404
        if att.expired_at is not None or att.expires_at < _now():
            return {'error': 'attachment expired'}, 410
        if admin and (owner[0] is None or str(owner[0]) != str(user.id)):
            await record_admin_access(db, user, None, f'help_attachment:C_{cid}/{comm}/{n}')
        stored_path, name = att.stored_path, att.original_name
    # Defence in depth: the stored path must still sit in this message's directory.
    expected_dir = os.path.realpath(help_attachment_dir(cid, comm))
    real = os.path.realpath(stored_path)
    if os.path.dirname(real) != expected_dir or not os.path.isfile(real):
        return {'error': 'attachment file missing'}, 404
    resp = send_file(real, mimetype='application/octet-stream',
                     as_attachment=True, download_name=name, conditional=False)
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Content-Security-Policy'] = "sandbox; default-src 'none'"
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


@auth_bp.route('/api/help/resolve', methods=['POST'])
async def help_resolve():
    """Annotator marks a help-desk thread resolved, or reopens it.

    Resolving only stamps session.help_resolved_at: a user inquiry sent after that
    stamp outranks the mark (see _help_thread_states), so closing a thread can
    never bury a fresh question. Posting resolved=false clears the stamp."""
    async with _session_factory() as db:
        auth_session, user = await current_auth(db)
        if not is_admin(auth_session, user):
            return {'error': 'not authorized'}, 403
        if not csrf_valid(auth_session):
            return {'error': 'invalid CSRF token'}, 403
        body = request.get_json(silent=True) or {}
        conversion_id = body.get('conversion_id')
        resolved = bool(body.get('resolved', True))
        if not conversion_id:
            return {'error': 'conversion_id is required'}, 400
        result = await db.execute(
            update(Session).where(Session.conversion_id == conversion_id)
            .values(help_resolved_at=_now() if resolved else None))
        if result.rowcount == 0:
            return {'error': 'session not found'}, 404
        await record_admin_access(
            db, user, None,
            f'help_{"resolve" if resolved else "reopen"}:C_{conversion_id}')
        await db.commit()
    return {'ok': True, 'resolved': resolved}, 200
