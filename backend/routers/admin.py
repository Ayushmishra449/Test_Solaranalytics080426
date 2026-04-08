"""
backend/routers/admin.py
========================
Admin-only routes for user management and plant access control.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List

from database import get_db
from models import User, Plant
from schemas import UserCreate, UserUpdate, UserResponse, MessageResponse
from auth.routes import get_current_user
from auth.jwt import hash_password

router = APIRouter(prefix="/api/admin", tags=["Admin"])

def check_admin(user: User = Depends(get_current_user)):
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    return user

@router.get("/users", response_model=List[UserResponse])
def list_users(db: Session = Depends(get_db), admin: User = Depends(check_admin)):
    return db.query(User).all()

@router.post("/users", response_model=UserResponse)
def create_user(payload: UserCreate, db: Session = Depends(get_db), admin: User = Depends(check_admin)):
    existing = db.query(User).filter(User.email == payload.email).first()
    if existing:
        raise HTTPException(status_code=400, detail="User already exists")
    
    user = User(
        email = payload.email,
        full_name = payload.full_name,
        hashed_password = hash_password(payload.password),
        is_admin = payload.is_admin or False,
        allowed_plants = payload.allowed_plants
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user

@router.put("/users/{user_id}", response_model=UserResponse)
def update_user(
    user_id: int,
    payload: UserUpdate,
    db: Session = Depends(get_db),
    admin: User = Depends(check_admin),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if payload.email is not None:
        email = payload.email.strip()
        if not email:
            raise HTTPException(status_code=400, detail="Email cannot be empty")
        exists = db.query(User).filter(User.email == email, User.id != user_id).first()
        if exists:
            raise HTTPException(status_code=400, detail="Email already in use")
        user.email = email

    if payload.full_name is not None:
        user.full_name = payload.full_name.strip() or None

    if payload.password is not None:
        password = payload.password.strip()
        if password:
            user.hashed_password = hash_password(password)

    if payload.is_active is not None:
        user.is_active = bool(payload.is_active)

    if payload.is_admin is not None:
        user.is_admin = bool(payload.is_admin)

    if payload.allowed_plants is not None:
        user.allowed_plants = payload.allowed_plants.strip() or None
    elif payload.is_admin is True:
        user.allowed_plants = None

    db.commit()
    db.refresh(user)
    return user

@router.delete("/users/{user_id}", response_model=MessageResponse)
def delete_user(user_id: int, db: Session = Depends(get_db), admin: User = Depends(check_admin)):
    if admin.id == user_id:
        raise HTTPException(status_code=400, detail="Cannot delete self")
        
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    db.delete(user)
    db.commit()
    return MessageResponse(message="User deleted successfully")
