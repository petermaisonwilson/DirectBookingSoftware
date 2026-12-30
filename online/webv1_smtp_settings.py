"""Client-scoped SMTP Setup, credential protection and explicit test actions."""
import json
import re
import smtplib
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from .app import esc, form_data, layout
from .database import iso_now
from .font_preferences import preference
from .setup015_core import audit, context_for, require_csrf, working_company
from .smtp_secrets import encrypt_password, SecretUnavailable
from .smtp_settings import (audit_settings, close_smtp, email_address, open_authenticated,
                            public_config, saved_settings, validate_settings)
from .sql import execute_sql
from .webv1_customer_communications import deliver, delivery_config, _message_id

PATH='/setup/email-configuration'


def _check_form(context,data):
    require_csrf(context,data)
    if data.get('client_id')!=str(working_company(context)):
        raise HTTPException(409,'Client context changed. Reopen Email Configuration.')


def _save(database,context,cid,data):
    try:
        fields=validate_settings(data)
        password=data.get('password','')
        if len(password)>4096 or '\x00' in password:
            raise ValueError('Enter a valid SMTP password.')
        with database.reservation_write_transaction(cid) as c:
            old=saved_settings(c,cid)
            if data.get('revision','')!=(old['revision'] if old else ''):
                raise HTTPException(409,'Settings changed. Reopen Email Configuration.')
            changed_identity=not old or any(fields[k]!=old[k] for k in ('host','port','tls_mode','username'))
            if changed_identity and not password:
                raise ValueError('Re-enter the password for a new server, port, encryption mode or username.')
            encrypted=encrypt_password(database,cid,password) if password else old['password_ciphertext']
            if old and not password and all(fields[k]==old[k] for k in fields):
                return
            revision=uuid4().hex
            row=dict(fields,password_ciphertext=encrypted,revision=revision,updated_at=iso_now(),company_id=cid)
            # Verify decryptability before enabling (no network call on save).
            if row['enabled']:
                public_config(database,cid,row,allow_disabled=True)
            execute_sql(c,'''
                INSERT INTO company_smtp_settings(company_id,host,port,tls_mode,sender,username,password_ciphertext,enabled,revision,updated_at)
                VALUES (:company_id,:host,:port,:tls_mode,:sender,:username,:password_ciphertext,:enabled,:revision,:updated_at)
                ON CONFLICT(company_id) DO UPDATE SET host=excluded.host,port=excluded.port,tls_mode=excluded.tls_mode,
                    sender=excluded.sender,username=excluded.username,password_ciphertext=excluded.password_ciphertext,
                    enabled=excluded.enabled,revision=excluded.revision,updated_at=excluded.updated_at
            ''',row)
            safe=audit_settings(row)
            safe['password_changed']=bool(password)
            audit(database,context,cid,'SMTP_SETTINGS_UPDATED','company',cid,
                  before=audit_settings(old),after=safe,connection=c)
    except SecretUnavailable as exc:
        raise HTTPException(409,str(exc)) from None
    except (ValueError,TypeError):
        # Do not echo form values (they may contain credentials).
        raise HTTPException(400,'Enter valid SMTP settings. Re-enter the password when changing the connection identity.') from None


def _test(database,context,cid,data,kind):
    nonce=data.get('nonce','')
    if not re.fullmatch(r'[a-f0-9]{32}',nonce):
        raise HTTPException(400,'Reopen Email Configuration before testing.')
    recipient=None
    if kind=='email':
        if data.get('confirm')!='yes':
            raise HTTPException(400,'Confirm that this is a mailbox you control.')
        try:
            recipient=email_address(data.get('recipient'))
        except ValueError:
            raise HTTPException(400,'Enter one valid test recipient.') from None
    details=dict(reference=nonce,subject='DBS SMTP test',message='This is an authorised DBS email configuration test. It contains no customer or booking information.',
                 recipient=recipient,email_font=preference(context,'email_font'))
    with database.reservation_write_transaction(cid) as c:
        row=saved_settings(c,cid)
        if not row or data.get('revision')!=row['revision']:
            raise HTTPException(409,'Save the SMTP settings, then reopen Email Configuration.')
        existing=execute_sql(c,"SELECT id FROM audit_log WHERE company_id=:cid AND action='SMTP_TEST_STARTED' AND entity_id=:nonce",(cid,nonce)).fetchone()
        if existing:
            return
        try:
            config=public_config(database,cid,row,allow_disabled=True)
        except (SecretUnavailable,ValueError):
            raise HTTPException(409,'SMTP credentials are unavailable. Save a new password.') from None
        info=dict(kind=kind,revision=row['revision'],sender=config['sender'],recipient=recipient)
        if kind=='email':
            info.update(subject=details['subject'],message=details['message'],message_id=_message_id(details,config['sender']))
        audit(database,context,cid,'SMTP_TEST_STARTED','smtp_test',nonce,after=info,connection=c)
    if kind=='connection':
        server=None
        try:
            server=open_authenticated(config)
            outcome,label='connected','Authenticated TLS connection passed. No email was sent.'
        except (OSError,smtplib.SMTPException):
            outcome,label='not_connected','Could not establish an authenticated TLS connection.'
        except Exception:
            outcome,label='not_connected','Connection unavailable. Verify the saved settings.'
        finally:
            close_smtp(server)
    else:
        try:
            outcome,label=deliver(cid,details,config=config)
        except Exception:
            outcome,label='uncertain','Delivery is not confirmed. Check the provider before another test.'
    with database.reservation_write_transaction(cid) as c:
        audit(database,context,cid,'SMTP_TEST_RESULT','smtp_test',nonce,
              after=dict(info,outcome=outcome,result=label),connection=c)


def register_smtp_settings(app):
    database=app.state.database

    @app.get(PATH,response_class=HTMLResponse)
    def page(request:Request,saved:int=0):
        context=context_for(database,request)
        cid=int(working_company(context))
        with database.connect() as c:
            row=saved_settings(c,cid)
            history=execute_sql(c,"SELECT created_at,after_json FROM audit_log WHERE company_id=:cid AND action='SMTP_TEST_RESULT' ORDER BY id DESC LIMIT 10",(cid,)).fetchall()
        current=row or {}
        csrf=esc(context['csrf_token'])
        revision=esc(current.get('revision',''))
        hidden=f'<input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="client_id" value="{cid}"><input type="hidden" name="revision" value="{revision}">'
        mode=current.get('tls_mode','implicit')
        status='No saved settings'
        if row:
            status='Saved; customer email delivery disabled'
            try:
                public_config(database,cid,row,allow_disabled=True)
                if row['enabled']:
                    status='Saved; customer email delivery enabled'
            except (SecretUnavailable,ValueError):
                status='Saved credentials unavailable; customer email delivery disabled'
        elif delivery_config(cid,database):
            status='Deployment-managed email configuration. Saving on this page replaces it for this client.'
        title='Email Configuration'
        company=database.company(cid)
        client_name=company['name']
        notice='<p class="ok">Email configuration saved.</p>' if saved else ''
        recent=''
        for event in history:
            detail=json.loads(event['after_json'] or '{}')
            recent+=f'<li>{esc(event["created_at"])} — {esc(detail.get("kind"))}: {esc(detail.get("result"))} {esc(detail.get("recipient") or "")}</li>'
        tests=''
        if row:
            tests=f'''<section class="card"><h2>Connection and delivery tests</h2>
            <p>Tests use the saved settings, even when customer email delivery is disabled.</p>
            <form method="post" action="{PATH}/test-connection">{hidden}<input type="hidden" name="nonce" value="{uuid4().hex}"><button>Test Connection</button></form>
            <form method="post" action="{PATH}/send-test">{hidden}<input type="hidden" name="nonce" value="{uuid4().hex}">
            <label for="test-recipient">Test recipient</label><input id="test-recipient" type="email" name="recipient" required maxlength="254">
            <label class="authorisation-check"><input type="checkbox" name="confirm" value="yes" required><span>I control this test mailbox and authorise one test email.</span></label>
            <p><button>Send Test Email</button></p></form>
            <h3>Recent test results</h3><ul>{recent or '<li>No test results recorded.</li>'}</ul></section>'''
        body=f'''<h1>{title}</h1><p><strong>Client:</strong> {esc(client_name)}</p><p><a href="/setup">Return to Setup</a></p>{notice}
        <p><strong>Status:</strong> {esc(status)}</p>
        <form class="card" method="post" action="{PATH}" autocomplete="off">{hidden}
        <label for="smtp-host">SMTP server</label><input id="smtp-host" name="host" required maxlength="253" value="{esc(current.get('host',''))}">
        <label for="smtp-port">SMTP port</label><input id="smtp-port" name="port" type="number" required value="{esc(current.get('port',465))}">
        <label for="smtp-mode">Encryption</label><select id="smtp-mode" name="tls_mode">
           <option value="implicit" {'selected' if mode=='implicit' else ''}>SSL/TLS (465)</option>
           <option value="starttls" {'selected' if mode=='starttls' else ''}>STARTTLS (587)</option></select>
        <label for="smtp-sender">Sender email address</label><input id="smtp-sender" name="sender" type="email" required maxlength="254" value="{esc(current.get('sender',''))}">
        <label for="smtp-username">SMTP username</label><input id="smtp-username" name="username" required maxlength="320" value="{esc(current.get('username',''))}">
        <label for="smtp-password">SMTP password</label><input id="smtp-password" name="password" type="password" autocomplete="new-password" maxlength="4096" {'required' if not row else ''}>
        <p class="muted">{'Password stored securely; leave blank to keep it. Re-enter it if changing the connection identity.' if row else 'Password is encrypted when saved; never displayed again.'}</p>
        <label class="authorisation-check"><input type="checkbox" name="enabled" value="1" {'checked' if current.get('enabled') else ''}><span>Enable customer email delivery (every message requires staff approval)</span></label>
        <p><button>Save settings</button></p></form>{tests}'''
        return HTMLResponse(layout(title,body,context),headers={'Cache-Control':'no-store'})

    @app.post(PATH)
    async def save(request:Request):
        context=context_for(database,request)
        data=await form_data(request)
        _check_form(context,data)
        await run_in_threadpool(_save,database,context,int(working_company(context)),data)
        return RedirectResponse(PATH+'?saved=1',303)

    @app.post(PATH+'/test-connection')
    async def test_connection(request:Request):
        context=context_for(database,request)
        data=await form_data(request)
        _check_form(context,data)
        await run_in_threadpool(_test,database,context,int(working_company(context)),data,'connection')
        return RedirectResponse(PATH,303)

    @app.post(PATH+'/send-test')
    async def test_email(request:Request):
        context=context_for(database,request)
        data=await form_data(request)
        _check_form(context,data)
        await run_in_threadpool(_test,database,context,int(working_company(context)),data,'email')
        return RedirectResponse(PATH,303)
