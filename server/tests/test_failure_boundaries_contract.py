"""5.5 offline source contract. Real HTTP adapters with MockTransport and real SQLite ORM.
Synthetic tokens only; no provider network. Native async/PG/device/SIP/outbox remain gates.
"""
import asyncio
from datetime import timedelta

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select, func

from app.models import Admin, Alert, AlertStep, Device, EscalationProfile, EscalationStepDefinition
from app.models.enums import AlertState
from app.services import alerts, dispatch, escalation, push, telegram
from app.services.dispatch import DeviceRef, PushDispatcher
from app.services.push import FcmClient, PushResult, ServiceAccount
from app.services.telegram import TelegramClient
from test_alert_transfer_contract import ACTOR, ID, fixture, Bridge

SECRET = "SYNTHETIC-DO-NOT-ECHO"


def account():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()
    return ServiceAccount("synthetic-project","fixture@example.invalid",pem)


async def fcm_exchange(account, send, *, token_response=None):
    calls=[]
    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/token":
            return token_response or httpx.Response(200,json={"access_token":SECRET,"expires_in":3600})
        return send(request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result=await FcmClient(account,http=http).send_data("synthetic-token",{"summary":"fixture"})
    assert SECRET not in (result.note or "")
    return result,calls


def test_fcm_malformed_success_send_timeout_and_preconnect_failure_no_replay():
    acc=account()
    async def run():
        for response in [
            httpx.Response(200,text=SECRET),httpx.Response(200,json=[]),httpx.Response(200,json={}),
            httpx.Response(200,json={"name":""}),httpx.Response(202,json={"unexpected":SECRET}),
        ]:
            result,calls=await fcm_exchange(acc,lambda req:response)
            assert result.outcome=="unknown" and not result.token_invalid and len(calls)==2
        accepted,calls=await fcm_exchange(acc,lambda req:httpx.Response(200,json={"name":SECRET}))
        assert accepted.outcome=="delivered" and len(calls)==2
        def timeout(req):raise httpx.ReadTimeout(SECRET,request=req)
        def connect(req):raise httpx.ConnectError(SECRET,request=req)
        for callback,outcome in [(timeout,"unknown"),(connect,"failed")]:
            result,calls=await fcm_exchange(acc,callback)
            assert result.outcome==outcome and len(calls)==2 and not result.token_invalid
        result,calls=await fcm_exchange(acc,lambda req:pytest.fail("no FCM send"),token_response=httpx.Response(200,json={"access_token":[],"secret":SECRET}))
        assert result.outcome=="failed" and len(calls)==1
        result,calls=await fcm_exchange(acc,lambda req:pytest.fail("no FCM send"),token_response=httpx.Response(403,text=SECRET))
        assert result.outcome=="failed" and len(calls)==1
    asyncio.run(run())


def error_body(code,status,error_code,typed=True):
    return {"error":{"code":code,"status":status,"message":SECRET,
        "details":[{"@type":"type.googleapis.com/google.firebase.fcm.v1.FcmError" if typed else "unknown","errorCode":error_code}]}}


def test_fcm_only_typed_unregistered_is_revocation_no_raw_provider_bodies():
    acc=account()
    async def run():
        cases=[
            (404,error_body(404,"NOT_FOUND","UNREGISTERED"),True),
            (404,error_body(404,"NOT_FOUND","UNREGISTERED",False),False),
            (404,{"error":{"code":404,"status":"NOT_FOUND","message":SECRET}},False),
            (400,error_body(400,"INVALID_ARGUMENT","INVALID_ARGUMENT"),False),
            (403,error_body(403,"PERMISSION_DENIED","SENDER_ID_MISMATCH"),False),
            (503,{"error":{"status":"UNAVAILABLE","details":{}}},False),
            (429,error_body(429,"RESOURCE_EXHAUSTED","QUOTA_EXCEEDED"),False),
            (404,{"error":[SECRET]},False),
        ]
        for code,body,invalid in cases:
            result,calls=await fcm_exchange(acc,lambda req:httpx.Response(code,json=body))
            assert result.token_invalid is invalid and result.outcome==("invalid_token" if invalid else "failed")
            assert len(calls)==2
        result,_=await fcm_exchange(acc,lambda req:httpx.Response(502,text=SECRET))
        assert result.outcome=="failed" and not result.token_invalid
    asyncio.run(run())


def test_telegram_invalid_success_and_timeout_redact_fake_token_and_body():
    async def run():
        async def exchange(handler):
            calls=[]
            def wrap(req):
                calls.append(req.url.path.rsplit("/",1)[-1])
                return handler(req)
            async with httpx.AsyncClient(transport=httpx.MockTransport(wrap)) as http:
                result=await TelegramClient("123:"+SECRET,http=http).send_alert("fixture",title="t",body="b",alert_id=ID,step=1)
            assert SECRET not in (result.note or "") and calls==["sendMessage"]
            return result
        good=await exchange(lambda req:httpx.Response(200,json={"ok":True,"result":{"message_id":42}}))
        assert good.outcome=="delivered" and good.message_id==42
        for body in [None,[],{},{"ok":"true"},{"ok":True},{"ok":True,"result":{"message_id":True}},{"ok":True,"result":{"message_id":"42"}}]:
            result=await exchange(lambda req:httpx.Response(200,json=body))
            assert result.outcome=="unknown" and result.message_id is None
        result=await exchange(lambda req:httpx.Response(200,text=SECRET))
        assert result.outcome=="unknown"
        result=await exchange(lambda req:httpx.Response(200,json={"ok":False,"error_code":403,"description":SECRET}))
        assert result.outcome=="failed" and "403" in result.note
        assert (await exchange(lambda req:httpx.Response(403,text=SECRET))).outcome=="failed"
        def timeout(req):raise httpx.ReadTimeout(str(req.url),request=req)
        def connect(req):raise httpx.ConnectError(str(req.url),request=req)
        assert (await exchange(timeout)).outcome=="unknown"
        assert (await exchange(connect)).outcome=="failed"
    asyncio.run(run())


def test_real_fanout_continues_and_cleanup_preserves_exact_replacement_token():
    engine,factory,_=fixture()
    with factory() as db:
        db.add_all([
            Device(id="d-dead",admin_id=ACTOR,token="dead",platform="android"),
            Device(id="d-replaced",admin_id=ACTOR,token="new",platform="android"),
        ]);db.commit()
        alert=db.get(Alert,ID)
        class MockFcm:
            def __init__(self):self.sent=[]
            async def send_data(self,token,data,**kwargs):
                self.sent.append(token)
                if token=="throw":raise RuntimeError(SECRET)
                if token=="good":return PushResult("delivered",SECRET)
                return PushResult("invalid_token",SECRET,token_invalid=True)
        fcm=MockFcm();adapter=PushDispatcher(lambda:Bridge(factory),fcm)
        devices=[DeviceRef("d-throw","throw","android"),DeviceRef("d-good","good","android"),
                 DeviceRef("d-dead","dead","android"),DeviceRef("d-replaced","old","android")]
        async def run():
            results=await adapter._fan_out(devices,alert,{"fixture":"true"})
            assert fcm.sent==["throw","good","dead","old"]
            assert [r.outcome for _,r in results]==["unknown","delivered","invalid_token","invalid_token"]
            outcome,note=await adapter._finish(results,"fixture")
            assert outcome=="delivered" and SECRET not in note and "1 из 4" in note and "отключено 1" in note
        try:asyncio.run(run())
        finally:db.close()
    try:
        with factory() as db:
            assert db.get(Device,"d-dead").is_active is False
            assert db.get(Device,"d-replaced").is_active is True and db.get(Device,"d-replaced").token=="new"
    finally:engine.dispose()


def test_cleanup_exception_does_not_erase_accepted_send_or_claim_delivery(monkeypatch):
    adapter=PushDispatcher(lambda:pytest.fail("no real DB"),None)
    async def broken(devices):raise RuntimeError(SECRET)
    monkeypatch.setattr(adapter,"_deactivate",broken)
    d=DeviceRef("device","synthetic","android")
    async def run():
        outcome,note=await adapter._finish([(d,PushResult("delivered",SECRET)),(d,PushResult("invalid_token",SECRET,True))],"fixture")
        assert outcome=="delivered" and "не подтверждено" in note and SECRET not in note
        outcome,note=await adapter._finish([(d,PushResult("unknown",SECRET))],"fixture")
        assert outcome=="unknown" and SECRET not in note
        assert (await adapter._finish([],"fixture"))[0]=="failed"
    asyncio.run(run())


def test_actual_worker_offline_unknown_sip_unconnected_and_restart(monkeypatch):
    engine,factory,_=fixture()
    moment=alerts.now()+timedelta(seconds=1)
    clock=[moment];monkeypatch.setattr(escalation,"now",lambda:clock[0])
    with factory() as db:
        db.get(EscalationProfile,"profile").max_steps=3
        a=db.get(EscalationStepDefinition,"d1");a.channel="push";a.target="current"
        b=db.get(EscalationStepDefinition,"d2");b.channel="telegram";b.target="current"
        db.add(EscalationStepDefinition(id="d3",profile_id="profile",step=3,channel="call",delay_seconds=3600,target="current"))
        db.add(Device(id="stale-phone",admin_id=ACTOR,token="synthetic-stale",platform="android",last_seen_at=moment-timedelta(days=1)))
        db.commit()
    class NoProvider:
        def __init__(self):self.called=[]
        async def send(self,channel,alert,target,*,step):
            self.called.append((channel,step))
            if channel=="telegram":raise RuntimeError(SECRET)
            return await PushDispatcher(lambda:Bridge(factory),None).send(channel,alert,target,step=step)
    recorder=NoProvider()
    async def fresh():
        async with Bridge(factory) as session:return await escalation.process_due_alert(session,ID,recorder)
    try:
        assert asyncio.run(fresh())=="step:1"
        assert recorder.called==[]
        assert asyncio.run(fresh())=="skipped"
        clock[0]+=timedelta(seconds=30)
        assert asyncio.run(fresh())=="step:2"
        assert recorder.called==[("telegram",2)]
        assert asyncio.run(fresh())=="skipped"
        clock[0]+=timedelta(seconds=30)
        assert asyncio.run(fresh())=="step:3"
        assert recorder.called==[("telegram",2),("call",3)]
        with factory() as db:
            row=db.get(Alert,ID)
            steps=list(db.scalars(select(AlertStep).order_by(AlertStep.step)))
            assert [s.outcome for s in steps]==["failed","unknown","skipped"]
            assert all(SECRET not in (s.note or "") for s in steps)
            assert row.current_step==3 and row.state==AlertState.NOTIFYING
        clock[0]+=timedelta(seconds=300)
        assert asyncio.run(fresh())=="expired"
        assert len(recorder.called)==2
    finally:engine.dispose()


def test_synthetic_sip_busy_noanswer_line_failure_and_cancellation(monkeypatch):
    for outcome in ("busy","no_answer","failed","unknown"):
        engine,factory,_=fixture();moment=alerts.now()+timedelta(seconds=1)
        monkeypatch.setattr(escalation,"now",lambda:moment)
        with factory() as db:
            db.get(EscalationStepDefinition,"d1").channel="call";db.commit()
        class Port:
            async def send(self,*args,**kwargs):return outcome,"synthetic SIP outcome"
        async def run():
            async with Bridge(factory) as session:return await escalation.process_due_alert(session,ID,Port())
        try:
            assert asyncio.run(run())=="step:1"
            with factory() as db:
                row=db.get(Alert,ID)
                assert row.current_step==1 and alerts.coerce_aware(row.next_action_at)==moment+timedelta(seconds=30)
                assert db.scalar(select(AlertStep)).outcome==outcome
        finally:engine.dispose()
    engine,factory,_=fixture()
    monkeypatch.setattr(escalation,"now",lambda:alerts.now()+timedelta(seconds=1))
    class Cancel:
        async def send(self,*args,**kwargs):raise asyncio.CancelledError
    async def run_cancel():
        async with Bridge(factory) as session:return await escalation.process_due_alert(session,ID,Cancel())
    try:
        with pytest.raises(asyncio.CancelledError):asyncio.run(run_cancel())
        with factory() as db:
            assert db.get(Alert,ID).current_step==0
            assert db.scalar(select(func.count()).select_from(AlertStep))==0
    finally:engine.dispose()


def test_actual_httpx_info_filter_suppresses_only_telegram_bot_url():
    import logging
    records=[]
    class Capture(logging.Handler):
        def emit(self, record): records.append(record.getMessage())
    log=logging.getLogger("httpx")
    previous_level=log.level;handler=Capture();log.addHandler(handler);log.setLevel(logging.INFO)
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda req:httpx.Response(200,json={"ok":True,"result":{"message_id":42}})
        )) as http:
            result=await TelegramClient("123:"+SECRET,http=http).send_alert("fixture",title="t",body="b",alert_id=ID,step=1)
            assert result.outcome=="delivered"
            # A real HTTPX summary for a non-provider URL must remain visible.
            await http.get("https://example.invalid/synthetic")
    try:
        asyncio.run(run())
        assert records and any("https://example.invalid/synthetic" in row for row in records)
        assert all(SECRET not in row and "api.telegram.org/bot" not in row for row in records)
    finally:
        log.removeHandler(handler);log.setLevel(previous_level)
