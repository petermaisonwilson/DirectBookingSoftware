"""Customer-safe documents derived from the canonical reservation, not Setup pricing.

The same read model is intended for print and communication composition. It has
no write or send side effects. Internal notes, audit details and private manual
discount information must never be copied into it.
"""
from decimal import Decimal
import json

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse

from .app import esc
from .font_preferences import font_stack, preference
from .setup015_core import context_for, working_company
from .sql import execute_sql
from .webv1_duration_display import _duration
from .webv1_operational_reservations import reservation_financials


def money(value):
    return Decimal(str(value or 0)).quantize(Decimal('0.01'))


def cash(value, currency):
    return f'{currency} {money(value):.2f}'


def date_label(value):
    from datetime import date
    try:
        return date.fromisoformat(str(value)[:10]).strftime('%d/%m/%Y')
    except ValueError:
        return str(value or '')


def _rows(c, sql, args):
    return [dict(row) for row in execute_sql(c, sql, args).fetchall()]


def _one(c, sql, args):
    row = execute_sql(c, sql, args).fetchone()
    return dict(row) if row is not None else None


def customer_price_lines(snapshot, agreed_total):
    """Return only reconciled, customer-safe stored charges.

    No private adjustment amount or reason is exposed. Where the private
    adjustment or a historical snapshot prevents an exact public breakdown,
    show the agreed Element total rather than imply an incorrect calculation.
    """
    if snapshot.get('manual_discount') or (snapshot.get('amendment') or {}).get('manual_discount'):
        return []
    lines = snapshot.get('lines') or []
    if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines):
        return []
    allowed = []
    for line in lines:
        label = str(line.get('item') or '')
        if not label or 'manual discount' in label.casefold():
            return []
        allowed.append((label, money(line.get('amount'))))
    if sum((amount for _, amount in allowed), Decimal(0)) != money(agreed_total):
        return []
    return allowed


def _party(c, master, allocation):
    # The source IDs come from the already tenant-scoped canonical allocation.
    cid = master['company_id']
    if master['booking_id']:
        prefix, fk, source = 'booking', 'booking_element_id', allocation['booking_element_id']
    elif allocation['enquiry_element_id']:
        prefix, fk, source = 'enquiry_element', 'enquiry_element_id', allocation['enquiry_element_id']
    else:
        prefix, fk, source = 'enquiry', 'enquiry_id', master['enquiry_id']
    people = _rows(c, f'SELECT p.quantity,t.name FROM {prefix}_people p '
        'JOIN setup_person_types t ON t.id=p.person_type_id AND t.company_id=p.company_id '
        f'WHERE p.company_id=:tenant AND p.{fk}=:source AND p.quantity>0 ORDER BY t.name', (cid, source))
    extras = _rows(c, f'SELECT a.quantity,t.name FROM {prefix}_addons a '
        'JOIN setup_addons t ON t.id=a.addon_id AND t.company_id=a.company_id '
        f'WHERE a.company_id=:tenant AND a.{fk}=:source AND a.quantity>0 ORDER BY t.name', (cid, source))
    return people, extras


def document_for(c, cid, rid, *, kind='summary', payment_id=None):
    """Build a strictly allowlisted customer document from a consistent read."""
    master = _one(c, 'SELECT * FROM reservations WHERE company_id=:tenant AND id=:reservation', (cid, rid))
    if master is None:
        raise HTTPException(404, 'Reservation not found')
    company = _one(c, 'SELECT name,contact_email,phone FROM companies WHERE id=:tenant', (cid,))
    customer = _one(c, 'SELECT first_name,last_name,email FROM customer_records WHERE company_id=:tenant AND id=:customer',
                    (cid, master['customer_id']))
    if customer is None:
        raise HTTPException(409, 'Link a customer before preparing a document')
    currency = str(master['currency'])
    bid = master['booking_id']
    booking = _one(c, 'SELECT reference FROM bookings WHERE company_id=:tenant AND id=:booking', (cid, bid)) if bid else None
    if bid and booking is None:
        raise HTTPException(409, 'Booking record unavailable')
    reference = booking['reference'] if booking else master['reference']
    financial = reservation_financials(c, cid, rid)
    state = master['state']
    title = 'Enquiry summary'
    blocks = []
    if kind == 'payment':
        if not bid or payment_id is None:
            raise HTTPException(404, 'Payment not found')
        payment = _one(c, 'SELECT p.id,p.amount,p.payment_date,p.method,p.reference FROM booking_payments p '
            'WHERE p.company_id=:tenant AND p.reservation_id=:reservation AND p.id=:payment '
            'AND NOT EXISTS (SELECT 1 FROM booking_payment_voids v WHERE v.company_id=p.company_id AND v.payment_id=p.id)',
            (cid,rid,payment_id))
        if payment is None:
            raise HTTPException(404, 'Current payment not found')
        title = 'Payment acknowledgement'
        blocks.append(('Payment received', [
            ('Receipt reference', f'{reference}/P{payment["id"]}'),
            ('Payment date', date_label(payment['payment_date'])),
            ('Method', payment['method']),
            ('Transaction reference', payment['reference']),
            ('Amount received', cash(payment['amount'], currency)),
        ]))
    elif kind != 'summary':
        raise HTTPException(404, 'Document not found')
    elif state == 'CANCELLED':
        title = 'Booking cancellation'
    elif bid:
        amended = _one(c, 'SELECT id FROM booking_amendments WHERE company_id=:tenant AND booking_id=:booking ORDER BY id DESC LIMIT 1', (cid,bid))
        title = 'Revised booking confirmation' if amended else 'Booking confirmation'
    if kind == 'summary':
        if state == 'CANCELLED':
            blocks.append(('Booking status', [('Status','Cancelled - accommodation released')]))
        elif bid:
            blocks.append(('Booking status', [('Status','Confirmed')]))
        else:
            blocks.append(('Enquiry status', [('Status','Enquiry only - not a confirmed booking'),
                ('Availability','Released - availability must be checked again' if state == 'ENQUIRY_RELEASED' else 'Subject to availability and confirmation')]))
        allocations = _rows(c, 'SELECT re.*,se.name AS setup_name,se.pricing_method AS setup_method '
            'FROM reservation_elements re JOIN setup_elements se ON se.company_id=re.company_id AND se.id=re.element_id '
            'WHERE re.company_id=:tenant AND re.reservation_id=:reservation ORDER BY re.id', (cid,rid))
        if not allocations or sum((money(a['total_amount']) for a in allocations),Decimal(0)) != money(financial['total']):
            raise HTTPException(409, 'Reservation Elements and total must reconcile before issuing a document')
        for element in allocations:
            snapshot = json.loads(element['pricing_snapshot_json'] or '{}')
            name = snapshot.get('element_name') or element['setup_name']
            method = snapshot.get('pricing_method') or element['setup_method']
            start,end,units = _duration(element['arrival_date'],element['departure_date'],method)
            daily = str(method).lower() == 'per day'
            people,extras = _party(c, master, element)
            details = [('Start date' if daily else 'Arrival',start),('End date' if daily else 'Departure',end),
                       ('Duration',f'{units} {"day" if daily else "night"}{"s" if units != 1 else ""}'),
                       ('Lead guest',element['lead_name']),
                       ('People',', '.join(f'{x["name"]} x {x["quantity"]}' for x in people)),
                       ('Extras',', '.join(f'{x["name"]} x {x["quantity"]}' for x in extras))]
            details += [(label,cash(amount,currency) if amount else 'Included')
                        for label, amount in customer_price_lines(snapshot,element['total_amount'])]
            details.append(('Element total',cash(element['total_amount'],currency)))
            blocks.append((str(name), details))
    if state == 'CANCELLED':
        cancellation = _one(c, 'SELECT refund_amount,retained_amount FROM booking_cancellations '
                            'WHERE company_id=:tenant AND reservation_id=:reservation',(cid,rid))
        if cancellation:
            refunded = execute_sql(c, 'SELECT COALESCE(SUM(amount),0) FROM booking_refunds '
                                   'WHERE company_id=:tenant AND reservation_id=:reservation',(cid,rid)).fetchone()[0]
            blocks.append(('Cancellation settlement',[
                ('Payments received',cash(financial['paid'],currency)),
                ('Approved refund',cash(cancellation['refund_amount'],currency)),
                ('Refund recorded as completed',cash(refunded,currency)),
                ('Refund still due',cash(max(Decimal(0),money(cancellation['refund_amount'])-money(refunded)),currency)),
                ('Amount retained',cash(cancellation['retained_amount'],currency)),
            ]))
        else:
            blocks.append(('Cancellation settlement',[('Payments received',cash(financial['paid'],currency)),
                ('Refund status','Please contact the business for settlement details')]))
    else:
        amounts = [('Provisional total' if not bid else 'Booking total',cash(financial['total'],currency))]
        if bid:
            amounts += [('Payments received',cash(financial['paid'],currency)),
                        ('Outstanding balance',cash(financial['outstanding'],currency))]
        blocks.append(('Account', amounts))
    return {'title':title,'reference':str(reference),'business':company['name'],
            'contact_email':company['contact_email'],'phone':company['phone'],
            'customer':f'{customer["first_name"]} {customer["last_name"]}'.strip(),
            'recipient':customer['email'],'blocks':blocks}


def document_text(doc):
    parts = [doc['business'],doc['title'],f'Reference: {doc["reference"]}',f'Customer: {doc["customer"]}']
    for heading,details in doc['blocks']:
        parts.extend(['',heading])
        parts.extend(f'{label}: {value}' for label,value in details if value not in (None,''))
    parts.extend(['',*filter(None,[doc['contact_email'],doc['phone']])])
    return '\n'.join(parts)


def render_document(doc, rid, *, kind="summary", payment_id=None, font="Arial"):
    email_path=f"/operations/reservations/{int(rid)}/communications?kind={kind}"
    if kind=="payment":
        email_path += f"&payment_id={int(payment_id)}"
    email_path += "#compose-email"
    sections = ''.join('<section><h2>'+esc(heading)+'</h2><dl>'+''.join(
        '<dt>'+esc(label)+'</dt><dd>'+esc(value)+'</dd>' for label,value in details if value not in ('',None))+'</dl></section>'
        for heading,details in doc['blocks'])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>{esc(doc['title'])} - {esc(doc['reference'])}</title><style>
body{{font:16px/1.45 {font_stack(font)};color:#243746;max-width:760px;margin:2rem auto;padding:0 1rem}}
h1{{font-size:1.75rem;margin:.5rem 0}}h2{{font-size:1.1rem;border-bottom:1px solid #bacbd4;padding-bottom:.3rem}}
dl{{display:grid;grid-template-columns: minmax(9rem, 1fr) 2fr;gap:.3rem 1rem;margin:0}}
dt{{font-weight:bold}}dd{{margin:0;overflow-wrap:anywhere}}section{{margin:1rem 0;break-inside:avoid}}
nav{{display:flex;flex-wrap:wrap;gap:1rem;align-items:center;margin-bottom:1.5rem}}
button{{padding:.5rem .9rem;font:inherit;cursor:pointer}}.email-customer{{display:inline-block;background:#225d8f;color:white;padding:.5rem .9rem;border-radius:6px;text-decoration:none}}footer{{border-top:1px solid #bacbd4;margin-top:1.5rem;padding-top:.75rem}}
@media print{{nav{{display:none}}body{{margin:0;padding:0;max-width:none;color:black;font-size:11pt}}}}
</style></head><body><nav><a href="/operations/reservations/{int(rid)}">Return to reservation</a>
<button type="button" onclick="window.print()">Print / save as PDF</button>
<a class="email-customer" href="{esc(email_path)}">Email to customer</a></nav>
<header><strong>{esc(doc['business'])}</strong><h1>{esc(doc['title'])}</h1>
<p>Reference: {esc(doc['reference'])}<br>Customer: {esc(doc['customer'])}</p></header>
{sections}<footer>{esc(doc['contact_email'])} {esc(doc['phone'])}</footer></body></html>"""


def register_customer_document_routes(app):
    database = app.state.database

    @app.get('/operations/reservations/{reservation_id:int}/documents', response_class=HTMLResponse)
    def customer_document(reservation_id:int, request:Request, kind:str='summary', payment_id:int|None=None):
        context = context_for(database,request)
        cid = int(working_company(context))
        # Use the existing tenant transaction to prevent a simultaneous inventory/
        # finance change from mixing document data across different versions.
        with database.reservation_write_transaction(cid) as c:
            doc = document_for(c,cid,reservation_id,kind=kind,payment_id=payment_id)
        return HTMLResponse(render_document(doc,reservation_id,kind=kind,payment_id=payment_id,font=preference(context,"system_font")),headers={'Cache-Control':'no-store'})
