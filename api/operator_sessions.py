"""Individually provisioned operator identities and short-lived, revocable sessions."""

import hashlib
import json
import secrets
import threading
import time
from functools import lru_cache

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

from infrastructure.config import Config


class OperatorRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, 'Invalid login payload') from None

        return handle


router = APIRouter(prefix="/operator/session", route_class=OperatorRoute)
_ITERATIONS = 600_000
_TTL = 3600
_lock = threading.Lock()
_sessions: dict[str, tuple[str, str, float]] = {}
_attempts: dict[str, tuple[int, float]] = {}


@lru_cache(maxsize=1)
def _accounts(raw: str) -> dict[str, tuple[str, bytes, bytes]]:
    try:
        accounts = {}
        for username, account in json.loads(raw).items():
            role = account['role']
            salt, digest = (bytes.fromhex(part) for part in account['password_hash'].split(':'))
            if not username or role not in ('viewer', 'operator') or len(salt) != 16 or len(digest) != 32:
                return {}
            accounts[username] = (role, salt, digest)
        return accounts
    except (ValueError, TypeError, KeyError, AttributeError):
        return {}


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def session_role(token: str) -> str | None:
    if not token or len(token) != 43:
        return None
    with _lock:
        session = _sessions.get(_token_id(token))
    if not session:
        return None
    username, role, expires = session
    account = _accounts(Config.OPERATOR_ACCOUNTS_JSON).get(username)
    return role if expires > time.monotonic() and account and account[0] == role else None


def bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get('authorization', '').partition(' ')
    return token if scheme.lower() == 'bearer' else ''


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=256)


@router.post('')
def create_session(login: Login, request: Request):
    accounts = _accounts(Config.OPERATOR_ACCOUNTS_JSON)
    if not accounts:
        raise HTTPException(503, 'Operator login unavailable')
    now = time.monotonic()
    client = request.client.host if request.client else ''
    with _lock:
        for key, (_, until) in list(_attempts.items()):
            if until <= now:
                del _attempts[key]
        ip_key, user_key = f'ip:{client}', f'user:{login.username}'
        if len(_attempts) >= 4096 or any(_attempts.get(key, (0, now))[0] >= limit for key, limit in ((ip_key, 20), (user_key, 8))):
            raise HTTPException(429, 'Too many login attempts')
        for key in (ip_key, user_key):
            count, until = _attempts.get(key, (0, now + 60))
            _attempts[key] = (count + 1, until)
    account = accounts.get(login.username)
    role, salt, expected = account or ('', bytes(16), bytes(32))
    digest = hashlib.pbkdf2_hmac('sha256', login.password.encode(), salt, _ITERATIONS)
    if not secrets.compare_digest(digest, expected) or not account:
        raise HTTPException(401, 'Invalid credentials')
    token = secrets.token_urlsafe(32)
    with _lock:
        for key, (user, _, until) in list(_sessions.items()):
            if until <= now or user == login.username:
                del _sessions[key]
        _attempts.pop(user_key, None)
        _sessions[_token_id(token)] = (login.username, role, now + _TTL)
    return {'token': token, 'role': role, 'expires_in': _TTL}


@router.delete('', status_code=204)
def delete_session(request: Request):
    token = bearer_token(request)
    if len(token) == 43:
        with _lock:
            _sessions.pop(_token_id(token), None)
    return Response(status_code=204)
