"""Auth service: registration, login, token issue/refresh and verification."""
import hashlib
import hmac
import os
import secrets
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import Header
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, ForeignKey, String, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from dfs_common.db import Database
from dfs_common.web import ApiError, create_service, ok

SERVICE = "auth-service"


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(10), default="user")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC))


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RegisterIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=128)


class RefreshIn(BaseModel):
    refresh_token: str


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(actual.hex(), digest)


def create_app(database_url: str | None = None, jwt_secret: str | None = None):
    db = Database(database_url or os.environ["DATABASE_URL"], Base)
    db.init_schema()
    secret = jwt_secret or os.environ["JWT_SECRET"]
    access_ttl = int(os.getenv("ACCESS_TOKEN_TTL_SECONDS", "3600"))
    refresh_days = int(os.getenv("REFRESH_TOKEN_TTL_DAYS", "7"))
    admin_email = os.getenv("ADMIN_EMAIL", "").lower()
    app = create_service(SERVICE, ready_checks={"database": db.ping})

    def issue_tokens(session, user: User) -> dict:
        now = datetime.now(UTC)
        access = jwt.encode(
            {"sub": str(user.id), "role": user.role, "iat": now,
             "exp": now + timedelta(seconds=access_ttl)},
            secret, algorithm="HS256")
        refresh = secrets.token_urlsafe(32)
        session.add(RefreshToken(
            user_id=user.id,
            token_hash=hashlib.sha256(refresh.encode()).hexdigest(),
            expires_at=now + timedelta(days=refresh_days)))
        return {"user_id": user.id, "token": access, "refresh_token": refresh}

    @app.post("/auth/register", status_code=201)
    def register(body: RegisterIn):
        email = body.email.lower()
        with db.session() as s:
            user = User(name=body.name, email=email,
                        password_hash=hash_password(body.password),
                        role="admin" if email == admin_email else "user")
            s.add(user)
            try:
                s.flush()
            except IntegrityError:
                raise ApiError(409, "EMAIL_TAKEN", "Email is already registered") from None
            tokens = issue_tokens(s, user)
            s.commit()
        return ok(SERVICE, tokens, 201)

    @app.post("/auth/login")
    def login(body: LoginIn):
        with db.session() as s:
            user = s.scalar(select(User).where(User.email == body.email.lower()))
            if not user or not check_password(body.password, user.password_hash):
                raise ApiError(401, "INVALID_CREDENTIALS", "Wrong email or password")
            tokens = issue_tokens(s, user)
            s.commit()
        return ok(SERVICE, tokens)

    @app.post("/auth/refresh")
    def refresh(body: RefreshIn):
        token_hash = hashlib.sha256(body.refresh_token.encode()).hexdigest()
        invalid = ApiError(401, "INVALID_TOKEN", "Refresh token is invalid or expired")
        with db.session() as s:
            row = s.scalar(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
            if not row:
                raise invalid
            expires = row.expires_at
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            user_id = row.user_id
            # Rotation: the delete succeeds for only one of two concurrent requests.
            used = s.execute(delete(RefreshToken).where(RefreshToken.id == row.id))
            if used.rowcount != 1 or expires < datetime.now(UTC):
                s.commit()
                raise invalid
            tokens = issue_tokens(s, s.get(User, user_id))
            s.commit()
        return ok(SERVICE, tokens)

    @app.get("/auth/verify")
    def verify(authorization: str = Header(default="")):
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise ApiError(401, "UNAUTHORIZED", "Bearer token required")
        try:
            claims = jwt.decode(token, secret, algorithms=["HS256"])
        except jwt.PyJWTError:
            raise ApiError(401, "INVALID_TOKEN", "Token is invalid or expired") from None
        with db.session() as s:
            user = s.get(User, int(claims["sub"]))
        if not user:
            raise ApiError(401, "INVALID_TOKEN", "User no longer exists")
        return ok(SERVICE, {"user_id": user.id, "email": user.email, "role": user.role})

    return app
