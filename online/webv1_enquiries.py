from __future__ import annotations
from .webv1_reservation_routes import enquiry_path
from .sql import execute_sql, column_rows

import json
from urllib.parse import quote_plus

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .app import esc, layout
from .setup015_core import context_for, one, rows, working_company
from .webv1_bookings import enquiry_conversion_panel
from .webv1_status_availability import availability_state
from .webv1_enquiry_builder import _calculate, displayed_end_date
from .webv1_duration_display import _progress_label
from .database import iso_now
from .app import form_data
from .setup015_core import audit, require_csrf

STATUSES = ('new', 'closed', 'converted')


def _status_label(value: str) -> str:
    return 'Released' if str(value) == 'closed' else str(value).title()


def _customer_name(row) -> str:
    name = f"{row['first_name']} {row['last_name']}".strip()
    return name or '(Unnamed customer)'


def _fmt_day(value) -> str:
    if not value:
        return '—'
    parts = str(value).split('-')
    return f'{parts[2]}/{parts[1]}/{parts[0]}' if len(parts) == 3 else str(value)



def _enquiry_action(database,row, context) -> str:
    enquiry_id=int(row['id']); csrf=esc(context['csrf_token']); status=str(row['status'])
    if status == 'converted': return '—'
    if status == 'closed':
        return f'<form method="post" action="{enquiry_path(database,working_company(context),enquiry_id)}/reopen" style="display:inline"><input type="hidden" name="csrf" value="{csrf}"><button class="secondary">REOPEN ENQUIRY</button></form>'
    if not int(row['holding_space'] or 0): return '—'
    return f'''<form method="post" action="{enquiry_path(database,working_company(context),enquiry_id)}/release" style="display:inline" onsubmit="return confirm('Release this enquiry? The enquiry and its history will be retained, but its reserved availability will be released.')"><input type="hidden" name="csrf" value="{csrf}"><button class="secondary">RELEASE ENQUIRY</button></form>'''

def _edit_history(database, company_id: int, enquiry_id: int) -> str:
    """Client-facing change history; technical audit stays append-only."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    events=rows(database, "SELECT a.created_at,a.action,a.before_json,a.after_json,a.actor_role,\n        u.email AS actor_email FROM audit_log a\n        LEFT JOIN users u ON u.id=a.actor_user_id\n        WHERE a.company_id=:q550_0 AND a.entity_type='enquiry' AND a.entity_id=:q550_1\n          ORDER BY a.id DESC", (company_id,str(enquiry_id)))
    # Every enquiry has a creation timestamp even if an older workflow did not
    # write a corresponding audit event. Never attribute it to an unknown user.
    created = one(database, 'SELECT created_at FROM enquiries WHERE id=:q551_0 AND company_id=:q551_1', (enquiry_id,company_id))
    person_names={str(r['id']):str(r['name']) for r in rows(database,
        'SELECT id,name FROM setup_person_types WHERE company_id=:q567_0',(company_id,))}
    addon_names={str(r['id']):str(r['name']) for r in rows(database,
        'SELECT id,name FROM setup_addons WHERE company_id=:q568_0',(company_id,))}
    element_details = rows(database,'SELECT id,name,pricing_method FROM setup_elements WHERE company_id=:tenant',(company_id,))
    element_names = {str(r['id']):str(r['name']) for r in element_details}
    element_methods = {str(r['id']):str(r['pricing_method']) for r in element_details}
    def historic_method(data):
        if data.get('pricing_method'): return str(data['pricing_method'])
        try: snapshot = json.loads(data.get('pricing_snapshot_json') or '{}')
        except (TypeError,ValueError): snapshot = {}
        return snapshot.get('pricing_method') or element_methods.get(str(data.get('element_id')),'')
    def date_text(value): return esc(_fmt_day(value))
    def money(value): return f'€{float(value):.2f}'
    def count_changes(label, before, after, names):
        changes=[]
        for key in sorted(set(before)|set(after),key=str):
            old=int(before.get(key,0)); new=int(after.get(key,0))
            if old!=new:
                name=esc(names.get(str(key),'Item '+str(key)))
                changes.append(f'{name} changed from {old} to {new}')
        return changes
    from .webv1_customer_communications import communication_history, communication_summary, EVENTS
    master=one(database,'SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry',(company_id,enquiry_id))
    grouped=communication_history(database,company_id,int(master['id'])) if master else {}
    shown=set()
    entries=[]
    for event in events:
        try:
            before=json.loads(event['before_json'] or '{}')
            after=json.loads(event['after_json'] or '{}')
        except (ValueError,TypeError): continue
        action=str(event['action'] or '')
        if action in EVENTS and after.get('reference') in grouped:
            ref=after['reference']
            if ref not in shown:
                shown.add(ref)
                entries.append(f'<div>{communication_summary(int(master["id"]),ref,grouped[ref])}</div>')
            continue
        changes=[]
        before_method = historic_method(before)
        after_method = historic_method(after) or before_method
        for key,label in [('arrival_date','Arrival'),('departure_date','End date' if after_method.lower() == 'per day' else 'Departure')]:
            old_date, new_date = before.get(key),after.get(key)
            if key == 'departure_date':
                old_date = displayed_end_date(old_date,before_method)
                new_date = displayed_end_date(new_date,after_method)
            if old_date != new_date:
                changes.append(f'{label} changed from {date_text(old_date)} to {date_text(new_date)}')
        if str(before.get('element_id'))!=str(after.get('element_id')):
            old=esc(element_names.get(str(before.get('element_id')),'Previous Element'))
            new=esc(element_names.get(str(after.get('element_id')),'New Element'))
            changes.append(f'Element changed from {old} to {new}')
        for key,names in [('people',person_names),('addons',addon_names)]:
            old=before.get(key) or {}; new=after.get(key) or {}
            if isinstance(old,dict) and isinstance(new,dict):
                changes.extend(count_changes(key,old,new,names))
        if before.get('provisional_total')!=after.get('provisional_total'):
            value_label = 'Element value' if after.get('operation') else 'Enquiry value'
            changes.append(f'{value_label} changed from {money(before.get("provisional_total") or 0)} to {money(after.get("provisional_total") or 0)}')
        if changes and action == 'ENQUIRY_UPDATED' and before.get('element_id') == after.get('element_id'):
            name = after.get('element_name') or before.get('element_name') or element_names.get(str(after.get('element_id')))
            if name: changes.insert(0,'Element: '+esc(name))
        labels={'ENQUIRY_UPDATED':'Enquiry amended','ENQUIRY_RELEASED':'Enquiry released — space freed','ENQUIRY_REOPENED':'Enquiry reopened — availability checked','ENQUIRY_CREATED':'Enquiry created','ENQUIRY_CONVERTED':'Enquiry converted to booking'}
        label=labels.get(action,action.replace('_',' ').title())
        if action=='ENQUIRY_UPDATED' and not changes: continue
        actor=esc(event['actor_email'] or event['actor_role'] or 'Staff')
        try:
            dt=datetime.fromisoformat(str(event['created_at']).replace('Z','+00:00'))
            if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone.utc)
            stamp=dt.astimezone(ZoneInfo('Europe/Paris')).strftime('%d/%m/%Y %H:%M')
        except (ValueError,TypeError): stamp=esc(event['created_at'] or '')
        items=''.join(f'<li>{change}</li>' for change in changes)
        entries.append(f'<div><strong>{stamp} — {actor} — {esc(label)}</strong>{f"<ul>{items}</ul>" if items else ""}</div>')
    if created and created['created_at'] and not any(str(e['action'])=='ENQUIRY_CREATED' for e in events):
        try:
            dt=datetime.fromisoformat(str(created['created_at']).replace('Z','+00:00'))
            if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone.utc)
            stamp=dt.astimezone(ZoneInfo('Europe/Paris')).strftime('%d/%m/%Y %H:%M')
        except (ValueError,TypeError):
            stamp=esc(str(created['created_at']))
        entries.append(f'<div><strong>{stamp} — Enquiry created</strong> (original creator not recorded)</div>')
    return '<div class="card"><h2>Enquiry history</h2>'+(''.join(entries) if entries else '<p>No recorded actions yet. The original enquiry details are shown above.</p>')+'</div>'


def register_enquiry_routes(app) -> None:
    database = app.state.database
    # Build 302 v3 databases are also opened directly by the portable launcher
    # and test harness, so keep this additive schema upgrade idempotent here as
    # well as in Alembic migration 0007.
    with database.connect() as c:
        columns={str(r['name']) for r in column_rows(c, 'enquiry_elements')}
        if columns and 'recovery_state' not in columns:
            execute_sql(c, "ALTER TABLE enquiry_elements ADD COLUMN recovery_state TEXT NOT NULL DEFAULT 'held'")
        if columns:
            execute_sql(c, "CREATE INDEX IF NOT EXISTS idx_enquiry_elements_recovery ON enquiry_elements(company_id,enquiry_id,recovery_state)")

    @app.get('/operations/enquiries', response_class=HTMLResponse)
    def enquiry_register(request: Request, q: str = '', status: str = '', arrival_from: str = '', arrival_to: str = '', enquiry_from: str = '', enquiry_to: str = ''):
        context = context_for(database, request); company_id = working_company(context)
        search=q.strip(); status_filter=status.strip().lower()
        where=['e.company_id=:q553_0']; params=[company_id]
        if search:
            term=f'%{search}%'
            where.append('(lower(c.first_name) LIKE lower(:q570_0) OR lower(c.last_name) LIKE lower(:q570_1) OR lower(c.email) LIKE lower(:q570_2) OR lower(c.phone) LIKE lower(:q570_3) OR CAST(e.id AS TEXT) LIKE :q570_4)')
            params.extend([term]*5)
        holding_clause="""e.status NOT IN ('closed','converted')
            AND NOT EXISTS (SELECT 1 FROM bookings bx WHERE bx.company_id=e.company_id AND bx.enquiry_id=e.id)
            AND COALESCE((SELECT bs.blocks_availability FROM booking_status_definitions bs WHERE bs.id=e.workflow_status_id AND bs.company_id=e.company_id AND bs.active=1),1)=1
            AND (EXISTS (SELECT 1 FROM enquiry_elements eh WHERE eh.company_id=e.company_id AND eh.enquiry_id=e.id AND COALESCE(eh.recovery_state,'held')='held')
                 OR NOT EXISTS (SELECT 1 FROM enquiry_elements ex WHERE ex.company_id=e.company_id AND ex.enquiry_id=e.id))"""
        if status_filter=='holding': where.append('('+holding_clause+')')
        elif status_filter=='confirmed': where.append("EXISTS (SELECT 1 FROM bookings bc WHERE bc.company_id=e.company_id AND bc.enquiry_id=e.id AND bc.status NOT IN ('cancelled','canceled'))")
        elif status_filter=='released': where.append("e.status='closed'")
        elif status_filter=='new': where.append("e.status='new'")
        for field,raw,operator in [('e.arrival_date',arrival_from,'>='),('e.arrival_date',arrival_to,'<='),('substr(e.created_at,1,10)',enquiry_from,'>='),('substr(e.created_at,1,10)',enquiry_to,'<=')]:
            if raw.strip():
                where.append(f'{field}{operator}:filter_{len(params)}'); params.append(raw.strip())
        enquiries=rows(database,f"SELECT e.*,c.first_name,c.last_name,c.email,c.phone,\n            '' AS element_names,\n            (SELECT SUM(ee.provisional_total) FROM enquiry_elements ee WHERE ee.enquiry_id=e.id AND ee.company_id=e.company_id) AS elements_total,\n            (SELECT er.provisional_total FROM enquiry_requests er WHERE er.enquiry_id=e.id AND er.company_id=e.company_id) AS legacy_total,\n            (SELECT b.total_amount FROM bookings b WHERE b.company_id=e.company_id AND b.enquiry_id=e.id ORDER BY b.id DESC LIMIT 1) AS booking_total,\n            CASE WHEN {holding_clause} THEN 1 ELSE 0 END AS holding_space\n            FROM enquiries e LEFT JOIN customer_records c ON c.id=e.customer_id AND c.company_id=e.company_id\n            WHERE {' AND '.join(where)} ORDER BY e.id DESC",tuple(params))
        enquiries = [dict(item) for item in enquiries]
        names = {}
        for item in rows(database,
                "SELECT ee.enquiry_id,COALESCE(se.name,ee.element_type,'Element') AS name "
                'FROM enquiry_elements ee LEFT JOIN setup_elements se '
                'ON se.id=ee.element_id AND se.company_id=ee.company_id '
                'WHERE ee.company_id=:company_id ORDER BY ee.enquiry_id,ee.sort_order,ee.id', (company_id,)):
            names.setdefault(int(item['enquiry_id']), []).append(str(item['name']))
        for item in enquiries:
            item['element_names'] = ', '.join(names.get(int(item['id']), []))
        options=[('','All'),('new','New'),('holding','Holding Space'),('confirmed','Confirmed'),('released','Released')]
        status_options=''.join(f'<option value="{v}" {"selected" if status_filter==v else ""}>{label}</option>' for v,label in options)
        def report_status(r):
            if r['booking_total'] is not None:return 'Confirmed'
            if str(r['status'])=='closed':return 'Released'
            if int(r['holding_space'] or 0):return 'Holding Space'
            return _status_label(r['status'])
        def amount(r):
            v=r['booking_total'] if r['booking_total'] is not None else (r['elements_total'] if r['elements_total'] is not None else r['legacy_total'])
            return float(v or 0)
        total=sum(amount(r) for r in enquiries)
        result_rows=''.join(f"""<tr><td><a href="{enquiry_path(database,company_id,int(r['id']))}">#{int(r['id'])}</a></td><td>{esc(_customer_name(r))}</td><td>{_fmt_day(str(r['created_at'] or '')[:10])}</td><td>{_fmt_day(r['arrival_date'])}</td><td>{_fmt_day(r['departure_date'])}</td><td>{esc(r['element_names'] or '—')}</td><td>€{amount(r):,.2f}</td><td>{esc(report_status(r))}</td><td class="screen-only">{_enquiry_action(database,r,context)}</td></tr>""" for r in enquiries) or '<tr><td colspan="9">No matching enquiries.</td></tr>'
        def date_input(name,value,label):
            return f'<div><label>{label}</label><input type="date" name="{name}" value="{esc(value)}"></div>'
        body=f"""<style>@media print{{nav,header,.screen-only,form,.button,button{{display:none!important}} .card{{box-shadow:none!important;border:0!important}} table{{width:100%;font-size:10pt}} th,td{{padding:5px!important}} a{{color:inherit;text-decoration:none}} }}</style>
        <h1>Enquiries</h1><p class="screen-only"><a href="/operations">← Operations</a></p>
        <div class="card screen-only"><form method="get" action="/operations/enquiries"><div class="grid">
        <div><label>Customer or enquiry reference</label><input name="q" value="{esc(search)}" placeholder="Name, reference, email or telephone"></div>
        <div><label>Status</label><select name="status">{status_options}</select></div>
        {date_input('arrival_from',arrival_from,'Arrival from')}{date_input('arrival_to',arrival_to,'Arrival to')}
        {date_input('enquiry_from',enquiry_from,'Enquiry received from')}{date_input('enquiry_to',enquiry_to,'Enquiry received to')}
        </div><p><button>Show Results</button> <a class="button secondary" href="/operations/enquiries">Clear</a></p></form></div>
        <div class="card"><p><strong>{len(enquiries)}</strong> matching enquiries · <strong>€{total:,.2f}</strong> combined value</p>
        <p>Status: {esc(dict(options).get(status_filter,'All'))} · Arrival: {esc(arrival_from or 'Any')} to {esc(arrival_to or 'Any')} · Received: {esc(enquiry_from or 'Any')} to {esc(enquiry_to or 'Any')}</p>
        <p class="screen-only"><button type="button" onclick="window.print()">Print Report</button></p>
        <table><thead><tr><th>No.</th><th>Customer</th><th>Received</th><th>Arrival</th><th>Departure</th><th>Elements</th><th>Value</th><th>Status</th><th class="screen-only">Action</th></tr></thead><tbody>{result_rows}</tbody></table></div>"""
        return layout('Enquiries',body,context)

    @app.get('/operations/enquiries/{enquiry_id}', response_class=HTMLResponse)
    def enquiry_detail(enquiry_id: int, request: Request, saved: int = 0, convert_error: str = ''):
        context = context_for(database, request); company_id = working_company(context)
        enquiry = one(database, 'SELECT e.*,c.first_name,c.last_name,c.email,c.phone FROM enquiries e LEFT JOIN customer_records c ON c.id=e.customer_id AND c.company_id=e.company_id WHERE e.id=:q554_0 AND e.company_id=:q554_1', (enquiry_id, company_id))
        if enquiry is None:
            return HTMLResponse(layout('Enquiry not found', '<div class="error">Enquiry not found.</div>', context), 404)
        request_row = one(database, 'SELECT er.*,se.name AS element_name,se.pricing_method FROM enquiry_requests er LEFT JOIN setup_elements se ON se.id=er.element_id AND se.company_id=er.company_id WHERE er.enquiry_id=:q555_0 AND er.company_id=:q555_1', (enquiry_id, company_id))
        element_rows = rows(database, 'SELECT ee.*,se.name AS element_name,se.pricing_method FROM enquiry_elements ee LEFT JOIN setup_elements se ON se.id=ee.element_id AND se.company_id=ee.company_id WHERE ee.enquiry_id=:q556_0 AND ee.company_id=:q556_1 ORDER BY ee.sort_order,ee.id', (enquiry_id, company_id))
        people = rows(database, 'SELECT ep.quantity,pt.name FROM enquiry_people ep JOIN setup_person_types pt ON pt.id=ep.person_type_id AND pt.company_id=ep.company_id WHERE ep.enquiry_id=:q557_0 AND ep.company_id=:q557_1 ORDER BY pt.name', (enquiry_id, company_id))
        addons = rows(database, 'SELECT ea.quantity,a.name FROM enquiry_addons ea JOIN setup_addons a ON a.id=ea.addon_id AND a.company_id=ea.company_id WHERE ea.enquiry_id=:q558_0 AND ea.company_id=:q558_1 ORDER BY a.name', (enquiry_id, company_id))
        customer_link = f'<a href="/operations/customers/{int(enquiry["customer_id"])}">{esc(_customer_name(enquiry))}</a>' if enquiry['customer_id'] is not None else esc(_customer_name(enquiry))
        notice = '<div class="ok">Enquiry saved.</div>' if saved else ''
        if convert_error: notice += f'<div class="error">{esc(convert_error)}</div>'
        if element_rows:
            element_cards=[]; grand_total=0.0
            for erow in element_rows:
                eeid=int(erow['id'])
                epeople=rows(database, 'SELECT ep.quantity,pt.name FROM enquiry_element_people ep JOIN setup_person_types pt ON pt.id=ep.person_type_id AND pt.company_id=ep.company_id WHERE ep.enquiry_element_id=:q576_0 AND ep.company_id=:q576_1 ORDER BY pt.name', (eeid,company_id))
                eaddons=rows(database, 'SELECT ea.quantity,a.name FROM enquiry_element_addons ea JOIN setup_addons a ON a.id=ea.addon_id AND a.company_id=ea.company_id WHERE ea.enquiry_element_id=:q577_0 AND ea.company_id=:q577_1 ORDER BY a.name', (eeid,company_id))
                if not eaddons:
                    eaddons=rows(database, 'SELECT ea.quantity,a.name FROM enquiry_addons ea JOIN setup_addons a ON a.id=ea.addon_id AND a.company_id=ea.company_id WHERE ea.enquiry_id=:q582_0 AND ea.company_id=:q582_1 AND (ea.enquiry_element_id=:q582_2 OR ea.enquiry_element_id IS NULL) ORDER BY a.name', (enquiry_id,company_id,eeid))
                people_text=', '.join(f'{esc(r["name"])} × {int(r["quantity"])}' for r in epeople) or '—'
                addons_text=', '.join(f'{esc(r["name"])} × {int(r["quantity"])}' for r in eaddons) or '—'
                subtotal=float(erow['provisional_total'] or 0); grand_total+=subtotal
                recovery=str(erow['recovery_state'] or 'held') if 'recovery_state' in erow.keys() else 'held'
                if recovery == 'needs_replacement':
                    recovery_html = f'<div style="border:2px solid #b42318;background:#fff1f0;padding:10px;border-radius:7px"><strong style="color:#b42318">NOT AVAILABLE — REPLACEMENT REQUIRED</strong><br>The original Element is no longer available for these dates. <a class="button" href="/availability/calendar-v2?recovery_enquiry={enquiry_id}&recovery_element={eeid}&element_type={quote_plus(str(erow["element_type"] or ""))}&arrival={esc(erow["arrival_date"])}&departure={esc(erow["departure_date"])}">FIND REPLACEMENT</a></div>'
                else:
                    recovery_html = ''
                    if str(enquiry['status']) == 'new':
                        # "Held again" is a recovery state, not the normal state
                        # of a newly-created Enquiry.  Only an Enquiry with an
                        # actual reopen lifecycle event has reacquired its space.
                        reopened = one(database, "SELECT 1 FROM audit_log\n                            WHERE company_id=:q584_0 AND entity_type='enquiry' AND entity_id=:q584_1\n                              AND action='ENQUIRY_REOPENED' LIMIT 1",
                            (company_id, str(enquiry_id)))
                        hold_label = 'AVAILABLE — HELD AGAIN' if reopened else 'HOLDING SPACE'
                        recovery_html = f'<p><strong style="color:#267326">{hold_label}</strong></p>'
                element_cards.append(f'<h3>{esc(erow["element_name"] or "Element")}</h3>{recovery_html}<p><strong>Element Type:</strong> {esc(erow["element_type"] or "—")}<br><strong>Guest surname:</strong> {esc(erow["lead_name"] or "—")}<br><strong>Arrival:</strong> {_fmt_day(erow["arrival_date"])}<br><strong>Departure:</strong> {_fmt_day(displayed_end_date(erow["departure_date"],erow["pricing_method"]))}<br><strong>Duration:</strong> {_progress_label(erow["arrival_date"],erow["departure_date"],erow["pricing_method"])}<br><strong>People:</strong> {people_text}<br><strong>Add-ons:</strong> {addons_text}<br><strong>Element total:</strong> €{subtotal:.2f}</p>')
            request_html=f'<div class="card"><h2>Requested stay</h2>{"".join(element_cards)}<p><strong>Provisional total: €{grand_total:.2f}</strong></p><p><a class="button" href="{enquiry_path(database,working_company(context),enquiry_id)}/edit">Edit / Recalculate Enquiry</a></p></div>'
        elif request_row is None:
            request_html = f'<div class="card"><h2>Requested stay</h2><p>No Element Type or Element has been attached yet.</p><p><a class="button" href="{enquiry_path(database,working_company(context),enquiry_id)}/edit">Edit Enquiry</a></p></div>'
        else:
            people_text = ', '.join(f'{esc(r["name"])} × {int(r["quantity"])}' for r in people) or '—'
            addons_text = ', '.join(f'{esc(r["name"])} × {int(r["quantity"])}' for r in addons) or '—'
            total_text = f'€{float(request_row["provisional_total"]):.2f}' if request_row['provisional_total'] is not None else 'Not priced yet'
            breakdown = ''
            try: snapshot = json.loads(request_row['pricing_snapshot_json'] or '{}')
            except (TypeError, json.JSONDecodeError): snapshot = {}
            if snapshot.get('lines'):
                line_rows = ''.join(f'<tr><td>{esc(line.get("item", ""))}</td><td>{esc(line.get("rule", ""))}</td><td>€{float(line.get("amount", 0)):.2f}</td></tr>' for line in snapshot['lines'])
                breakdown = f'<h3>Provisional price breakdown</h3><table><thead><tr><th>Item</th><th>Rule used</th><th>Amount</th></tr></thead><tbody>{line_rows}</tbody></table>'
            request_html = f'''<div class="card"><h2>Requested stay</h2><p><strong>Element Type:</strong> {esc(request_row['element_type'] or '—')}<br><strong>Specific Element:</strong> {esc(request_row['element_name'] or 'Not selected')}<br><strong>People:</strong> {people_text}<br><strong>Add-ons:</strong> {addons_text}<br><strong>Provisional total:</strong> {total_text}</p>{breakdown}<p><a class="button" href="{enquiry_path(database,working_company(context),enquiry_id)}/edit">Edit / Recalculate Enquiry</a></p></div>'''
        shown_end = max((displayed_end_date(r['departure_date'],r['pricing_method']) for r in element_rows if r['departure_date']),default=str(enquiry['departure_date'] or ''))
        if not element_rows and request_row is not None:
            shown_end = displayed_end_date(enquiry['departure_date'],request_row['pricing_method'])
        conversion = enquiry_conversion_panel(database, context, enquiry_id, compact=True)
        # Enquiry detail is also opened from the calendar conflict inspector.
        # Expose the existing edit and release controls without forcing a
        # detour through the enquiry search results.
        edit_actions = f'<a class="button" href="{enquiry_path(database,working_company(context),enquiry_id)}/edit">Edit / Recalculate Enquiry</a>'
        release_action = ''
        if str(enquiry['status']) not in ('closed', 'converted'):
            release_action = f''' <form method="post" action="{enquiry_path(database,working_company(context),enquiry_id)}/release" style="display:inline" onsubmit="return confirm('Release this enquiry and free its reserved space? The record and history will be retained.')"><input type="hidden" name="csrf" value="{esc(context['csrf_token'])}"><button type="submit" class="secondary">Release Enquiry</button></form>'''
        body = f'''<h1>Enquiry #{int(enquiry['id'])}</h1><p><a href="/availability/calendar-v2">← Return to Master Calendar</a> &nbsp; <a href="/operations/enquiries">Enquiry Search</a></p><div class="card enquiry-actions" style="display:flex;align-items:center;gap:12px;flex-wrap:wrap"><strong>Enquiry actions:</strong><div class="enquiry-primary-actions" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">{edit_actions}{conversion}</div><div class="enquiry-release-action" style="margin-left:auto">{release_action}</div></div>{notice}<p><a class="button secondary" href="{enquiry_path(database,company_id,enquiry_id)}/documents">Customer document</a> <a class="button secondary" href="{enquiry_path(database,company_id,enquiry_id)}/communications">Customer communications</a></p><div class="grid"><div class="card"><h2>Customer</h2><p><strong>{customer_link}</strong></p><p>Email: {esc(enquiry['email'] or '—')}<br>Telephone: {esc(enquiry['phone'] or '—')}</p></div><div class="card"><h2>Enquiry</h2><p><strong>Status:</strong> {esc(_status_label(enquiry['status']))}<br><strong>Arrival:</strong> {_fmt_day(enquiry['arrival_date'])}<br><strong>Departure:</strong> {_fmt_day(shown_end)}<br><strong>Party size:</strong> {esc(enquiry['party_size'] if enquiry['party_size'] is not None else '—')}<br><strong>Source:</strong> {esc(enquiry['source'] or '—')}</p></div></div><div class="card"><h2>Notes</h2><p>{esc(enquiry['notes'] or '—')}</p></div>{request_html}{_edit_history(database,company_id,enquiry_id)}'''
        return layout(f'Enquiry #{int(enquiry["id"])}', body, context)

    @app.post('/operations/enquiries/{enquiry_id}/release')
    async def release_enquiry(enquiry_id: int, request: Request):
        context = context_for(database, request); company_id = int(working_company(context))
        data = await form_data(request); require_csrf(context, data)
        enquiry = one(database, 'SELECT * FROM enquiries WHERE id=:q559_0 AND company_id=:q559_1', (enquiry_id, company_id))
        if enquiry is None:
            return RedirectResponse('/operations/enquiries', 303)
        if str(enquiry['status']) == 'converted':
            return RedirectResponse('/operations/enquiries', 303)
        if str(enquiry['status']) != 'closed':
            with database.reservation_write_transaction(company_id) as c:
                current = execute_sql(c, 'SELECT status FROM enquiries WHERE company_id=:tenant AND id=:enquiry', (company_id, enquiry_id)).fetchone()
                if current is None or str(current['status']) in ('converted', 'closed'):
                    return RedirectResponse('/operations/enquiries', 303)
                enquiry = current
                execute_sql(c, "UPDATE enquiries SET status='closed',updated_at=:q578_0 WHERE id=:q578_1 AND company_id=:q578_2", (iso_now(), enquiry_id, company_id))
                from .webv1_operational_reservations import save_enquiry
                save_enquiry(c, company_id, enquiry_id)
                audit(database, context, company_id, 'ENQUIRY_RELEASED', 'enquiry', enquiry_id, before={'status': enquiry['status']}, after={'status': 'closed', 'availability_released': True}, connection=c)
        return RedirectResponse('/operations/enquiries', 303)

    @app.post('/operations/enquiries/{enquiry_id}/reopen')
    async def reopen_enquiry(enquiry_id: int, request: Request):
        context = context_for(database, request)
        company_id = int(working_company(context))
        data = await form_data(request)
        require_csrf(context, data)
        with database.reservation_write_transaction(company_id) as c:
            enquiry = execute_sql(c, 'SELECT * FROM enquiries WHERE company_id=:tenant AND id=:enquiry',
                                  (company_id, enquiry_id)).fetchone()
            if enquiry is None or str(enquiry['status']) != 'closed':
                return RedirectResponse('/operations/enquiries', 303)
            elements = execute_sql(c, 'SELECT * FROM enquiry_elements WHERE company_id=:tenant '
                'AND enquiry_id=:enquiry ORDER BY sort_order,id', (company_id, enquiry_id)).fetchall()
            now = iso_now()
            if not elements:
                legacy = execute_sql(c, 'SELECT element_id FROM enquiry_requests WHERE company_id=:tenant '
                    'AND enquiry_id=:enquiry', (company_id, enquiry_id)).fetchone()
                if (legacy is None or legacy['element_id'] is None
                        or not enquiry['arrival_date'] or not enquiry['departure_date']):
                    return RedirectResponse(f'{enquiry_path(database,working_company(context),enquiry_id)}?convert_error=Availability+must+be+rechecked+before+this+Enquiry+can+be+reopened', 303)
                final = availability_state(database, company_id, int(legacy['element_id']),
                    str(enquiry['arrival_date']), str(enquiry['departure_date']), exclude_enquiry_id=enquiry_id)
                if not final.get('available'):
                    return RedirectResponse(f'{enquiry_path(database,working_company(context),enquiry_id)}?convert_error=Cannot+reopen:+the+original+Element+is+no+longer+available', 303)
                execute_sql(c, "UPDATE enquiries SET status='new',updated_at=:now WHERE company_id=:tenant AND id=:enquiry",
                            (now, company_id, enquiry_id))
                from .webv1_operational_reservations import save_enquiry
                save_enquiry(c, company_id, enquiry_id)
                audit(database, context, company_id, 'ENQUIRY_REOPENED', 'enquiry', enquiry_id,
                    before={'status': 'closed'}, after={'status': 'new', 'availability_rechecked': True,
                    'legacy_single_element': True}, connection=c)
                return RedirectResponse(f'{enquiry_path(database,working_company(context),enquiry_id)}?saved=1', 303)
            available_ids, missing_ids = [], []
            for element in elements:
                final = availability_state(database, company_id, int(element['element_id']),
                    str(element['arrival_date']), str(element['departure_date']), exclude_enquiry_id=enquiry_id)
                (available_ids if final.get('available') else missing_ids).append(int(element['id']))
            execute_sql(c, "UPDATE enquiries SET status='new',updated_at=:now WHERE company_id=:tenant AND id=:enquiry",
                        (now, company_id, enquiry_id))
            for state, ids in (('held', available_ids), ('needs_replacement', missing_ids)):
                for element_id in ids:
                    execute_sql(c, 'UPDATE enquiry_elements SET recovery_state=:state,updated_at=:now '
                        'WHERE company_id=:tenant AND enquiry_id=:enquiry AND id=:element',
                        (state, now, company_id, enquiry_id, element_id))
            from .webv1_operational_reservations import save_enquiry
            save_enquiry(c, company_id, enquiry_id)
            audit(database, context, company_id, 'ENQUIRY_REOPENED', 'enquiry', enquiry_id,
                before={'status': 'closed'}, after={'status': 'new', 'availability_rechecked': True,
                'elements_reheld': available_ids, 'elements_needing_replacement': missing_ids}, connection=c)
        message = ('Enquiry+reopened.' if not missing_ids else
            f'Enquiry+partly+reopened:+{len(available_ids)}+Element(s)+held,+{len(missing_ids)}+require+replacement.')
        return RedirectResponse(f'{enquiry_path(database,working_company(context),enquiry_id)}?convert_error={message}', 303)

    @app.post('/operations/enquiries/{enquiry_id}/elements/{enquiry_element_id}/replace')
    async def replace_recovery_element(enquiry_id:int,enquiry_element_id:int,request:Request):
        context=context_for(database,request); company_id=int(working_company(context))
        data=await form_data(request); require_csrf(context,data)
        enquiry=one(database,"SELECT * FROM enquiries WHERE id=:q562_0 AND company_id=:q562_1 AND status='new'",(enquiry_id,company_id))
        old=one(database,'SELECT * FROM enquiry_elements WHERE id=:q563_0 AND enquiry_id=:q563_1 AND company_id=:q563_2',(enquiry_element_id,enquiry_id,company_id))
        if enquiry is None or old is None or str(old['recovery_state'] or 'held')!='needs_replacement':
            return JSONResponse({'ok':False,'error':'That Enquiry Element is not awaiting replacement.'},status_code=409)
        try:
            element_id=int(data.get('element_id','')); arrival=str(data.get('arrival_date','')); departure=str(data.get('departure_date',''))
        except (TypeError,ValueError):
            return JSONResponse({'ok':False,'error':'Choose a valid replacement Element.'},status_code=409)
        state=availability_state(database,company_id,element_id,arrival,departure,exclude_enquiry_id=enquiry_id)
        if not state.get('available'):
            return JSONResponse({'ok':False,'error':state.get('reason') or 'That Element is no longer available.'},status_code=409)
        chosen=one(database,'SELECT * FROM setup_elements WHERE id=:q564_0 AND company_id=:q564_1 AND active=1',(element_id,company_id))
        if chosen is None or str(chosen['element_type'])!=str(old['element_type']):
            return JSONResponse({'ok':False,'error':'Choose a replacement from the same Element Type.'},status_code=409)
        values={'arrival_date':arrival,'departure_date':departure,'party_size':str(int(old['party_size'] or 0)),'source':'Availability','notes':'','element_type':str(old['element_type']),'element_id':str(element_id)}
        for p in rows(database,'SELECT person_type_id,quantity FROM enquiry_element_people WHERE enquiry_element_id=:q565_0 AND company_id=:q565_1',(enquiry_element_id,company_id)):
            values[f'person_{int(p["person_type_id"])}']=str(int(p['quantity'] or 0))
        for a in rows(database,'SELECT addon_id,quantity FROM enquiry_element_addons WHERE enquiry_element_id=:q566_0 AND company_id=:q566_1',(enquiry_element_id,company_id)):
            if int(a['quantity'] or 0)>0:
                values[f'addon_{int(a["addon_id"])}']=str(int(a['quantity'])); values[f'addon_selected_{int(a["addon_id"])}']='1'; values[f'addon_when_{int(a["addon_id"])}']='every_day'
        calculation,_,error=_calculate(database,company_id,values)
        if error or calculation is None:
            return JSONResponse({'ok':False,'error':error or 'Unable to price that replacement.'},status_code=409)
        snap=json.dumps({'element_type':calculation['element_type'],'element_id':calculation['element_id'],'element_name':calculation['element_name'],'year':calculation['year'],'nights':calculation['nights'],'people_total':calculation['people_total'],'addon_when':calculation['addon_when'],'addon_days':calculation['addon_days'],'addon_people':calculation['addon_people'],'addon_person_days':calculation['addon_person_days'],'selected_addons':calculation['selected_addons'],'lines':calculation['lines'],'total':calculation['total']},separators=(',',':'))
        now=iso_now()
        with database.reservation_write_transaction(company_id) as c:
            current = execute_sql(c, 'SELECT ee.recovery_state,e.status FROM enquiry_elements ee '
                'JOIN enquiries e ON e.id=ee.enquiry_id AND e.company_id=ee.company_id '
                'WHERE ee.company_id=:tenant AND ee.enquiry_id=:enquiry AND ee.id=:element',
                (company_id, enquiry_id, enquiry_element_id)).fetchone()
            if current is None or current['recovery_state'] != 'needs_replacement' or current['status'] != 'new':
                return JSONResponse({'ok':False,'error':'This Enquiry Element has already changed. Refresh it before saving.'},status_code=409)
            final = availability_state(database, company_id, element_id, arrival, departure, exclude_enquiry_id=enquiry_id)
            if not final.get('available'):
                return JSONResponse({'ok':False,'error':str(final.get('reason') or 'That Element is no longer available.')},status_code=409)
            execute_sql(c, "UPDATE enquiry_elements SET element_id=:q573_0,arrival_date=:q573_1,departure_date=:q573_2,provisional_total=:q573_3,pricing_snapshot_json=:q573_4,recovery_state='held',updated_at=:q573_5 WHERE id=:q573_6 AND enquiry_id=:q573_7 AND company_id=:q573_8",(element_id,arrival,departure,float(calculation['total']),snap,now,enquiry_element_id,enquiry_id,company_id))
            bounds=execute_sql(c, 'SELECT MIN(arrival_date) a,MAX(departure_date) d,SUM(COALESCE(party_size,0)) p FROM enquiry_elements WHERE enquiry_id=:q583_0 AND company_id=:q583_1',(enquiry_id,company_id)).fetchone()
            execute_sql(c, 'UPDATE enquiries SET arrival_date=:q574_0,departure_date=:q574_1,party_size=:q574_2,updated_at=:q574_3 WHERE id=:q574_4 AND company_id=:q574_5',(bounds['a'],bounds['d'],int(bounds['p'] or 0),now,enquiry_id,company_id))
            unresolved=int(execute_sql(c, "SELECT COUNT(*) n FROM enquiry_elements WHERE enquiry_id=:q585_0 AND company_id=:q585_1 AND recovery_state='needs_replacement'",(enquiry_id,company_id)).fetchone()['n'])
            from .webv1_operational_reservations import save_enquiry
            save_enquiry(c, company_id, enquiry_id)
            audit(database, context, company_id, 'ENQUIRY_ELEMENT_REPLACED', 'enquiry', enquiry_id, before={'enquiry_element_id': enquiry_element_id, 'element_id': int(old['element_id']), 'arrival_date': old['arrival_date'], 'departure_date': old['departure_date']}, after={'enquiry_element_id': enquiry_element_id, 'element_id': element_id, 'arrival_date': arrival, 'departure_date': departure, 'remaining_replacements': unresolved}, connection=c)
        return JSONResponse({'ok':True,'enquiry_id':enquiry_id,'remaining_replacements':unresolved})

