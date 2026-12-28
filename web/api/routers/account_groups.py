"""Account groups: Multilogin-style folders for selecting many accounts at once."""
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from api.db import get_session, now_utc
from api.models import Account
from api.models_account_groups import AccountGroup, AccountGroupMember

router = APIRouter(prefix="/api/account-groups", tags=["account-groups"])
COLOR_PATTERN = r"^#[0-9a-fA-F]{3,8}$"


class GroupCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    color: str = Field(default="#8b5cf6", pattern=COLOR_PATTERN)
    notes: str = Field(default="", max_length=500)
    account_ids: list[int] = Field(default_factory=list)


class GroupPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    color: Optional[str] = Field(default=None, pattern=COLOR_PATTERN)
    notes: Optional[str] = Field(default=None, max_length=500)


class MembersChange(BaseModel):
    account_ids: list[int] = Field(default_factory=list)
    mode: Literal["add", "remove", "set"] = "add"


def _members(session: Session) -> dict[int, list[int]]:
    existing = set(session.exec(select(Account.id)).all())
    out: dict[int, list[int]] = {}
    for m in session.exec(select(AccountGroupMember)).all():
        if m.account_id in existing:
            out.setdefault(m.group_id, []).append(m.account_id)
    return out


def _serialize(group: AccountGroup, members: dict[int, list[int]]) -> dict:
    ids = sorted(members.get(group.id or 0, []))
    return {"id": group.id, "name": group.name, "color": group.color, "notes": group.notes,
            "account_ids": ids, "account_count": len(ids),
            "created_at": group.created_at, "updated_at": group.updated_at}


def _check_accounts(session: Session, ids: list[int]) -> list[int]:
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    found = set(session.exec(select(Account.id).where(Account.id.in_(ids))).all())
    missing = [i for i in ids if i not in found]
    if missing:
        raise HTTPException(status_code=404, detail=f"Account(s) not found: {', '.join(map(str, missing))}")
    return ids


def _get(session: Session, group_id: int) -> AccountGroup:
    group = session.get(AccountGroup, group_id)
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    return group


def _name_taken(session: Session, name: str, exclude: Optional[int] = None) -> bool:
    for g in session.exec(select(AccountGroup)).all():
        if g.name.strip().lower() == name.strip().lower() and g.id != exclude:
            return True
    return False


@router.get("")
def list_groups(session: Session = Depends(get_session)):
    members = _members(session)
    groups = session.exec(select(AccountGroup).order_by(AccountGroup.name)).all()
    return [_serialize(g, members) for g in groups]


@router.post("", status_code=status.HTTP_201_CREATED)
def create_group(payload: GroupCreate, session: Session = Depends(get_session)):
    if _name_taken(session, payload.name):
        raise HTTPException(status_code=409, detail="A group with this name already exists")
    ids = _check_accounts(session, payload.account_ids)
    group = AccountGroup(name=payload.name.strip(), color=payload.color, notes=payload.notes)
    session.add(group)
    session.commit()
    session.refresh(group)
    session.add_all([AccountGroupMember(group_id=group.id, account_id=i) for i in ids])
    session.commit()
    return _serialize(group, _members(session))


@router.patch("/{group_id}")
def update_group(group_id: int, payload: GroupPatch, session: Session = Depends(get_session)):
    group = _get(session, group_id)
    if payload.name is not None:
        if _name_taken(session, payload.name, exclude=group_id):
            raise HTTPException(status_code=409, detail="A group with this name already exists")
        group.name = payload.name.strip()
    if payload.color is not None:
        group.color = payload.color
    if payload.notes is not None:
        group.notes = payload.notes
    group.updated_at = now_utc()
    session.add(group)
    session.commit()
    session.refresh(group)
    return _serialize(group, _members(session))


@router.post("/{group_id}/members")
def change_members(group_id: int, payload: MembersChange, session: Session = Depends(get_session)):
    group = _get(session, group_id)
    ids = _check_accounts(session, payload.account_ids)
    current = {m.account_id: m for m in session.exec(
        select(AccountGroupMember).where(AccountGroupMember.group_id == group_id)).all()}
    if payload.mode == "set":
        for account_id, row in current.items():
            if account_id not in ids:
                session.delete(row)
    if payload.mode in ("add", "set"):
        session.add_all([AccountGroupMember(group_id=group_id, account_id=i) for i in ids if i not in current])
    if payload.mode == "remove":
        for i in ids:
            if i in current:
                session.delete(current[i])
    group.updated_at = now_utc()
    session.add(group)
    session.commit()
    session.refresh(group)
    return _serialize(group, _members(session))


@router.delete("/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group(group_id: int, session: Session = Depends(get_session)):
    group = _get(session, group_id)
    for m in session.exec(select(AccountGroupMember).where(AccountGroupMember.group_id == group_id)).all():
        session.delete(m)
    session.delete(group)
    session.commit()
