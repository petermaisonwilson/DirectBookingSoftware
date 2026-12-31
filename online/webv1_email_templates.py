"""Tenant-scoped reusable email templates. Rendering never dispatches email."""
import json
import re
from datetime import datetime
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .app import esc, form_data, layout
from .database import iso_now
from .setup015_core import audit, context_for, require_csrf, working_company
from .smtp_settings import email_address
from .sql import execute_sql
from .webv1_customer_documents import document_for, document_text, cash
from .webv1_operational_reservations import reservation_financials
from .email_automation_rules import read_rule,parse_rule,save_rule,controls,TRIGGERS

PATH='/setup/email-templates'
FIELDS={
    'customer_first_name':'Customer first name',
    'customer_last_name':'Customer last name',
    'customer_name':'Customer full name',
    'customer_email':'Customer email',
    'business_name':'Business name',
    'business_email':'Business contact email',
    'business_phone':'Business phone',
    'booking_reference':'Enquiry or booking reference',
    'arrival_date':'Earliest arrival / start date',
    'departure_date':'Latest departure / end date',
    'booking_total':'Reservation total (provisional for enquiries)',
    'payments_received':'Payments received',
    'outstanding_balance':'Outstanding balance',
    'booking_summary':'Full customer-safe booking / enquiry summary',
    'payment_acknowledgement':'Full payment acknowledgement (requires a selected payment)',
    'payment_amount':'Selected payment amount',
    'payment_date':'Selected payment date',
    'payment_method':'Selected payment method',
    'receipt_reference':'Selected receipt reference',
}
TOKEN=re.compile(r'\{\{\s*([a-z_]+)\s*\}\}')
MULTILINE={'booking_summary','payment_acknowledgement'}
PAYMENT_FIELDS={'payment_acknowledgement','payment_amount','payment_date','payment_method','receipt_reference'}


def tokens(value,subject=False):
    names=set(TOKEN.findall(value))
    remainder=TOKEN.sub('',value)
    if '{{' in remainder or '}}' in remainder or names-FIELDS.keys():
        raise ValueError('Choose only supported data fields from the list.')
    if subject and names & MULTILINE:
        raise ValueError('Full document fields can only be used in the message.')
    return names


def copy_addresses(value):
    items=[email_address(x) for x in re.split(r'[;,]',str(value or '')) if x.strip()]
    if len(items)>10:
        raise ValueError('Use no more than ten copy addresses.')
    return list(dict.fromkeys(items))


def template_rows(c,cid,include_inactive=False):
    return [dict(r) for r in execute_sql(c,'SELECT * FROM email_templates WHERE company_id=:tenant'+
            ('' if include_inactive else ' AND active=1')+' ORDER BY lower(name),id',(cid,)).fetchall()]


def get_template(c,cid,tid,active_only=True):
    row=execute_sql(c,'SELECT * FROM email_templates WHERE company_id=:tenant AND id=:id'+
                    (' AND active=1' if active_only else ''),(cid,tid)).fetchone()
    if row is None:
        raise HTTPException(404,'Email template not found or inactive')
    return dict(row)


def _data(c,cid,rid,pid,names):
    master=execute_sql(c,'SELECT * FROM reservations WHERE company_id=:tenant AND id=:rid',(cid,rid)).fetchone()
    if master is None: raise HTTPException(404,'Reservation not found')
    customer=execute_sql(c,'SELECT first_name,last_name,email FROM customer_records WHERE company_id=:tenant AND id=:id',(cid,master['customer_id'])).fetchone()
    if customer is None: raise HTTPException(409,'Link a customer before composing a message')
    company=execute_sql(c,'SELECT name,contact_email,phone FROM companies WHERE id=:tenant',(cid,)).fetchone()
    bid=master['booking_id']
    booking=execute_sql(c,'SELECT reference FROM bookings WHERE company_id=:tenant AND id=:id',(cid,bid)).fetchone() if bid else None
    financial=reservation_financials(c,cid,rid)
    cur=master['currency']
    values=dict(customer_first_name=customer['first_name'],customer_last_name=customer['last_name'],
        customer_name=f'{customer["first_name"]} {customer["last_name"]}'.strip(),customer_email=customer['email'],
        business_name=company['name'],business_email=company['contact_email'],business_phone=company['phone'],
        booking_reference=booking['reference'] if booking else master['reference'],
        booking_total=cash(financial['total'],cur),payments_received=cash(financial['paid'],cur),
        outstanding_balance=cash(financial['outstanding'],cur))
    if names & {'arrival_date','departure_date','booking_summary'}:
        doc=document_for(c,cid,rid)
        starts=[]; ends=[]
        for _,lines in doc['blocks']:
            for label,value in lines:
                if label in ('Arrival','Start date','Departure','End date'):
                    try: day=datetime.strptime(value,'%d/%m/%Y')
                    except (ValueError,TypeError): continue
                    (starts if label in ('Arrival','Start date') else ends).append(day)
        values.update(arrival_date=min(starts).strftime('%d/%m/%Y') if starts else '',
                      departure_date=max(ends).strftime('%d/%m/%Y') if ends else '',
                      booking_summary=document_text(doc))
    if names & PAYMENT_FIELDS:
        if not pid: raise HTTPException(409,'This template needs a payment. Open Customer Communications from the relevant payment acknowledgement.')
        doc=document_for(c,cid,rid,kind='payment',payment_id=pid)
        payment=dict(doc['blocks'][0][1])
        values.update(payment_acknowledgement=document_text(doc),payment_amount=payment['Amount received'],
                      payment_date=payment['Payment date'],payment_method=payment['Method'],receipt_reference=payment['Receipt reference'])
    return values


def render_template(c,cid,rid,tid,pid=None,*,automatic=False):
    row=get_template(c,cid,tid,active_only=not automatic)
    names=tokens(row['subject'],True)|tokens(row['body'])
    values=_data(c,cid,rid,pid,names)
    if any(values.get(n) in (None,'') for n in names):
        missing=', '.join(FIELDS[n] for n in sorted(names) if values.get(n) in (None,''))
        raise HTTPException(409,'Missing template data: '+missing)
    def substitute(text): return TOKEN.sub(lambda m:str(values[m.group(1)]),text)
    subject=substitute(row['subject']); message=substitute(row['body'])
    if not subject.strip() or len(subject)>200 or '\r' in subject or '\n' in subject or not message.strip() or len(message)>50000:
        raise HTTPException(409,'The populated email exceeds message limits. Edit the template.')
    return dict(template_id=row['id'],template_name=row['name'],template_revision=row['revision'],
                subject=subject,message=message,recipient=values['customer_email'],
                copy_recipients=json.loads(row['bcc_json']))


def _page(context,body,status=200):
    return HTMLResponse(layout('Email templates',body,context),status_code=status,headers={'Cache-Control':'no-store'})


def register_email_templates(app):
    db=app.state.database
    @app.get(PATH,response_class=HTMLResponse)
    def index(request:Request,edit:str='',saved:int=0):
        context=context_for(db,request);cid=int(working_company(context))
        with db.connect() as c:
            rows=template_rows(c,cid,True)
            row=get_template(c,cid,edit,False) if edit else {}
            rules={r['id']:read_rule(c,cid,r['id']) for r in rows}
            rule=read_rule(c,cid,edit) if edit else read_rule(c,cid,'')
            recent=execute_sql(c,'SELECT d.*,t.name FROM email_automation_dispatches d JOIN email_templates t ON t.company_id=d.company_id AND t.id=d.template_id WHERE d.company_id=:tenant ORDER BY d.claimed_at DESC LIMIT 30',(cid,)).fetchall()
        links=''.join(f'<tr><td>{esc(r["name"])}</td><td>{esc(r["subject"])}</td><td>{("Manual + automatic" if r["active"] else "Automatic") if rules[r["id"]]["enabled"] else ("Manual" if r["active"] else "Inactive")}</td><td><a href="{PATH}?edit={esc(r["id"])}">Edit</a></td></tr>' for r in rows)
        options=''.join(f'<option value="{{{{{name}}}}}">{esc(label)} — {{{{{name}}}}}</option>' for name,label in FIELDS.items())
        bcc=', '.join(json.loads(row.get('bcc_json','[]')))
        dispatch_rows=''.join(f'<tr><td>{esc(x["claimed_at"])}</td><td>{esc(x["name"])}</td><td>{esc(x["outcome"])}</td><td>{esc(x["result"])}</td><td><a href="/operations/reservations/{int(x["reservation_id"])}">Booking / enquiry</a></td></tr>' for x in recent)
        form=f'''<h1>Email templates</h1><p><a href="/setup">Return to Setup</a></p>
        {"<p class='ok'>Template saved.</p>" if saved else ""}
        <div class="card"><h2>Saved templates</h2><table><thead><tr><th>Name</th><th>Subject</th><th>Sending</th><th></th></tr></thead><tbody>{links or '<tr><td colspan="4">No templates yet.</td></tr>'}</tbody></table>
        <p><a class="button secondary" href="{PATH}">Create new template</a></p></div>
        <form class="card" method="post" action="{PATH}"><h2>{"Edit template" if edit else "Create template"}</h2>
        <input type="hidden" name="csrf" value="{esc(context['csrf_token'])}"><input type="hidden" name="id" value="{esc(edit)}"><input type="hidden" name="revision" value="{esc(row.get('revision',''))}">
        <label>Template name</label><input name="name" required maxlength="120" value="{esc(row.get('name',''))}">
        <label>Subject</label><input id="template-subject" name="subject" required maxlength="200" value="{esc(row.get('subject',''))}">
        <label>Insert DBS data</label><select id="template-field">{options}</select>
        <p><button type="button" class="secondary" onclick="insertField('template-subject')">Insert into subject</button>
        <button type="button" class="secondary" onclick="insertField('template-message')">Insert into message</button></p>
        <label>Message</label><textarea id="template-message" name="body" rows="18" required maxlength="50000" style="width:100%;min-height:16em">{esc(row.get('body',''))}</textarea>
        <label>Send blind copies to (optional)</label><input name="copy_recipients" value="{esc(bcc)}" placeholder="name@example.com, another@example.com">
        <p>Separate addresses with commas or semicolons. Customers cannot see blind-copy addresses.</p>
        <label class="authorisation-check"><input type="checkbox" name="active" value="yes" {"checked" if row.get('active',1) else ""}><span>Available for manual sending</span></label>
        {controls(rule)}
        <button>Save template</button></form>
        <div class="card"><h2>Recent automatic sending results</h2><table><thead><tr><th>Claimed (UTC)</th><th>Template</th><th>Outcome</th><th>Result</th><th>Reservation</th></tr></thead><tbody>{dispatch_rows or '<tr><td colspan="5">No automatic sending attempts yet.</td></tr>'}</tbody></table></div>
        <script>function insertField(id){{const el=document.getElementById(id),v=document.getElementById('template-field').value;el.setRangeText(v,el.selectionStart,el.selectionEnd,'end');el.focus();}}</script>'''
        return _page(context,form)

    @app.post(PATH)
    async def save(request:Request):
        context=context_for(db,request);cid=int(working_company(context))
        data=await form_data(request);require_csrf(context,data)
        tid=str(data.get('id',''));name=str(data.get('name','')).strip()
        subject=str(data.get('subject','')).strip();body=str(data.get('body',''))
        try:
            if not name or len(name)>120 or '\r' in name or '\n' in name: raise ValueError('Enter a template name of up to 120 characters.')
            if not subject or len(subject)>200 or '\r' in subject or '\n' in subject: raise ValueError('Enter a subject of up to 200 characters.')
            if not body.strip() or len(body)>50000: raise ValueError('Enter a message of up to 50,000 characters.')
            fields=tokens(subject,True)|tokens(body)
            copies=copy_addresses(data.get('copy_recipients',''))
            auto_enabled,settings=parse_rule(data,fields & PAYMENT_FIELDS)
        except ValueError as e: raise HTTPException(400,str(e)) from None
        active=int(data.get('active')=='yes');revision=uuid4().hex
        with db.reservation_write_transaction(cid) as c:
            before=get_template(c,cid,tid,False) if tid else None
            if before and before['revision']!=data.get('revision'): raise HTTPException(409,'Template changed. Reopen it before saving.')
            if any(r['id']!=tid and r['name'].casefold()==name.casefold() for r in template_rows(c,cid,True)):
                raise HTTPException(409,'A template with this name already exists.')
            tid=tid or uuid4().hex
            after=dict(id=tid,name=name,subject=subject,body=body,bcc_json=json.dumps(copies),active=active,revision=revision)
            if before:
                execute_sql(c,'UPDATE email_templates SET name=:name,subject=:subject,body=:body,bcc_json=:bcc,active=:active,revision=:rev,updated_at=:time WHERE company_id=:tenant AND id=:id',
                            (name,subject,body,after['bcc_json'],active,revision,iso_now(),cid,tid))
            else:
                execute_sql(c,'INSERT INTO email_templates(company_id,id,name,subject,body,bcc_json,active,revision,updated_at) VALUES(:tenant,:id,:name,:subject,:body,:bcc,:active,:rev,:time)',
                            (cid,tid,name,subject,body,after['bcc_json'],active,revision,iso_now()))
            previous_rule=read_rule(c,cid,tid)
            save_rule(c,cid,tid,auto_enabled,settings)
            after['automation']=read_rule(c,cid,tid)
            if before:before['automation']=previous_rule
            audit(db,context,cid,'EMAIL_TEMPLATE_SAVED','email_template',tid,before=before,after=after,connection=c)
        return RedirectResponse(PATH+'?saved=1&edit='+tid,303)
