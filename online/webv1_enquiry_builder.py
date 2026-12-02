from __future__ import annotations
from .webv1_reservation_routes import enquiry_path, booking_path
from .sql import lock_inventory, execute_sql, insert_sql, column_rows

import json
from contextlib import nullcontext
from datetime import date, timedelta

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .app import esc, form_data, layout
from .database import iso_now
from .setup015_calculator import _addon_rule, _element_rate_for_date, _price_addon, _price_element, _price_person
from .setup015_core import audit, context_for, one, require_csrf, rows, valid_whole, working_company
from .webv1_addon_person import addon_person_mode, addon_person_payload, addon_person_rates
from .webv1_addon_when import stay_dates, when_options, when_payload
from .webv1_status_availability import availability_state


def _customer_name(row) -> str:
    name = f"{row['first_name']} {row['last_name']}".strip()
    return name or '(Unnamed customer)'


def _customer(database, company_id: int, customer_id: int):
    return one(database, 'SELECT * FROM customer_records WHERE id=:q95_0 AND company_id=:q95_1 AND active=1', (customer_id, company_id))


def _enquiry(database, company_id: int, enquiry_id: int):
    return one(database, 'SELECT e.*,c.first_name,c.last_name,c.email,c.phone FROM enquiries e LEFT JOIN customer_records c ON c.id=e.customer_id AND c.company_id=e.company_id WHERE e.id=:q96_0 AND e.company_id=:q96_1', (enquiry_id, company_id))


def _int_or_zero(value) -> int:
    try: return int(value or 0)
    except (TypeError, ValueError): return 0


def _setup_payload(database, company_id: int):
    types = rows(database, 'SELECT name FROM setup_element_types WHERE company_id=:q97_0 AND active=1 ORDER BY lower(name)', (company_id,))
    elements = rows(database, 'SELECT * FROM setup_elements WHERE company_id=:q98_0 AND active=1 ORDER BY element_type,lower(name)', (company_id,))
    people = rows(database, 'SELECT * FROM setup_person_types WHERE company_id=:q99_0 AND active=1 ORDER BY lower(name)', (company_id,))
    addons = rows(database, 'SELECT * FROM setup_addons WHERE company_id=:q100_0 AND active=1 ORDER BY lower(name)', (company_id,))
    years = rows(database, 'SELECT year FROM setup_years WHERE company_id=:q101_0 ORDER BY year', (company_id,))
    element_json = [{'id': int(e['id']), 'name': str(e['name']), 'type': str(e['element_type'])} for e in elements]
    people_json = [{'id': int(p['id']), 'name': str(p['name']), 'short': str(p['short_name'] or p['name'])[:8]} for p in people]
    addon_json = [{'id': int(a['id']), 'name': str(a['name'])} for a in addons]
    from .setup015_calculator import _resolved_addon_rule
    overrides = {(int(r['year']),int(r['element_id']),int(r['addon_id'])):r for r in rows(database,'SELECT * FROM setup_element_addons WHERE company_id=:tenant',(company_id,))}
    type_rules = {(int(r['year']),str(r['element_type']),int(r['addon_id'])):r for r in rows(database,'SELECT * FROM setup_type_addons WHERE company_id=:tenant',(company_id,))}
    person_prices = {(int(r['year']),int(r['element_id']),int(r['person_type_id'])):float(r['rate']) for r in rows(database,'SELECT year,element_id,person_type_id,rate FROM setup_person_prices WHERE company_id=:tenant',(company_id,))}
    rule_map: dict[str, dict[str, dict[str, object]]] = {}
    person_rate_map: dict[str, dict[str, dict[str, float]]] = {}
    for yr_row in years:
        year = int(yr_row['year']); ykey = str(year); rule_map[ykey] = {}; person_rate_map[ykey] = {}
        for element in elements:
            ekey = str(int(element['id'])); rule_map[ykey][ekey] = {}; person_rate_map[ykey][ekey] = {}
            for addon in addons:
                rule = _resolved_addon_rule(overrides.get((year,int(element['id']),int(addon['id']))),type_rules.get((year,str(element['element_type']),int(addon['id']))))
                rule_map[ykey][ekey][str(int(addon['id']))] = {'allowed': bool(rule['allowed']), 'source': str(rule['source']), 'min': rule['min'], 'max': rule['max'], 'rate': rule['rate']}
            for person in people:
                price = person_prices.get((year,int(element['id']),int(person['id'])))
                if price is not None: person_rate_map[ykey][ekey][str(int(person['id']))] = price
    addon_modes, addon_person_rate_map = addon_person_payload(database, company_id, addons, years)
    return types, elements, people, addons, element_json, people_json, addon_json, rule_map, person_rate_map, when_payload(database, company_id, addons), addon_modes, addon_person_rate_map


def _saved_values(database, company_id: int, enquiry) -> dict[str, str]:
    values = {'arrival_date': str(enquiry['arrival_date'] or ''), 'departure_date': str(enquiry['departure_date'] or ''), 'party_size': '' if enquiry['party_size'] is None else str(int(enquiry['party_size'])), 'source': str(enquiry['source'] or ''), 'notes': str(enquiry['notes'] or ''), 'element_type': '', 'element_id': ''}
    # Current Enquiries are element-specific.  Read the authoritative first
    # Enquiry Element (and its own people/add-ons) rather than the legacy
    # enquiry-wide compatibility rows.  This prevents a held Enquiry opening
    # with zero people or apparently missing Add-ons.
    element_row = one(database, 'SELECT * FROM enquiry_elements WHERE enquiry_id=:q102_0 AND company_id=:q102_1 ORDER BY sort_order,id LIMIT 1', (enquiry['id'], company_id))
    eeid = None
    if element_row:
        eeid = int(element_row['id'])
        values['arrival_date'] = str(element_row['arrival_date'] or values['arrival_date'])
        values['departure_date'] = str(element_row['departure_date'] or values['departure_date'])
        values['party_size'] = '' if element_row['party_size'] is None else str(int(element_row['party_size']))
        values['element_type'] = str(element_row['element_type'] or '')
        values['element_id'] = '' if element_row['element_id'] is None else str(int(element_row['element_id']))
    else:
        request_row = one(database, 'SELECT * FROM enquiry_requests WHERE enquiry_id=:q109_0 AND company_id=:q109_1', (enquiry['id'], company_id))
        if request_row:
            values['element_type'] = str(request_row['element_type'] or '')
            values['element_id'] = '' if request_row['element_id'] is None else str(int(request_row['element_id']))
    people_sql = 'SELECT person_type_id,quantity FROM enquiry_element_people WHERE enquiry_element_id=:q103_0 AND company_id=:q103_1' if eeid else 'SELECT person_type_id,quantity FROM enquiry_people WHERE enquiry_id=:q104_0 AND company_id=:q104_1'
    for row in rows(database, people_sql, ((eeid if eeid else enquiry['id']), company_id)):
        values[f'person_{int(row["person_type_id"])}'] = str(int(row['quantity']))
    selected_days: set[int] = set()
    if eeid:
        # Element-specific enquiry storage is intentionally separate from the
        # older enquiry-wide add-on tables.
        for row in rows(database, 'SELECT addon_id,quantity FROM enquiry_element_addons WHERE enquiry_element_id=:q110_0 AND company_id=:q110_1', (eeid, company_id)):
            aid=int(row['addon_id']); values[f'addon_{aid}']=str(int(row['quantity'])); values[f'addon_selected_{aid}']='1'; values[f'addon_when_{aid}']='every_day'
    else:
        for row in rows(database, 'SELECT addon_id,service_date,quantity FROM enquiry_addon_days WHERE enquiry_id=:q111_0 AND company_id=:q111_1', (enquiry['id'], company_id)):
            aid=int(row['addon_id']); selected_days.add(aid); values[f'addon_day_{aid}_{row["service_date"]}']=str(int(row['quantity']))
        for row in rows(database, 'SELECT addon_id,person_type_id,quantity FROM enquiry_addon_people WHERE enquiry_id=:q112_0 AND company_id=:q112_1', (enquiry['id'], company_id)):
            values[f'addon_person_{int(row["addon_id"])}_{int(row["person_type_id"])}']=str(int(row['quantity']))
        for row in rows(database, 'SELECT addon_id,person_type_id,service_date,quantity FROM enquiry_addon_person_days WHERE enquiry_id=:q113_0 AND company_id=:q113_1', (enquiry['id'], company_id)):
            aid=int(row['addon_id']); selected_days.add(aid); values[f'addon_day_person_{aid}_{int(row["person_type_id"])}_{row["service_date"]}']=str(int(row['quantity']))
        for row in rows(database, 'SELECT addon_id,quantity FROM enquiry_addons WHERE enquiry_id=:q114_0 AND company_id=:q114_1', (enquiry['id'], company_id)):
            aid=int(row['addon_id']); values[f'addon_{aid}']=str(int(row['quantity'])); values[f'addon_when_{aid}']='selected_days' if aid in selected_days else 'every_day'; values[f'addon_selected_{aid}']='1'
        for row in rows(database, 'SELECT addon_id FROM enquiry_selected_addons WHERE enquiry_id=:q115_0 AND company_id=:q115_1 ORDER BY sort_order,addon_id', (enquiry['id'], company_id)):
            values[f'addon_selected_{int(row["addon_id"])}']='1'
    return values

def _validate_dates(values: dict[str, str]) -> tuple[date | None, date | None, str]:
    arrival = values.get('arrival_date', '').strip(); departure = values.get('departure_date', '').strip()
    if bool(arrival) != bool(departure): return None, None, 'Enter both arrival and departure dates, or leave both blank.'
    if not arrival: return None, None, ''
    try: start = date.fromisoformat(arrival); end = date.fromisoformat(departure)
    except ValueError: return None, None, 'Enter valid arrival and departure dates.'
    if end <= start: return None, None, 'Departure date must be after arrival date.'
    return start, end, ''


def _selected_days_amount(method: str, rate: float, day_quantities: dict[str, int]) -> float:
    total_qty = sum(day_quantities.values()); used_days = sum(1 for qty in day_quantities.values() if qty > 0)
    if method in {'Per quantity', 'Per quantity per night', 'Per quantity per day'}: return rate * total_qty
    if method in {'Per night', 'Per day'}: return rate * used_days
    if method == 'Fixed once': return rate if used_days else 0.0
    return 0.0


def _calculate(database, company_id: int, values: dict[str, str]):
    selected_type = values.get('element_type', '').strip(); element_id = _int_or_zero(values.get('element_id'))
    element = one(database, 'SELECT * FROM setup_elements WHERE company_id=:q105_0 AND id=:q105_1 AND active=1 AND element_type=:q105_2', (company_id, element_id, selected_type))
    if element is None: return None, set(), 'Choose a specific Element before calculating a provisional price.'
    start, end, date_error = _validate_dates(values)
    if date_error: return None, {'arrival_date', 'departure_date'}, date_error
    if start is None or end is None: return None, {'arrival_date', 'departure_date'}, 'Arrival and Departure dates are required to calculate a provisional price.'
    if start.year != (end - timedelta(days=1)).year: return None, {'arrival_date', 'departure_date'}, 'The current proven pricing engine requires the stay to remain within one pricing year.'
    year = start.year; nights = (end - start).days; service_dates = stay_dates(start.isoformat(), end.isoformat())
    people = rows(database, 'SELECT * FROM setup_person_types WHERE company_id=:q106_0 AND active=1 ORDER BY lower(name)', (company_id,))
    people_counts: dict[int, int] = {}; people_total = 0; errors: set[str] = set(); person_names = {int(p['id']): str(p['name']) for p in people}
    for person in people:
        key = f'person_{int(person["id"])}'
        try: qty = valid_whole(values.get(key, '0'))
        except (TypeError, ValueError): qty = 0; errors.add(key)
        people_counts[int(person['id'])] = qty; people_total += qty
    if people_total <= 0: errors.update(f'person_{int(p["id"])}' for p in people); return None, errors, 'Enter at least one person.'
    if errors: return None, errors, 'Correct every highlighted Person quantity.'
    occupancy = one(database, 'SELECT max_total FROM setup_occupancy WHERE company_id=:q107_0 AND year=:q107_1 AND element_id=:q107_2', (company_id, year, element_id))
    if occupancy is None: return None, set(), 'Occupancy Setup is incomplete for this Element and year.'
    if people_total > int(occupancy['max_total']): errors.update(f'person_{int(p["id"])}' for p in people)
    for person in people:
        limit = one(database, 'SELECT max_count FROM setup_person_limits WHERE company_id=:q116_0 AND year=:q116_1 AND element_id=:q116_2 AND person_type_id=:q116_3', (company_id, year, element_id, person['id']))
        if limit is None or people_counts[int(person['id'])] > int(limit['max_count']): errors.add(f'person_{int(person["id"])}')
    if errors: return None, errors, 'The selected people exceed the configured occupancy rules for this Element.'
    nightly_rates=[]; season_names=[]
    for offset in range(nights):
        day=start+timedelta(days=offset); season, rate=_element_rate_for_date(database,company_id,element_id,day)
        if season is None or rate is None: return None, {'arrival_date','departure_date'}, f'Pricing Setup is incomplete for {day.isoformat()}.'
        nightly_rates.append(rate); season_names.append(str(season['name']))
    element_amount=_price_element(element['pricing_method'],nightly_rates,people_total); unique_seasons=', '.join(dict.fromkeys(season_names)); lines=[{'item':str(element['name']),'rule':f'{element["pricing_method"]}; season(s): {unique_seasons}','amount':element_amount}]; total=element_amount
    # Persist the rate portions used by the existing calculation, without
    # changing its total or repeating the base charge in the line sum.
    if element['pricing_method'] in {'Per night','Per day','Per person per night'}:
        parts = []
        for offset, (season_name, rate) in enumerate(zip(season_names,nightly_rates)):
            day = (start+timedelta(days=offset)).isoformat()
            if parts and parts[-1]['season']==season_name and parts[-1]['rate']==rate:
                parts[-1]['units'] += 1
                parts[-1]['last_charge_date'] = day
            else:
                parts.append({'season':season_name,'rate':rate,'units':1,'first_charge_date':day,'last_charge_date':day})
        for part in parts:
            part['people_factor'] = people_total if element['pricing_method']=='Per person per night' else 1
            part['amount'] = round(_price_element(element['pricing_method'],[part['rate']]*part['units'],people_total),2)
        lines[0]['rate_parts'] = parts

    for person in people:
        qty=people_counts[int(person['id'])]; price=one(database,'SELECT rate FROM setup_person_prices WHERE company_id=:q117_0 AND year=:q117_1 AND element_id=:q117_2 AND person_type_id=:q117_3',(company_id,year,element_id,person['id']))
        if price is None: return None,{f'person_{int(person["id"])}'},'Person pricing Setup is incomplete for this Element and year.'
        if qty:
            rate=float(price['rate']); amount=_price_person(element['pricing_method'],rate,qty,nights); lines.append({'item':str(person['name']),'rule':f'{qty} × €{rate:.2f}; follows Element pricing method {element["pricing_method"]}','amount':amount}); total+=amount
    addon_counts={}; addon_days={}; addon_people={}; addon_person_days={}; addon_when={}; addon_errors=set(); selected_ids=[]
    addons=rows(database,'SELECT * FROM setup_addons WHERE company_id=:q108_0 AND active=1 ORDER BY lower(name)',(company_id,))
    for addon in addons:
        aid=int(addon['id']); key=f'addon_{aid}'; active_when={str(r['option_code']) for r in when_options(database,company_id,aid)}; when_code=values.get(f'addon_when_{aid}','').strip()
        if when_code not in active_when: when_code='every_day' if 'every_day' in active_when else (next(iter(active_when),'every_day'))
        rule=_addon_rule(database,company_id,year,element,aid); mode=addon_person_mode(database,company_id,aid)
        explicit_selected = values.get(f'addon_selected_{aid}') == '1'
        has_any = _int_or_zero(values.get(key)) > 0 or any(k.startswith(f'addon_day_{aid}_') and _int_or_zero(v)>0 for k,v in values.items()) or any((k.startswith(f'addon_person_{aid}_') or k.startswith(f'addon_day_person_{aid}_')) and _int_or_zero(v)>0 for k,v in values.items())
        if not (explicit_selected or has_any): continue
        selected_ids.append(aid); addon_when[aid]=when_code
        if not rule['allowed']:
            addon_errors.add(f'addon_selected_{aid}'); continue
        if mode=='person_type':
            rates=addon_person_rates(database,company_id,aid,year); method=str(addon['pricing_method'])
            if method not in {'Per quantity','Per quantity per night','Per quantity per day'}: return None,set(),f'{addon["name"]} is configured for Person Type pricing but its pricing method is not quantity-based.'
            active_people=[p for p in people if people_counts[int(p['id'])]>0]
            if when_code=='selected_days':
                date_map={}; total_qty=0; amount=0.0; selected_parts=[]
                for service_date in service_dates:
                    per_person={}; date_total=0; person_bits=[]
                    for person in active_people:
                        pid=int(person['id']); day_key=f'addon_day_person_{aid}_{pid}_{service_date}'
                        try: qty=valid_whole(values.get(day_key,'0'))
                        except (TypeError,ValueError): qty=0; addon_errors.add(day_key)
                        if qty>people_counts[pid]: addon_errors.add(day_key)
                        if qty:
                            if pid not in rates: addon_errors.add(day_key)
                            else: amount+=rates[pid]*qty
                            person_bits.append(f'{person_names[pid]} {qty}')
                        per_person[pid]=qty; date_total+=qty; total_qty+=qty
                    if date_total and (date_total<int(rule['min']) or date_total>int(rule['max'])): addon_errors.add(f'addon_selected_{aid}')
                    date_map[service_date]=per_person
                    if person_bits: selected_parts.append(f'{service_date}: '+', '.join(person_bits))
                addon_counts[aid]=total_qty; addon_person_days[aid]=date_map; addon_people[aid]={}; addon_days[aid]={}
                if total_qty: lines.append({'item':str(addon['name']),'rule':'Selected days — '+'; '.join(selected_parts)+'; Person Type prices','amount':amount}); total+=amount
            else:
                per_person={}; total_qty=0; base_amount=0.0; bits=[]
                for person in active_people:
                    pid=int(person['id']); person_key=f'addon_person_{aid}_{pid}'
                    try: qty=valid_whole(values.get(person_key,'0'))
                    except (TypeError,ValueError): qty=0; addon_errors.add(person_key)
                    if qty>people_counts[pid]: addon_errors.add(person_key)
                    if qty:
                        if pid not in rates: addon_errors.add(person_key)
                        else: base_amount+=rates[pid]*qty
                        bits.append(f'{person_names[pid]} {qty} × €{rates.get(pid,0):.2f}')
                    per_person[pid]=qty; total_qty+=qty
                if total_qty and (total_qty<int(rule['min']) or total_qty>int(rule['max'])): addon_errors.add(f'addon_selected_{aid}')
                amount=base_amount*nights if method in {'Per quantity per night','Per quantity per day'} else base_amount
                addon_counts[aid]=total_qty; addon_people[aid]=per_person; addon_person_days[aid]={}; addon_days[aid]={}
                if total_qty: lines.append({'item':str(addon['name']),'rule':f'Every day; Person Type prices; {", ".join(bits)}; {method}','amount':amount}); total+=amount
            continue
        if when_code=='selected_days':
            day_quantities={}
            for service_date in service_dates:
                day_key=f'addon_day_{aid}_{service_date}'
                try: day_qty=valid_whole(values.get(day_key,'0'))
                except (TypeError,ValueError): day_qty=0; addon_errors.add(day_key)
                if day_qty and (day_qty<int(rule['min']) or day_qty>int(rule['max'])): addon_errors.add(day_key)
                day_quantities[service_date]=day_qty
            total_qty=sum(day_quantities.values()); addon_counts[aid]=total_qty; addon_days[aid]=day_quantities; addon_people[aid]={}; addon_person_days[aid]={}
            if total_qty:
                amount=_selected_days_amount(str(addon['pricing_method']),float(rule['rate']),day_quantities); selected_text=', '.join(f'{d}: {q}' for d,q in day_quantities.items() if q); lines.append({'item':str(addon['name']),'rule':f'Selected days — {selected_text}; €{float(rule["rate"]):.2f}','amount':amount}); total+=amount
        else:
            try: qty=valid_whole(values.get(key,'0'))
            except (TypeError,ValueError): qty=0; addon_errors.add(key)
            addon_counts[aid]=qty; addon_days[aid]={}; addon_people[aid]={}; addon_person_days[aid]={}
            if qty:
                if qty<int(rule['min']) or qty>int(rule['max']): addon_errors.add(key); continue
                amount=_price_addon(addon['pricing_method'],float(rule['rate']),qty,nights); lines.append({'item':str(addon['name']),'rule':f'Every day; {rule["source"]}; qty {qty}; {addon["pricing_method"]} @ €{float(rule["rate"]):.2f}','amount':amount}); total+=amount
    for key,value in values.items():
        if key.startswith('addon_person_') and _int_or_zero(value)>0:
            pid=_int_or_zero(key.split('_')[-1])
            if people_counts.get(pid,0)<=0: addon_errors.add(key)
        if key.startswith('addon_day_person_') and _int_or_zero(value)>0:
            parts=key.split('_'); pid=_int_or_zero(parts[4])
            if people_counts.get(pid,0)<=0: addon_errors.add(key)
    if addon_errors: return None,addon_errors,'One or more Add-on quantities are unavailable, exceed the people on the Enquiry, have a missing Person Type price, or fall outside the configured minimum/maximum quantity.'
    from .webv1_duration_discounts import duration_discount
    discount=duration_discount(database,company_id,element_id,nights,total)
    if discount['discount_amount']>0:
        rule=discount['rule'] or {}
        lines.append({'item':'Duration discount','rule':f"{rule.get('name','Discount')} — {int(rule.get('min_nights',nights))}+ nights",'amount':-float(discount['discount_amount'])})
    return {'pricing_method':str(element['pricing_method']),'element_id':element_id,'element_type':selected_type,'element_name':str(element['name']),'year':year,'nights':nights,'people_total':people_total,'people_counts':people_counts,'addon_counts':addon_counts,'addon_days':addon_days,'addon_people':addon_people,'addon_person_days':addon_person_days,'addon_when':addon_when,'selected_addons':selected_ids,'lines':lines,'base_amount':discount['base_amount'],'discount_amount':discount['discount_amount'],'discount_rule':discount['rule'],'total':discount['final_amount']},set(),''


def displayed_end_date(value, pricing_method):
    """Show the final service day for day-priced Elements; retain checkout for nights."""
    from .webv1_duration_display import visible_end_date
    return visible_end_date(value,pricing_method)


def _form_page(database, context, customer, values: dict[str,str], *, enquiry_id: int|None=None, errors=None, message='', result=None, editor_path='', editor_back='', editor_title='', display_service_end=False):
    company_id=working_company(context); errors=errors or set(); types,elements,people,addons,element_json,people_json,addon_json,rule_map,person_rate_map,when_map,addon_modes,addon_person_rates_map=_setup_payload(database,company_id)
    type_names=[str(r['name']) for r in types]; selected_type=values.get('element_type','').strip(); selected_element_id=_int_or_zero(values.get('element_id'))
    if selected_type not in type_names: selected_type=''; selected_element_id=0
    type_options='<option value="">-- not decided yet --</option>'+''.join(f'<option value="{esc(n)}" {"selected" if n==selected_type else ""}>{esc(n)}</option>' for n in type_names)
    element_options='<option value="">-- no specific Element yet --</option>'+''.join(f'<option value="{int(e["id"])}" data-type="{esc(e["element_type"])}" {"selected" if int(e["id"])==selected_element_id else ""}>{esc(e["name"])}</option>' for e in elements)
    error_html=f'<div class="error">{esc(message)}</div>' if message else ''; title=f'Edit Enquiry #{enquiry_id}' if enquiry_id else 'New Enquiry'; back=f'{enquiry_path(database,working_company(context),enquiry_id)}' if enquiry_id else f'/operations/customers/{int(customer["id"])}'; action=f'{enquiry_path(database,working_company(context),enquiry_id)}/edit' if enquiry_id else f'/operations/customers/{int(customer["id"])}/enquiries/new'
    if editor_path:
        action = editor_path
        back = editor_back
        title = editor_title or 'Edit Reservation Element'
    def style(key): return 'border:2px solid #c62828;' if key in errors else ''
    edit_notice = '<div class="ok"><strong>Current space remains held while you edit.</strong> Nothing changes until you save. If the proposed Element or dates are unavailable, the existing hold is kept.</div>' if enquiry_id else ''
    current_summary = ''
    if enquiry_id:
        enquiry_element_count = int(one(database, 'SELECT COUNT(*) AS n FROM enquiry_elements WHERE enquiry_id=:q128_0 AND company_id=:q128_1', (enquiry_id, company_id))['n'])
        if enquiry_element_count > 1 and not editor_path:
            from .webv1_operational_reservations import identity
            from .webv1_reservation_editor import allocations, page
            with database.connect() as c:
                master = identity(c,company_id,enquiry_id=enquiry_id)
                items = allocations(c,master)
            return page(database,context,master,items)
        element_name = next((str(e['name']) for e in elements if int(e['id']) == selected_element_id), 'Element not yet selected')
        people_bits = []
        for p in people:
            qty = _int_or_zero(values.get(f'person_{int(p["id"])}'))
            if qty: people_bits.append(f'{qty} {str(p["name"])}')
        addon_bits = []
        for a in addons:
            aid=int(a['id'])
            if values.get(f'addon_selected_{aid}')=='1' or _int_or_zero(values.get(f'addon_{aid}'))>0:
                qty=_int_or_zero(values.get(f'addon_{aid}'))
                addon_bits.append(str(a['name']) + (f' ×{qty}' if qty else ''))
        stay = f'{values.get("arrival_date","")} → {values.get("departure_date","")}'
        current_summary = f'''<div class="card" style="border-left:4px solid #267326"><h2 style="margin-top:0">Current held enquiry</h2><p style="font-size:17px"><strong>{esc(element_name)}</strong> &nbsp;|&nbsp; {esc(stay)}</p><p><strong>People:</strong> {esc(", ".join(people_bits) or "Not specified")}</p><p><strong>Add-ons:</strong> {esc(", ".join(addon_bits) or "None")}</p><p class="muted">Choose only the section you need to change. The other details stay as they are. <strong>To close an open change section, click the same change button again.</strong></p><p><button type="button" class="secondary edit-choice" data-target="stay-edit">CHANGE DATES</button> <button type="button" class="secondary edit-choice" data-target="element-edit">CHANGE ELEMENT</button> <button type="button" class="secondary edit-choice" data-target="requirements-edit">CHANGE PEOPLE / ADD-ONS</button> <button type="button" class="secondary edit-choice" data-target="all-edit">EDIT EVERYTHING</button></p></div>'''
    departure_control = f'<label>Departure date</label><input id="departure_date" style="{style("departure_date")}" type="date" name="departure_date" value="{esc(values.get("departure_date",""))}">'
    if display_service_end:
        method = next((str(e['pricing_method']) for e in elements if int(e['id']) == selected_element_id),'')
        end_label = 'End date (last day)' if method.strip().lower() in {'per day'} else 'Departure date'
        departure_control = (f'<label id="display-end-label" for="display-departure-date">{end_label}</label>'
            f'<input id="display-departure-date" type="date" name="display_departure_date" value="{esc(displayed_end_date(values.get("departure_date",""),method))}" required>'
            f'<input id="departure_date" type="hidden" name="departure_date" value="{esc(values.get("departure_date",""))}">')
    body=f'''<h1>{esc(title)}</h1><p><a href="{back}">← Back</a></p>{edit_notice}{current_summary}{error_html}<form method="post" action="{action}" id="integrated-enquiry-form"><input type="hidden" name="csrf" value="{esc(context['csrf_token'])}">
<div class="card enquiry-edit-section" data-edit-section="stay"><h2>Customer &amp; stay</h2><p><strong>Customer:</strong> {esc(_customer_name(customer))}</p><div class="grid"><div><label>Arrival date</label><input id="arrival_date" style="{style('arrival_date')}" type="date" name="arrival_date" value="{esc(values.get('arrival_date',''))}"></div><div>{departure_control}</div><div><label>Party size (if breakdown not known yet)</label><input style="{style('party_size')}" type="number" min="1" name="party_size" value="{esc(values.get('party_size',''))}"></div><div><label>Source</label><input name="source" placeholder="Phone, website, walk-in..." value="{esc(values.get('source',''))}"></div></div></div>
<div class="card enquiry-edit-section" data-edit-section="element"><h2>Element</h2><div class="grid"><div><label>Element Type</label><select id="element_type" name="element_type">{type_options}</select></div><div><label>Specific Element (optional)</label><select id="element_id" name="element_id">{element_options}</select></div></div></div>
<div class="card enquiry-edit-section" data-edit-section="requirements"><h2>People</h2><div class="grid">'''
    for person in people:
        key=f'person_{int(person["id"])}'; body+=f'<div><label>{esc(person["name"])} <span class="muted" id="person-rate-{int(person["id"])}"></span></label><input class="person-input" data-person-id="{int(person["id"])}" style="{style(key)}" type="number" min="0" name="{key}" value="{esc(values.get(key,"0"))}"></div>'
    body+='''</div></div><div class="card enquiry-edit-section" data-edit-section="requirements"><h2>Add-ons</h2><p class="muted">Choose an Add-on from the list. ✕ N/A = Not available for selected Element. Leave a date at 0 if none are required.</p><div style="display:grid;grid-template-columns:minmax(0,2fr) minmax(220px,1fr);gap:18px;align-items:start"><div id="selected-addons"><p class="muted" id="no-addons">No Add-ons selected.</p>'''
    for addon in addons:
        aid=int(addon['id']); key=f'addon_{aid}'; options=when_map.get(str(aid),[]); selected_when=values.get(f'addon_when_{aid}',options[0]['code'] if options else 'every_day'); option_html=''.join(f'<option value="{esc(o["code"])}" {"selected" if o["code"]==selected_when else ""}>{esc(o["label"])}</option>' for o in options); selected=values.get(f'addon_selected_{aid}')=='1' or _int_or_zero(values.get(key))>0
        if addon_modes.get(str(aid),'single')=='person_type':
            qty_html='<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(95px,1fr))">'
            for person in people:
                pid=int(person['id']); pkey=f'addon_person_{aid}_{pid}'; short=str(person['short_name'] or person['name'])[:8]
                qty_html+=f'<div class="addon-person-wrap" data-person-id="{pid}"><label style="font-size:12px">{esc(short)} <span class="muted addon-person-rate" data-addon="{aid}" data-person="{pid}"></span></label><input class="addon-person-input" data-addon-id="{aid}" data-person-id="{pid}" style="{style(pkey)}" type="number" min="0" name="{pkey}" value="{esc(values.get(pkey,"0"))}"></div>'
            qty_html+='</div>'
        else: qty_html=f'<input class="addon-input" data-addon-id="{aid}" style="{style(key)}" type="number" min="0" name="{key}" value="{esc(values.get(key,"0"))}">'
        body+=f'''<div class="addon-detail card" data-addon-id="{aid}" style="display:{'block' if selected else 'none'};margin:0 0 12px 0"><input class="addon-selected-hidden" type="hidden" name="addon_selected_{aid}" value="{'1' if selected else '0'}"><div style="display:flex;justify-content:space-between;gap:12px"><div><h3 style="margin:0">{esc(addon['name'])}</h3><span class="muted">{'Priced by Person Type' if addon_modes.get(str(aid))=='person_type' else esc(addon['pricing_method'])}</span></div><button type="button" class="secondary addon-remove" data-addon-id="{aid}">Remove</button></div><p id="addon-rule-{aid}" class="muted">Choose dates and a specific Element.</p><div class="grid"><div class="addon-main-qty" data-addon-id="{aid}"><label>Quantity</label>{qty_html}</div><div><label>When?</label><select class="addon-when" data-addon-id="{aid}" name="addon_when_{aid}">{option_html}</select></div></div><div id="addon-days-{aid}" style="margin-top:10px"></div></div>'''
    body+='''</div><aside class="card" style="margin:0;position:sticky;top:12px"><h3 style="margin-top:0">Available Add-ons</h3><div id="addon-picker"></div></aside></div><p><a href="/setup/addons/when">Configure Add-on Timings &amp; Person Pricing in Setup</a></p></div>'''
    calculate_label = 'CHECK CHANGES &amp; PRICE' if enquiry_id else 'Calculate provisional price'
    save_label = 'SAVE CHANGES' if enquiry_id else 'Save Enquiry'
    body+=f'''<div class="card"><h2>Notes</h2><textarea name="notes" rows="5" style="width:100%;padding:9px;border:1px solid #aeb8c4;border-radius:6px">{esc(values.get('notes',''))}</textarea></div><div class="card"><h2>Provisional price</h2><p><button type="submit" name="action" value="calculate">{calculate_label}</button> <button type="submit" name="action" value="save">{save_label}</button></p></div>'''
    if result:
        line_rows=''.join(f'<tr><td>{esc(line["item"])}</td><td>{esc(line["rule"])}</td><td>€{float(line["amount"]):.2f}</td></tr>' for line in result['lines']); body+=f'<div class="card"><h2>Calculated provisional total: €{float(result["total"]):.2f}</h2><table><thead><tr><th>Item</th><th>Rule used</th><th>Amount</th></tr></thead><tbody>{line_rows}</tbody></table><p><button type="submit" name="action" value="save">Save Enquiry with this price</button></p></div>'
    body+='</form>'
    day_values={}; person_day_values={}
    for key,value in values.items():
        if key.startswith('addon_day_person_'):
            parts=key.split('_',5)
            if len(parts)==6: person_day_values.setdefault(parts[3],{}).setdefault(parts[4],{})[parts[5]]=value
        elif key.startswith('addon_day_'):
            parts=key.split('_',3)
            if len(parts)==4: day_values.setdefault(parts[2],{})[parts[3]]=value
    body+=f'''<script>(function(){{
const elements={json.dumps(element_json)};const people={json.dumps(people_json)};const addons={json.dumps(addon_json)};const rules={json.dumps(rule_map)};const personRates={json.dumps(person_rate_map)};const addonModes={json.dumps(addon_modes)};const addonPersonRates={json.dumps(addon_person_rates_map)};const dayValues={json.dumps(day_values)};const personDayValues={json.dumps(person_day_values)};const typeSel=document.getElementById('element_type'),elementSel=document.getElementById('element_id'),arrival=document.getElementById('arrival_date'),departure=document.getElementById('departure_date'),originalElement={json.dumps(str(selected_element_id) if selected_element_id else '')};
function dates(){{if(!arrival.value||!departure.value)return[];const a=new Date(arrival.value+'T00:00:00Z'),b=new Date(departure.value+'T00:00:00Z');if(!(b>a))return[];const out=[];for(let d=new Date(a);d<b;d.setUTCDate(d.getUTCDate()+1))out.push(d.toISOString().slice(0,10));return out;}}
function pretty(s){{const p=s.split('-');return new Date(Date.UTC(+p[0],+p[1]-1,+p[2])).toLocaleDateString(undefined,{{weekday:'short',day:'numeric',month:'short'}});}}
function count(pid){{const i=document.querySelector('.person-input[data-person-id="'+pid+'"]');return i?Number(i.value||0):0;}} function activePeople(){{return people.filter(p=>count(p.id)>0);}}
function personDayInputs(aid,d){{const saved=personDayValues[String(aid)]||{{}};return activePeople().map(function(p){{const v=Number(((saved[String(p.id)]||{{}})[d])||0);return '<div><label>'+p.short+' <span class="muted addon-person-day-rate" data-addon="'+aid+'" data-person="'+p.id+'"></span></label><input class="addon-day-person-qty" data-addon="'+aid+'" data-person="'+p.id+'" data-date="'+d+'" type="number" min="0" max="'+count(p.id)+'" name="addon_day_person_'+aid+'_'+p.id+'_'+d+'" value="'+v+'"></div>';}}).join('');}}
function renderDays(aid){{const detail=document.querySelector('.addon-detail[data-addon-id="'+aid+'"]');if(!detail||detail.style.display==='none')return;const sel=detail.querySelector('.addon-when'),box=document.getElementById('addon-days-'+aid),main=detail.querySelector('.addon-main-qty'),allDates=dates(),mode=addonModes[String(aid)]||'single';if(sel.value==='selected_days'){{main.style.display='none';main.querySelectorAll('input').forEach(i=>i.disabled=true);if(mode==='person_type')box.innerHTML='<strong>Selected days</strong><p class="muted">Only Person Types on this Enquiry are shown.</p>'+allDates.map(d=>'<div style="border-top:1px solid #eee;padding:8px 0"><strong>'+pretty(d)+'</strong><div class="grid">'+personDayInputs(aid,d)+'</div></div>').join('');else{{const saved=dayValues[String(aid)]||{{}};box.innerHTML='<strong>Selected days</strong><div class="grid">'+allDates.map(d=>'<div><label>'+pretty(d)+'</label><input class="addon-day-qty" type="number" min="0" name="addon_day_'+aid+'_'+d+'" value="'+Number(saved[d]||0)+'"></div>').join('')+'</div>';}}}}else{{main.style.display='block';box.innerHTML='';}}updateState(aid);}}
function selectAddon(aid,on){{const d=document.querySelector('.addon-detail[data-addon-id="'+aid+'"]'),h=d.querySelector('.addon-selected-hidden'),c=document.querySelector('.addon-picker-check[data-addon-id="'+aid+'"]');h.value=on?'1':'0';d.style.display=on?'block':'none';if(c)c.checked=on;if(on){{document.getElementById('selected-addons').appendChild(d);renderDays(aid);}}else d.querySelectorAll('input[type=number]').forEach(i=>i.value='0');document.getElementById('no-addons').style.display=document.querySelectorAll('.addon-detail[style*="block"]').length?'none':'block';}}
function updatePicker(){{const year=arrival.value?arrival.value.slice(0,4):'',eid=elementSel.value,ename=elementSel.selectedOptions[0]?elementSel.selectedOptions[0].textContent:'selected Element',box=document.getElementById('addon-picker');box.innerHTML='';addons.forEach(function(a){{const r=(((rules[year]||{{}})[eid]||{{}})[String(a.id)]),allowed=Boolean(r&&r.allowed),selected=document.querySelector('.addon-selected-hidden[name="addon_selected_'+a.id+'"]').value==='1';const row=document.createElement('label');row.style.cssText='display:block;padding:7px 0;border-bottom:1px solid #eee';if(allowed)row.innerHTML='<input style="width:auto" class="addon-picker-check" data-addon-id="'+a.id+'" type="checkbox" '+(selected?'checked':'')+'> '+a.name;else row.innerHTML='<span style="color:#b42318">'+a.name+' ✕ N/A: '+ename+'</span>';box.appendChild(row);}});box.querySelectorAll('.addon-picker-check').forEach(c=>c.addEventListener('change',()=>selectAddon(c.dataset.addonId,c.checked)));}}
function updateState(aid){{const year=arrival.value?arrival.value.slice(0,4):'',eid=elementSel.value,r=(((rules[year]||{{}})[eid]||{{}})[String(aid)]),detail=document.querySelector('.addon-detail[data-addon-id="'+aid+'"]'),text=document.getElementById('addon-rule-'+aid),sel=detail.querySelector('.addon-when'),selectedDays=sel.value==='selected_days',mode=addonModes[String(aid)]||'single';if(r&&r.allowed){{text.textContent=r.source+'; min '+r.min+', max '+r.max+(mode==='person_type'?'; Person Type prices':'; €'+Number(r.rate).toFixed(2));detail.querySelectorAll('.addon-main-qty input').forEach(i=>i.disabled=selectedDays);}}else{{detail.querySelectorAll('input,select').forEach(i=>{{if(!i.classList.contains('addon-selected-hidden'))i.disabled=true;}});if(r)text.textContent='N/A: '+(elementSel.selectedOptions[0]?.textContent||'selected Element');}}const rateSet=((addonPersonRates[String(aid)]||{{}})[year]||{{}});detail.querySelectorAll('.addon-person-wrap').forEach(w=>{{const pid=w.dataset.personId;w.style.display=count(pid)>0?'block':'none';const input=w.querySelector('input');input.max=String(count(pid));if(count(pid)<=0)input.value='0';}});document.querySelectorAll('.addon-person-rate[data-addon="'+aid+'"],.addon-person-day-rate[data-addon="'+aid+'"]').forEach(s=>{{const rate=rateSet[String(s.dataset.person)];s.textContent=rate===undefined?'':'€'+Number(rate).toFixed(2);}});}}
function applyRules(){{const year=arrival.value?arrival.value.slice(0,4):'',eid=elementSel.value;document.querySelectorAll('.person-input').forEach(i=>{{const rate=((personRates[year]||{{}})[eid]||{{}})[i.dataset.personId];document.getElementById('person-rate-'+i.dataset.personId).textContent=rate===undefined?'':'€'+Number(rate).toFixed(2);}});updatePicker();document.querySelectorAll('.addon-detail').forEach(d=>{{if(d.style.display!=='none')renderDays(d.dataset.addonId);}});}}
function rebuildElements(){{const wanted=typeSel.value,old=elementSel.value||originalElement;elementSel.innerHTML='<option value="">-- no specific Element yet --</option>';elements.filter(e=>e.type===wanted).forEach(e=>{{const o=document.createElement('option');o.value=String(e.id);o.textContent=e.name;if(String(e.id)===old)o.selected=true;elementSel.appendChild(o);}});applyRules();}}
document.querySelectorAll('.addon-remove').forEach(b=>b.addEventListener('click',()=>selectAddon(b.dataset.addonId,false)));document.querySelectorAll('.addon-when').forEach(s=>s.addEventListener('change',()=>renderDays(s.dataset.addonId)));document.querySelectorAll('.person-input').forEach(i=>i.addEventListener('input',applyRules));typeSel.addEventListener('change',()=>{{elementSel.value='';rebuildElements();}});elementSel.addEventListener('change',applyRules);arrival.addEventListener('change',applyRules);departure.addEventListener('change',applyRules);rebuildElements();
}})();</script>'''
    if enquiry_id:
        body+='''<script>(function(){const sections=[...document.querySelectorAll('.enquiry-edit-section')];let openChoice='';function show(which){sections.forEach(function(section){const key=section.dataset.editSection;section.style.display=(which==='all'||key===which)?'block':'none';});}function closeAll(){sections.forEach(function(section){section.style.display='none';});openChoice='';}document.querySelectorAll('.edit-choice').forEach(function(button){button.addEventListener('click',function(){const target=button.dataset.target;if(openChoice===target){closeAll();return;}openChoice=target;show(target==='all-edit'?'all':target.replace('-edit',''));document.getElementById('integrated-enquiry-form').scrollIntoView({behavior:'smooth',block:'start'});});});closeAll();})();</script>'''
    if display_service_end:
        methods = {str(e['id']):str(e['pricing_method']).strip().lower() for e in elements}
        body += f"""<script id="review-service-end-date">
        (()=>{{
          const methods={json.dumps(methods)}, choice=document.getElementById('element_id');
          const start=document.getElementById('arrival_date'), boundary=document.getElementById('departure_date');
          const shown=document.getElementById('display-departure-date'), label=document.getElementById('display-end-label');
          const perDay=()=>['per day'].includes(methods[choice.value]);
          const shift=(value,days)=>{{if(!value)return '';const d=new Date(value+'T00:00:00Z');if(Number.isNaN(d.getTime()))return '';d.setUTCDate(d.getUTCDate()+days);return d.toISOString().slice(0,10);}};
          const refresh=()=>{{label.textContent=perDay()?'End date (last day)':'Departure date';shown.value=perDay()?shift(boundary.value,-1):boundary.value;shown.min=perDay()?start.value:shift(start.value,1);}};
          shown.addEventListener('change',()=>{{boundary.value=perDay()?shift(shown.value,1):shown.value;boundary.dispatchEvent(new Event('change',{{bubbles:true}}));}});
          boundary.addEventListener('change',refresh);start.addEventListener('change',refresh);choice.addEventListener('change',()=>{{refresh();boundary.dispatchEvent(new Event('change',{{bubbles:true}}));}});
          refresh();
        }})();</script>"""
    return layout(title,body,context)


def _basic_values(data: dict[str,str]) -> dict[str,str]: return {k:data.get(k,'').strip() for k in ('arrival_date','departure_date','party_size','source','notes','element_type','element_id')}


def _save(database, context, company_id:int, customer_id:int, values:dict[str,str], calculation, enquiry_id:int|None=None, *, locked_connection=None)->int:
    now=iso_now(); selected_type=values.get('element_type','').strip(); element_id=_int_or_zero(values.get('element_id')) or None
    if calculation:
        party_size=int(calculation['people_total']); provisional_total=float(calculation['total']); snapshot_json=json.dumps({'pricing_method':calculation.get('pricing_method',''),'element_type':calculation['element_type'],'element_id':calculation['element_id'],'element_name':calculation['element_name'],'year':calculation['year'],'nights':calculation['nights'],'people_total':calculation['people_total'],'addon_when':calculation['addon_when'],'addon_days':calculation['addon_days'],'addon_people':calculation['addon_people'],'addon_person_days':calculation['addon_person_days'],'selected_addons':calculation['selected_addons'],'lines':calculation['lines'],'base_amount':calculation.get('base_amount',calculation['total']),'discount_amount':calculation.get('discount_amount',0),'discount_rule':calculation.get('discount_rule'),'total':calculation['total']},separators=(',',':'))
    else: party_size=_int_or_zero(values.get('party_size')) or None; provisional_total=None; snapshot_json='{}'
    created=enquiry_id is None
    with (nullcontext(locked_connection) if locked_connection is not None else database.connect()) as c:
        if locked_connection is None:
            lock_inventory(c, company_id)
        if element_id and values.get('arrival_date') and values.get('departure_date'):
            from .webv1_reservation_core import migrated_inventory_conflict
            if migrated_inventory_conflict(c, company_id, element_id, values['arrival_date'], values['departure_date'], exclude_enquiry_id=enquiry_id):
                raise ValueError('This Element is allocated to a central reservation.')
            if calculation is not None:
                token = str(context['token']) if 'token' in context.keys() else ''
                final = availability_state(database, company_id, element_id,
                    values['arrival_date'], values['departure_date'], session_token=token,
                    exclude_enquiry_id=enquiry_id)
                if not final.get('available'):
                    raise ValueError(str(final.get('reason') or 'That Element is no longer available.'))
        if created: enquiry_id=int(insert_sql(c, 'INSERT INTO enquiries(company_id,customer_id,status,source,arrival_date,departure_date,party_size,notes,created_at,updated_at) VALUES (:q134_0,:q134_1,:q134_2,:q134_3,:q134_4,:q134_5,:q134_6,:q134_7,:q134_8,:q134_9)',(company_id,customer_id,'new',values.get('source',''),values.get('arrival_date') or None,values.get('departure_date') or None,party_size,values.get('notes',''),now,now)).lastrowid)
        else: execute_sql(c, 'UPDATE enquiries SET source=:q121_0,arrival_date=:q121_1,departure_date=:q121_2,party_size=:q121_3,notes=:q121_4,updated_at=:q121_5 WHERE id=:q121_6 AND company_id=:q121_7',(values.get('source',''),values.get('arrival_date') or None,values.get('departure_date') or None,party_size,values.get('notes',''),now,enquiry_id,company_id))
        for table in ('enquiry_people','enquiry_addons','enquiry_addon_days','enquiry_addon_people','enquiry_addon_person_days','enquiry_selected_addons'): execute_sql(c, f'DELETE FROM {table} WHERE enquiry_id=:q151_0 AND company_id=:q151_1',(enquiry_id,company_id))
        if selected_type: execute_sql(c, 'INSERT INTO enquiry_requests(enquiry_id,company_id,element_type,element_id,provisional_total,pricing_snapshot_json,updated_at) VALUES (:q122_0,:q122_1,:q122_2,:q122_3,:q122_4,:q122_5,:q122_6) ON CONFLICT(enquiry_id) DO UPDATE SET element_type=excluded.element_type,element_id=excluded.element_id,provisional_total=excluded.provisional_total,pricing_snapshot_json=excluded.pricing_snapshot_json,updated_at=excluded.updated_at',(enquiry_id,company_id,selected_type,element_id,provisional_total,snapshot_json,now))
        else: execute_sql(c, 'DELETE FROM enquiry_requests WHERE enquiry_id=:q123_0 AND company_id=:q123_1',(enquiry_id,company_id))
        if calculation:
            for pid,qty in calculation['people_counts'].items():
                if qty:execute_sql(c, 'INSERT INTO enquiry_people(enquiry_id,company_id,person_type_id,quantity) VALUES (:q135_0,:q135_1,:q135_2,:q135_3)',(enquiry_id,company_id,pid,qty))
            for order,aid in enumerate(calculation['selected_addons'],1): execute_sql(c, 'INSERT INTO enquiry_selected_addons(enquiry_id,company_id,addon_id,sort_order) VALUES (:q129_0,:q129_1,:q129_2,:q129_3)',(enquiry_id,company_id,aid,order))
            for aid,qty in calculation['addon_counts'].items():
                if qty:execute_sql(c, 'INSERT INTO enquiry_addons(enquiry_id,company_id,addon_id,quantity) VALUES (:q136_0,:q136_1,:q136_2,:q136_3)',(enquiry_id,company_id,aid,qty))
            for aid,daily in calculation['addon_days'].items():
                for d,qty in daily.items():
                    if qty:execute_sql(c, 'INSERT INTO enquiry_addon_days(enquiry_id,company_id,addon_id,service_date,quantity) VALUES (:q140_0,:q140_1,:q140_2,:q140_3,:q140_4)',(enquiry_id,company_id,aid,d,qty))
            for aid,pp in calculation['addon_people'].items():
                for pid,qty in pp.items():
                    if qty:execute_sql(c, 'INSERT INTO enquiry_addon_people(enquiry_id,company_id,addon_id,person_type_id,quantity) VALUES (:q141_0,:q141_1,:q141_2,:q141_3,:q141_4)',(enquiry_id,company_id,aid,pid,qty))
            for aid,bydate in calculation['addon_person_days'].items():
                for d,pp in bydate.items():
                    for pid,qty in pp.items():
                        if qty:execute_sql(c, 'INSERT INTO enquiry_addon_person_days(enquiry_id,company_id,addon_id,person_type_id,service_date,quantity) VALUES (:q147_0,:q147_1,:q147_2,:q147_3,:q147_4,:q147_5)',(enquiry_id,company_id,aid,pid,d,qty))
        # Commit enquiry-wide and authoritative per-Element requirements together.
        # A failure in either representation must roll back the entire save.
        if selected_type and element_id and calculation:
            existing=execute_sql(c, 'SELECT id FROM enquiry_elements WHERE enquiry_id=:q137_0 AND company_id=:q137_1 ORDER BY sort_order,id LIMIT 1',(enquiry_id,company_id)).fetchone()
            if existing is None:
                eeid=int(insert_sql(c, 'INSERT INTO enquiry_elements(enquiry_id,company_id,element_type,element_id,arrival_date,departure_date,lead_name,party_size,provisional_total,pricing_snapshot_json,sort_order,created_at,updated_at) VALUES (:q142_0,:q142_1,:q142_2,:q142_3,:q142_4,:q142_5,:q142_6,:q142_7,:q142_8,:q142_9,:q142_10,:q142_11,:q142_12)',(enquiry_id,company_id,selected_type,element_id,values.get('arrival_date') or '',values.get('departure_date') or '','',party_size,provisional_total,snapshot_json,1,now,now)).lastrowid)
            else:
                eeid=int(existing['id']);execute_sql(c, 'UPDATE enquiry_elements SET element_type=:q130_0,element_id=:q130_1,arrival_date=:q130_2,departure_date=:q130_3,party_size=:q130_4,provisional_total=:q130_5,pricing_snapshot_json=:q130_6,updated_at=:q130_7 WHERE id=:q130_8 AND company_id=:q130_9',(selected_type,element_id,values.get('arrival_date') or '',values.get('departure_date') or '',party_size,provisional_total,snapshot_json,now,eeid,company_id))
            for table in ('enquiry_people','enquiry_addons','enquiry_addon_days','enquiry_addon_people','enquiry_addon_person_days','enquiry_selected_addons'):
                cols={str(r['name']) for r in column_rows(c, table)}
                if 'enquiry_element_id' in cols:execute_sql(c, f'UPDATE {table} SET enquiry_element_id=:q153_0 WHERE enquiry_id=:q153_1 AND company_id=:q153_2 AND enquiry_element_id IS NULL',(eeid,enquiry_id,company_id))
            # Keep the authoritative per-element requirement tables in sync.
            # The legacy enquiry-wide rows remain compatibility data only.
            write_element_requirements(c, company_id, eeid, calculation)
        from .webv1_operational_reservations import save_enquiry
        save_enquiry(c, company_id, enquiry_id)
        if created:
            audit(database, context, company_id, 'ENQUIRY_CREATED', 'enquiry', enquiry_id,
                  after={'customer_id': customer_id, 'element_type': selected_type,
                         'element_id': element_id, 'provisional_total': provisional_total}, connection=c)
        else:
            before_data = values.get('__audit_before') if isinstance(values.get('__audit_before'), dict) else None
            details = {}
            for table, field, label in (
                ('enquiry_element_people', 'person_type_id', 'people'),
                ('enquiry_element_addons', 'addon_id', 'addons'),
            ):
                result = execute_sql(c, f'SELECT {field},quantity FROM {table} '
                    'WHERE enquiry_element_id=(SELECT id FROM enquiry_elements '
                    'WHERE enquiry_id=:enquiry_id AND company_id=:company_id ORDER BY sort_order,id LIMIT 1) '
                    'AND company_id=:tenant', (enquiry_id, company_id, company_id)).fetchall()
                details[label] = {str(row[field]): int(row['quantity']) for row in result}
            after_data = dict(details, customer_id=customer_id, element_type=selected_type,
                element_id=element_id, arrival_date=values.get('arrival_date') or None,
                departure_date=values.get('departure_date') or None, party_size=party_size,
                provisional_total=provisional_total)
            audit(database, context, company_id, 'ENQUIRY_UPDATED', 'enquiry', enquiry_id,
                  before=before_data, after=after_data, connection=c)
    return int(enquiry_id)


def register_enquiry_builder_routes(app)->None:
    database=app.state.database
    @app.get('/operations/customers/{customer_id}/enquiries/new',response_class=HTMLResponse)
    def new(customer_id:int,request:Request):
        context=context_for(database,request); cid=working_company(context); customer=_customer(database,cid,customer_id)
        if customer is None:return HTMLResponse(layout('Customer not found','<div class="error">Customer not found.</div>',context),404)
        return _form_page(database,context,customer,{})
    @app.post('/operations/customers/{customer_id}/enquiries/new',response_class=HTMLResponse)
    async def create(customer_id:int,request:Request):
        context=context_for(database,request); cid=working_company(context); customer=_customer(database,cid,customer_id)
        if customer is None:return HTMLResponse(layout('Customer not found','<div class="error">Customer not found.</div>',context),404)
        data=await form_data(request); require_csrf(context,data); values=dict(data); basic=_basic_values(data); _,_,date_error=_validate_dates(basic)
        if date_error:return HTMLResponse(_form_page(database,context,customer,values,errors={'arrival_date','departure_date'},message=date_error),400)
        if basic['party_size']:
            try:
                if int(basic['party_size'])<1:raise ValueError
            except ValueError:return HTMLResponse(_form_page(database,context,customer,values,errors={'party_size'},message='Party size must be a whole number of at least 1.'),400)
        if basic['element_type'] and one(database,'SELECT id FROM setup_element_types WHERE company_id=:q132_0 AND active=1 AND lower(name) = lower(:q132_1)',(cid,basic['element_type'])) is None:return HTMLResponse(_form_page(database,context,customer,values,message='Choose a valid Element Type.'),400)
        calculation=None; action=data.get('action','save')
        if action=='calculate' or _int_or_zero(basic['element_id']):
            calculation,calc_errors,calc_message=_calculate(database,cid,values)
            if calc_message:return HTMLResponse(_form_page(database,context,customer,values,errors=calc_errors,message=calc_message),400 if action=='save' or _int_or_zero(basic['element_id']) else 200)
        if action=='calculate':return HTMLResponse(_form_page(database,context,customer,values,result=calculation),200)
        try:
            eid=_save(database,context,cid,customer_id,basic|values,calculation)
        except ValueError as exc:
            return HTMLResponse(_form_page(database,context,customer,values,message=str(exc)),409)
        return RedirectResponse(f'{enquiry_path(database,cid,eid)}?saved=1',303)
    @app.get('/operations/enquiries/{enquiry_id}/edit',response_class=HTMLResponse)
    def edit(enquiry_id:int,request:Request):
        context=context_for(database,request); cid=working_company(context); enquiry=_enquiry(database,cid,enquiry_id)
        if enquiry is None:return HTMLResponse(layout('Enquiry not found','<div class="error">Enquiry not found.</div>',context),404)
        if str(enquiry['status'] or '').lower() == 'converted':
            booking=one(database,'SELECT id,reference FROM bookings WHERE company_id=:q125_0 AND enquiry_id=:q125_1 ORDER BY id DESC LIMIT 1',(cid,enquiry_id))
            destination=f'{booking_path(database,working_company(context),int(booking["id"]))}' if booking is not None else f'{enquiry_path(database,working_company(context),enquiry_id)}'
            return RedirectResponse(destination,303)
        destination = enquiry_path(database,cid,enquiry_id)
        if destination.startswith('/operations/reservations/'):
            return RedirectResponse(destination+'/edit',303)
        return _form_page(database,context,_customer(database,cid,int(enquiry['customer_id'])),_saved_values(database,cid,enquiry),enquiry_id=enquiry_id)
    @app.post('/operations/enquiries/{enquiry_id}/edit',response_class=HTMLResponse)
    async def update(enquiry_id:int,request:Request):
        context=context_for(database,request); cid=working_company(context); enquiry=_enquiry(database,cid,enquiry_id)
        if enquiry is None:return HTMLResponse(layout('Enquiry not found','<div class="error">Enquiry not found.</div>',context),404)
        if str(enquiry['status'] or '').lower() == 'converted':
            booking=one(database,'SELECT id,reference FROM bookings WHERE company_id=:q126_0 AND enquiry_id=:q126_1 ORDER BY id DESC LIMIT 1',(cid,enquiry_id))
            destination=f'{booking_path(database,working_company(context),int(booking["id"]))}' if booking is not None else f'{enquiry_path(database,working_company(context),enquiry_id)}'
            return RedirectResponse(destination,303)
        element_count=int(one(database,'SELECT COUNT(*) AS n FROM enquiry_elements WHERE enquiry_id=:q133_0 AND company_id=:q133_1',(enquiry_id,cid))['n'])
        if element_count > 1:
            # Multi-Element writes require an explicitly selected allocation and
            # the review token supplied by the shared reservation editor.
            return HTMLResponse('Choose an Element through the reservation editor before saving. DBS has not changed anything.',409)
        customer=_customer(database,cid,int(enquiry['customer_id'])); data=await form_data(request); require_csrf(context,data); values=dict(data); basic=_basic_values(data); _,_,date_error=_validate_dates(basic)
        if date_error:return HTMLResponse(_form_page(database,context,customer,values,enquiry_id=enquiry_id,errors={'arrival_date','departure_date'},message=date_error),400)
        calculation=None; action=data.get('action','save')
        if action=='calculate' or _int_or_zero(basic['element_id']):
            calculation,calc_errors,calc_message=_calculate(database,cid,values)
            if calc_message:return HTMLResponse(_form_page(database,context,customer,values,enquiry_id=enquiry_id,errors=calc_errors,message=calc_message),400)
        if action=='calculate':return HTMLResponse(_form_page(database,context,customer,values,enquiry_id=enquiry_id,result=calculation),200)
        # Never surrender the existing Enquiry hold just because Edit was opened.
        # Before committing a changed Element/date combination, prove the proposed
        # replacement is available while excluding this Enquiry's own current hold.
        if calculation and _int_or_zero(basic['element_id']):
            state=availability_state(database,cid,_int_or_zero(basic['element_id']),basic['arrival_date'],basic['departure_date'],exclude_enquiry_id=enquiry_id)
            if not state.get('available'):
                msg='Changes not saved. Your existing held space is unchanged. '+str(state.get('reason') or 'The proposed Element or dates are not available.')
                return HTMLResponse(_form_page(database,context,customer,values,enquiry_id=enquiry_id,message=msg),409)
        before_element=one(database,'SELECT element_type,element_id,arrival_date,departure_date,party_size,provisional_total FROM enquiry_elements WHERE enquiry_id=:q118_0 AND company_id=:q118_1 ORDER BY sort_order,id LIMIT 1',(enquiry_id,cid))
        before_people=rows(database,'SELECT person_type_id,quantity FROM enquiry_element_people WHERE enquiry_element_id=(SELECT id FROM enquiry_elements WHERE enquiry_id=:q119_0 AND company_id=:q119_1 ORDER BY sort_order,id LIMIT 1) AND company_id=:q119_2 ORDER BY person_type_id',(enquiry_id,cid,cid))
        before_addons=rows(database,'SELECT addon_id,quantity FROM enquiry_element_addons WHERE enquiry_element_id=(SELECT id FROM enquiry_elements WHERE enquiry_id=:q120_0 AND company_id=:q120_1 ORDER BY sort_order,id LIMIT 1) AND company_id=:q120_2 ORDER BY addon_id',(enquiry_id,cid,cid))
        audit_before=None
        if before_element is not None:
            audit_before={'element_type':str(before_element['element_type'] or ''),'element_id':before_element['element_id'],'arrival_date':before_element['arrival_date'],'departure_date':before_element['departure_date'],'party_size':before_element['party_size'],'people':{int(x['person_type_id']):int(x['quantity']) for x in before_people},'addons':{int(x['addon_id']):int(x['quantity']) for x in before_addons},'provisional_total':before_element['provisional_total']}
        save_values=basic|values
        if audit_before is not None: save_values['__audit_before']=audit_before
        # Serialize the final inventory check and amendment commit. A competing
        # SQLite writer cannot allocate the same Element between these operations.
        with database.connect() as locked:
            lock_inventory(locked, cid)
            current = execute_sql(locked, 'SELECT status FROM enquiries WHERE company_id=:tenant AND id=:enquiry', (cid, enquiry_id)).fetchone()
            if current is None or str(current['status']) == 'converted':
                return RedirectResponse(f'{enquiry_path(database,working_company(context),enquiry_id)}', 303)
            if calculation and _int_or_zero(basic['element_id']):
                final_state=availability_state(database,cid,_int_or_zero(basic['element_id']),basic['arrival_date'],basic['departure_date'],exclude_enquiry_id=enquiry_id)
                if not final_state.get('available'):
                    msg='Changes not saved. Your existing held space is unchanged. '+str(final_state.get('reason') or 'The proposed Element or dates are not available.')
                    return HTMLResponse(_form_page(database,context,customer,values,enquiry_id=enquiry_id,message=msg),409)
            count = execute_sql(locked,'SELECT COUNT(*) n FROM enquiry_elements WHERE company_id=:tenant AND enquiry_id=:enquiry',(cid,enquiry_id)).fetchone()['n']
            if int(count) > 1:
                return HTMLResponse('Choose an Element through the reservation editor before saving.',409)
            _save(database,context,cid,int(enquiry['customer_id']),save_values,calculation,enquiry_id=enquiry_id,locked_connection=locked)
        return RedirectResponse(f'{enquiry_path(database,working_company(context),enquiry_id)}?saved=1',303)
    @app.get('/operations/enquiries/{enquiry_id}/build',response_class=HTMLResponse)
    def old(enquiry_id:int,request:Request,element_type:str='',element:str=''):
        context=context_for(database,request); cid=working_company(context)
        if _enquiry(database,cid,enquiry_id) is None:return HTMLResponse(layout('Enquiry not found','<div class="error">Enquiry not found.</div>',context),404)
        return RedirectResponse(f'{enquiry_path(database,working_company(context),enquiry_id)}/edit',303)


def write_element_requirements(c, company_id, eeid, calculation):
    """Shared authoritative requirements writer; caller owns the inventory transaction."""
    for table in ('enquiry_element_people','enquiry_element_addons','enquiry_element_addon_days','enquiry_element_addon_people','enquiry_element_addon_person_days','enquiry_element_selected_addons'):
        execute_sql(c, f'DELETE FROM {table} WHERE enquiry_element_id=:element AND company_id=:tenant', (eeid, company_id))
    for pid,qty in calculation['people_counts'].items():
        if qty:execute_sql(c, 'INSERT INTO enquiry_element_people(enquiry_element_id,company_id,person_type_id,quantity) VALUES (:q138_0,:q138_1,:q138_2,:q138_3)',(eeid,company_id,pid,qty))
    for order,aid in enumerate(calculation['selected_addons'],1):
        execute_sql(c, 'INSERT INTO enquiry_element_selected_addons(enquiry_element_id,company_id,addon_id,sort_order) VALUES (:q131_0,:q131_1,:q131_2,:q131_3)',(eeid,company_id,aid,order))
    for aid,qty in calculation['addon_counts'].items():
        if qty:execute_sql(c, 'INSERT INTO enquiry_element_addons(enquiry_element_id,company_id,addon_id,quantity) VALUES (:q139_0,:q139_1,:q139_2,:q139_3)',(eeid,company_id,aid,qty))
    for aid,daily in calculation['addon_days'].items():
        for d,qty in daily.items():
            if qty:execute_sql(c, 'INSERT INTO enquiry_element_addon_days(enquiry_element_id,company_id,addon_id,service_date,quantity) VALUES (:q143_0,:q143_1,:q143_2,:q143_3,:q143_4)',(eeid,company_id,aid,d,qty))
    for aid,pp in calculation['addon_people'].items():
        for pid,qty in pp.items():
            if qty:execute_sql(c, 'INSERT INTO enquiry_element_addon_people(enquiry_element_id,company_id,addon_id,person_type_id,quantity) VALUES (:q144_0,:q144_1,:q144_2,:q144_3,:q144_4)',(eeid,company_id,aid,pid,qty))
    for aid,bydate in calculation['addon_person_days'].items():
        for d,pp in bydate.items():
            for pid,qty in pp.items():
                if qty:execute_sql(c, 'INSERT INTO enquiry_element_addon_person_days(enquiry_element_id,company_id,addon_id,person_type_id,service_date,quantity) VALUES (:q148_0,:q148_1,:q148_2,:q148_3,:q148_4,:q148_5)',(eeid,company_id,aid,pid,d,qty))
