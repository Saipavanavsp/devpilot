"""Users, sessions and roles."""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session as DbSession

from devpilot.config import Settings
from devpilot.db import Database
from devpilot.db.models import AuditLog, Membership, Organisation, Session, User, utcnow
from devpilot.runtime.tasks import default_organisation

# Each role can do everything the ones before it can.
ROLES = ("viewer", "developer", "admin", "owner")
MIN_PASSWORD = 12
SCRYPT = {"n": 2**15, "r": 8, "p": 1, "maxmem": 64 * 1024 * 1024}


class AccountError(Exception):
    def __init__(self, message: str, code: str = "invalid_request", status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def role_allows(role: str, needed: str) -> bool:
    return ROLES.index(role) >= ROLES.index(needed)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **SCRYPT)
    return f"scrypt${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, expected = stored.split("$")
        digest = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), **SCRYPT)
    except ValueError:
        return False
    return hmac.compare_digest(digest, base64.b64decode(expected))


# Compared against when the account doesn't exist, so both cases take the same time.
DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Login:
    token: str
    session: Session
    user: User


class Accounts:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database = database
        self.settings = settings

    def needs_setup(self) -> bool:
        with self.database.session() as session:
            return not session.scalar(select(func.count()).select_from(User))

    def register(self, email: str, name: str, password: str, setup_token: str | None) -> User:
        """Create an account. The first one owns the default organisation."""
        with self.database.session() as session:
            first = not session.scalar(select(func.count()).select_from(User))
            if first:
                expected = self.settings.web_token
                if expected and not hmac.compare_digest(
                    (setup_token or "").encode(), expected.encode()
                ):
                    raise AccountError(
                        "Creating the first account needs the server's DEVPILOT_WEB_TOKEN.",
                        "setup_token_required",
                        403,
                    )
                organisation = default_organisation(session)
                # Two simultaneous first registrations must not both become owner.
                session.execute(
                    select(Organisation.id)
                    .where(Organisation.id == organisation.id)
                    .with_for_update()
                )
                if session.scalar(select(func.count()).select_from(User)):
                    raise AccountError("The server was just set up.", "conflict", 409)
            elif not self.settings.allow_registration:
                raise AccountError(
                    "Registration is closed. Ask an administrator for an account.",
                    "registration_closed",
                    403,
                )
            else:
                organisation = Organisation(name=f"{name}'s organisation")
                session.add(organisation)
                session.flush()
            user = self._add_user(session, email, name, password)
            session.add(Membership(org_id=organisation.id, user_id=user.id, role="owner"))
            audit(session, organisation.id, user.id, "user.registered", user.email)
            return user

    @staticmethod
    def _add_user(session: DbSession, email: str, name: str, password: str) -> User:
        email = email.strip().lower()
        if session.scalar(select(User.id).where(User.email == email)):
            raise AccountError("This e-mail address already has an account.", "conflict", 409)
        user = User(email=email, name=name.strip(), password_hash=hash_password(password))
        session.add(user)
        session.flush()
        return user

    def login(self, email: str, password: str) -> Login:
        with self.database.session() as session:
            user = session.scalar(select(User).where(User.email == email.strip().lower()))
            valid = verify_password(password, user.password_hash if user else DUMMY_HASH)
            if user is None or not valid or not user.is_active:
                raise AccountError("Wrong e-mail address or password.", "invalid_login", 401)
            session.execute(delete(Session).where(Session.expires_at <= utcnow()))
            token = secrets.token_urlsafe(32)
            row = Session(
                user_id=user.id,
                token_hash=token_hash(token),
                expires_at=utcnow() + timedelta(hours=self.settings.session_hours),
            )
            session.add(row)
            session.flush()
            return Login(token, row, user)

    def authenticate(self, token: str) -> User | None:
        with self.database.session() as session:
            row = session.scalar(select(Session).where(Session.token_hash == token_hash(token)))
            if row is None or row.expires_at <= utcnow():
                return None
            user = session.get(User, row.user_id)
            return user if user and user.is_active else None

    def logout(self, token: str) -> None:
        with self.database.session() as session:
            session.execute(delete(Session).where(Session.token_hash == token_hash(token)))

    def change_password(self, user_id: str, current: str, new: str) -> None:
        """Also ends every session, in case the old password was known to someone else."""
        with self.database.session() as session:
            user = session.get_one(User, user_id)
            if not verify_password(current, user.password_hash):
                raise AccountError("The current password is wrong.", "invalid_login", 403)
            user.password_hash = hash_password(new)
            session.execute(delete(Session).where(Session.user_id == user_id))

    def role(self, user_id: str, org_id: str) -> str | None:
        with self.database.session() as session:
            membership = session.get(Membership, (org_id, user_id))
            return membership.role if membership else None

    def add_member(
        self, org_id: str, actor: User, actor_role: str, email: str, name: str, role: str,
        password: str | None,
    ) -> Membership:  # fmt: skip
        """Add a person, creating the account if needed."""
        if not role_allows(actor_role, role):
            raise AccountError("You can't give a role above your own.", "forbidden", 403)
        with self.database.session() as session:
            user = session.scalar(select(User).where(User.email == email.strip().lower()))
            if user is None:
                if not password:
                    raise AccountError(
                        "This person has no account yet, so an initial password is needed.",
                        "password_required",
                        422,
                    )
                user = self._add_user(session, email, name or email.split("@")[0], password)
            elif session.get(Membership, (org_id, user.id)):
                raise AccountError("This person is already a member.", "conflict", 409)
            membership = Membership(org_id=org_id, user_id=user.id, role=role)
            session.add(membership)
            audit(session, org_id, actor.id, "member.added", user.email, {"role": role})
            session.flush()
            return membership

    def set_role(
        self, org_id: str, actor: User, actor_role: str, user_id: str, role: str | None
    ) -> None:
        """Change a member's role, or remove the member if role is None."""
        with self.database.session() as session:
            session.execute(
                select(Organisation.id).where(Organisation.id == org_id).with_for_update()
            )
            membership = session.get(Membership, (org_id, user_id))
            if membership is None:
                raise AccountError("Unknown member.", "not_found", 404)
            if not role_allows(actor_role, membership.role) or (
                role and not role_allows(actor_role, role)
            ):
                raise AccountError("You can't change a role above your own.", "forbidden", 403)
            if membership.role == "owner" and role != "owner":
                owners = session.scalar(
                    select(func.count())
                    .select_from(Membership)
                    .where(Membership.org_id == org_id, Membership.role == "owner")
                )
                if owners == 1:
                    raise AccountError("An organisation needs an owner.", "last_owner", 409)
            if role is None:
                session.delete(membership)
            else:
                membership.role = role
            audit(session, org_id, actor.id, "member.changed", user_id, {"role": role})


def audit(
    session: DbSession,
    org_id: str | None,
    user_id: str | None,
    action: str,
    target: str = "",
    detail: dict | None = None,
) -> None:
    session.add(
        AuditLog(
            org_id=org_id, user_id=user_id, action=action, target=target[:255], detail=detail or {}
        )
    )
