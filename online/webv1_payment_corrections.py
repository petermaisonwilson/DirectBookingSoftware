"""Correct a receipt without deleting its original financial or audit record."""
from datetime import date
from urllib.parse import quote

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .app import esc, form_data, layout
from .database import iso_now
from .reservation_money import finite_amount
from .setup015_core import audit, context_for, require_csrf, rows, working_company
from .sql import execute_sql
from .webv1_booking_finance import booking_financials, sync_payment_status
from .webv1_operational_reservations import insert_financial, require_staff_company


def payment_for(c, cid, rid, pid):
    row = execute_sql(c, 'SELECT p.* FROM booking_payments p JOIN reservations r '
        'ON r.company_id=p.company_id AND r.id=p.reservation_id AND r.booking_id=p.booking_id '
        'WHERE p.company_id=:tenant AND p.reservation_id=:reservation AND p.id=:payment',
        (cid,rid,pid)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail='Payment not found for this reservation')
    return dict(row)


def correction_page(database, context, cid, rid, pid, values=None, message=''):
    values = values or {}
    with database.connect() as c:
        payment = payment_for(c,cid,rid,pid)
        void = execute_sql(c,'SELECT reason FROM booking_payment_voids WHERE company_id=:tenant AND payment_id=:payment',(cid,pid)).fetchone()
        financials = booking_financials(database,cid,int(payment['booking_id']),connection=c)
        replacement_limit = round(max(0.0,financials['total']-financials['paid']+float(payment['amount'])),2)
    if void:
        raise HTTPException(status_code=409, detail='This payment has already been voided')
    options = '<option value="">Choose a method for a replacement</option>' + ''.join(
        f'<option value="{m["id"]}" {"selected" if str(m["id"])==str(values.get("payment_method_id", "")) else ""}>{esc(m["name"])}</option>'
        for m in rows(database,"SELECT * FROM payment_method_definitions WHERE company_id=:tenant AND active=1 AND method_type<>'card' ORDER BY display_order,name",(cid,)))
    error = f'<div class="error" role="alert">{esc(message)}</div>' if message else ''
    body = f'''<h1>Void / Correct Payment</h1>{error}<p><a href="/operations/reservations/{rid}">Return to Booking</a></p>
    <div class="card"><p><strong>Original payment #{pid}:</strong> €{float(payment['amount']):.2f}<br>
    <strong>Date:</strong> {esc(payment['payment_date'])}<br><strong>Method:</strong> {esc(payment['method'])}<br>
    <strong>Reference:</strong> {esc(payment['reference'])}</p>
    <p>The original remains visible as voided. This corrects the record; it does not return money to the customer or cancel the booking.</p>
    <form method="post"><input type="hidden" name="csrf" value="{esc(context['csrf_token'])}">
    <label>Correction reason (required)</label><textarea name="reason" required>{esc(values.get('reason',''))}</textarea>
    <h2>Optional replacement payment</h2><p>Leave the amount blank to void only. To correct the receipt, enter the replacement below; both actions will be saved together.</p>
    <label>Replacement amount (€), maximum {replacement_limit:.2f}</label><input type="number" name="replacement_amount" min="0.01" max="{replacement_limit:.2f}" step="0.01" value="{esc(values.get('replacement_amount',''))}">
    <label>Replacement payment date</label><input type="date" name="payment_date" value="{esc(values.get('payment_date',payment['payment_date']))}">
    <label>Replacement method</label><select name="payment_method_id">{options}</select>
    <label>Replacement reference</label><input name="reference" value="{esc(values.get('reference',''))}">
    <label class="authorisation-check"><input type="checkbox" name="acknowledge" value="yes" required><span>I authorise this correction of the recorded payment.</span></label>
    <p><button>Save Payment Correction</button></p></form></div>'''
    return layout('Correct Payment',body,context)


def correct_payment(database, context, cid, rid, pid, data):
    require_staff_company(context,cid)
    if context['role'] not in ('operator','supervisor'):
        raise ValueError('Only authorised staff may correct a payment.')
    reason = str(data.get('reason','')).strip()
    if not reason or data.get('acknowledge') != 'yes':
        raise ValueError('Enter the correction reason and authorise the correction.')
    raw = str(data.get('replacement_amount','')).strip()
    amount = round(finite_amount(raw.replace(',','.'), 'replacement amount'),2) if raw else None
    if amount is not None and amount <= 0:
        raise ValueError('A replacement payment must be greater than zero; leave blank to void only.')
    if amount is not None:
        try:
            date.fromisoformat(str(data.get('payment_date','')))
            method_id = int(data.get('payment_method_id',''))
        except (ValueError,TypeError):
            raise ValueError('Enter a valid replacement date and choose an active payment method.')
    with database.reservation_write_transaction(cid) as c:
        original = payment_for(c,cid,rid,pid)
        bid = int(original['booking_id'])
        if execute_sql(c,'SELECT payment_id FROM booking_payment_voids WHERE company_id=:tenant AND payment_id=:payment',(cid,pid)).fetchone():
            raise ValueError('This payment has already been voided. Reopen the booking to review its payments.')
        before = booking_financials(database,cid,bid,connection=c)
        corrected_paid = round(before['paid']-float(original['amount'])+(amount or 0),2)
        cancellation = execute_sql(c,'SELECT refund_amount,retained_amount FROM booking_cancellations WHERE company_id=:tenant AND booking_id=:booking',(cid,bid)).fetchone()
        refunded = float(execute_sql(c,'SELECT COALESCE(SUM(amount),0) FROM booking_refunds WHERE company_id=:tenant AND booking_id=:booking',(cid,bid)).fetchone()[0])
        # Never invalidate an authorised/settled refund or silently rewrite its approval.
        if corrected_paid < max(refunded,float(cancellation['refund_amount']) if cancellation else 0):
            raise ValueError('The corrected paid total would be below an approved or completed refund. Review the refund authorisation before correcting this payment.')
        replacement = None
        now = iso_now()
        if amount is not None:
            method = execute_sql(c,'SELECT * FROM payment_method_definitions WHERE company_id=:tenant AND id=:method AND active=1',(cid,method_id)).fetchone()
            if method is None or method['method_type']=='card':
                raise ValueError('Choose an active payment method. Card-provider recording is not configured.')
            replacement = insert_financial(c,'booking_payments',cid,bid,amount,str(data['payment_date']),str(method['name']),
                str(data.get('reference','')).strip(),f'Replacement for payment #{pid}: {reason}',context['user_id'],now,replaces_payment_id=pid)
        execute_sql(c,'INSERT INTO booking_payment_voids(payment_id,company_id,booking_id,reservation_id,replacement_payment_id,reason,created_by_user_id,created_at) '
            'VALUES (:payment,:tenant,:booking,:reservation,:replacement,:reason,:staff,:created)',
            (pid,cid,bid,rid,replacement,reason,context['user_id'],now))
        after = booking_financials(database,cid,bid,connection=c)
        if cancellation:
            execute_sql(c,'UPDATE booking_cancellations SET retained_amount=:retained WHERE company_id=:tenant AND booking_id=:booking',
                        (round(after['paid']-float(cancellation['refund_amount']),2),cid,bid))
        sync_payment_status(database,cid,bid,connection=c,context=context)
        if replacement is not None:
            audit(database,context,cid,'BOOKING_PAYMENT_RECORDED','booking',bid,
                after={'payment_id':replacement,'amount':amount,'method':str(method['name']),
                       'payment_date':data['payment_date'],'replaces_payment_id':pid,'reason':reason},connection=c)
        audit(database,context,cid,'BOOKING_PAYMENT_VOIDED','booking',bid,
            before={'payment_id':pid,'amount':float(original['amount']),**before},
            after={'payment_id':pid,'original_amount':float(original['amount']),'replacement_payment_id':replacement,
                   'replacement_amount':amount,'reason':reason,
                   'approved_refund':float(cancellation['refund_amount']) if cancellation else 0,
                   'retained_after_correction':round(after['paid']-float(cancellation['refund_amount']),2) if cancellation else after['paid'],**after},connection=c)
        return after


def register_payment_correction_routes(app):
    database = app.state.database
    path = '/operations/reservations/{reservation_id:int}/payments/{payment_id:int}/correct'

    @app.get(path,response_class=HTMLResponse)
    def review(reservation_id:int,payment_id:int,request:Request):
        context=context_for(database,request);cid=int(working_company(context))
        return correction_page(database,context,cid,reservation_id,payment_id)

    @app.post(path)
    async def apply(reservation_id:int,payment_id:int,request:Request):
        context=context_for(database,request);cid=int(working_company(context))
        data=await form_data(request);require_csrf(context,data)
        try:
            correct_payment(database,context,cid,reservation_id,payment_id,data)
        except ValueError as exc:
            return HTMLResponse(correction_page(database,context,cid,reservation_id,payment_id,data,str(exc)),400)
        return RedirectResponse(f'/operations/reservations/{reservation_id}?message='+quote('Payment corrected; history retained'),303)
