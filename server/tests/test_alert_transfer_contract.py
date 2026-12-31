"""Offline contract: real ORM/SQLite + production services behind only an await boundary.
No provider or real DB. Native async SQLite/PG and device receipt remain acceptance gates.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from threading import Barrier
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

from app.models import (
    Admin, Alert, AlertStep, AlertTransfer, Base, Check, EscalationProfile,
    EscalationStepDefinition, Host, OnCallShift, Project,
)
from app.models.enums import AlertState, Severity
from app.schemas.alerts import ReassignRequest, ReassignResponse
from app.services import alerts, escalation

ID = "alt_synthetic"
ACTOR, TARGET, OTHER = "actor", "target", "other"
KEY = "synthetic-request-0001"


class Bridge:
    def __init__(self, factory): self.db = factory()
    async def __aenter__(self): return self
    async def __aexit__(self, *_): self.db.close()
    async def execute(self, *args, **kwargs): return self.db.execute(*args, **kwargs)
    async def get(self, *args, **kwargs): return self.db.get(*args, **kwargs)
    def get_bind(self): return self.db.get_bind()
    def add(self, row): self.db.add(row)
    async def flush(self): self.db.flush()
    async def commit(self): self.db.commit()
    async def rollback(self): self.db.rollback()


def fixture(shared=False):
    kwargs = {}
    url = "sqlite:///:memory:"
    if shared:
        url = f"sqlite:///file:transfer-{uuid.uuid4().hex}?mode=memory&cache=shared&uri=true"
        kwargs = dict(poolclass=QueuePool, pool_size=5, max_overflow=0, connect_args={"check_same_thread": False, "timeout": 5})
    engine = create_engine(url, **kwargs)
    keeper = engine.connect() if shared else None
    Base.metadata.create_all(keeper or engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    moment = alerts.now()
    with factory() as db:
        db.add(Project(id="p", name="synthetic", api_key="unused-fixture"))
        db.add(EscalationProfile(id="profile", respects_quiet_hours=False, max_steps=2))
        for ident, role, active in [(ACTOR,"admin",True),(TARGET,"admin",True),(OTHER,"admin",True),("viewer","viewer",True),("disabled","admin",False)]:
            db.add(Admin(id=ident,email=ident+"@example.invalid",name=ident,password_hash="unused-fixture",role=role,is_active=active,timezone="UTC"))
        db.commit()
        db.add(Host(id="h", project_id="p", name="h"))
        db.add_all([
            EscalationStepDefinition(id="d1",profile_id="profile",step=1,channel="telegram",delay_seconds=0,target="all"),
            EscalationStepDefinition(id="d2",profile_id="profile",step=2,channel="telegram",delay_seconds=3600,target="current"),
            OnCallShift(id="s1",admin_id=ACTOR,role="primary",starts_at=moment-timedelta(minutes=1),ends_at=moment+timedelta(hours=1)),
            OnCallShift(id="s2",admin_id=TARGET,role="backup",starts_at=moment-timedelta(minutes=1),ends_at=moment+timedelta(hours=1)),
        ])
        db.commit()
        db.add(Check(id="c",project_id="p",host_id="h",key="c"))
        db.commit()
        db.add(Alert(id=ID,project_id="p",host_id="h",check_id="c",profile_id="profile",dedup_key="synthetic",severity=Severity.WARNING,
            state=AlertState.TRIGGERED,summary="synthetic",first_seen_at=moment-timedelta(days=1),last_seen_at=moment,next_action_at=moment))
        db.commit()
    return engine, factory, keeper


async def move(factory, actor=ACTOR, target=TARGET, **opts):
    async with Bridge(factory) as session:
        row = await session.get(Alert, ID)
        result = await alerts.reassign_alert(session,row,actor_id=actor,target_id=target,**opts)
        await session.commit()
        return result


def test_assignment_reopens_acked_and_restarts_real_worker_to_stable_target():
    engine,factory,_=fixture()
    class Recorder:
        def __init__(self): self.seen=[]
        async def send(self, channel, alert, target, *, step):
            self.seen.append((channel,target.admin_id,step))
            return "delivered","mock provider accepted"
    async def run():
        async with Bridge(factory) as db:
            row=await db.get(Alert,ID)
            await alerts.ack_alert(db,row,ACTOR,ACTOR)
            await db.commit()
        receipt=await move(factory)
        assert receipt.assigned_admin_id==TARGET and receipt.reopened and receipt.delivery_status=="unconfirmed"
        # Remove the roster AFTER transfer. A fresh process must still use durable ID.
        with factory() as db:
            db.delete(db.get(OnCallShift,"s2")); db.commit()
            row=db.get(Alert,ID)
            assert row.state==AlertState.NOTIFYING and row.current_step==0 and row.next_action_at is not None
            assert row.assigned_admin_id==TARGET and row.acked_at is None and row.assignment_version==1
        rec=Recorder()
        async with Bridge(factory) as db:
            assert await escalation.process_due_alert(db,ID,rec)=="step:1"
        assert rec.seen==[("telegram",TARGET,1)]
        with factory() as db:
            row=db.get(Alert,ID)
            assert row.assignment_last_delivery_status=="provider_accepted"
            assert alerts.coerce_aware(row.next_action_at)==alerts.coerce_aware(row.assigned_at)+timedelta(hours=1)
            step=db.scalar(select(AlertStep).where(AlertStep.channel=="telegram"))
            assert step.assignment_version==1 and step.target_admin_id==TARGET and step.outcome=="accepted"
    try: asyncio.run(run())
    finally: engine.dispose()


def test_explicit_receipt_replay_conflict_and_stale_legacy():
    engine,factory,_=fixture()
    try:
        a=asyncio.run(move(factory,request_id=KEY,expected_version=0))
        b=asyncio.run(move(factory,request_id=KEY,expected_version=0))
        assert b.replayed and (a.transfer_id,a.accepted_at)==(b.transfer_id,b.accepted_at)
        with pytest.raises(alerts.AlertError):
            asyncio.run(move(factory,request_id=KEY,expected_version=0,comment="changed"))
        c=asyncio.run(move(factory,actor=TARGET,target=ACTOR,request_id="synthetic-request-0002",expected_version=1))
        assert c.assignment_version==2 and c.previous_admin_id==TARGET
        with pytest.raises(alerts.AlertError):
            asyncio.run(move(factory,request_id=KEY,expected_version=0))
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(AlertTransfer))==2
            assert db.scalar(select(func.count()).select_from(AlertStep).where(AlertStep.channel=="reassign"))==2
    finally: engine.dispose()
    engine,factory,_=fixture()
    try:
        a=asyncio.run(move(factory)); b=asyncio.run(move(factory))
        assert b.replayed and a.transfer_id==b.transfer_id
        asyncio.run(move(factory,actor=TARGET,target=ACTOR))
        with pytest.raises(alerts.AlertError): asyncio.run(move(factory))
    finally: engine.dispose()


def test_auth_roster_terminal_and_owner_guards():
    engine,factory,_=fixture()
    try:
        for actor,target in [(ACTOR,ACTOR),("viewer",TARGET),(ACTOR,OTHER),(ACTOR,"disabled"),("disabled",TARGET)]:
            with pytest.raises(alerts.ReassignDenied): asyncio.run(move(factory,actor=actor,target=target))
        with pytest.raises(alerts.ReassignTargetMissing): asyncio.run(move(factory,target="missing"))
        with factory() as db:
            db.add(OnCallShift(id="overlap",admin_id=OTHER,role="backup",starts_at=alerts.now()-timedelta(minutes=1),ends_at=alerts.now()+timedelta(hours=1))); db.commit()
        with pytest.raises(alerts.ReassignDenied): asyncio.run(move(factory))
        with factory() as db:
            db.delete(db.get(OnCallShift,"overlap")); db.commit()
        asyncio.run(move(factory))
        with pytest.raises(alerts.ReassignDenied): asyncio.run(move(factory,actor=OTHER,target=ACTOR))
        async def verify():
            async with Bridge(factory) as db:
                row=await db.get(Alert,ID)
                with pytest.raises(alerts.ReassignDenied): await alerts.ack_alert(db,row,ACTOR,ACTOR)
                await db.rollback()
                row=await db.get(Alert,ID)
                with pytest.raises(alerts.ReassignDenied): await alerts.snooze_alert(db,row,5,admin_id=ACTOR)
                await db.rollback()
                row=await db.get(Alert,ID)
                await alerts.ack_alert(db,row,TARGET,TARGET)
                stamp=row.acked_at; await db.commit()
                await alerts.ack_alert(db,row,TARGET,TARGET)
                assert alerts.coerce_aware(row.acked_at)==alerts.coerce_aware(stamp)
                await db.commit()
            with factory() as db:
                row=db.get(Alert,ID);row.state=AlertState.RESOLVED;db.commit()
            with pytest.raises(alerts.AlertError): await move(factory,actor=TARGET,target=ACTOR)
        asyncio.run(verify())
    finally: engine.dispose()


def test_disabled_assigned_admin_never_falls_back_to_other_people():
    engine,factory,_=fixture()
    try:
        asyncio.run(move(factory))
        with factory() as db:
            db.get(Admin,TARGET).is_active=False; db.commit()
        class NoSend:
            async def send(self,*args,**kwargs): pytest.fail("unavailable target must not dispatch")
        async def run():
            async with Bridge(factory) as db:
                assert await escalation.process_due_alert(db,ID,NoSend())=="step:1"
        asyncio.run(run())
        with factory() as db:
            row=db.get(Alert,ID)
            assert row.assigned_admin_id==TARGET and row.assignment_last_delivery_status=="failed"
            step=db.scalar(select(AlertStep).where(AlertStep.channel=="telegram"))
            assert step.target_admin_id is None and step.outcome=="failed"
    finally: engine.dispose()


def test_concurrent_sqlite_transfer_one_committed_receipt():
    engine,factory,keeper=fixture(shared=True)
    barrier=Barrier(2)
    async def attempt(key):
        async with Bridge(factory) as session:
            alert=await session.get(Alert,ID)
            barrier.wait(timeout=5)
            try:
                result=await alerts.reassign_alert(session,alert,actor_id=ACTOR,target_id=TARGET,request_id=key,expected_version=0)
                await session.commit(); return result.transfer_id
            except alerts.AlertError:
                await session.rollback(); return None
            except OperationalError as exc:
                assert "locked" in str(exc).lower() or "busy" in str(exc).lower()
                await session.rollback(); return None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda key: asyncio.run(attempt(key)),["synthetic-race-00001","synthetic-race-00002"]))
        with factory() as db:
            n=db.scalar(select(func.count()).select_from(AlertTransfer))
            assert n<=1 and sum(x is not None for x in results)==n
        # Both may encounter SQLite shared-cache lock contention. A fresh
        # transaction can safely recover; never manufacture a successful receipt.
        if not n: asyncio.run(move(factory,request_id=KEY,expected_version=0))
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(AlertTransfer))==1
            assert db.get(Alert,ID).assignment_version==1
    finally: keeper.close();engine.dispose()


def test_actual_migration_preserves_legacy_and_refuses_used_downgrade():
    rev=import_module("migrations.versions.e8a21c4f6d90_alert_transfer")
    engine=create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as db:
            db.execute(text("CREATE TABLE alerts (id VARCHAR(64) PRIMARY KEY, state VARCHAR(16))"))
            db.execute(text("CREATE TABLE alert_steps (id VARCHAR(64) PRIMARY KEY, outcome VARCHAR(16))"))
            db.execute(text("INSERT INTO alerts VALUES ('legacy','acked')"))
            db.execute(text("INSERT INTO alert_steps VALUES ('old','delivered')"))
            with Operations.context(MigrationContext.configure(db)): rev.upgrade()
            assert db.execute(text("SELECT id,state,assigned_admin_id,assignment_version FROM alerts")).one()==("legacy","acked",None,0)
            assert db.execute(text("SELECT id,outcome,assignment_version FROM alert_steps")).one()==("old","delivered",None)
            assert inspect(db).has_table("alert_transfers")
            db.execute(text("UPDATE alerts SET assignment_version=1,assigned_admin_id='target'"))
            with pytest.raises(RuntimeError), Operations.context(MigrationContext.configure(db)): rev.downgrade()
            db.execute(text("UPDATE alerts SET assignment_version=0,assigned_admin_id=NULL"))
            with Operations.context(MigrationContext.configure(db)): rev.downgrade()
            assert db.execute(text("SELECT id,state FROM alerts")).one()==("legacy","acked")
            assert db.execute(text("SELECT id,outcome FROM alert_steps")).one()==("old","delivered")
    finally: engine.dispose()


def test_old_and_new_wire_schema_and_idempotency_key_strict():
    from dataclasses import asdict
    engine,factory,_=fixture()
    try:
        old=ReassignRequest(admin_id=TARGET)
        assert old.request_id is None and old.expected_version is None
        for payload in [{"admin_id":TARGET,"request_id":KEY},{"admin_id":TARGET,"expected_version":0},
            {"admin_id":TARGET,"request_id":"small","expected_version":0},{"admin_id":TARGET,"request_id":KEY,"expected_version":True}]:
            with pytest.raises(ValueError): ReassignRequest(**payload)
        req=ReassignRequest(admin_id=TARGET,request_id=KEY,expected_version=0)
        receipt=asyncio.run(move(factory,request_id=req.request_id,expected_version=req.expected_version))
        wire=ReassignResponse(**asdict(receipt)).model_dump(mode="json")
        assert wire["alert_id"]==ID and wire["assigned_admin_id"]==TARGET and wire["delivery_status"]=="unconfirmed"
        assert wire["reassigned_to"]==TARGET and wire["state"]=="triggered"
    finally: engine.dispose()


def test_actual_asgi_route_with_synthetic_identity_override():
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.api import deps
    from app.api.routes import alerts as alert_routes
    engine,factory,_=fixture()
    actor=[ACTOR]
    app=FastAPI()
    app.include_router(alert_routes.router,prefix="/alerts")
    async def db_override():
        async with Bridge(factory) as db: yield db
    async def admin_override():
        # Explicit test-only identity override, not actual JWT acceptance.
        with factory() as db: return db.get(Admin,actor[0])
    app.dependency_overrides[deps.get_session]=db_override
    app.dependency_overrides[deps.current_admin]=admin_override
    async def run():
        async with AsyncClient(transport=ASGITransport(app=app),base_url="http://synthetic.invalid") as client:
            initial=await client.get("/alerts/"+ID)
            assert initial.status_code==200 and initial.json()["assignment_version"]==0
            path="/alerts/"+ID+"/reassign"
            body={"admin_id":TARGET,"request_id":KEY,"expected_version":0}
            first=await client.post(path,json=body)
            assert first.status_code==200,first.text
            receipt=first.json()
            assert receipt["assigned_admin_id"]==TARGET and receipt["delivery_status"]=="unconfirmed"
            retry=await client.post(path,json=body)
            assert retry.status_code==200 and retry.json()["transfer_id"]==receipt["transfer_id"] and retry.json()["replayed"]
            denied=await client.post("/alerts/"+ID+"/ack",json={})
            assert denied.status_code==403,denied.text
            actor[0]=TARGET
            accepted=await client.post("/alerts/"+ID+"/ack",json={})
            assert accepted.status_code==200 and accepted.json()["state"]=="acked"
            detail=await client.get("/alerts/"+ID)
            assert detail.status_code==200 and detail.json()["assignment_acknowledged"]
            assert detail.json()["assigned_admin_id"]==TARGET and detail.json()["assignment_last_delivery_status"]=="unconfirmed"
            assert any(s["channel"]=="reassign" and s["outcome"]=="accepted" and s["assignment_version"]==1
                for s in detail.json()["escalation_history"])
    try: asyncio.run(run())
    finally: engine.dispose()
