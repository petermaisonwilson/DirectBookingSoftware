"""Explicit staff-approved customer communications with permanent reservation history.

No lifecycle action, GET request or retry worker sends email. A compose POST
creates an immutable preview; a separate authorised Send POST claims it once.
Transport credentials are deployment configuration, never form or audit data.
"""
from datetime import datetime
from email.message import EmailMessage
from email.headerregistry import Address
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
from .webv1_customer_documents import document_for, document_text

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


def _address(value):
    value=str(value or '').strip()
    if len(value)>254 or '\r' in value or '\n' in value:
        raise ValueError('Enter one valid email address')
    try:
        addr=Address(addr_spec=value)
        if not addr.username or not addr.domain or '.' not in addr.domain:
            raise ValueError()
    except Exception:
        raise ValueError('Enter one valid email address') from None
    return addr.addr_spec


def _checksum(doc):
    return sha256(json.dumps(doc,sort_keys=True,ensure_ascii=False,default=str).encode()).hexdigest()


def delivery_config(cid):
    """Deployment owns verified mail identities for each client independently."""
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
    message['Message-ID']=_message_id(details,sender)
    message.set_content(details['message'])
    message.add_alternative(email_html(details),subtype='html')
    server=None
    transmitting=False
    try:
        tls=ssl.create_default_context()
        if config.get('tls_mode','implicit')=='starttls':
            server=smtplib.SMTP(config['host'],config['port'],timeout=15)
            server.ehlo()
            server.starttls(context=tls)
            server.ehlo()
        else:
            server=smtplib.SMTP_SSL(config['host'],config['port'],timeout=15,context=tls)
        server.login(config['username'],config['password'])
        transmitting=True
        refused=server.send_message(message)
        if refused:
            return 'not_sent','Mail provider refused the recipient.'
        return 'accepted','Accepted by the mail provider; inbox delivery is not guaranteed.'
    except (smtplib.SMTPAuthenticationError,smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPDataError):
        return 'not_sent','Mail provider explicitly rejected the authentication or message.'
    except (OSError,smtplib.SMTPException):
        if not transmitting:
            return 'not_sent','Could not establish an authenticated TLS connection. No message submitted.'
        return 'uncertain','Delivery is not confirmed. Check the provider before manually resending.'
    finally:
        if server is not None:
            # A failed QUIT cannot undo a successful DATA response. Always
            # close, without replacing the definitive SMTP outcome.
            try:
                server.quit()
            except (OSError,smtplib.SMTPException):
                pass
            finally:
                server.close()


def _local(value):
    try:
        return datetime.fromisoformat(str(value)).astimezone(ZoneInfo('Europe/Paris')).strftime('%d/%m/%Y %H:%M:%S')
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


def _compose(database,context,cid,rid,kind='free',payment_id=None,resend='',notice=''):
    with database.reservation_write_transaction(cid) as c:
        master=_master(c,cid,rid);customer=_customer(c,master)
        history=_group(_events(c,cid,rid))
        doc=document_for(c,cid,rid,kind=kind,payment_id=payment_id) if kind in ('summary','payment') else None
        if kind not in ('free','summary','payment'):
            raise HTTPException(404,'Message type not found')
        source_hash=_checksum(doc) if doc else ''
        subject=f'{doc["title"]} - {doc["reference"]}' if doc else ''
        message=document_text(doc) if doc else ''
        recipient=customer['email']
        if resend:
            earlier=history.get(resend)
            if not earlier or earlier[0]['event_type']!='COMMUNICATION_PREVIEW':
                raise HTTPException(404,'Communication not found')
            previous=earlier[0]['after']
            recipient=previous['recipient'];subject=previous['subject'];message=previous['message']
            # Historic content may not represent today's reservation. Treat this
            # as a new free-text message and visibly require fresh review.
            kind='free';payment_id=None;source_hash=''
            notice='Copied previous message. Review the content and current booking before sending.'
    base=_url(rid)
    config=delivery_config(cid)
    hist=[]
    for ref,events in reversed(list(history.items())):
        first=events[0];details=first['after'];last=events[-1];result=last['after']
        state={'COMMUNICATION_PREVIEW':'Preview only','COMMUNICATION_CANCELLED':'Cancelled - not sent',
               'COMMUNICATION_APPROVED':'Approved - outcome unknown; check before resending',
               'COMMUNICATION_RESULT':result.get('outcome','Unknown')}.get(last['event_type'],'Unknown')
        approval=next((e['after'] for e in events if e['event_type']=='COMMUNICATION_APPROVED'),None) or {}
        sender=approval.get('sender') or details.get('sender')
        sender_label=sender or 'Not configured / not recorded'
        message_id=approval.get('message_id')
        provider_identity=(f'<br>SMTP Message-ID (attempt): <span data-exact-message>{esc(message_id)}</span>' if message_id else '')
        trail=''.join(f'<li>{esc(_local(e["created_at"]))} | {esc(e["actor"])} | {esc(e["event_type"].replace("COMMUNICATION_","").title())} {esc((e["after"] or {}).get("result",""))}</li>' for e in events)
        hist.append(f'<section class="card"><h3><span data-exact-message>{esc(details["subject"])}</span> — {esc(state)}</h3>'
            f'<p>Reference: {esc(ref)}<br>From: <span data-exact-message>{esc(sender_label)}</span><br>To: <span data-exact-message>{esc(details["recipient"])}</span>{provider_identity}<br>Type: {esc(details["type"])}</p>'
            f'<details><summary>Exact message and event history</summary><pre data-exact-message style="font-family:{esc(font_stack(details.get("email_font",DEFAULT_FONT)))};white-space:pre-wrap;overflow-wrap:anywhere">{esc(details["message"])}</pre>'
            f'<p>Attachments: none</p><ul>{trail}</ul></details>'
            f'<p><a href="{base}?resend={quote(ref)}">Copy for new authorised send</a></p></section>')
    body=f'''<h1>Customer communications</h1><p><a href="/operations/reservations/{rid}">Return to reservation</a></p>
    <p>{esc(notice)}</p><p>{('Configured sender: '+esc(config['sender'])+'. Delivery requires approval.') if config else 'Email delivery is not configured for this client. No message can be sent.'}</p>
    <p><a href="{base}?kind=summary">Compose current customer document</a> | <a href="{base}">Free-text email</a></p>
    <div class="card"><h2>Compose email</h2><form method="post" action="{base}/preview">
    <input type="hidden" name="csrf" value="{esc(context['csrf_token'])}">
    <input type="hidden" name="kind" value="{esc(kind)}"><input type="hidden" name="payment_id" value="{payment_id or ''}">
    <input type="hidden" name="source_hash" value="{esc(source_hash)}">
    <label>Recipient</label><input type="email" name="recipient" required value="{esc(recipient)}" maxlength="254">
    <label>Subject</label><input name="subject" required value="{esc(subject)}" maxlength="200">
    <label for="email-message">Message</label><textarea id="email-message" name="message" rows="18" style="display:block;width:100%;min-height:12em;resize:vertical;font-family:{esc(font_stack(preference(context,"email_font")))};font-size:11pt;line-height:1.45;padding:10px;border:1px solid #aeb8c4;border-radius:6px" maxlength="50000" required>{esc(message)}</textarea>
    <p>Attachments: none. Customer document content is included in the message.</p>
    <button>Review email</button></form></div><h2>Communication history</h2>
    {''.join(hist) or '<p>No customer communications recorded.</p>'}'''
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
        if kind not in ('free','summary','payment'):
            raise ValueError('Unknown message type')
        pid=int(data['payment_id']) if kind=='payment' and data.get('payment_id') else None
    except (ValueError,TypeError) as exc:
        raise HTTPException(400,str(exc)) from None
    with database.reservation_write_transaction(cid) as c:
        master=_master(c,cid,rid)
        doc=document_for(c,cid,rid,kind=kind,payment_id=pid) if kind!='free' else None
        source_hash=_checksum(doc) if doc else ''
        if doc and data.get('source_hash')!=source_hash:
            raise HTTPException(409,'Reservation changed. Reopen composition to review current details.')
        config=delivery_config(cid)
        details=dict(sender=config['sender'] if config else None,reference=uuid4().hex,recipient=recipient,subject=subject,message=message,
                     type=doc['title'] if doc else 'Free-text email',kind=kind,payment_id=pid,
                     source_hash=source_hash,attachments=[],email_font=preference(context,"email_font"))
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
            current=document_for(c,cid,rid,kind=details['kind'],payment_id=details['payment_id'])
            if _checksum(current)!=details['source_hash']:
                raise HTTPException(409,'Reservation changed. Prepare a new message before sending.')
        config=delivery_config(cid)
        sender=config['sender'] if config else None
        if sender!=details.get('sender'):
            raise HTTPException(409,'Configured sender changed. Prepare a new message before sending.')
        message_id=_message_id(details,sender) if sender else None
        # Persist an approval/claim before any external side effect. A duplicate
        # POST, browser refresh or crash cannot trigger an automatic resend.
        _event(database,context,c,master,'COMMUNICATION_APPROVED',{'reference':ref,'recipient':details['recipient'],'sender':sender,'message_id':message_id})
    try:
        outcome,label=deliver(cid,details,config=config)
    except Exception:
        outcome,label='uncertain','Delivery is not confirmed. Check the provider before manually resending.'
    with database.reservation_write_transaction(cid) as c:
        master=_master(c,cid,rid)
        _event(database,context,c,master,'COMMUNICATION_RESULT',dict(reference=ref,outcome=outcome,result=label,sender=sender,message_id=message_id))
    return label


def register_customer_communication_routes(app):
    database=app.state.database
    path='/operations/reservations/{reservation_id:int}/communications'

    @app.get(path,response_class=HTMLResponse)
    def compose(reservation_id:int,request:Request,kind:str='free',payment_id:int|None=None,resend:str='',notice:str=''):
        context=context_for(database,request)
        return _compose(database,context,int(working_company(context)),reservation_id,kind,payment_id,resend,notice)

    @app.post(path+'/preview',response_class=HTMLResponse)
    async def preview(reservation_id:int,request:Request):
        context=context_for(database,request);cid=int(working_company(context));data=await form_data(request)
        require_csrf(context,data)
        details=await run_in_threadpool(_prepare,database,context,cid,reservation_id,data)
        base=_url(reservation_id)
        return _page(context,'Review email',f'''<h1>Review email before sending</h1><div class="card">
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
