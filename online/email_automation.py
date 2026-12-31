"""Opt-in automation worker; all sends share the canonical communication audit and SMTP transport."""
import json
import logging
from datetime import date, datetime, time, timedelta, timezone
from threading import Event, Thread
from uuid import uuid4
from zoneinfo import ZoneInfo

from .database import iso_now
from .email_automation_rules import DATE_TRIGGERS, PAYMENT_TRIGGERS, TRIGGERS, read_rule
from .sql import execute_sql
from .webv1_operational_reservations import reservation_financials
from .webv1_duration_display import visible_end_date

EVENTS={'enquiry_created':'ENQUIRY_CREATED','booking_confirmed':'BOOKING_CREATED',
        'booking_amended':'BOOKING_AMENDED','booking_cancelled':'BOOKING_CANCELLED',
        'payment_received':'BOOKING_PAYMENT_RECORDED','deposit_received':'BOOKING_PAYMENT_RECORDED',
        'balance_received':'BOOKING_PAYMENT_RECORDED'}
MAX_AGE=timedelta(hours=24)
logger=logging.getLogger(__name__)


def _utc(value):
    d=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    return d.replace(tzinfo=d.tzinfo or timezone.utc).astimezone(timezone.utc)


def _local_due(day,s):
    return datetime.combine(day,time.fromisoformat(s['time']),ZoneInfo(s['timezone'])).astimezone(timezone.utc)


def _dates(c,cid,rid):
    rows=execute_sql(c,'SELECT re.arrival_date,re.departure_date,re.pricing_snapshot_json,se.pricing_method FROM reservation_elements re '
        'JOIN setup_elements se ON se.company_id=re.company_id AND se.id=re.element_id WHERE re.company_id=:tenant AND re.reservation_id=:rid',(cid,rid)).fetchall()
    if not rows:return None,None
    starts=[];ends=[]
    for row in rows:
        method=json.loads(row['pricing_snapshot_json'] or '{}').get('pricing_method') or row['pricing_method']
        starts.append(date.fromisoformat(str(row['arrival_date'])))
        ends.append(date.fromisoformat(visible_end_date(row['departure_date'],method)))
    return min(starts),max(ends)


def _valid_payments(c,cid,rid):
    return [dict(p) for p in execute_sql(c,'SELECT p.id,p.amount FROM booking_payments p WHERE p.company_id=:tenant AND p.reservation_id=:rid '
        'AND NOT EXISTS(SELECT 1 FROM booking_payment_voids v WHERE v.company_id=p.company_id AND v.payment_id=p.id) ORDER BY p.id',(cid,rid)).fetchall()]


def _eligibility(c,cid,master,s,pid):
    rid=master['id']; state=master['state']; trigger=s['trigger']
    required=('CANCELLED' if trigger=='booking_cancelled' else None if trigger=='enquiry_created' else 'CONFIRMED')
    if required and state!=required:return False
    if trigger=='enquiry_created' and state not in ('ENQUIRY_HELD','ENQUIRY_RELEASED'):return False
    if s['status']!='any' and state!=s['status']:return False
    f=reservation_financials(c,cid,rid);paid=f['paid'];total=f['total'];outstanding=f['outstanding']
    if trigger in PAYMENT_TRIGGERS:
        payments=_valid_payments(c,cid,rid)
        chosen=next((p for p in payments if p['id']==pid),None)
        if not chosen:return False
        before=round(sum(float(p['amount']) for p in payments if p['id']<pid),2)
        after=round(before+float(chosen['amount']),2)
        if trigger=='deposit_received' and not (before==0 and 0<after<total):return False
        if trigger=='balance_received' and not (before<total<=after and outstanding==0):return False
    condition=s['payment']
    if condition=='any':return True
    if condition=='none':return paid==0
    if condition=='outstanding':return outstanding>0
    if condition=='part_paid':return 0<paid<total
    if condition=='fully_paid':return outstanding==0
    rule=execute_sql(c,'SELECT * FROM payment_rules WHERE company_id=:tenant',(cid,)).fetchone()
    if not rule or rule['always_require_full_payment'] or (rule['full_payment_threshold'] is not None and total<=float(rule['full_payment_threshold'])):
        deposit=total
    else:
        deposit=min(total,round(total*float(rule['deposit_value'])/100 if rule['deposit_type']=='percent' else float(rule['deposit_value']),2))
    return paid<deposit if condition=='deposit_due' else paid>=deposit


def _candidates(c,cid,rule,now,rid=None,*,future_until=None):
    limit=future_until or now
    s=rule['settings'];trigger=s['trigger'];activated=_utc(rule['activated_at'])
    if trigger in EVENTS:
        query='SELECT id,reservation_id,details_json,created_at FROM reservation_history WHERE company_id=:tenant AND event_type=:kind AND id>:minimum'
        args=(cid,EVENTS[trigger],int(rule['event_watermark']))
        if rid is not None:query+=' AND reservation_id=:rid';args+= (rid,)
        for e in execute_sql(c,query+' ORDER BY id',args).fetchall():
            occurred=_utc(e['created_at'])
            if s['timing']=='immediate':due=occurred
            else:due=_local_due(occurred.astimezone(ZoneInfo(s['timezone'])).date()+timedelta(days=s['days']),s)
            if due<occurred:due=occurred
            if due>limit:continue
            after=json.loads(e['details_json']).get('after') or {}
            pid=after.get('payment_id') if trigger in PAYMENT_TRIGGERS else None
            yield (int(e['reservation_id']),f'event:{trigger}:{e["id"]}',int(pid) if pid else None,due)
        return
    query='SELECT id FROM reservations WHERE company_id=:tenant AND state=:state'
    args=(cid,'CONFIRMED')
    if rid is not None:query+=' AND id=:rid';args+=(rid,)
    for row in execute_sql(c,query+' ORDER BY id',args).fetchall():
        rid2=int(row['id']);arrival,departure=_dates(c,cid,rid2)
        if arrival is None:continue
        if trigger=='arrival':anchor=arrival
        elif trigger=='departure':anchor=departure
        else:
            payment_rule=execute_sql(c,'SELECT balance_due_days FROM payment_rules WHERE company_id=:tenant',(cid,)).fetchone()
            if payment_rule is None:continue
            anchor=arrival-timedelta(days=int(payment_rule['balance_due_days'] or 0))
        offset=-s['days'] if s['timing']=='before' else s['days'] if s['timing']=='after' else 0
        day=anchor+timedelta(days=offset)
        repeat=int(s['repeat_days'])
        if repeat:
            today=now.astimezone(ZoneInfo(s['timezone'])).date()
            base=day
            if today>=base:
                day+=timedelta(days=((today-base).days//repeat)*repeat)
                if _local_due(day,s)>now:day-=timedelta(days=repeat)
            if future_until:
                day=max(day,base)
            elif day<base or today<base:
                continue
        while True:
            due=_local_due(day,s)
            if due>limit or (repeat and day>departure):break
            if due>=activated:
                key=f'date:{trigger}:{anchor.isoformat()}:{day.isoformat() if repeat else "once"}'
                yield (rid2,key,None,due)
            if not repeat or not future_until:break
            day+=timedelta(days=repeat)


def automation_paused(c,cid):
    row=execute_sql(c,'SELECT paused FROM company_email_automation WHERE company_id=:tenant',(cid,)).fetchone()
    return bool(row and row['paused'])


def _claimed(c,cid,tid,rid,key):
    return execute_sql(c,'SELECT 1 FROM email_automation_dispatches WHERE company_id=:tenant AND template_id=:template AND reservation_id=:rid AND occurrence_key=:key',(cid,tid,rid,key)).fetchone() is not None


def _record(c,cid,tid,rid,key,ref,outcome,result,now):
    execute_sql(c,'INSERT INTO email_automation_dispatches(company_id,template_id,reservation_id,occurrence_key,reference,outcome,result,claimed_at) '
        'VALUES(:tenant,:template,:rid,:key,:ref,:outcome,:result,:at)',
        (cid,tid,rid,key,ref,outcome,result,now.isoformat(timespec='seconds')))


def _dispatch(database,cid,tid,rid,key,now):
    from .webv1_email_templates import render_template
    from .webv1_customer_communications import _event,_master,_message_id,_checksum,delivery_config,deliver
    from .smtp_settings import email_address
    from fastapi import HTTPException
    context=dict(user_id=None,role='automation',acting_company_id=cid)
    with database.reservation_write_transaction(cid) as c:
        rule=read_rule(c,cid,tid)
        if automation_paused(c,cid) or not rule['enabled'] or _claimed(c,cid,tid,rid,key):return 0
        # Re-read trigger dates, state, financials and template inside the shared
        # tenant lock. A competing worker cannot claim the same occurrence.
        candidate=next((q for q in _candidates(c,cid,rule,now,rid) if q[1]==key),None)
        if not candidate:return 0
        _,_,pid,due=candidate
        master=_master(c,cid,rid)
        if not _eligibility(c,cid,master,rule['settings'],pid):return 0
        if now-due>MAX_AGE:
            _record(c,cid,tid,rid,key,None,'expired','Due time missed by more than 24 hours. Review manually.',now)
            return 0
        try:
            rendered=render_template(c,cid,rid,tid,pid,automatic=True)
            recipient=email_address(rendered['recipient'])
        except (HTTPException,ValueError) as exc:
            reason=str(exc.detail) if isinstance(exc,HTTPException) else str(exc)
            _record(c,cid,tid,rid,key,None,'not_sent',reason,now)
            return 0
        font=execute_sql(c,'SELECT email_font FROM companies WHERE id=:tenant',(cid,)).fetchone()[0]
        config=delivery_config(cid,database,c)
        sender=config['sender'] if config else None
        ref=uuid4().hex
        details=dict(reference=ref,recipient=recipient,sender=sender,subject=rendered['subject'],message=rendered['message'],
            type=rendered['template_name'],template_id=tid,template_revision=rendered['template_revision'],
            kind='template',payment_id=pid,source_hash=_checksum(rendered),attachments=[],email_font=font,
            copy_recipients=[a for a in rendered['copy_recipients'] if a.casefold()!=recipient.casefold()],
            send_mode='automatic',automation_trigger=TRIGGERS[rule['settings']['trigger']],automation_occurrence=key,
            scheduled_at=due.isoformat(),config_revision=config.get('revision') if config else None)
        message_id=_message_id(details,sender) if sender else None
        _record(c,cid,tid,rid,key,ref,'claimed','Claimed; mail provider outcome not yet recorded.',now)
        _event(database,context,c,master,'COMMUNICATION_PREVIEW',details)
        _event(database,context,c,master,'COMMUNICATION_APPROVED',dict(reference=ref,recipient=recipient,
            sender=sender,message_id=message_id,copy_recipients=details['copy_recipients'],send_mode='automatic'))
    # External transport outside the database write lock. A crash after claim
    # never retries automatically: the unresolved record remains visible.
    try:outcome,label=deliver(cid,details,config=config)
    except Exception:outcome,label='uncertain','Delivery is not confirmed. Check the provider before manually resending.'
    with database.reservation_write_transaction(cid) as c:
        _event(database,context,c,_master(c,cid,rid),'COMMUNICATION_RESULT',dict(reference=ref,outcome=outcome,result=label,
            sender=sender,message_id=message_id,copy_recipients=details['copy_recipients'],send_mode='automatic'))
        execute_sql(c,'UPDATE email_automation_dispatches SET outcome=:outcome,result=:label WHERE company_id=:tenant AND template_id=:template AND reservation_id=:rid AND occurrence_key=:key',
            (outcome,label,cid,tid,rid,key))
    return 1


def run_cycle(database,now=None,company_id=None):
    now=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    with database.connect() as c:
        sql='SELECT company_id,template_id FROM email_automation_rules WHERE enabled=1'
        args=()
        if company_id is not None:sql+=' AND company_id=:tenant';args=(company_id,)
        rules=[dict(r) for r in execute_sql(c,sql,args).fetchall()]
    count=0
    for item in rules:
        cid=int(item['company_id']);tid=item['template_id']
        try:
            with database.connect() as c:
                rule=read_rule(c,cid,tid)
                if automation_paused(c,cid) or not rule['enabled']:continue
                due=[]
                for q in _candidates(c,cid,rule,now):
                    if _claimed(c,cid,tid,q[0],q[1]):continue
                    current=execute_sql(c,'SELECT * FROM reservations WHERE company_id=:tenant AND id=:rid',(cid,q[0])).fetchone()
                    if current and _eligibility(c,cid,current,rule['settings'],q[2]):
                        due.append(q)
                        if len(due)>=100:break
            for rid,key,_,_ in due[:100]:
                count+=_dispatch(database,cid,tid,rid,key,now)
        except Exception:
            logger.exception('Email automation rule processing failed for client %s',cid)
    return count


def register_automation_worker(app):
    stop=Event()
    def loop():
        while not stop.wait(60):
            try:run_cycle(app.state.database)
            except Exception:logger.exception('Email automation cycle failed')
    def startup():
        stop.clear()
        app.state.email_automation_thread=Thread(target=loop,name='dbs-email-automation',daemon=True)
        app.state.email_automation_thread.start()
    def shutdown():
        stop.set()
        worker=getattr(app.state,'email_automation_thread',None)
        if worker:worker.join(timeout=5)
    app.add_event_handler('startup',startup)
    app.add_event_handler('shutdown',shutdown)
