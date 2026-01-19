from __future__ import annotations

import json
import os
import random
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Optional, Dict, List

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import (
    create_engine, String, Integer, DateTime, Text, ForeignKey
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, Session, relationship

def to_rfc3339(dt: datetime) -> str:
    # Ensure timezone-aware, then return RFC3339 (Swagger-friendly)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")

# -------------------------
# Database setup (SQLite)
# -------------------------

DB_URL = os.getenv("DM_DB_URL", "sqlite:///./dm.sqlite")
engine = create_engine(DB_URL, connect_args={"check_same_thread": False})

class Base(DeclarativeBase):
    pass

class Campaign(Base):
    __tablename__ = "campaigns"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String, default="")
    premise: Mapped[str] = mapped_column(Text, default="")
    tone: Mapped[str] = mapped_column(String, default="")
    rules_style: Mapped[str] = mapped_column(String, default="narrative-first")
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

    turns: Mapped[List["Turn"]] = relationship(back_populates="campaign", cascade="all, delete-orphan")

class Turn(Base):
    __tablename__ = "turns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    campaign_id: Mapped[str] = mapped_column(String, ForeignKey("campaigns.id"), index=True)
    turn_number: Mapped[int] = mapped_column(Integer, default=1)
    player_input: Mapped[str] = mapped_column(Text, default="")
    dm_narration: Mapped[str] = mapped_column(Text, default="")
    state_json: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

    campaign: Mapped[Campaign] = relationship(back_populates="turns")

Base.metadata.create_all(engine)


# -------------------------
# Simple API key auth
# -------------------------

API_KEY = os.getenv("DM_API_KEY", "dev-key")  # change this in production

def require_api_key(x_api_key: Optional[str]) -> None:
    if x_api_key != API_KEY:
        raise HTTPException(status_code=401, detail="Unauthorized")


# -------------------------
# Pydantic models (requests/responses)
# -------------------------

class PlayerCharacter(BaseModel):
    name: str
    ancestry: str
    class_: str = Field(alias="class")
    level: int = 1
    background: str

class CampaignCreateRequest(BaseModel):
    title: Optional[str] = "Untitled Campaign"
    premise: str
    tone: str
    rulesStyle: str = "narrative-first"
    startingLocation: str
    playerCharacter: PlayerCharacter

class GameState(BaseModel):
    # Keep this flexible; you can expand later.
    summary: str
    location: str
    time: str
    inventory: List[str] = []
    quests: List[str] = []
    flags: Dict[str, Any] = {}

class CampaignCreateResponse(BaseModel):
    campaignId: str
    openingNarration: str
    state: GameState

class CampaignStateResponse(BaseModel):
    campaignId: str
    state: GameState
    updatedAt:str

class TurnAppendRequest(BaseModel):
    playerInput: str
    dmNarration: Optional[str] = ""
    newState: GameState

class TurnAppendResponse(BaseModel):
    campaignId: str
    turnNumber: int
    state: GameState
    updatedAt: str

class DiceRollRequest(BaseModel):
    expression: str
    seed: Optional[int] = None

class DiceRollResponse(BaseModel):
    expression: str
    rolls: List[int]
    modifier: int
    total: int
    detail: str


# -------------------------
# Dice roller (supports NdM+K / NdM-K)
# -------------------------

DICE_RE = re.compile(r"^\s*(\d+)d(\d+)\s*([+-]\s*\d+)?\s*$", re.IGNORECASE)

def roll_dice(expr: str, seed: Optional[int] = None) -> DiceRollResponse:
    m = DICE_RE.match(expr)
    if not m:
        raise HTTPException(status_code=400, detail="Invalid dice expression. Use format like 1d20+5 or 2d6-1")

    n = int(m.group(1))
    sides = int(m.group(2))
    mod_str = m.group(3) or "+0"
    modifier = int(mod_str.replace(" ", ""))

    if n < 1 or n > 200:
        raise HTTPException(status_code=400, detail="Dice count out of range (1..200)")
    if sides < 2 or sides > 1000:
        raise HTTPException(status_code=400, detail="Dice sides out of range (2..1000)")

    rng = random.Random(seed) if seed is not None else random.Random()
    rolls = [rng.randint(1, sides) for _ in range(n)]
    total = sum(rolls) + modifier
    detail = f"{' + '.join(map(str, rolls))} {('+' if modifier >= 0 else '-')} {abs(modifier)} = {total}" if modifier != 0 else f"{' + '.join(map(str, rolls))} = {total}"

    return DiceRollResponse(
        expression=expr.strip(),
        rolls=rolls,
        modifier=modifier,
        total=total,
        detail=detail
    )


# -------------------------
# FastAPI app + endpoints
# -------------------------

app = FastAPI(title="Campaign DM Backend", version="1.0.0")


@app.post("/v1/campaigns", response_model=CampaignCreateResponse, status_code=201)
def create_campaign(payload: CampaignCreateRequest, x_api_key: Optional[str] = Header(default=None)):
    require_api_key(x_api_key)

    campaign_id = "cmp_" + secrets.token_hex(6)

    # Initial saved state (you can expand this schema later)
    state = GameState(
        summary=f"You begin your journey in {payload.startingLocation}.",
        location=payload.startingLocation,
        time="Day 1",
        inventory=[],
        quests=["Survive, explore, and uncover what’s really going on."],
        flags={
            "tone": payload.tone,
            "rulesStyle": payload.rulesStyle,
            "pc": {
                "name": payload.playerCharacter.name,
                "ancestry": payload.playerCharacter.ancestry,
                "class": payload.playerCharacter.class_,
                "level": payload.playerCharacter.level,
                "background": payload.playerCharacter.background,
            },
        },
    )

    opening = (
        f"{payload.startingLocation} greets you with a sense of possibility.\n"
        f"{payload.premise}\n"
        "What do you do?"
    )

    with Session(engine) as session:
        c = Campaign(
            id=campaign_id,
            title=payload.title or "Untitled Campaign",
            premise=payload.premise,
            tone=payload.tone,
            rules_style=payload.rulesStyle,
            state_json=state.model_dump_json(),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(c)
        session.commit()

    return CampaignCreateResponse(campaignId=campaign_id, openingNarration=opening, state=state)


@app.get("/v1/campaigns/{campaign_id}/state", response_model=CampaignStateResponse)
def get_campaign_state(campaign_id: str, x_api_key: Optional[str] = Header(default=None)):
    require_api_key(x_api_key)

    with Session(engine) as session:
        c = session.get(Campaign, campaign_id)
        if not c:
            raise HTTPException(status_code=404, detail="Campaign not found")
        state = GameState(**json.loads(c.state_json))
        return CampaignStateResponse(campaignId=c.id, state=state, updatedAt=to_rfc3339(c.updated_at))


@app.post("/v1/campaigns/{campaign_id}/turns", response_model=TurnAppendResponse)
def append_turn(campaign_id: str, payload: TurnAppendRequest, x_api_key: Optional[str] = Header(default=None)):
    require_api_key(x_api_key)

    with Session(engine) as session:
        c = session.get(Campaign, campaign_id)
        if not c:
            raise HTTPException(status_code=404, detail="Campaign not found")

        # Determine next turn number
        last_turn = session.query(Turn).filter(Turn.campaign_id == campaign_id).order_by(Turn.turn_number.desc()).first()
        next_turn = (last_turn.turn_number + 1) if last_turn else 1

        t = Turn(
            campaign_id=campaign_id,
            turn_number=next_turn,
            player_input=payload.playerInput,
            dm_narration=payload.dmNarration or "",
            state_json=payload.newState.model_dump_json(),
        )
        session.add(t)

        # Update campaign latest state
        c.state_json = payload.newState.model_dump_json()
        c.updated_at = datetime.now(timezone.utc)

        session.commit()

        return TurnAppendResponse(
            campaignId=campaign_id,
            turnNumber=next_turn,
            state=payload.newState,
            updatedAt=to_rfc3339(c.updated_at)
        )


@app.post("/v1/dice/roll", response_model=DiceRollResponse)
def dice_roll(payload: DiceRollRequest, x_api_key: Optional[str] = Header(default=None)):
    require_api_key(x_api_key)
    return roll_dice(payload.expression, payload.seed)


@app.get("/health")
def health():
    return {"status": "ok"}
