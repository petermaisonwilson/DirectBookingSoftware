"""Validated per-template automation configuration. Saving never sends email."""
import json
from datetime import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .app import esc
from .database import iso_now
from .sql import execute_sql

TRIGGERS={
 'enquiry_created':'Enquiry created','booking_confirmed':'Booking confirmed',
 'booking_amended':'Booking amended','booking_cancelled':'Booking cancelled',
 'payment_received':'Any payment received','deposit_received':'First partial payment received (deposit)',
 'balance_received':'Payment clears outstanding balance',
 'arrival':'Arrival date','departure':'Departure date','balance_due':'Balance due date',
}
DATE_TRIGGERS={'arrival','departure','balance_due'}
PAYMENT_TRIGGERS={'payment_received','deposit_received','balance_received'}
STATES={'any':'Any applicable status','ENQUIRY_HELD':'Holding Space','ENQUIRY_RELEASED':'Released','CONFIRMED':'Confirmed','CANCELLED':'Cancelled'}
PAYMENTS={'any':'Any payment status','none':'No payment received','outstanding':'Outstanding balance',
          'part_paid':'Part paid','fully_paid':'Fully paid','deposit_due':'Deposit outstanding','deposit_paid':'Deposit paid'}
DEFAULT={'trigger':'arrival','timing':'before','days':1,'time':'09:00','timezone':'Europe/Paris',
         'status':'CONFIRMED','payment':'any','repeat_days':0}
ZONES={'Europe/Paris':'France / Central Europe','Europe/London':'UK','UTC':'UTC'}


def read_rule(c,cid,tid):
    row=execute_sql(c,'SELECT * FROM email_automation_rules WHERE company_id=:tenant AND template_id=:id',(cid,tid)).fetchone()
    if row is None: return dict(enabled=0,settings=dict(DEFAULT),activated_at='',event_watermark=0)
    out=dict(row);out['settings']=json.loads(out['settings_json']);return out


def parse_rule(data,fields):
    enabled=int(data.get('auto_enabled')=='yes')
    if not enabled:
        return enabled,None
    if data.get('auto_authorise')!='yes':
        raise ValueError('Explicitly authorise automatic sending before saving.')
    mode=str(data.get('auto_trigger',''))
    timing=str(data.get('auto_timing',''))
    status=str(data.get('auto_status',''))
    payment=str(data.get('auto_payment',''))
    zone=str(data.get('auto_timezone',''))
    if mode not in TRIGGERS or timing not in ('immediate','before','after') or status not in STATES or payment not in PAYMENTS or zone not in ZONES:
        raise ValueError('Choose valid automation trigger, timing, status, payment condition and timezone.')
    if mode not in DATE_TRIGGERS and timing=='before':
        raise ValueError('An event cannot send before it happens.')
    allowed=('any','ENQUIRY_HELD','ENQUIRY_RELEASED') if mode=='enquiry_created' else ('any','CANCELLED') if mode=='booking_cancelled' else ('any','CONFIRMED')
    if status not in allowed:
        raise ValueError('The selected booking status cannot qualify for this trigger.')
    if fields and mode not in PAYMENT_TRIGGERS:
        raise ValueError('Payment-specific fields require a payment trigger.')
    days=int(data.get('auto_days',0)); repeat=int(data.get('auto_repeat_days',0))
    if not 0<=days<=365 or not 0<=repeat<=60:
        raise ValueError('Choose timing from 0 to 365 days and repeat interval from 0 to 60 days.')
    if timing=='immediate':days=0
    if repeat and (mode not in ('arrival','balance_due') or payment!='outstanding'):
        raise ValueError('Repeating is only available for arrival/balance-due reminders while a balance remains outstanding.')
    at=str(data.get('auto_time','09:00'))
    try:
        t=time.fromisoformat(at)
        if t.tzinfo or t.second or t.microsecond: raise ValueError()
        ZoneInfo(zone)
    except (ValueError,ZoneInfoNotFoundError): raise ValueError('Choose a valid send time and timezone.') from None
    return enabled,dict(trigger=mode,timing=timing,days=days,time=t.strftime('%H:%M'),timezone=zone,status=status,payment=payment,repeat_days=repeat)


def save_rule(c,cid,tid,enabled,settings):
    old=read_rule(c,cid,tid)
    settings=settings or old['settings']
    watermark=execute_sql(c,'SELECT COALESCE(MAX(id),0) FROM reservation_history WHERE company_id=:tenant',(cid,)).fetchone()[0]
    # Each explicit activation applies only to future events and future due times.
    execute_sql(c,'INSERT INTO email_automation_rules(company_id,template_id,enabled,settings_json,activated_at,event_watermark) '
        'VALUES(:tenant,:id,:enabled,:settings,:at,:watermark) ON CONFLICT(company_id,template_id) DO UPDATE SET '
        'enabled=excluded.enabled,settings_json=excluded.settings_json,activated_at=excluded.activated_at,event_watermark=excluded.event_watermark',
        (cid,tid,enabled,json.dumps(settings,sort_keys=True),iso_now(),int(watermark)))


def controls(rule):
    s=rule['settings']
    def select(name,choices,key):
        opts=''.join(f'<option value="{esc(v)}" {"selected" if v==s[key] else ""}>{esc(label)}</option>' for v,label in choices.items())
        return f'<select name="{name}">{opts}</select>'
    return f'''<h3>Automatic sending</h3>
    <label class="authorisation-check"><input type="checkbox" name="auto_enabled" value="yes" {"checked" if rule["enabled"] else ""}><span>Enable automatic sending</span></label>
    <label>Trigger</label>{select("auto_trigger",TRIGGERS,"trigger")}
    <label>Timing</label>{select("auto_timing",{"immediate":"Immediately / on the date","before":"Days before","after":"Days after"},"timing")}
    <div class="grid"><div><label>Number of days</label><input type="number" name="auto_days" min="0" max="365" value="{s['days']}"></div>
    <div><label>Send time (date or delayed triggers)</label><input type="time" name="auto_time" value="{esc(s['time'])}"></div></div>
    <label>Time zone</label>{select("auto_timezone",ZONES,"timezone")}
    <label>Booking status condition</label>{select("auto_status",STATES,"status")}
    <label>Payment condition</label>{select("auto_payment",PAYMENTS,"payment")}
    <label>Repeat every X days (0 = once)</label><input type="number" name="auto_repeat_days" min="0" max="60" value="{s['repeat_days']}">
    <p>Repeat only arrival or balance-due reminders while payment remains outstanding; stops at departure. No prior events or past due dates are sent on activation. The server checks for due messages each minute.</p>
    <label class="authorisation-check"><input type="checkbox" name="auto_authorise" value="yes"><span>I authorise automatic sending of this template when its conditions are met.</span></label>
    <p>Preview the wording using a booking before enabling. Disable automatic sending at any time. Do not use these operational rules for marketing emails.</p>'''
