"""Explicit staff-approved customer communications with permanent reservation history.

No lifecycle action, GET request or retry worker sends email. A compose POST
creates an immutable preview; a separate authorised Send POST claims it once.
Transport credentials are encrypted and never returned to the browser or audit data.
"""
from datetime import datetime, timezone
from email.message import EmailMessage
from hashlib import sha256
import json
import os
import smtplib
import ssl
from uuid import uuid4
from zoneinfo import ZoneInfo
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .app import esc, form_data, layout
from .font_preferences import DEFAULT_FONT, font_stack, preference
from .setup015_core import audit, context_for, require_csrf, working_company
from .sql import execute_sql
from .smtp_settings import email_address as _address, saved_settings, public_config, open_authenticated, close_smtp
from .smtp_secrets import SecretUnavailable
from .webv1_customer_documents import document_for, document_text
from .webv1_email_templates import render_template, template_rows

EVENTS = ('COMMUNICATION_PREVIEW','COMMUNICATION_CANCELLED','COMMUNICATION_APPROVED','COMMUNICATION_RESULT')


def _master(c,cid,rid):
    row=execute_sql(c,'SELECT * FROM reservations WHERE company_id=:tenant AND id=:reservation',(cid,rid)).fetchone()
    if row is None:
        raise HTTPException(404,'Reservation not found')
    return dict(row)


def _events(c,cid,rid):
    found=execute_sql(c,'SELECT event_type,actor,details_json,created_at FROM reservation_history '
        'WHERE company_id=:tenant AND reservation_id=:reservation AND event_type IN '
        "('COMMUNICATION_PREVIEW','COMMUNICATION_CANCELLED','COMMUNICATION_APPROVED','COMMUNICATION_RESULT') ORDER BY id",
        (cid,rid)).fetchall()
    return [dict(event_type=r['event_type'],actor=r['actor'],created_at=r['created_at'],
                 **json.loads(r['details_json'])) for r in found]


def _event(database,context,c,master,event,details):
    source='booking' if master['booking_id'] else 'enquiry'
    source_id=master[source+'_id']
    if source_id is None:
        raise HTTPException(409,'Reservation has no operational source')
    audit(database,context,master['company_id'],event,source,source_id,after=details,connection=c)


def _customer(c,master):
    row=execute_sql(c,'SELECT first_name,last_name,email FROM customer_records WHERE company_id=:tenant AND id=:customer',
                    (master['company_id'],master['customer_id'])).fetchone()
    if row is None:
        raise HTTPException(409,'Link a customer before composing a message')
    return dict(row)


def _checksum(doc):
    return sha256(json.dumps(doc,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()


def delivery_config(cid,database=None,connection=None):
    """Saved settings take precedence; a disabled or unreadable row fails closed."""
    if database is not None:
        if connection is None:
            with database.connect() as c:
                return delivery_config(cid,database,c)
        row=saved_settings(connection,cid)
        if row is not None:
            try:
                return public_config(database,cid,row)
            except (SecretUnavailable,ValueError):
                return None
    # Existing deployment-only configurations remain supported when no saved
    # row exists. Never fall back after the client has chosen to disable it.
    try:
        value=json.loads(os.environ.get('DBS_SMTP_CONFIG_JSON','{}')).get(str(cid))
        if not isinstance(value,dict):
            return None
        if not all(isinstance(value.get(key),str) for key in ('host','sender','username','password')):
            return None
        host=value['host'].strip()
        mode=value.get('tls_mode','implicit')
        if mode not in ('implicit','starttls'):
            return None
        port=int(value.get('port',465 if mode=='implicit' else 587))
        username=value['username']
        password=value['password']
        if not host or any(ch.isspace() for ch in host) or not 1<=port<=65535 or not username or not password:
            return None
        return dict(host=host,port=port,tls_mode=mode,sender=_address(value['sender']),
                    username=username,password=password)
    except (ValueError,TypeError,KeyError,AttributeError):
        return None


def email_html(details):
    text=esc(details['message']).replace('\r\n','\n').replace('\r','\n').replace('\n','<br>')
    return f'<html><body><div style="font-family:{esc(font_stack(details.get("email_font",DEFAULT_FONT)))};font-size:11pt;white-space:pre-wrap">{text}</div></body></html>'


_CONFIG_UNSET=object()


def _message_id(details,sender):
    return f'<{details["reference"]}@{sender.split("@")[-1]}>'


def deliver(cid,details,*,config=_CONFIG_UNSET):
    """Authenticated TLS SMTP; explicit rejection vs uncertain DATA outcome.

    The caller may pass the exact configuration captured at approval. Secrets
    never go into the message, browser or immutable history.
    """
    if config is _CONFIG_UNSET:
        config=delivery_config(cid)
    if not config:
        return 'not_sent','No verified email service configured for this client.'
    sender=config['sender']
    message=EmailMessage()
    message['From']=sender;message['To']=details['recipient']
    message['Subject']=details['subject']
    copies=details.get('copy_recipients',[])
    if copies: message['Bcc']=', '.join(copies)
    message['Message-ID']=_message_id(details,sender)
    message.set_content(details['message'])
    message.add_alternative(email_html(details),subtype='html')
    server=None
    transmitting=False
    try:
        server=open_authenticated(config)
        transmitting=True
        refused=server.send_message(message)
        if refused:
            rejected={str(address).casefold() for address in refused}
            if details['recipient'].casefold() in rejected:
                return 'not_sent','Mail provider refused the customer recipient. Any accepted blind copies may still have been sent.'
            return 'accepted','Accepted by the mail provider; inbox delivery is not guaranteed. One or more blind-copy recipients were refused: '+', '.join(a for a in copies if a.casefold() in rejected)
        return 'accepted','Accepted by the mail provider; inbox delivery is not guaranteed.'
    except (smtplib.SMTPAuthenticationError,smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPDataError):
        return 'not_sent','Mail provider explicitly rejected the authentication or message.'
    except (OSError,smtplib.SMTPException):
        if not transmitting:
            return 'not_sent','Could not establish an authenticated TLS connection. No message submitted.'
        return 'uncertain','Delivery is not confirmed. Check the provider before manually resending.'
    finally:
        close_smtp(server)


def _local(value):
    try:
        dt=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(ZoneInfo('Europe/Paris')).strftime('%d/%m/%Y %H:%M:%S')
    except ValueError:
        return str(value)


def _page(context,title,body,status=200):
    return HTMLResponse(layout(title,body,context),status_code=status,headers={'Cache-Control':'no-store'})


def _url(rid):
    return f'/operations/reservations/{int(rid)}/communications'


def _group(events):
    grouped={}
    for event in events:
        details=event.get('after') or {}
        ref=details.get('reference')
        if ref:
            grouped.setdefault(ref,[]).append(event)
    return grouped


def communication_history(database,cid,rid):
    """Canonical tenant-scoped communication read model."""
    with database.connect() as c:
        _master(c,cid,rid)
        return _group(_events(c,cid,rid))


def _communication_status(events):
    last=events[-1]
    outcome=(last.get('after') or {}).get('outcome')
    if last['event_type']=='COMMUNICATION_RESULT':
        return {'accepted':'Sent — accepted by mail provider','not_sent':'Not sent',
                'uncertain':'Delivery uncertain — check provider before resending'}.get(outcome,'Unknown outcome')
    return {'COMMUNICATION_PREVIEW':'Preview only — not sent',
            'COMMUNICATION_CANCELLED':'Cancelled - not sent',
            'COMMUNICATION_APPROVED':'Approved - outcome unknown; check before resending'}.get(last['event_type'],'Unknown')


def _communication_links(rid,ref):
    base=_url(rid); token=quote(str(ref),safe='')
    return (f'<span class="communication-controls"><a href="{base}/original/{token}">View original email</a> | '
            f'<a href="{base}/original/{token}?print_view=1">Print</a> | '
            f'<a href="{base}?resend={token}#compose-email" title="Copy for new authorised send">Resend</a></span>')


def communication_summary(rid,ref,events):
    details=events[0]['after']
    approval=next((e for e in events if e['event_type']=='COMMUNICATION_APPROVED'),None)
    result=next((e for e in events if e['event_type']=='COMMUNICATION_RESULT'),None)
    sender=(approval or {}).get('after',{}).get('sender') or details.get('sender') or 'Not configured / not recorded'
    reason=(result or {}).get('after',{}).get('result','')
    latest=events[-1]
    related=details.get('resend_of')
    copies=details.get('copy_recipients',[])
    copy_line=f'<br>Blind copies: {esc(", ".join(copies))}' if copies else ''
    mode_line=(f'<br>Automatic — {esc(details.get("automation_trigger",""))} | Scheduled: {esc(_local(details.get("scheduled_at","")))}' if details.get('send_mode')=='automatic' else '<br>Manual sending')
    relation=(f'<br>Resend of: <a href="{_url(rid)}/original/{quote(str(related),safe="")}">{esc(related)}</a>'
              if related else '')
    return (f'<strong>{esc(details.get("subject",""))}</strong> — {esc(_communication_status(events))}<br>'
            f'{esc(details.get("type","Email"))} | From: {esc(sender)} | To: {esc(details.get("recipient",""))}<br>'
            f'{"Mail provider result" if result else "Approved" if approval else "Prepared or cancelled"}: {esc(_local(latest["created_at"]))} | {esc(latest["actor"])}'
            f'{f"<br>{esc(reason)}" if reason else ""}{copy_line}{mode_line}{relation}<br>{_communication_links(rid,ref)}')


def _original(database,context,cid,rid,ref,print_view=False):
    events=communication_history(database,cid,rid).get(ref)
    if not events or events[0]['event_type']!='COMMUNICATION_PREVIEW':
        raise HTTPException(404,'Communication not found')
    details=events[0]['after']
    trail=''.join(f'<li>{esc(_local(e["created_at"]))} | {esc(e["actor"])} | {esc(e["event_type"].replace("COMMUNICATION_","").title())} {esc((e["after"] or {}).get("result",""))}</li>' for e in events)
    body=f'''<style>@media print{{nav, header, .communication-controls{{display:none!important}} body{{margin:0;padding:0;max-width:none;color:black}}}}</style>
    <h1>Original email</h1><div class="card"><p>{communication_summary(rid,ref,events)}</p>
    <p>Communication reference: {esc(ref)}</p>
    <pre data-exact-message style="font-family:{esc(font_stack(details.get("email_font",DEFAULT_FONT)))};font-size:11pt;white-space:pre-wrap;overflow-wrap:anywhere">{esc(details["message"])}</pre>
    <h2>Communication audit trail</h2><ul>{trail}</ul></div>
    <div class="communication-controls"><button type="button" onclick="window.print()">Print / save as PDF</button>
    <a href="{_url(rid)}#communication-history">Return to Customer Communications</a> |
    <a href="/operations/reservations/{rid}">Return to Enquiry / Booking</a></div>'''
    if print_view:
        body+='<script>window.addEventListener("load",()=>window.print());</script>'
    return _page(context,'Original email',body)


def _compose(database,context,cid,rid,kind='free',payment_id=None,resend='',notice='',template_id=''):
    with database.reservation_write_transaction(cid) as c:
        master=_master(c,cid,rid);customer=_customer(c,master)
        history=_group(_events(c,cid,rid))
        compose_font=preference(context,'email_font')
        templates=template_rows(c,cid)
        template=None;copies=[]
        if template_id and not resend:
            template=render_template(c,cid,rid,template_id,payment_id)
            kind='template'
        doc=document_for(c,cid,rid,kind=kind,payment_id=payment_id) if kind in ('summary','payment') else None
        if kind not in ('free','summary','payment','template') or (kind=='template' and not template):
            raise HTTPException(404,'Message type not found')
        source_hash=_checksum(doc) if doc else ''
        subject=f'{doc["title"]} - {doc["reference"]}' if doc else ''
        message=document_text(doc) if doc else ''
        recipient=customer['email']
        if template:
            subject=template['subject'];message=template['message'];recipient=template['recipient']
            source_hash=_checksum(template);copies=template['copy_recipients']
        if resend:
            earlier=history.get(resend)
            if not earlier or earlier[0]['event_type']!='COMMUNICATION_PREVIEW':
                raise HTTPException(404,'Communication not found')
            previous=earlier[0]['after']
            recipient=previous['recipient'];subject=previous['subject'];message=previous['message']
            compose_font=previous.get('email_font',DEFAULT_FONT)
            copies=previous.get('copy_recipients',[])
            template_id=''
            # Historic content may not represent today's reservation. Treat this
            # as a new free-text message and visibly require fresh review.
            kind='free';payment_id=None;source_hash=''
            notice='Copied previous message. Review the content and current booking before sending.'
    base=_url(rid)
    config=delivery_config(cid,database)
    hist=[]
    for ref,events in reversed(list(history.items())):
        details=events[0]['after']
        approval=next((e['after'] for e in events if e['event_type']=='COMMUNICATION_APPROVED'),None) or {}
        message_id=approval.get('message_id')
        provider_identity=(f'<br>SMTP Message-ID (attempt): <span data-exact-message>{esc(message_id)}</span>' if message_id else '')
        trail=''.join(f'<li>{esc(_local(e["created_at"]))} | {esc(e["actor"])} | {esc(e["event_type"].replace("COMMUNICATION_","").title())} {esc((e["after"] or {}).get("result",""))}</li>' for e in events)
        hist.append(f'<section class="card"><h3>Communication</h3><p>{communication_summary(rid,ref,events)}</p>'
            f'<p>Reference: {esc(ref)}{provider_identity}</p>'
            f'<details><summary>Exact message and event history</summary><pre data-exact-message style="font-family:{esc(font_stack(details.get("email_font",DEFAULT_FONT)))};white-space:pre-wrap;overflow-wrap:anywhere">{esc(details["message"])}</pre>'
            f'<p>Attachments: none</p><ul>{trail}</ul></details></section>')
    options=''.join(f'<option value="{esc(t["id"])}" {"selected" if t["id"]==template_id else ""}>{esc(t["name"])}</option>' for t in templates)
    payment_field=f'<input type="hidden" name="payment_id" value="{payment_id}">' if payment_id else ''
    picker=(f'<form method="get" action="{base}#compose-email">{payment_field}<label>Choose email template</label><select name="template_id" required><option value="">Select template...</option>{options}</select><button>Use template</button></form>' if options else '<p>No saved email templates. <a href="/setup/email-templates">Create a template in Setup</a>.</p>')
    copy_note=f'<p>Blind copies: {esc(", ".join(copies))}</p>' if copies else ''
    body=f'''<h1>Customer communications</h1><p><a href="/operations/reservations/{rid}">Return to reservation</a></p>
    <p>{esc(notice)}</p><p>{('Configured sender: '+esc(config['sender'])+'. Delivery requires approval.') if config else 'Email delivery is not configured for this client. No message can be sent.'}</p>
    <p><a href="{base}?kind=summary#compose-email">Compose current customer document</a> | <a href="{base}#compose-email">Free-text email</a></p>
    <h2 id="communication-history">Communication history</h2>
    {''.join(hist) or '<p>No customer communications recorded.</p>'}
    <div class="card" id="compose-email" style="scroll-margin-top:16px"><h2>Compose email</h2>{picker}{copy_note}<form method="post" action="{base}/preview">
    <input type="hidden" name="csrf" value="{esc(context['csrf_token'])}">
    <input type="hidden" name="template_id" value="{esc(template_id)}"><input type="hidden" name="kind" value="{esc(kind)}"><input type="hidden" name="payment_id" value="{payment_id or ''}">
    <input type="hidden" name="source_hash" value="{esc(source_hash)}"><input type="hidden" name="resend_of" value="{esc(resend)}">
    <label>Recipient</label><input type="email" name="recipient" required value="{esc(recipient)}" maxlength="254">
    <label>Subject</label><input name="subject" required value="{esc(subject)}" maxlength="200">
    <label for="email-message">Message</label><textarea id="email-message" name="message" rows="18" style="display:block;width:100%;min-height:12em;resize:vertical;font-family:{esc(font_stack(compose_font))};font-size:11pt;line-height:1.45;padding:10px;border:1px solid #aeb8c4;border-radius:6px" maxlength="50000" required>{esc(message)}</textarea>
    <p>Attachments: none. Customer document content is included in the message.</p>
    <button>Review email</button></form></div>'''
    return _page(context,'Customer communications',body)


def _prepare(database,context,cid,rid,data):
    try:
        recipient=_address(data.get('recipient'))
        subject=str(data.get('subject','')).strip()
        message=str(data.get('message',''))
        if not subject or len(subject)>200 or any(x in subject for x in ('\r','\n')):
            raise ValueError('Enter a subject of up to 200 characters on one line')
        if not message.strip() or len(message)>50000:
            raise ValueError('Enter a message of up to 50,000 characters')
        kind=data.get('kind','free')
        if kind not in ('free','summary','payment','template'):
            raise ValueError('Unknown message type')
        pid=int(data['payment_id']) if kind in ('payment','template') and data.get('payment_id') else None
    except (ValueError,TypeError) as exc:
        raise HTTPException(400,str(exc)) from None
    with database.reservation_write_transaction(cid) as c:
        master=_master(c,cid,rid)
        doc=document_for(c,cid,rid,kind=kind,payment_id=pid) if kind in ('summary','payment') else None
        template=render_template(c,cid,rid,str(data.get('template_id','')),pid) if kind=='template' else None
        source_hash=_checksum(template or doc) if template or doc else ''
        if (template or doc) and data.get('source_hash')!=source_hash:
            raise HTTPException(409,'Reservation changed. Reopen composition to review current details.')
        resend_of=str(data.get('resend_of','')).strip()
        previous=None
        if resend_of:
            prior=_group(_events(c,cid,rid)).get(resend_of)
            if not prior or prior[0]['event_type']!='COMMUNICATION_PREVIEW' or kind!='free':
                raise HTTPException(404,'Original communication not found')
            previous=prior[0]['after']
        def normal_lines(value):
            return str(value).replace('\r\n','\n').replace('\r','\n')
        exact=bool(previous and previous.get('recipient')==recipient and previous.get('subject')==subject
                   and normal_lines(previous.get('message'))==normal_lines(message))
        if exact: message=previous['message']
        selected_font=previous.get('email_font',DEFAULT_FONT) if exact else preference(context,"email_font")
        copies=(previous or template or {}).get('copy_recipients',[])
        # Do not send duplicate copies to the selected customer address.
        copies=[a for a in copies if a.casefold()!=recipient.casefold()]
        config=delivery_config(cid,database,c)
        details=dict(config_revision=config.get('revision') if config else None,sender=config['sender'] if config else None,reference=uuid4().hex,recipient=recipient,subject=subject,message=message,
                     type=doc['title'] if doc else 'Free-text email',kind=kind,payment_id=pid,
                     source_hash=source_hash,attachments=[],email_font=selected_font,copy_recipients=copies)
        if template:
            details.update(type=template['template_name'],template_id=template['template_id'],template_revision=template['template_revision'])
        if resend_of:
            details.update(resend_of=resend_of,resend_exact=exact)
            if exact: details["type"]=previous.get("type","Free-text email")
            for key in ('template_id','template_revision'):
                if key in previous: details[key]=previous[key]
        _event(database,context,c,master,'COMMUNICATION_PREVIEW',details)
    return details


def _approve(database,context,cid,rid,ref,decision):
    if decision not in ('send','cancel'):
        raise HTTPException(400,'Choose Send or Cancel')
    with database.reservation_write_transaction(cid) as c:
        master=_master(c,cid,rid);events=_group(_events(c,cid,rid)).get(ref)
        if not events or events[0]['event_type']!='COMMUNICATION_PREVIEW':
            raise HTTPException(404,'Message preview not found')
        first=events[0];details=first['after']
        if first['actor_user_id']!=context['user_id']:
            raise HTTPException(403,'Only the staff member who prepared the preview can approve it')
        if len(events)>1:
            return 'This preview has already been resolved. No additional email sent.'
        if decision=='cancel':
            _event(database,context,c,master,'COMMUNICATION_CANCELLED',{'reference':ref})
            return 'Cancelled. No email sent.'
        if details['kind']!='free':
            current=(render_template(c,cid,rid,details['template_id'],details['payment_id']) if details['kind']=='template'
                     else document_for(c,cid,rid,kind=details['kind'],payment_id=details['payment_id']))
            if _checksum(current)!=details['source_hash']:
                raise HTTPException(409,'Reservation changed. Prepare a new message before sending.')
        config=delivery_config(cid,database,c)
        sender=config['sender'] if config else None
        if sender!=details.get('sender') or (config.get('revision') if config else None)!=details.get('config_revision'):
            raise HTTPException(409,'Configured email settings changed. Prepare a new message before sending.')
        message_id=_message_id(details,sender) if sender else None
        # Persist an approval/claim before any external side effect. A duplicate
        # POST, browser refresh or crash cannot trigger an automatic resend.
        _event(database,context,c,master,'COMMUNICATION_APPROVED',{'reference':ref,'recipient':details['recipient'],'sender':sender,'message_id':message_id,'copy_recipients':details.get('copy_recipients',[])})
    try:
        outcome,label=deliver(cid,details,config=config)
    except Exception:
        outcome,label='uncertain','Delivery is not confirmed. Check the provider before manually resending.'
    with database.reservation_write_transaction(cid) as c:
        master=_master(c,cid,rid)
        _event(database,context,c,master,'COMMUNICATION_RESULT',dict(reference=ref,outcome=outcome,result=label,sender=sender,message_id=message_id,copy_recipients=details.get('copy_recipients',[])))
    return label


def register_customer_communication_routes(app):
    database=app.state.database
    path='/operations/reservations/{reservation_id:int}/communications'

    @app.get(path,response_class=HTMLResponse)
    def compose(reservation_id:int,request:Request,kind:str='free',payment_id:int|None=None,resend:str='',notice:str='',template_id:str=''):
        context=context_for(database,request)
        return _compose(database,context,int(working_company(context)),reservation_id,kind,payment_id,resend,notice,template_id)

    @app.get(path+'/original/{reference}',response_class=HTMLResponse)
    def original(reservation_id:int,reference:str,request:Request,print_view:bool=False):
        context=context_for(database,request)
        return _original(database,context,int(working_company(context)),reservation_id,reference,print_view)

    @app.post(path+'/preview',response_class=HTMLResponse)
    async def preview(reservation_id:int,request:Request):
        context=context_for(database,request);cid=int(working_company(context));data=await form_data(request)
        require_csrf(context,data)
        details=await run_in_threadpool(_prepare,database,context,cid,reservation_id,data)
        base=_url(reservation_id)
        copy_note=f'<p>Blind copies: {esc(", ".join(details.get("copy_recipients",[])))}</p>' if details.get('copy_recipients') else ''
        resend_notice=(f'<p>Resend of {esc(details["resend_of"])} — {"original wording and font" if details["resend_exact"] else "edited copy"}. Review before sending.</p>'
                       if details.get('resend_of') else '')
        return _page(context,'Review email',f'''<h1>Review email before sending</h1><div class="card">{resend_notice}{copy_note}
        <p><strong>From:</strong> <span data-exact-message>{esc(details.get('sender') or 'Not configured')}</span><br><strong>To:</strong> <span data-exact-message>{esc(details['recipient'])}</span><br><strong>Subject:</strong> <span data-exact-message>{esc(details['subject'])}</span></p>
        <pre data-exact-message style="font-family:{esc(font_stack(details.get("email_font",DEFAULT_FONT)))};font-size:11pt;white-space:pre-wrap;overflow-wrap:anywhere">{esc(details['message'])}</pre><p>Attachments: none</p>
        <form method="post" action="{base}/decision"><input type="hidden" name="csrf" value="{esc(context['csrf_token'])}">
        <input type="hidden" name="reference" value="{esc(details['reference'])}">
        <button name="decision" value="send">Send</button> <button class="secondary" name="decision" value="cancel">Cancel</button></form></div>''')

    @app.post(path+'/decision')
    async def decide(reservation_id:int,request:Request):
        context=context_for(database,request);data=await form_data(request);require_csrf(context,data)
        result=await run_in_threadpool(_approve,database,context,int(working_company(context)),reservation_id,
                                      data.get('reference',''),data.get('decision',''))
        return RedirectResponse(_url(reservation_id)+'?notice='+quote(result),303)
