"""Tenant-wide read model of communications and scheduler projections."""
import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .app import esc, form_data, layout
from .email_automation import _candidates, _claimed, _eligibility, automation_paused, MAX_AGE
from .email_automation_rules import read_rule, TRIGGERS
from .setup015_core import audit, context_for, require_csrf, working_company
from .smtp_settings import email_address
from .sql import execute_sql
from .webv1_customer_communications import communication_summary, _local
from .webv1_email_templates import render_template, template_rows

PATH='/operations/communications'
PAGE_SIZE=50


def _booking_refs(c,cid):
    return {int(r['id']):r['ref'] for r in execute_sql(c,
        'SELECT r.id,COALESCE(b.reference,r.reference) AS ref FROM reservations r '
        'LEFT JOIN bookings b ON b.company_id=r.company_id AND b.id=r.booking_id WHERE r.company_id=:tenant',(cid,)).fetchall()}


def _booking_link(rid,refs):
    return f'<a href="/operations/reservations/{int(rid)}">{esc(refs.get(rid,rid))}</a>'


def _history(c,cid):
    groups={}
    for row in execute_sql(c,'SELECT reservation_id,event_type,actor,details_json,created_at FROM reservation_history '
        'WHERE company_id=:tenant AND event_type IN '
        "('COMMUNICATION_PREVIEW','COMMUNICATION_CANCELLED','COMMUNICATION_APPROVED','COMMUNICATION_RESULT') ORDER BY id",(cid,)).fetchall():
        event=dict(row)
        event.update(json.loads(event.pop('details_json')))
        ref=(event.get('after') or {}).get('reference')
        if ref:groups.setdefault((int(event['reservation_id']),ref),[]).append(event)
    out=[]
    for (rid,ref),events in groups.items():
        if events[0]['event_type']!='COMMUNICATION_PREVIEW':continue
        end=events[-1]
        outcome=(end.get('after') or {}).get('outcome')
        status='sent' if outcome=='accepted' else 'attention' if outcome in ('not_sent','uncertain') or end['event_type']=='COMMUNICATION_APPROVED' else 'review'
        out.append((end['created_at'],rid,ref,status,events))
    for row in execute_sql(c,'SELECT d.*,t.name FROM email_automation_dispatches d JOIN email_templates t '
        'ON t.company_id=d.company_id AND t.id=d.template_id WHERE d.company_id=:tenant AND d.reference IS NULL',(cid,)).fetchall():
        # No message was prepared; there is no historic original to resend.
        out.append((row['claimed_at'],int(row['reservation_id']),None,'attention',dict(row)))
    return sorted(out,key=lambda x:str(x[0]),reverse=True)


def _project(c,cid,now,refs):
    out=[]
    until=now+timedelta(days=30)
    for template in template_rows(c,cid,True):
        tid=template['id'];rule=read_rule(c,cid,tid)
        if not rule['enabled']:continue
        for rid,key,pid,due in _candidates(c,cid,rule,now,future_until=until):
            if _claimed(c,cid,tid,rid,key):continue
            master=execute_sql(c,'SELECT * FROM reservations WHERE company_id=:tenant AND id=:rid',(cid,rid)).fetchone()
            if not master or not _eligibility(c,cid,master,rule['settings'],pid):continue
            recipient='';subject=template['subject'];reason=''
            try:
                rendered=render_template(c,cid,rid,tid,pid,automatic=True)
                recipient=email_address(rendered['recipient']);subject=rendered['subject']
            except (HTTPException,ValueError) as e:
                reason=str(e.detail) if isinstance(e,HTTPException) else str(e)
            if now-due>MAX_AGE:reason='Missed by more than 24 hours; requires manual review.'
            out.append((due,rid,template['name'],TRIGGERS[rule['settings']['trigger']],recipient,subject,reason))
    return sorted(out,key=lambda x:x[0])


def register_communications_centre(app):
    db=app.state.database

    @app.get(PATH,response_class=HTMLResponse)
    def centre(request:Request,status:str='all',mode:str='all',page:int=1,q:str=''):
        context=context_for(db,request);cid=int(working_company(context))
        if status not in ('all','sent','attention','review') or mode not in ('all','automatic','manual') or page<1:
            raise HTTPException(400,'Invalid communication filter')
        now=datetime.now(timezone.utc)
        with db.connect() as c:
            paused=automation_paused(c,cid);refs=_booking_refs(c,cid)
            history=_history(c,cid);projected=_project(c,cid,now,refs)
        filtered=[]
        for at,rid,ref,kind,record in history:
            actual_mode=record[0]['after'].get('send_mode','manual') if ref else 'automatic'
            if status!='all' and status!=kind or mode!='all' and mode!=actual_mode:continue
            details=record[0]['after'] if ref else record
            if q and q.casefold() not in ' '.join(str(v) for v in [refs.get(rid,rid),details.get('subject',''),details.get('recipient',''),details.get('type',''),details.get('name','')]).casefold():continue
            if ref:
                summary=communication_summary(rid,ref,record)
            else:
                summary=f'<strong>{esc(record["name"])}</strong> — {esc(record["outcome"])}<br>{esc(record["result"])}<br>No email was prepared. <a href="/operations/reservations/{rid}/communications">Review booking communications</a> | <a href="/setup/email-templates?edit={esc(record["template_id"])}">Review template</a>'
            filtered.append(f'<tr><td>{esc(_local(at))}</td><td>{_booking_link(rid,refs)}</td><td>{summary}</td></tr>')
        def options(values,current):
            return ''.join(f'<option value="{key}" {"selected" if current==key else ""}>{label}</option>' for key,label in values)
        status_choices=options([('all','All results'),('sent','Sent / accepted'),('attention','Needs attention'),('review','Prepared / cancelled')],status)
        mode_choices=options([('all','All sending methods'),('automatic','Automatic'),('manual','Manual')],mode)
        def link(n,label):
            return f'<a href="{PATH}?{esc(urlencode(dict(status=status,mode=mode,q=q,page=n)))}#history">{label}</a>'
        pages=max(1,(len(filtered)+PAGE_SIZE-1)//PAGE_SIZE)
        page=min(page,pages)
        nav=(link(page-1,'Previous')+' | ' if page>1 else '')+f'Page {page} of {pages}'+(' | '+link(page+1,'Next') if page<pages else '')
        history_html=''.join(filtered[(page-1)*PAGE_SIZE:page*PAGE_SIZE]) or '<tr><td colspan="3">No matching communications.</td></tr>'
        scheduled=''.join(f'<tr><td>{esc(_local(due.isoformat()))}</td><td>{_booking_link(rid,refs)}</td><td>{esc(name)}<br>{esc(trigger)}</td><td>{esc(recipient)}<br>{esc(subject)}</td><td>{esc(reason or ("Paused" if paused else "Due" if due<=now else "Scheduled"))}</td></tr>'
            for due,rid,name,trigger,recipient,subject,reason in projected[:100]) or '<tr><td colspan="5">No currently eligible automatic emails due within 30 days.</td></tr>'
        attention=sum(1 for x in history if x[3]=='attention')
        body=f'''<h1>Communications Centre</h1><p><a href="/operations">Return to Operations</a> | <a href="/setup/email-templates">Email templates</a></p>
        <div class="card"><h2>Automatic sending: {"Paused" if paused else "Enabled"}</h2>
        <p>Pausing prevents new automatic sends. Manual emails remain available. An already claimed send may finish. On resuming, eligible messages due in the last 24 hours may send; older missed occurrences require manual review.</p>
        <form method="post" action="{PATH}/pause"><input type="hidden" name="csrf" value="{esc(context['csrf_token'])}">
        <button name="paused" value="{0 if paused else 1}">{"Resume automatic sending" if paused else "Pause automatic sending"}</button></form></div>
        <div class="card"><h2>Scheduled automatic emails</h2>
        <p>{len(projected)} currently eligible occurrence(s) through the next 30 days. Showing the first 100, in France/Central Europe time. This is a live forecast; booking changes, payment and template rules are rechecked before sending. Future event-triggered emails appear only after the event occurs.</p>
        <table><thead><tr><th>Due time</th><th>Booking / enquiry</th><th>Template / trigger</th><th>Recipient / subject</th><th>Status</th></tr></thead><tbody>{scheduled}</tbody></table></div>
        <div class="card" id="history"><h2>Communication history</h2><p>{attention} recorded result(s) needing attention (includes unresolved attempts).</p>
        <form method="get" action="{PATH}#history"><div class="grid"><div><label>Result</label><select name="status">{status_choices}</select></div>
        <div><label>Sending method</label><select name="mode">{mode_choices}</select></div>
        <div><label>Booking reference, recipient or subject</label><input name="q" value="{esc(q)}"></div></div><button>Filter</button></form>
        <p>All times France/Central Europe. SMTP acceptance is not proof of inbox delivery. Check uncertain attempts with the provider before resending.</p>
        <table><thead><tr><th>Latest activity</th><th>Booking / enquiry</th><th>Communication</th></tr></thead><tbody>{history_html}</tbody></table>
        <p>{nav} — {len(filtered)} result(s)</p></div>'''
        return HTMLResponse(layout('Communications Centre',body,context),headers={'Cache-Control':'no-store'})

    @app.post(PATH+'/pause')
    async def pause(request:Request):
        context=context_for(db,request);cid=int(working_company(context));data=await form_data(request);require_csrf(context,data)
        if data.get('paused') not in ('0','1'):raise HTTPException(400,'Choose pause or resume')
        paused=int(data['paused'])
        with db.reservation_write_transaction(cid) as c:
            before=automation_paused(c,cid)
            execute_sql(c,'INSERT INTO company_email_automation(company_id,paused) VALUES(:tenant,:paused) '
                'ON CONFLICT(company_id) DO UPDATE SET paused=excluded.paused',(cid,paused))
            if before!=bool(paused):
                audit(db,context,cid,'EMAIL_AUTOMATION_PAUSE_CHANGED','company_email_automation',cid,
                    before={'paused':before},after={'paused':bool(paused)},connection=c)
        return RedirectResponse(PATH,303)
