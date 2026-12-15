"""
Authentication bridge — one CodePilot login grants Factory access.

Resolves the CodePilot JWT (P1 token), then finds-or-creates the matching
ForgeFlow user row by email. Legacy ForgeFlow accounts with the same email
keep ownership of their existing projects.
"""
import secrets
from fastapi import Depends
from sqlalchemy.orm import Session

from app.api.auth import get_current_user as cp_get_current_user
from app.factory.db import get_db
from app.factory.models.user import User


def get_current_user(
    user=Depends(cp_get_current_user),
    db: Session = Depends(get_db),
) -> User:
    fu = db.query(User).filter(User.email == user.email).first()
    if fu is None:
        base = (user.username or user.email.split("@")[0] or "factory_user")
        username = base
        n = 1
        while db.query(User).filter(User.username == username).first():
            username = f"{{base}}{{n}}"
            n += 1
        fu = User(
            email=user.email,
            username=username,
            hashed_password=secrets.token_hex(24),  # never used for login
        )
        db.add(fu)
        db.commit()
        db.refresh(fu)
    return fu
