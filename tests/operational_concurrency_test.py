"""Real HTTP journey, concurrent writers and audit-failure rollback on either backend."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from html.parser import HTMLParser
import json
import os
import socket
import subprocess
import sys
import time
from urllib.request import urlopen
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from operational_backend import create_app
from fastapi.testclient import TestClient
from online.app import COOKIE_NAME
from online.database import iso_now
from online.sql import execute_sql, insert_sql
from online.webv1 import register_web_v1
from online.webv1_booking_amendments import amendment_quote
from online.webv1_status_availability import availability_state


class OperationalJourneyTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.app = create_app(Path(self.temp.name) / 'operational.sqlite', seed_demo=True)
        register_web_v1(self.app)
        self.db = self.app.state.database
        self.clients = [TestClient(self.app, raise_server_exceptions=False) for _ in range(2)]
        self.contexts = []
        for client in self.clients:
            self.assertEqual(client.post('/login', data={'email': 'operator@forestview.test',
                'password': 'Operator013!'}, follow_redirects=False).status_code, 303)
            self.contexts.append(self.db.session_context(client.cookies.get(COOKIE_NAME)))
        self.cid = int(self.contexts[0]['company_id'])
        with self.db.connect() as c:
            execute_sql(c, "INSERT INTO setup_element_types(company_id,name) VALUES (:tenant,'Camping')", (self.cid,))
            execute_sql(c, 'INSERT INTO setup_years(company_id,year) VALUES (:tenant,2038)', (self.cid,))
            self.season = int(insert_sql(c, "INSERT INTO setup_seasons(company_id,year,name,start_date,end_date) "
                "VALUES (:tenant,2038,'Season','2038-01-01','2038-12-31')", (self.cid,)).lastrowid)
            self.person = int(insert_sql(c, "INSERT INTO setup_person_types(company_id,name,short_name) "
                "VALUES (:tenant,'Adult','A')", (self.cid,)).lastrowid)
            self.customer = int(insert_sql(c,
                'INSERT INTO customer_records(company_id,first_name,last_name,email,mobile_phone,created_at,updated_at) '
                "VALUES (:tenant,'Race','Customer','race@example.test','0612345678',:created,:updated)",
                (self.cid, iso_now(), iso_now())).lastrowid)
            self.cash = int(execute_sql(c, "SELECT id FROM payment_method_definitions WHERE company_id=:tenant AND name='Cash'",
                                       (self.cid,)).fetchone()['id'])
        self.element = self.new_element('Pitch A')
        print('Operational journey backend:', self.db.dialect_name)

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.temp.cleanup()

    def new_element(self, name):
        with self.db.connect() as c:
            eid = int(insert_sql(c, "INSERT INTO setup_elements(company_id,name,element_type,pricing_method) "
                "VALUES (:tenant,:name,'Camping','Per night')", (self.cid, name)).lastrowid)
            execute_sql(c, 'INSERT INTO setup_element_rates(company_id,year,element_id,season_id,rate) '
                'VALUES (:tenant,2038,:element,:season,100)', (self.cid, eid, self.season))
            execute_sql(c, 'INSERT INTO setup_occupancy(company_id,year,element_id,max_total) '
                'VALUES (:tenant,2038,:element,2)', (self.cid, eid))
            execute_sql(c, 'INSERT INTO setup_person_limits(company_id,year,element_id,person_type_id,max_count,min_count) '
                'VALUES (:tenant,2038,:element,:person,2,0)', (self.cid, eid, self.person))
            execute_sql(c, 'INSERT INTO setup_person_prices(company_id,year,element_id,person_type_id,rate) '
                'VALUES (:tenant,2038,:element,:person,0)', (self.cid, eid, self.person))
        return eid

    def csrf(self, index=0):
        return self.contexts[index]['csrf_token']

    def scalar(self, sql, params=()):
        with self.db.connect() as c:
            return execute_sql(c, sql, params).fetchone()[0]

    def test_bulk_requirements_preserve_overrides_and_years(self):
        from online.webv1_booking_requirements_refinements import _addon_caps, _addon_max_anywhere
        from online.webv1_booking_requirements import _relevant_addon_ids_for_type
        from online.setup015_calculator import _addon_rule
        second = self.new_element('Override pitch')
        with self.db.connect() as c:
            addon = int(insert_sql(c,"INSERT INTO setup_addons(company_id,name,pricing_method,ask_before_availability) VALUES (:tenant,'Must have','Fixed once',1)",(self.cid,)).lastrowid)
            execute_sql(c,"INSERT INTO setup_type_addons(company_id,year,element_type,addon_id,allowed,min_qty,max_qty,rate) VALUES (:tenant,2038,'Camping',:addon,1,0,5,0)",(self.cid,addon))
            execute_sql(c,"INSERT INTO setup_element_addons(company_id,year,element_id,addon_id,state,min_qty,max_qty,rate) VALUES (:tenant,2038,:element,:addon,'N',0,0,0)",(self.cid,self.element,addon))
        for year in (2038,2039):
            live = set()
            with self.db.connect() as c:
                elements = execute_sql(c,'SELECT * FROM setup_elements WHERE company_id=:tenant AND active=1',(self.cid,)).fetchall()
            for element in elements:
                if _addon_rule(self.db,self.cid,year,element,addon)['allowed']: live.add(addon)
            self.assertEqual(_relevant_addon_ids_for_type(self.db,self.cid,'Camping',year),live)
        self.assertEqual(_addon_caps(self.db,self.cid)[addon],_addon_max_anywhere(self.db,self.cid,addon))
        with self.db.connect() as c:
            execute_sql(c,"INSERT INTO setup_element_addons(company_id,year,element_id,addon_id,state,min_qty,max_qty,rate) VALUES (:tenant,2038,:element,:addon,'Y',0,7,0)",(self.cid,second,addon))
        self.assertEqual(_addon_caps(self.db,self.cid)[addon],7)
        self.assertEqual(_addon_caps(self.db,self.cid)[addon],_addon_max_anywhere(self.db,self.cid,addon))

    def test_empty_master_calendar_requires_party_before_selection(self):
        page = self.clients[0].get('/availability/calendar-v2?start=2038-06-01')
        self.assertEqual(page.status_code,200)
        self.assertIn('const needsRequirements=true',page.text)
        self.assertIn('data-needs-requirements="1"',page.text)
        self.assertIn("if(calendar.dataset.needsRequirements==='1')return;",page.text)
        self.assertIn('data-type="Camping"',page.text)
        form = self.clients[0].get('/availability/start?element_type=Camping')
        self.assertIn('value="Camping" selected',form.text)
        invalid = self.clients[0].post('/availability/requirements',data={
            'csrf':self.csrf(),'lead_name':'','element_type':'Camping',
            'arrival':'2038-06-01','departure':'2038-06-03',f'person_{self.person}':'1'})
        self.assertEqual(invalid.status_code,400)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds'),0)
        self.prepare(lead='Calendar Guest')
        ready = self.clients[0].get('/availability/calendar-v2?element_type=Camping&arrival=2038-06-01&departure=2038-06-03')
        self.assertIn('const needsRequirements=false',ready.text)
        self.assertEqual(self.hold().status_code,200)
        add = self.clients[0].get('/availability/start')
        self.assertIn('value="Calendar Guest"',add.text)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds'),1)
        other = self.clients[1].get('/availability/calendar-v2?start=2038-06-01')
        self.assertIn('const needsRequirements=true',other.text)

    def prepare(self, index=0, lead='Customer'):
        response = self.clients[index].post('/availability/requirements', data={
            'csrf': self.csrf(index), 'lead_name': lead, 'element_type': 'Camping',
            'arrival': '2038-06-01', 'departure': '2038-06-03', f'person_{self.person}': '1'},
            follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)

    def hold(self, index=0, element=None):
        return self.clients[index].post('/availability/hold', data={'csrf': self.csrf(index),
            'element_id': element or self.element, 'arrival_date': '2038-06-01',
            'departure_date': '2038-06-03'})

    def basket_payload(self, hold_id, index=0):
        return {'csrf': self.csrf(index), 'hold_id': hold_id, 'existing_customer_id': self.customer,
                'first_name': 'Race', 'last_name': 'Customer', 'email': 'race@example.test',
                'mobile_phone': '0612345678', 'notes': 'HTTP acceptance journey'}

    def enquiry(self):
        self.prepare()
        held = self.hold()
        self.assertEqual(held.status_code, 200, held.text)
        response = self.clients[0].post('/availability/basket/customer',
            data=self.basket_payload(held.json()['hold']['id']), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertRegex(response.headers['location'], r'/operations/reservations/\d+')
        rid = int(re.search(r'/reservations/(\d+)', response.headers['location']).group(1))
        return int(self.scalar('SELECT enquiry_id FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)))

    def payment_payload(self):
        return {'csrf': self.csrf(), 'amount': '200', 'payment_date': '2038-05-01',
                'payment_method_id': self.cash, 'reference': 'Cash received'}

    def book(self, enquiry_id):
        response = self.clients[0].post(f'/operations/enquiries/{enquiry_id}/confirm-payment',
            data=self.payment_payload(), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertRegex(response.headers['location'], r'/operations/reservations/\d+')
        rid = int(re.search(r'/reservations/(\d+)', response.headers['location']).group(1))
        return int(self.scalar('SELECT booking_id FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)))

    def editor_payload(self, rid, allocation=None, *, element=None, action='save', arrival='2038-06-01', departure='2038-06-03'):
        from html import unescape
        url = f'/operations/reservations/{rid}/edit'
        query = f'?details=1&allocation_id={allocation}' if allocation else f'?details=1&add=1&chosen_element={element or self.element}&arrival={arrival}&departure={departure}'
        response = self.clients[0].get(url+query)
        self.assertEqual(response.status_code,200,response.text)
        token = re.search(r'name="version" value="([^\"]+)"',response.text).group(1)
        return {'csrf':self.csrf(),'version':unescape(token),'allocation_id':str(allocation or ''),
            'element_type':'Camping','element_id':str(element or self.element),
            'arrival_date':arrival,'departure_date':departure,f'person_{self.person}':'1','action':action}

    def test_shared_multi_element_editor_before_and_after_confirmation(self):
        enquiry = self.enquiry()
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(self.cid,enquiry)))
        url = f'/operations/reservations/{rid}/edit'
        second = self.new_element('Second pitch')
        third = self.new_element('Replacement pitch')
        response = self.clients[0].post(url,data=self.editor_payload(rid,element=second),follow_redirects=False)
        self.assertEqual(response.status_code,303,response.text)
        with self.db.connect() as c:
            items = [dict(r) for r in execute_sql(c,'SELECT * FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:id ORDER BY id',(self.cid,rid)).fetchall()]
        self.assertEqual(len(items),2)
        original, added = items
        page = self.clients[0].get(url)
        self.assertIn('Change on calendar',page.text)
        self.assertNotIn('will not open',page.text)
        legacy = self.clients[0].get(f'/operations/enquiries/{enquiry}/edit')
        self.assertIn('Add New Element',legacy.text)
        payload = self.editor_payload(rid,added['id'],element=third)
        payload.update(departure_date='2038-06-04', **{f'person_{self.person}':'2'})
        preview = self.clients[0].post(url,data=dict(payload,action='calculate'))
        self.assertEqual(preview.status_code,200,preview.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),400)
        saved = self.clients[0].post(url,data=payload,follow_redirects=False)
        self.assertEqual(saved.status_code,303,saved.text)
        with self.db.connect() as c:
            unchanged = dict(execute_sql(c,'SELECT * FROM reservation_elements WHERE id=:id',(original['id'],)).fetchone())
        self.assertEqual(unchanged,original)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),500)
        stale = self.clients[0].post(url,data=payload,follow_redirects=False)
        self.assertEqual(stale.status_code,409,stale.text)
        conflict = self.editor_payload(rid,added['id'],element=self.element)
        self.assertEqual(self.clients[0].post(url,data=conflict).status_code,409)
        # Confirm with a deposit, then use the SAME editor with both allocations.
        payment = dict(self.payment_payload(),amount='500')
        converted = self.clients[0].post(f'/operations/reservations/{rid}/confirm-payment',data=payment,follow_redirects=False)
        self.assertEqual(converted.status_code,303,converted.text)
        bid = self.scalar('SELECT booking_id FROM reservations WHERE id=:id',(rid,))
        with self.db.connect() as c:
            payments = [dict(r) for r in execute_sql(c,'SELECT * FROM booking_payments WHERE booking_id=:id',(bid,)).fetchall()]
        self.assertIn('Edit / Recalculate Elements',self.clients[0].get(f'/operations/reservations/{rid}').text)
        payload = self.editor_payload(rid,added['id'],element=third)
        payload.update(departure_date='2038-06-05',manual_discount='25',manual_discount_reason='Staff special')
        changed = self.clients[0].post(url,data=payload,follow_redirects=False)
        self.assertEqual(changed.status_code,303,changed.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),575)
        with self.db.connect() as c:
            self.assertEqual([dict(r) for r in execute_sql(c,'SELECT * FROM booking_payments WHERE booking_id=:id',(bid,)).fetchall()],payments)
        from online.webv1_booking_finance import booking_financials
        self.assertEqual(booking_financials(self.db,self.cid,bid)['outstanding'],75)
        self.assertIn('Staff special',self.clients[0].get(f'/operations/reservations/{rid}').text)
        # Add and remove after confirmation; retained amendments and payments survive.
        new = self.clients[0].post(url,data=self.editor_payload(rid,element=second),follow_redirects=False)
        self.assertEqual(new.status_code,303,new.text)
        remove = self.editor_payload(rid,added['id'],action='remove')
        self.clients[0]._transport.raise_server_exceptions = True
        response = self.clients[0].post(url,data=remove,follow_redirects=False)
        self.assertEqual(response.status_code,303,response.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),400)
        self.assertGreater(self.scalar('SELECT COUNT(*) FROM booking_amendments WHERE booking_id=:id',(bid,)),0)
        with self.db.connect() as c:
            self.assertEqual([dict(r) for r in execute_sql(c,'SELECT * FROM booking_payments WHERE booking_id=:id',(bid,)).fetchall()],payments)
        # Cancellation remains terminal for GET and crafted POST alike.
        with self.db.reservation_write_transaction(self.cid) as c:
            execute_sql(c,"UPDATE bookings SET status='cancelled' WHERE company_id=:tenant AND id=:id",(self.cid,bid))
            from online.webv1_operational_reservations import save_booking
            save_booking(c,self.cid,bid)
        self.assertEqual(self.clients[0].get(url).status_code,409)
        self.assertEqual(self.clients[0].post(url,data=payload).status_code,409)

    def test_shared_editor_inventory_ownership_removal_and_audit_rollback(self):
        enquiry = self.enquiry()
        rid = self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(self.cid,enquiry))
        aid = self.scalar('SELECT id FROM reservation_elements WHERE reservation_id=:id',(rid,))
        url = f'/operations/reservations/{rid}/edit'
        remove = self.editor_payload(rid,aid,action='remove')
        self.assertEqual(self.clients[0].post(url,data=remove).status_code,409)
        spoof = self.editor_payload(rid,aid)
        spoof['allocation_id'] = '999999'
        self.assertEqual(self.clients[0].post(url,data=spoof).status_code,409)
        second = self.new_element('Rollback pitch')
        payload = self.editor_payload(rid,element=second)
        with patch('online.webv1_reservation_editor.audit',side_effect=RuntimeError('audit unavailable')):
            self.assertEqual(self.clients[0].post(url,data=payload).status_code,500)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM enquiry_elements WHERE enquiry_id=:id',(enquiry,)),1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservation_elements WHERE reservation_id=:id',(rid,)),1)
        saved = self.clients[0].post(url,data=payload,follow_redirects=False)
        self.assertEqual(saved.status_code,303,saved.text)
        aid2 = self.scalar('SELECT MAX(id) FROM reservation_elements WHERE reservation_id=:id',(rid,))
        self.clients[0]._transport.raise_server_exceptions = True
        removed = self.clients[0].post(url,data=self.editor_payload(rid,aid2,action='remove'),follow_redirects=False)
        self.assertEqual(removed.status_code,303,removed.text)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM enquiry_elements WHERE enquiry_id=:id',(enquiry,)),1)

    def test_shared_editor_addon_days_duration_discounts_and_tenant_boundaries(self):
        enquiry = self.enquiry()
        rid = self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(self.cid,enquiry))
        aid = self.scalar('SELECT id FROM reservation_elements WHERE reservation_id=:id',(rid,))
        url = f'/operations/reservations/{rid}/edit'
        with self.db.connect() as c:
            addon = int(insert_sql(c,"INSERT INTO setup_addons(company_id,name,pricing_method,active) VALUES (:tenant,'Daily electric','Per quantity per night',1)",(self.cid,)).lastrowid)
            execute_sql(c,"INSERT INTO setup_type_addons(company_id,year,element_type,addon_id,allowed,min_qty,max_qty,rate) VALUES (:tenant,2038,'Camping',:addon,1,0,2,10)",(self.cid,addon))
            execute_sql(c,"INSERT INTO setup_addon_when_options(company_id,addon_id,option_code,label,active,sort_order) VALUES (:tenant,:addon,'selected_days','Selected days',1,1)",(self.cid,addon))
            execute_sql(c,"INSERT INTO setup_duration_discounts(company_id,name,min_nights,discount_type,discount_value,scope_type,element_id,active,created_at) VALUES (:tenant,'Three nights',3,'Percentage',10,'Element',:element,1,:created)",(self.cid,self.element,iso_now()))
        payload = self.editor_payload(rid,aid)
        payload.update(departure_date='2038-06-04',**{f'addon_selected_{addon}':'1',f'addon_when_{addon}':'selected_days',f'addon_day_{addon}_2038-06-02':'1'})
        saved = self.clients[0].post(url,data=payload,follow_redirects=False)
        self.assertEqual(saved.status_code,303,saved.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),279)
        reopened = self.clients[0].get(url+f'?details=1&allocation_id={aid}')
        self.assertIn(f'name="addon_when_{addon}"',reopened.text)
        self.assertIn('"2038-06-02": "1"',reopened.text)
        # Reduce below the duration threshold: discount disappears, day survives.
        payload = self.editor_payload(rid,aid)
        payload.update(**{f'addon_selected_{addon}':'1',f'addon_when_{addon}':'selected_days',f'addon_day_{addon}_2038-06-02':'1'})
        self.assertEqual(self.clients[0].post(url,data=payload,follow_redirects=False).status_code,303)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),210)
        with TestClient(self.app) as foreign:
            self.assertEqual(foreign.post('/login',data={'email':'operator@riverside.test','password':'Operator013!'},follow_redirects=False).status_code,303)
            self.assertEqual(foreign.get(url).status_code,404)
            self.assertEqual(foreign.post(url,data=payload).status_code,404)

    def test_calendar_reservation_edit_add_duplicate_and_sibling_safeguards(self):
        enquiry = self.enquiry()
        rid = self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(self.cid,enquiry))
        aid = self.scalar('SELECT id FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:id',(self.cid,rid))
        base = f'/operations/reservations/{rid}/edit'
        entry = self.clients[0].get(base,follow_redirects=False)
        self.assertEqual(entry.status_code,303)
        self.assertEqual(entry.headers['location'],f'/availability/calendar-v2?edit_reservation={rid}')
        page = self.clients[0].get(entry.headers['location'])
        self.assertEqual(page.status_code,200,page.text)
        self.assertIn('Master Calendar',page.text)
        self.assertIn('2038-06-01',page.text)
        self.assertIn('reservation-focus',page.text)
        self.assertIn(f'edit_allocation={aid}',page.text)
        self.assertNotIn('EDIT EVERYTHING',page.text)
        # The exact reported duplicate add must be refused before showing a form
        # and again for a crafted calculate/save request with a valid review token.
        other = self.new_element('Available new pitch')
        good = self.editor_payload(rid,element=other)
        bad = dict(good,element_id=str(self.element))
        before = self.scalar('SELECT COUNT(*) FROM enquiry_elements WHERE enquiry_id=:id',(enquiry,))
        for action in ('calculate','save'):
            response = self.clients[0].post(base,data=dict(bad,action=action),follow_redirects=False)
            self.assertEqual(response.status_code,409,response.text)
            self.assertIn('already allocated',response.text)
        duplicate = self.clients[0].get(base+f'?details=1&add=1&chosen_element={self.element}&arrival=2038-06-01&departure=2038-06-03')
        self.assertEqual(duplicate.status_code,409)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM enquiry_elements WHERE enquiry_id=:id',(enquiry,)),before)
        # Adjacent allocations of one physical pitch are valid. Editing the first
        # must retain the second as blocked, despite excluding this reservation
        # from the external availability query.
        adjacent = self.editor_payload(rid,element=self.element,arrival='2038-06-03',departure='2038-06-05')
        self.assertEqual(self.clients[0].post(base,data=adjacent,follow_redirects=False).status_code,303)
        from online.webv1_reservation_service import create_enquiry
        central = self.new_element('Central inventory')
        create_enquiry(self.db,self.cid,'CENTRAL-INVENTORY',self.customer,[{'element_id':central,'arrival_date':'2038-06-01','departure_date':'2038-06-03','total_amount':200}],iso_now())
        editing = self.clients[0].get(f'/availability/calendar-v2?edit_reservation={rid}&edit_allocation={aid}')
        self.assertEqual(editing.status_code,200,editing.text)
        class Cells(HTMLParser):
            def __init__(self): super().__init__(); self.days={}
            def handle_starttag(self,tag,attrs):
                attrs=dict(attrs)
                if 'cal-cell' in attrs.get('class','') and attrs.get('data-date'):
                    self.days.setdefault(attrs['data-date'],[]).append(attrs.get('class',''))
        cells=Cells();cells.feed(editing.text)
        self.assertTrue(any('date-pick' in c for c in cells.days['2038-06-01']))
        self.assertTrue(any('unavailable' in c for c in cells.days['2038-06-03']))
        attempted = self.editor_payload(rid,aid)
        attempted['departure_date']='2038-06-04'
        self.assertEqual(self.clients[0].post(base,data=attempted).status_code,409)
        # Selecting another pitch on the calendar pre-fills the full requirements
        # form; GET does not allocate it or change the original reservation.
        form = self.clients[0].get(base+f'?details=1&allocation_id={aid}&chosen_element={other}&arrival=2038-06-06&departure=2038-06-08')
        self.assertEqual(form.status_code,200,form.text)
        self.assertIn('value="2038-06-06"',form.text)
        self.assertNotIn('Current held enquiry',form.text)
        self.assertNotIn('EDIT EVERYTHING',form.text)
        self.assertEqual(self.scalar('SELECT element_id FROM reservation_elements WHERE id=:id',(aid,)),self.element)
        with TestClient(self.app) as foreign:
            foreign.post('/login',data={'email':'operator@riverside.test','password':'Operator013!'})
            self.assertEqual(foreign.get(entry.headers['location']).status_code,404)

    def test_review_day_end_dates_roundtrip_without_shortening_the_allocation(self):
        enquiry = self.enquiry()
        rid = self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(self.cid,enquiry))
        aid = self.scalar('SELECT id FROM reservation_elements WHERE reservation_id=:id',(rid,))
        url = f'/operations/reservations/{rid}/edit'
        with self.db.connect() as c:
            execute_sql(c,"UPDATE setup_elements SET pricing_method='Per day' WHERE company_id=:tenant AND id=:id",(self.cid,self.element))
        form = self.clients[0].get(url+f'?details=1&allocation_id={aid}&chosen_element={self.element}&arrival=2038-06-14&departure=2038-06-18')
        self.assertEqual(form.status_code,200,form.text)
        self.assertIn('End date (last day)',form.text)
        self.assertIn('name="display_departure_date" value="2038-06-17"',form.text)
        self.assertIn('name="departure_date" value="2038-06-18"',form.text)
        payload = self.editor_payload(rid,aid)
        payload.update(arrival_date='2038-06-14',departure_date='2099-01-01',display_departure_date='2038-06-17')
        preview = self.clients[0].post(url,data=dict(payload,action='calculate'))
        self.assertEqual(preview.status_code,200,preview.text)
        self.assertIn('name="display_departure_date" value="2038-06-17"',preview.text)
        self.assertEqual(self.scalar('SELECT departure_date FROM reservation_elements WHERE id=:id',(aid,)),'2038-06-03')
        saved = self.clients[0].post(url,data=payload,follow_redirects=False)
        self.assertEqual(saved.status_code,303,saved.text)
        self.assertEqual(self.scalar('SELECT departure_date FROM reservation_elements WHERE id=:id',(aid,)),'2038-06-18')
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),400)
        reopened = self.clients[0].get(url+f'?details=1&allocation_id={aid}')
        self.assertIn('name="display_departure_date" value="2038-06-17"',reopened.text)
        # A single day remains valid when arrival and displayed end are equal.
        payload = self.editor_payload(rid,aid)
        payload.update(arrival_date='2038-06-14',display_departure_date='2038-06-14')
        saved = self.clients[0].post(url,data=payload,follow_redirects=False)
        self.assertEqual(saved.status_code,303,saved.text)
        self.assertEqual(self.scalar('SELECT departure_date FROM reservation_elements WHERE id=:id',(aid,)),'2038-06-15')
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),100)
        # Night-priced checkout remains the following day and saves unchanged.
        with self.db.connect() as c:
            execute_sql(c,"UPDATE setup_elements SET pricing_method='Per night' WHERE company_id=:tenant AND id=:id",(self.cid,self.element))
        payload = self.editor_payload(rid,aid)
        payload.update(arrival_date='2038-06-14',display_departure_date='2038-06-18')
        self.assertEqual(self.clients[0].post(url,data=payload,follow_redirects=False).status_code,303)
        self.assertEqual(self.scalar('SELECT departure_date FROM reservation_elements WHERE id=:id',(aid,)),'2038-06-18')
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),400)

    def test_return_summary_actions_and_mixed_day_night_dates_and_history(self):
        enquiry = self.enquiry()
        rid = self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(self.cid,enquiry))
        first = self.scalar('SELECT id FROM reservation_elements WHERE reservation_id=:id',(rid,))
        url = f'/operations/reservations/{rid}/edit'
        pitch = self.editor_payload(rid,first)
        pitch.update(arrival_date='2038-01-14',departure_date='2038-01-18')
        self.assertEqual(self.clients[0].post(url,data=pitch,follow_redirects=False).status_code,303)
        peg = self.new_element('Peg B')
        with self.db.connect() as c:
            execute_sql(c,"UPDATE setup_elements SET element_type='Camping',pricing_method='Per day' WHERE company_id=:tenant AND id=:id",(self.cid,peg))
            execute_sql(c,'UPDATE setup_element_rates SET rate=10 WHERE company_id=:tenant AND element_id=:id',(self.cid,peg))
        payload = self.editor_payload(rid,element=peg,arrival='2038-01-14',departure='2038-01-21')
        self.assertEqual(self.clients[0].post(url,data=payload,follow_redirects=False).status_code,303)
        aid = self.scalar('SELECT id FROM reservation_elements WHERE reservation_id=:id AND element_id=:element',(rid,peg))
        payload = self.editor_payload(rid,aid,element=peg)
        payload.update(arrival_date='2038-01-14',display_departure_date='2038-01-17')
        self.assertEqual(self.clients[0].post(url,data=payload,follow_redirects=False).status_code,303)
        for path in (f'/availability/calendar-v2?edit_reservation={rid}',url+f'?details=1&allocation_id={aid}'):
            page=self.clients[0].get(path)
            self.assertEqual(page.status_code,200,page.text)
            self.assertIn(f'href="/operations/reservations/{rid}">Return to Enquiry</a>',page.text)
        summary=self.clients[0].get(f'/operations/reservations/{rid}')
        self.assertEqual(summary.status_code,200,summary.text)
        fish = summary.text.split('<h3>Peg B</h3>',1)[1].split('Element total:',1)[0]
        self.assertIn('Departure:</strong> 17/01/2038',fish)
        self.assertNotIn('Departure:</strong> 18/01/2038',fish)
        self.assertIn('4 days',fish)
        camp = summary.text.split('<h3>Pitch A</h3>',1)[1].split('Element total:',1)[0]
        self.assertIn('Departure:</strong> 18/01/2038',camp)
        self.assertIn('4 nights',camp)
        self.assertIn('End date changed from 20/01/2038 to 17/01/2038',summary.text)
        self.assertIn('Element: Peg B',summary.text)
        self.assertEqual(summary.text.count('>CONFIRM BOOKING</button>'),1)
        self.assertLess(summary.text.index('>CONFIRM BOOKING</button>'),summary.text.index('<h2>Customer</h2>'))
        self.assertLess(summary.text.index('enquiry-primary-actions'),summary.text.index('enquiry-release-action'))
        self.assertIn('class="enquiry-release-action" style="margin-left:auto"',summary.text)
        # Read older history without changing immutable records or requiring a
        # conversion: the original Element method supplies the display rule.
        from online.setup015_core import audit
        audit(self.db,self.contexts[0],self.cid,'ENQUIRY_UPDATED','enquiry',enquiry,
            before={'element_id':peg,'departure_date':'2038-01-21'},
            after={'element_id':peg,'departure_date':'2038-01-18'})
        self.assertIn('End date changed from 20/01/2038 to 17/01/2038',self.clients[0].get(f'/operations/reservations/{rid}').text)
        confirmation=self.clients[0].post(f'/operations/reservations/{rid}/convert',data={'csrf':self.csrf()})
        self.assertEqual(confirmation.status_code,200,confirmation.text)
        fish=confirmation.text.split('<h3>Peg B</h3>',1)[1].split('</div>',1)[0]
        self.assertIn('14/01/2038 to 17/01/2038',fish)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE enquiry_id=:id',(enquiry,)),0)
        converted=self.clients[0].post(f'/operations/reservations/{rid}/confirm-payment',data=dict(self.payment_payload(),amount='440'),follow_redirects=False)
        self.assertEqual(converted.status_code,303,converted.text)
        bid=self.scalar('SELECT booking_id FROM reservations WHERE id=:id',(rid,))
        booked=self.clients[0].get(f'/operations/reservations/{rid}')
        self.assertIn('Departure:</strong> 17/01/2038',booked.text)
        self.assertIn('Return to Booking',self.clients[0].get(f'/availability/calendar-v2?edit_reservation={rid}').text)
        self.assertIn(f'href="/operations/reservations/{rid}">Return to Booking</a>',self.clients[0].get(url+f'?details=1&allocation_id={aid}').text)
        pitch=self.editor_payload(rid,first)
        pitch.update(arrival_date='2038-01-14',departure_date='2038-01-20')
        self.assertEqual(self.clients[0].post(url,data=pitch,follow_redirects=False).status_code,303)
        booked=self.clients[0].get(f'/operations/reservations/{rid}')
        camp=booked.text.split('<h3>Pitch A</h3>',1)[1].split('</div>',1)[0]
        fish=booked.text.split('<h3>Peg B</h3>',1)[1].split('</div>',1)[0]
        self.assertIn('Duration:</strong> 6 nights',camp)
        self.assertIn('Duration:</strong> 4 days',fish)
        self.assertNotIn('8 night(s)',booked.text)
        self.assertEqual(self.scalar('SELECT departure_date FROM bookings WHERE id=:id',(bid,)),'2038-01-20')
        self.assertEqual(self.scalar('SELECT total_amount FROM bookings WHERE id=:id',(bid,)),640)
        from online.webv1_booking_finance import booking_financials
        self.assertEqual(booking_financials(self.db,self.cid,bid)['outstanding'],200)
        payload=self.editor_payload(rid,aid,element=peg)
        payload.update(arrival_date='2038-01-14',display_departure_date='2038-01-18')
        self.assertEqual(self.clients[0].post(url,data=payload,follow_redirects=False).status_code,303)
        booked=self.clients[0].get(f'/operations/reservations/{rid}')
        self.assertIn('Changed Element Peg B to 14/01/2038–18/01/2038',booked.text)
        self.assertEqual(self.scalar('SELECT SUM(amount) FROM booking_payments WHERE booking_id=:id',(bid,)),440)
        self.assertEqual(self.scalar('SELECT departure_date FROM reservation_elements WHERE id=:id',(aid,)),'2038-01-19')

    def race(self, functions):
        barrier = Barrier(len(functions))
        def run(fn):
            barrier.wait(timeout=15)
            return fn()
        with ThreadPoolExecutor(max_workers=len(functions)) as executor:
            return list(executor.map(run, functions))

    def test_closures_are_atomic_tenant_scoped_and_serialize_with_bookings(self):
        enquiry = self.enquiry()
        payload = {'csrf': self.csrf(), 'element_id': self.element,
                   'start_date': '2038-06-01', 'end_date': '2038-06-03', 'reason': 'Maintenance'}
        responses = self.race([
            lambda: self.clients[0].post(f'/operations/enquiries/{enquiry}/confirm-payment',
                data=self.payment_payload(), follow_redirects=False),
            lambda: self.clients[1].post('/setup/elements/availability/save',
                data=dict(payload, csrf=self.csrf(1)), follow_redirects=False)])
        self.assertTrue(all(r.status_code == 303 for r in responses),
                        [(r.status_code, r.text) for r in responses])
        bookings = self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (self.cid,))
        closures = self.scalar('SELECT COUNT(*) FROM element_closures WHERE company_id=:tenant', (self.cid,))
        self.assertEqual(bookings + closures, 1)
        # Competing closure writes themselves must also recheck after the lock.
        second = self.new_element('Maintenance pitch')
        responses = self.race([lambda index=index: self.clients[index].post(
            '/setup/elements/availability/save', data=dict(payload, element_id=second, csrf=self.csrf(index)),
            follow_redirects=False) for index in range(2)])
        self.assertTrue(all(r.status_code == 303 for r in responses))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_closures WHERE company_id=:tenant AND element_id=:element',
                                     (self.cid, second)), 1)
        closure = int(self.scalar('SELECT id FROM element_closures WHERE company_id=:tenant AND element_id=:element',
                                  (self.cid, second)))
        original = self.db.write_audit
        def fail(**kwargs):
            if kwargs['action'] in ('ELEMENT_CLOSURE_SAVED', 'ELEMENT_CLOSURE_DELETED'):
                raise RuntimeError('Injected closure history failure')
            return original(**kwargs)
        unused = self.new_element('Closure rollback pitch')
        with patch.object(self.db, 'write_audit', side_effect=fail):
            create = self.clients[0].post('/setup/elements/availability/save',
                data=dict(payload, element_id=unused), follow_redirects=False)
            self.assertEqual(create.status_code, 500)
            update = self.clients[0].post('/setup/elements/availability/save',
                data=dict(payload, id=closure, element_id=second, reason='Changed'), follow_redirects=False)
            delete = self.clients[0].post('/setup/elements/availability/delete',
                data={'csrf': self.csrf(), 'id': closure, 'element_id': second}, follow_redirects=False)
            self.assertEqual(update.status_code, 500)
            self.assertEqual(delete.status_code, 500)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_closures WHERE element_id=:element', (unused,)), 0)
        self.assertEqual(self.scalar('SELECT reason FROM element_closures WHERE company_id=:tenant AND id=:closure',
                                     (self.cid, closure)), 'Maintenance')
        with self.db.connect() as c:
            other = int(execute_sql(c, 'SELECT id FROM companies WHERE id<>:tenant ORDER BY id LIMIT 1', (self.cid,)).fetchone()[0])
            foreign = int(insert_sql(c, "INSERT INTO setup_elements(company_id,name,element_type,pricing_method) VALUES (:tenant,'Foreign pitch','Camping','Per night')",
                                     (other,)).lastrowid)
        rejected = self.clients[0].post('/setup/elements/availability/save',
            data=dict(payload, element_id=foreign), follow_redirects=False)
        self.assertEqual(rejected.status_code, 404)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_closures WHERE element_id=:element', (foreign,)), 0)
        # Canonical confirmed allocations have the same closure protection as bookings.
        from online.webv1_reservation_service import create_enquiry, change_reservation_state
        third = self.new_element('Canonical confirmed pitch')
        rid = create_enquiry(self.db, self.cid, 'CAN-CLOSURE', self.customer,
            [{'element_id': third, 'arrival_date': '2038-06-01', 'departure_date': '2038-06-03',
              'total_amount': 200}], iso_now())
        change_reservation_state(self.db, self.cid, rid, 'CONFIRMED', iso_now())
        rejected = self.clients[0].post('/setup/elements/availability/save',
            data=dict(payload, element_id=third), follow_redirects=False)
        self.assertEqual(rejected.status_code, 303)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_closures WHERE element_id=:element', (third,)), 0)

    def test_existing_operational_identity_upgrade_preserves_data_and_is_atomic(self):
        now = iso_now()
        with self.db.connect() as c:
            enquiry = int(insert_sql(c, "INSERT INTO enquiries(company_id,customer_id,status,arrival_date,departure_date,notes,created_at,updated_at) "
                "VALUES (:tenant,:customer,'converted','2038-08-01','2038-08-03','Original notes',:created,:updated)",
                (self.cid, self.customer, now, now)).lastrowid)
            ee = int(insert_sql(c, "INSERT INTO enquiry_elements(company_id,enquiry_id,element_type,element_id,arrival_date,departure_date,lead_name,provisional_total,pricing_snapshot_json,created_at,updated_at) "
                "VALUES (:tenant,:enquiry,'Camping',:element,'2038-08-01','2038-08-03','Original surname',200,:snapshot,:created,:updated)",
                (self.cid, enquiry, self.element, json.dumps({'total': 200, 'marker': 'Original quote'}), now, now)).lastrowid)
            booking = int(insert_sql(c, "INSERT INTO bookings(company_id,enquiry_id,customer_id,reference,status,arrival_date,departure_date,currency,total_amount,notes,created_at,updated_at) "
                "VALUES (:tenant,:enquiry,:customer,'HISTORIC-1','confirmed','2038-08-01','2038-08-03','GBP',200,'Original notes',:created,:updated)",
                (self.cid, enquiry, self.customer, now, now)).lastrowid)
            be = int(insert_sql(c, "INSERT INTO booking_elements(company_id,booking_id,element_id,arrival_date,departure_date,pricing_method_snapshot,unit_price_snapshot,total_amount,pricing_snapshot_json,lead_name) "
                "VALUES (:tenant,:booking,:element,'2038-08-01','2038-08-03','Per night',100,200,:snapshot,'Original surname')",
                (self.cid, booking, self.element, json.dumps({'total': 200, 'marker': 'Original quote'}))).lastrowid)
            payment = int(insert_sql(c, "INSERT INTO booking_payments(company_id,booking_id,amount,payment_date,method,reference,created_at) "
                "VALUES (:tenant,:booking,75,'2038-05-01','Cash','Original receipt',:created)", (self.cid, booking, now)).lastrowid)
            event = int(insert_sql(c, "INSERT INTO audit_log(company_id,actor_user_id,actor_role,action,entity_type,entity_id,after_json,created_at) "
                "VALUES (:tenant,:staff,'Operator','BOOKING_PAYMENT_RECORDED','booking',:booking,:details,:created)",
                (self.cid, self.contexts[0]['user_id'], str(booking), json.dumps({'payment_id': payment, 'amount': 75}), now)).lastrowid)
        from online.reservation_identity_upgrade import adopt_company
        with patch('online.webv1_reservation_service._history', side_effect=RuntimeError('Injected upgrade history failure')):
            with self.assertRaisesRegex(RuntimeError, 'upgrade history failure'):
                with self.db.reservation_write_transaction(self.cid) as c:
                    adopt_company(c, self.cid)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservations WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertIsNone(self.scalar('SELECT reservation_id FROM booking_payments WHERE company_id=:tenant AND id=:payment', (self.cid, payment)))
        # Restart uses the additive importer on the real configured backend.
        restarted = create_app(Path(self.temp.name) / 'operational.sqlite', seed_demo=False)
        register_web_v1(restarted)
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry AND booking_id=:booking',
                              (self.cid, enquiry, booking)))
        allocation = int(self.scalar('SELECT id FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:reservation AND enquiry_element_id=:enquiry_element AND booking_element_id=:booking_element',
                                     (self.cid, rid, ee, be)))
        self.assertEqual(self.scalar('SELECT reservation_id FROM booking_payments WHERE company_id=:tenant AND id=:payment', (self.cid, payment)), rid)
        self.assertEqual(self.scalar('SELECT amount FROM booking_payments WHERE company_id=:tenant AND id=:payment', (self.cid, payment)), 75)
        self.assertEqual(self.scalar('SELECT reference FROM booking_payments WHERE company_id=:tenant AND id=:payment', (self.cid, payment)), 'Original receipt')
        self.assertEqual(self.scalar('SELECT currency FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 'GBP')
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 200)
        self.assertEqual(self.scalar('SELECT lead_name FROM reservation_elements WHERE company_id=:tenant AND id=:allocation', (self.cid, allocation)), 'Original surname')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservation_history WHERE company_id=:tenant AND reservation_id=:reservation AND audit_log_id=:event', (self.cid, rid, event)), 1)
        from online.webv1_operational_reservations import reservation_financials
        with self.db.reservation_write_transaction(self.cid) as c:
            repeated = adopt_company(c, self.cid)
            self.assertEqual(repeated, {'enquiries': 0, 'bookings': 0, 'history': 0})
            self.assertEqual(reservation_financials(c, self.cid, rid), {'total': 200, 'paid': 75, 'outstanding': 125})
        self.assertEqual(self.scalar('SELECT id FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:reservation', (self.cid, rid)), allocation)
        from online.sql import INTEGRITY_ERRORS
        other = int(self.scalar('SELECT id FROM companies WHERE id<>:tenant ORDER BY id LIMIT 1', (self.cid,)))
        with self.assertRaises(INTEGRITY_ERRORS):
            with self.db.connect() as c:
                execute_sql(c, "INSERT INTO booking_payments(company_id,booking_id,reservation_id,amount,payment_date,method,created_at) VALUES (:tenant,:booking,:reservation,1,'2038-05-01','Cash',:created)",
                            (other, booking, rid, now))
        for table, bad_amount in ((table, amount) for table in ('booking_payments', 'booking_refunds') for amount in (-1, float('nan'), float('inf'))):
            with self.assertRaises(INTEGRITY_ERRORS):
                with self.db.connect() as c:
                    if table == 'booking_payments':
                        execute_sql(c, "INSERT INTO booking_payments(company_id,booking_id,reservation_id,amount,payment_date,method,created_at) VALUES (:tenant,:booking,:reservation,:amount,'2038-05-01','Cash',:created)",
                                    (self.cid, booking, rid, bad_amount, now))
                    else:
                        execute_sql(c, "INSERT INTO booking_refunds(company_id,booking_id,reservation_id,amount,refund_date,method,created_at) VALUES (:tenant,:booking,:reservation,:amount,'2038-05-01','Cash',:created)",
                                    (self.cid, booking, rid, bad_amount, now))

    def test_identity_adoption_refuses_cross_tenant_money_and_ambiguous_sources(self):
        from online.reservation_identity_upgrade import adopt_company
        now = iso_now()
        with self.db.connect() as c:
            other = int(execute_sql(c, 'SELECT id FROM companies WHERE id<>:tenant ORDER BY id LIMIT 1', (self.cid,)).fetchone()[0])
            foreign_booking = int(insert_sql(c, "INSERT INTO bookings(company_id,reference,status,arrival_date,departure_date,total_amount,created_at,updated_at) "
                "VALUES (:tenant,'FOREIGN-LEGACY','confirmed','2038-09-01','2038-09-03',100,:created,:updated)",
                (other, now, now)).lastrowid)
            payment = int(insert_sql(c, "INSERT INTO booking_payments(company_id,booking_id,amount,payment_date,method,created_at) "
                "VALUES (:tenant,:booking,25,'2038-05-01','Cash',:created)", (self.cid, foreign_booking, now)).lastrowid)
        with self.assertRaisesRegex(ValueError, 'cross-tenant booking owner'):
            with self.db.reservation_write_transaction(self.cid) as c:
                adopt_company(c, self.cid)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservations WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertEqual(self.scalar('SELECT amount FROM booking_payments WHERE company_id=:tenant AND id=:payment', (self.cid, payment)), 25)
        self.assertIsNone(self.scalar('SELECT reservation_id FROM booking_payments WHERE company_id=:tenant AND id=:payment', (self.cid, payment)))
        # A second, independent malformed legacy relationship must not choose
        # one booking arbitrarily or leave the first identity partially imported.
        with self.db.connect() as c:
            enquiry = int(insert_sql(c, "INSERT INTO enquiries(company_id,status,created_at,updated_at) VALUES (:tenant,'converted',:created,:updated)",
                                     (other, now, now)).lastrowid)
        with self.assertRaisesRegex(ValueError, 'missing booking owner'):
            with self.db.reservation_write_transaction(other) as c:
                adopt_company(c, other)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservations WHERE company_id=:tenant', (other,)), 0)
        with self.db.connect() as c:
            for reference in ('AMBIGUOUS-A', 'AMBIGUOUS-B'):
                insert_sql(c, "INSERT INTO bookings(company_id,enquiry_id,reference,status,arrival_date,departure_date,total_amount,created_at,updated_at) "
                    "VALUES (:tenant,:enquiry,:reference,'confirmed','2038-09-01','2038-09-03',100,:created,:updated)",
                    (other, enquiry, reference, now, now))
        with self.assertRaisesRegex(ValueError, 'ambiguous enquiry relationship'):
            with self.db.reservation_write_transaction(other) as c:
                adopt_company(c, other)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservations WHERE company_id=:tenant', (other,)), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (other,)), 3)

    def test_canonical_url_forms_and_lifecycle_keep_the_same_identity(self):
        # Make canonical and compatibility IDs differ so the URL tests cannot
        # accidentally pass by interpreting an enquiry/booking ID as a reservation.
        from online.webv1_reservation_service import create_enquiry, change_reservation_state
        previous = create_enquiry(self.db, self.cid, 'PREVIOUS-RESERVATION', self.customer,
            [{'element_id': self.element, 'arrival_date': '2038-07-01', 'departure_date': '2038-07-02', 'total_amount': 100}], iso_now())
        change_reservation_state(self.db, self.cid, previous, 'ENQUIRY_RELEASED', iso_now())
        enquiry = self.enquiry()
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry', (self.cid, enquiry)))
        self.assertNotEqual(rid, enquiry)
        url = f'/operations/reservations/{rid}'
        for suffix in ('', '/edit', '/confirm'):
            page = self.clients[0].get(url + suffix)
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn('text/html', page.headers['content-type'])
        edited = self.clients[0].get(url + '/edit')
        self.assertIn('Master Calendar',edited.text)
        self.assertIn('reservation-calendar-context',edited.text)
        self.assertIn(f'action="{url}/edit"',edited.text)
        confirmation = self.clients[0].get(url + '/confirm')
        self.assertIn(f'action="{url}/confirm-payment"', confirmation.text)
        for action, state in (('release', 'ENQUIRY_RELEASED'), ('reopen', 'ENQUIRY_HELD')):
            result = self.clients[0].post(url + '/' + action, data={'csrf': self.csrf()}, follow_redirects=False)
            self.assertEqual(result.status_code, 303)
            self.assertEqual(self.clients[0].get(url).status_code, 200)
            if action == 'reopen':
                self.assertTrue(result.headers['location'].startswith(url))
            self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), state)
        converted = self.clients[0].post(url + '/confirm-without-payment', data={
            'csrf': self.csrf(), 'reason': 'Approved staff exception'}, follow_redirects=False)
        self.assertEqual(converted.status_code, 303)
        self.assertEqual(converted.headers['location'].split('?', 1)[0], url)
        self.assertIn('created=1', converted.headers['location'])
        from online.webv1_reservation_core import ReservationError
        from online.webv1_reservation_service import amend_reservation, change_reservation_state
        with self.assertRaisesRegex(ReservationError, 'operational reservation command'):
            change_reservation_state(self.db, self.cid, rid, 'CANCELLED', iso_now())
        with self.assertRaisesRegex(ReservationError, 'operational reservation command'):
            amend_reservation(self.db, self.cid, rid, [], iso_now())
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 'CONFIRMED')
        booking_page = self.clients[0].get(url)
        self.assertEqual(booking_page.status_code, 200)
        self.assertIn(f'action="{url}/payments"', booking_page.text)
        self.assertIn('Enquiry Released', booking_page.text)
        self.assertIn('Enquiry Reopened', booking_page.text)
        rejected = self.clients[0].post(url + '/payments', data=dict(self.payment_payload(), csrf='wrong'), follow_redirects=False)
        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payments WHERE company_id=:tenant', (self.cid,)), 0)

    def test_support_mode_amendment_uses_the_selected_tenant(self):
        bid = self.book(self.enquiry())
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND booking_id=:booking', (self.cid, bid)))
        be = int(self.scalar('SELECT id FROM booking_elements WHERE company_id=:tenant AND booking_id=:booking', (self.cid, bid)))
        quote = amendment_quote(self.db, self.cid, bid, be, '2038-06-01', '2038-06-04')
        with TestClient(self.app) as supervisor:
            self.assertEqual(supervisor.post('/login', data={'email': 'supervisor@directbooking.test', 'password': 'Supervisor013!'}, follow_redirects=False).status_code, 303)
            context = self.db.session_context(supervisor.cookies.get(COOKIE_NAME))
            self.assertEqual(supervisor.post(f'/support/start/{self.cid}', data={'csrf': context['csrf_token']}, follow_redirects=False).status_code, 303)
            result = supervisor.post(f'/operations/reservations/{rid}/amend-apply',
                data={'csrf': context['csrf_token'], 'quote': json.dumps(quote)}, follow_redirects=False)
            self.assertEqual(result.status_code, 303, result.text)
            self.assertIn('Booking+amended', result.headers['location'])
            self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 300)
            self.assertEqual(self.scalar("SELECT actor_user_id FROM audit_log WHERE company_id=:tenant AND action='BOOKING_AMENDED'", (self.cid,)), context['user_id'])
            other = int(self.scalar('SELECT id FROM companies WHERE id<>:tenant ORDER BY id LIMIT 1', (self.cid,)))
            self.assertEqual(supervisor.post(f'/support/start/{other}', data={'csrf': context['csrf_token']}, follow_redirects=False).status_code, 303)
            self.assertEqual(supervisor.get(f'/operations/reservations/{rid}').status_code, 404)
            self.assertEqual(supervisor.post(f'/operations/reservations/{rid}/amend-apply', data={'csrf': context['csrf_token'], 'quote': json.dumps(quote)}, follow_redirects=False).status_code, 404)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 300)

    def test_nonfinite_payments_never_confirm_or_change_the_ledger(self):
        enquiry = self.enquiry()
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry', (self.cid, enquiry)))
        for amount in ('NaN', 'Infinity', '-Infinity'):
            response = self.clients[0].post(f'/operations/reservations/{rid}/confirm-payment',
                data=dict(self.payment_payload(), amount=amount), follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.assertIn('convert_error=', response.headers['location'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 'ENQUIRY_HELD')
        self.book(enquiry)
        for amount in ('NaN', 'Infinity', '-Infinity'):
            response = self.clients[0].post(f'/operations/reservations/{rid}/payments',
                data=dict(self.payment_payload(), amount=amount), follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.assertIn('message=', response.headers['location'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payments WHERE company_id=:tenant AND reservation_id=:reservation', (self.cid, rid)), 1)
        self.assertEqual(self.scalar('SELECT SUM(amount) FROM booking_payments WHERE company_id=:tenant AND reservation_id=:reservation', (self.cid, rid)), 200)

    def test_monetary_migration_failure_preserves_schema_data_and_can_retry(self):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine, inspect, text
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import DBAPIError
        from uuid import uuid4
        import math
        admin = None
        schema = None
        if self.db.dialect_name == 'postgresql':
            original = os.environ['DBS_TEST_POSTGRES_URL']
            parsed = make_url(original)
            self.assertTrue((parsed.database or '').endswith('_test'))
            admin = create_engine(original)
            schema = 'dbs_money_upgrade_' + uuid4().hex
            with admin.begin() as c:
                c.execute(text('CREATE SCHEMA ' + schema))
            url = parsed.update_query_dict({'options': '-csearch_path=' + schema}).render_as_string(hide_password=False)
        else:
            url = 'sqlite:///' + str(Path(self.temp.name) / 'money-upgrade.sqlite')
        engine = create_engine(url)
        config = Config('alembic.ini')
        config.set_main_option('sqlalchemy.url', url.replace('%', '%%'))
        try:
            command.upgrade(config, '0013_operational_identity')
            now = iso_now()
            with engine.begin() as c:
                cid = int(insert_sql(c, 'INSERT INTO companies(name,created_at) VALUES (:name,:created)', ('Migration rollback fixture', now)).lastrowid)
                rid = int(insert_sql(c, "INSERT INTO reservations(company_id,reference,state,created_at,updated_at) VALUES (:tenant,'ROLLBACK-CONTROL','ENQUIRY_RELEASED',:created,:updated)", (cid, now, now)).lastrowid)
                execute_sql(c, "INSERT INTO reservation_history(company_id,reservation_id,event_type,actor,created_at) VALUES (:tenant,:reservation,'CREATED','Before upgrade',:created)", (cid, rid, now))
                bid = int(insert_sql(c, "INSERT INTO bookings(company_id,reference,status,arrival_date,departure_date,created_at,updated_at) VALUES (:tenant,'ROLLBACK-BOOKING','confirmed','2038-06-01','2038-06-03',:created,:updated)", (cid, now, now)).lastrowid)
                payment = int(insert_sql(c, "INSERT INTO booking_payments(company_id,booking_id,amount,payment_date,method,created_at) VALUES (:tenant,:booking,:amount,'2038-05-01','Cash',:created)", (cid, bid, float('inf'), now)).lastrowid)
            with self.assertRaises(DBAPIError):
                command.upgrade(config, 'head')
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT version_num FROM alembic_version')).scalar_one(), '0013_operational_identity')
                self.assertTrue(math.isinf(c.execute(text('SELECT amount FROM booking_payments WHERE id=:payment'), {'payment': payment}).scalar_one()))
                self.assertEqual(c.execute(text('SELECT actor FROM reservation_history WHERE reservation_id=:reservation'), {'reservation': rid}).scalar_one(), 'Before upgrade')
                self.assertFalse(any(name.startswith('_alembic_tmp_') for name in inspect(c).get_table_names()))
                for table in ('reservations', 'reservation_elements', 'booking_payments', 'booking_refunds'):
                    self.assertFalse(any(check['name'].endswith('_finite') for check in inspect(c).get_check_constraints(table)))
            with self.assertRaises(DBAPIError):
                with engine.begin() as c:
                    c.execute(text("UPDATE reservation_history SET actor='Changed' WHERE reservation_id=:reservation"), {'reservation': rid})
            # Explicit correction of this disposable invalid fixture is separate
            # from migration; production migrations never overwrite an amount.
            with engine.begin() as c:
                c.execute(text('UPDATE booking_payments SET amount=75 WHERE id=:payment'), {'payment': payment})
            command.upgrade(config, 'head')
            with engine.connect() as c:
                self.assertEqual(c.execute(text('SELECT amount FROM booking_payments WHERE id=:payment'), {'payment': payment}).scalar_one(), 75)
                self.assertEqual(c.execute(text('SELECT actor FROM reservation_history WHERE reservation_id=:reservation'), {'reservation': rid}).scalar_one(), 'Before upgrade')
        finally:
            engine.dispose()
            if admin is not None:
                with admin.begin() as c:
                    c.execute(text('DROP SCHEMA ' + schema + ' CASCADE'))
                admin.dispose()

    def test_configured_nonblocking_statuses_keep_operational_and_canonical_availability_equal(self):
        enquiry = self.enquiry()
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry', (self.cid, enquiry)))
        held_status = int(self.scalar('SELECT workflow_status_id FROM enquiries WHERE company_id=:tenant AND id=:enquiry', (self.cid, enquiry)))
        def set_blocks(status_id, blocks):
            with self.db.connect() as c:
                row = dict(execute_sql(c, 'SELECT * FROM booking_status_definitions WHERE company_id=:tenant AND id=:status', (self.cid, status_id)).fetchone())
            payload = {'csrf': self.csrf(), 'id': status_id, 'name': row['name'], 'short_name': row['short_name'],
                       'colour': row['colour'], 'display_order': row['display_order'], 'internal_state': row['internal_state'],
                       'expiry_minutes': row['expiry_minutes'] if row['expiry_minutes'] is not None else ''}
            if blocks:
                payload['blocks_availability'] = '1'
            response = self.clients[0].post('/setup/booking-statuses/save', data=payload, follow_redirects=False)
            self.assertEqual(response.status_code, 303, response.text)
        from online.webv1_reservation_service import create_enquiry, change_reservation_state
        set_blocks(held_status, False)
        # Reproduce the older mapping that mistook a non-blocking status for a
        # released lifecycle, then verify idempotent correction without repricing.
        with self.db.connect() as c:
            execute_sql(c, "UPDATE reservations SET state='ENQUIRY_RELEASED' WHERE company_id=:tenant AND id=:reservation", (self.cid, rid))
        from online.reservation_identity_upgrade import adopt_company
        with self.db.reservation_write_transaction(self.cid) as c:
            adopt_company(c, self.cid)
            adopt_company(c, self.cid)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 'ENQUIRY_HELD')
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM reservation_history WHERE company_id=:tenant AND reservation_id=:reservation AND event_type='IDENTITY_STATE_RECONCILED'", (self.cid, rid)), 1)
        for index, booking in enumerate((False, True)):
            status = held_status if not booking else int(self.scalar('SELECT workflow_status_id FROM bookings WHERE company_id=:tenant AND id=:booking', (self.cid, bid)))
            set_blocks(status, False)
            self.assertTrue(availability_state(self.db, self.cid, self.element, '2038-06-01', '2038-06-03')['available'])
            if booking:
                closed = self.clients[0].post('/setup/elements/availability/save', data={
                    'csrf': self.csrf(), 'element_id': self.element, 'start_date': '2038-06-01',
                    'end_date': '2038-06-03', 'reason': 'Nonblocking status parity'}, follow_redirects=False)
                self.assertEqual(closed.status_code, 303)
                closure = int(self.scalar('SELECT id FROM element_closures WHERE company_id=:tenant AND element_id=:element', (self.cid, self.element)))
                self.assertEqual(self.clients[0].post('/setup/elements/availability/delete', data={
                    'csrf': self.csrf(), 'id': closure, 'element_id': self.element}, follow_redirects=False).status_code, 303)
            probe = create_enquiry(self.db, self.cid, f'NONBLOCKING-PROBE-{index}', self.customer,
                [{'element_id': self.element, 'arrival_date': '2038-06-01', 'departure_date': '2038-06-03', 'total_amount': 200}], iso_now())
            change_reservation_state(self.db, self.cid, probe, 'ENQUIRY_RELEASED', iso_now())
            set_blocks(status, True)
            self.assertFalse(availability_state(self.db, self.cid, self.element, '2038-06-01', '2038-06-03')['available'])
            if not booking:
                bid = self.book(enquiry)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 'CONFIRMED')
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 200)

    def test_actual_launcher_uses_the_configured_database(self, test_root=None, database_url=None):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        environment = dict(os.environ, DIRECTBOOKING_DATABASE_URL=database_url or self.db.config.database_url,
            DIRECTBOOKING_ENV='test', DIRECTBOOKING_SEED_DEMO='0', DIRECTBOOKING_NO_BROWSER='1',
            DIRECTBOOKING_HOST='127.0.0.1', DIRECTBOOKING_PORT=str(port))
        log_path = Path(self.temp.name) / 'server.log'
        with log_path.open('w') as log:
            process = subprocess.Popen([sys.executable, 'run_online.py'], env=environment,
                                       stdout=log, stderr=subprocess.STDOUT, cwd=test_root)
            try:
                deadline = time.monotonic() + 25
                health = None
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        with urlopen(f'http://127.0.0.1:{port}/health', timeout=1) as response:
                            health = json.loads(response.read())
                        break
                    except OSError:
                        time.sleep(0.1)
                self.assertIsNotNone(health, log_path.read_text())
                self.assertEqual(health['build'], '302')
                self.assertEqual(health['version'], 'v3')
                self.assertEqual(health['database_backend'], self.db.dialect_name)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    def test_retained_standalone_records_and_creation_entry_are_tenant_scoped(self):
        second = self.new_element('Pitch B')
        self.assertEqual(self.clients[0].get('/operations/master-reservations').status_code, 200)
        page = self.clients[0].get('/operations/master-reservations/new', follow_redirects=False)
        self.assertEqual(page.status_code, 303)
        self.assertEqual(page.headers['location'], '/availability/start')
        stale_form = self.clients[0].post('/operations/master-reservations/new', data={
            'csrf': self.csrf(), 'customer_id': self.customer, 'element_ids': [self.element, second],
            'arrival_date': '2038-07-01', 'departure_date': '2038-07-03', f'person_{self.person}': '1'}, follow_redirects=False)
        self.assertEqual(stale_form.status_code, 409)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservations WHERE company_id=:tenant', (self.cid,)), 0)
        # Preserve and read an earlier standalone service record without inventing
        # missing requirements. Normal UI creation is covered by the full journey.
        from online.webv1_reservation_service import create_enquiry
        rid = create_enquiry(self.db, self.cid, 'RETAINED-STANDALONE', self.customer,
            [{'element_id': eid, 'arrival_date': '2038-07-01', 'departure_date': '2038-07-03', 'total_amount': 200}
             for eid in (self.element, second)], iso_now(), actor='Forest Operator')
        url = f'/operations/reservations/{rid}'
        detail = self.clients[0].get(url)
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertIn('Pitch A', detail.text)
        self.assertIn('Pitch B', detail.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE company_id=:tenant AND id=:reservation',
                                     (self.cid, rid)), 400)
        self.assertEqual(self.scalar('SELECT actor FROM reservation_history WHERE company_id=:tenant AND reservation_id=:reservation',
                                     (self.cid, rid)), 'Forest Operator')
        calendar = self.clients[0].get('/availability/calendar-v2', params={
            'start': '2038-07-01', 'date_to': '2038-07-05', 'element_type': 'Camping'})
        self.assertEqual(calendar.status_code, 200, calendar.text)
        self.assertIn('href="' + url + '"', calendar.text)
        self.assertFalse(availability_state(self.db, self.cid, self.element, '2038-07-01', '2038-07-03')['available'])
        with TestClient(self.app) as foreign:
            self.assertEqual(foreign.post('/login', data={'email': 'operator@riverside.test',
                'password': 'Operator013!'}, follow_redirects=False).status_code, 303)
            self.assertEqual(foreign.get(url).status_code, 404)
            foreign_context = self.db.session_context(foreign.cookies.get(COOKIE_NAME))
            response = foreign.post('/operations/master-reservations/new', data={
                'csrf': foreign_context['csrf_token'], 'customer_id': self.customer, 'element_ids': self.element,
                'arrival_date': '2038-07-01', 'departure_date': '2038-07-03'}, follow_redirects=False)
            self.assertEqual(response.status_code, 409)
        from online.webv1_reservation_service import change_reservation_state
        change_reservation_state(self.db, self.cid, rid, 'ENQUIRY_RELEASED', iso_now(), actor='Forest Operator')
        calendar = self.clients[0].get('/availability/calendar-v2', params={
            'start': '2038-07-01', 'date_to': '2038-07-05', 'element_type': 'Camping'})
        self.assertNotIn('href="' + url + '"', calendar.text)
        self.assertTrue(availability_state(self.db, self.cid, self.element, '2038-07-01', '2038-07-03')['available'])

    def test_confirmation_without_payment_retains_staff_reason_atomically(self):
        enquiry_id = self.enquiry()
        original = self.db.write_audit
        def fail_authorisation(**kwargs):
            if kwargs['action'] == 'BOOKING_CONFIRMED_WITHOUT_PAYMENT':
                raise RuntimeError('Injected authorisation history failure')
            return original(**kwargs)
        from online.webv1_bookings import convert_enquiry
        pending = int(self.scalar("SELECT id FROM booking_status_definitions WHERE company_id=:tenant AND system_code='PAYMENT_PENDING'", (self.cid,)))
        with self.assertRaisesRegex(ValueError, 'authorisation reason'):
            convert_enquiry(self.db, self.contexts[0], self.cid, enquiry_id, pending)
        route = f'/operations/enquiries/{enquiry_id}/confirm-without-payment'
        with patch.object(self.db, 'write_audit', side_effect=fail_authorisation):
            response = self.clients[0].post(route, data={'csrf': self.csrf(), 'reason': 'Approved account'}, follow_redirects=False)
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (self.cid,)), 0)
        response = self.clients[0].post(route, data={'csrf': self.csrf(), 'reason': ''}, follow_redirects=False)
        self.assertIn('reason', response.headers['location'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (self.cid,)), 0)
        response = self.clients[0].post(route, data={'csrf': self.csrf(), 'reason': 'Approved account'}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        payload = self.scalar("SELECT after_json FROM audit_log WHERE company_id=:tenant "
            "AND action='BOOKING_CONFIRMED_WITHOUT_PAYMENT'", (self.cid,))
        self.assertEqual(json.loads(payload)['reason'], 'Approved account')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payments WHERE company_id=:tenant', (self.cid,)), 0)

    def test_staff_calendar_snapshot_matches_authoritative_availability(self):
        canonical = self.new_element('Canonical pitch')
        legacy = self.new_element('Legacy enquiry pitch')
        closed = self.new_element('Closed pitch')
        unpriced = self.new_element('Unpriced pitch')
        booked = self.new_element('Booked pitch')
        now = iso_now()
        from online.webv1_reservation_service import create_enquiry
        create_enquiry(self.db, self.cid, 'CANONICAL-PARITY', self.customer,
            [{'element_id': canonical, 'arrival_date': '2038-06-03', 'departure_date': '2038-06-05', 'total_amount': 200}], now)
        with self.db.connect() as c:
            execute_sql(c, 'INSERT INTO element_holds(company_id,element_id,session_token,arrival_date,departure_date,'
                'renewal_required_at,expires_at,created_at,updated_at) '
                "VALUES (:tenant,:element,'foreign-session','2038-06-02','2038-06-04',:renewal,:expiry,:created,:updated)",
                (self.cid, self.element, '2999-01-01T00:00:00+00:00', '2999-01-01T00:00:00+00:00', now, now))
            eid = int(insert_sql(c, 'INSERT INTO enquiries(company_id,customer_id,status,arrival_date,departure_date,created_at,updated_at) '
                "VALUES (:tenant,:customer,'new','2038-06-01','2038-06-03',:created,:updated)", (self.cid, self.customer, now, now)).lastrowid)
            execute_sql(c, 'INSERT INTO enquiry_elements(company_id,enquiry_id,element_id,element_type,arrival_date,departure_date,created_at,updated_at) '
                "VALUES (:tenant,:enquiry,:element,'Camping','2038-06-01','2038-06-03',:created,:updated)", (self.cid, eid, legacy, now, now))
            execute_sql(c, 'UPDATE enquiries SET workflow_status_id=NULL WHERE company_id=:tenant AND id=:enquiry', (self.cid, eid))
            execute_sql(c, 'INSERT INTO element_closures(company_id,element_id,start_date,end_date,reason,created_at,updated_at) '
                "VALUES (:tenant,:element,'2038-06-04','2038-06-07','Closed',:created,:updated)", (self.cid, closed, now, now))
            execute_sql(c, 'DELETE FROM setup_element_rates WHERE company_id=:tenant AND element_id=:element', (self.cid, unpriced))
            bid = int(insert_sql(c, 'INSERT INTO bookings(company_id,customer_id,reference,status,arrival_date,departure_date,created_at,updated_at) '
                "VALUES (:tenant,:customer,'PARITY-BOOKING','confirmed','2038-06-04','2038-06-06',:created,:updated)",
                (self.cid, self.customer, now, now)).lastrowid)
            execute_sql(c, 'INSERT INTO booking_elements(company_id,booking_id,element_id,arrival_date,departure_date,pricing_method_snapshot) '
                "VALUES (:tenant,:booking,:element,'2038-06-04','2038-06-06','Per night')", (self.cid, bid, booked))
        response = self.clients[0].get('/availability/calendar-v2', params={
            'date_from': '2038-06-01', 'date_to': '2038-06-10'})
        self.assertEqual(response.status_code, 200, response.text)
        class Cells(HTMLParser):
            def __init__(self):
                super().__init__()
                self.current = None
                self.depth = 0
                self.values = {}
            def handle_starttag(self, tag, attributes):
                attributes = dict(attributes)
                classes = attributes.get('class', '').split()
                if tag == 'div':
                    if self.current is None and 'element-row' in classes:
                        self.current = int(attributes['data-element'])
                        self.depth = 1
                    elif self.current is not None:
                        self.depth += 1
                if self.current is not None and 'cal-cell' in classes and 'data-date' in attributes:
                    self.values[(self.current, attributes['data-date'])] = 'available' in classes
            def handle_endtag(self, tag):
                if tag == 'div' and self.current is not None:
                    self.depth -= 1
                    if not self.depth:
                        self.current = None
        cells = Cells()
        cells.feed(response.text)
        for element in (self.element, canonical, legacy, closed, unpriced, booked):
            for offset in range(10):
                day = date(2038, 6, 1) + timedelta(days=offset)
                state = availability_state(self.db, self.cid, element, day.isoformat(), (day + timedelta(days=1)).isoformat())
                self.assertEqual(cells.values.get((element, day.isoformat())), state['available'], (element, day, state))

    def test_payments_never_exceed_locked_outstanding_including_corrections(self):
        from online.webv1_booking_finance import booking_financials
        enquiry=self.enquiry()
        rid=self.scalar('SELECT id FROM reservations WHERE enquiry_id=:id',(enquiry,))
        url=f'/operations/reservations/{rid}'
        rejected=self.clients[0].post(url+'/confirm-payment',data=dict(self.payment_payload(),amount='200.01'),follow_redirects=False)
        self.assertEqual(rejected.status_code,303)
        self.assertIn('convert_error',rejected.headers['location'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payments'),0)
        self.clients[0].post('/setup/payment-rules',data={'csrf':self.csrf(),'deposit_type':'percent',
            'deposit_value':'25','full_payment_threshold':'150','balance_due_days':'30'},follow_redirects=False)
        confirmed=self.clients[0].post(url+'/confirm-payment',data=dict(self.payment_payload(),amount='50'),follow_redirects=False)
        self.assertEqual(confirmed.status_code,303)
        bid=self.scalar('SELECT booking_id FROM reservations WHERE id=:id',(rid,))
        pid=self.scalar('SELECT id FROM booking_payments WHERE booking_id=:id',(bid,))
        page=self.clients[0].get(url)
        self.assertIn('max="150.00"',page.text)
        for path in (url+'/payments',f'/operations/bookings/{bid}/payments'):
            rejected=self.clients[0].post(path,data=dict(self.payment_payload(),amount='150.01'),follow_redirects=False)
            self.assertEqual(rejected.status_code,400,rejected.text)
            self.assertIn('outstanding balance',rejected.text)
        self.assertEqual(booking_financials(self.db,self.cid,bid)['paid'],50)
        # Shared command rejects an oversized payment even without an HTTP form.
        from online.webv1_operational_reservations import insert_financial
        with self.assertRaisesRegex(ValueError,'outstanding balance'):
            with self.db.reservation_write_transaction(self.cid) as c:
                insert_financial(c,'booking_payments',self.cid,bid,151,'2038-05-01','Cash','','',self.contexts[0]['user_id'],iso_now())
        # Two individually valid submissions cannot overpay their shared balance.
        responses=self.race([lambda index=index:self.clients[index].post(url+'/payments',
            data=dict(self.payment_payload(),csrf=self.csrf(index),amount='100'),follow_redirects=False) for index in range(2)])
        self.assertEqual(sorted(r.status_code for r in responses),[303,400])
        self.assertEqual(booking_financials(self.db,self.cid,bid),{'total':200,'paid':150,'outstanding':50})
        self.assertEqual(self.clients[0].post(url+'/payments',data=dict(self.payment_payload(),amount='50'),follow_redirects=False).status_code,303)
        for extra in ('0.01','50'):
            self.assertEqual(self.clients[0].post(url+'/payments',data=dict(self.payment_payload(),amount=extra),follow_redirects=False).status_code,400)
        self.assertEqual(booking_financials(self.db,self.cid,bid),{'total':200,'paid':200,'outstanding':0})
        correction={'csrf':self.csrf(),'reason':'Correct receipt','acknowledge':'yes','replacement_amount':'50.01',
                    'payment_date':'2038-05-01','payment_method_id':str(self.cash)}
        path=url+f'/payments/{pid}/correct'
        self.assertIn('max="50.00"',self.clients[0].get(path).text)
        self.assertEqual(self.clients[0].post(path,data=correction).status_code,400)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payment_voids'),0)
        self.assertEqual(self.clients[0].post(path,data=dict(correction,replacement_amount='50'),follow_redirects=False).status_code,303)
        self.assertEqual(booking_financials(self.db,self.cid,bid),{'total':200,'paid':200,'outstanding':0})
        page=self.clients[0].get(url)
        self.assertIn('<button disabled>Record Payment</button>',page.text)


    def test_cancellation_choices_derive_full_and_zero_and_preserve_partial_errors(self):
        for decision, entered, expected in (('full_refund','0',200),('partial_refund','75',75),('no_refund','200',0)):
            bid = self.book(self.enquiry())
            rid = self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND booking_id=:booking',(self.cid,bid))
            path = f'/operations/reservations/{rid}/cancel'
            payload = {'csrf':self.csrf(),'reason':'Correct cancellation choice','financial_note':'Customer instruction',
                       'refund_decision':decision,'refund_amount':entered,'acknowledge':'yes'}
            if decision=='partial_refund':
                for invalid in ('','0','200','201','NaN','-1'):
                    response = self.clients[0].post(path,data=dict(payload,refund_amount=invalid),follow_redirects=False)
                    self.assertEqual(response.status_code,400,response.text)
                    self.assertIn('Correct cancellation choice',response.text)
                    self.assertIn('Customer instruction',response.text)
                    self.assertIn('<form',response.text)
                    self.assertEqual(self.scalar('SELECT state FROM reservations WHERE id=:id',(rid,)),'CONFIRMED')
            response=self.clients[0].post(path,data=payload,follow_redirects=False)
            self.assertEqual(response.status_code,303,response.text)
            self.assertEqual(self.scalar('SELECT refund_amount FROM booking_cancellations WHERE company_id=:tenant AND booking_id=:booking',(self.cid,bid)),expected)
            self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_refunds WHERE company_id=:tenant AND booking_id=:booking',(self.cid,bid)),0)

    def test_payment_correction_replacement_void_history_and_tenant_boundaries(self):
        from online.webv1_booking_finance import booking_financials
        bid=self.book(self.enquiry())
        rid=self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND booking_id=:booking',(self.cid,bid))
        pid=self.scalar('SELECT id FROM booking_payments WHERE company_id=:tenant AND booking_id=:booking',(self.cid,bid))
        path=f'/operations/reservations/{rid}/payments/{pid}/correct'
        data={'csrf':self.csrf(),'reason':'Wrong amount typed','acknowledge':'yes','replacement_amount':'150',
              'payment_date':'2038-05-01','payment_method_id':str(self.cash),'reference':'Correct receipt'}
        self.assertEqual(self.clients[0].get(path).status_code,200)
        self.assertEqual(self.clients[0].post(path,data=dict(data,reason='')).status_code,400)
        self.assertEqual(self.clients[0].post(path,data=dict(data,csrf='bad')).status_code,403)
        for amount in ('NaN','inf','-1','0'):
            self.assertEqual(self.clients[0].post(path,data=dict(data,replacement_amount=amount)).status_code,400)
        with TestClient(self.app) as foreign:
            self.assertEqual(foreign.post('/login',data={'email':'operator@riverside.test','password':'Operator013!'},follow_redirects=False).status_code,303)
            ctx=self.db.session_context(foreign.cookies.get(COOKIE_NAME))
            self.assertEqual(foreign.get(path).status_code,404)
            self.assertEqual(foreign.post(path,data=dict(data,csrf=ctx['csrf_token'])).status_code,404)
        with self.db.connect() as c:
            original=dict(execute_sql(c,'SELECT * FROM booking_payments WHERE id=:id',(pid,)).fetchone())
        response=self.clients[0].post(path,data=data,follow_redirects=False)
        self.assertEqual(response.status_code,303,response.text)
        self.assertEqual(booking_financials(self.db,self.cid,bid),{'total':200,'paid':150,'outstanding':50})
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE id=:id',(rid,)),'CONFIRMED')
        replacement=self.scalar('SELECT replacement_payment_id FROM booking_payment_voids WHERE payment_id=:id',(pid,))
        docs=f'/operations/reservations/{rid}/documents'
        self.assertEqual(self.clients[0].get(docs,params={'kind':'payment','payment_id':pid}).status_code,404)
        receipt=self.clients[0].get(docs,params={'kind':'payment','payment_id':replacement})
        self.assertEqual(receipt.status_code,200)
        self.assertIn('EUR 150.00',receipt.text)
        self.assertNotIn('Wrong amount typed',receipt.text)

        with self.db.connect() as c:
            self.assertEqual(dict(execute_sql(c,'SELECT * FROM booking_payments WHERE id=:id',(pid,)).fetchone()),original)
        summary=self.clients[0].get(f'/operations/reservations/{rid}')
        for text in ('Voided: Wrong amount typed','Replacement for payment #','reason: Wrong amount typed','outstanding €50.00'):
            self.assertIn(text,summary.text)
        import sqlite3
        from sqlalchemy.exc import DBAPIError
        for mutation in ("UPDATE booking_payment_voids SET reason='rewrite' WHERE payment_id=:id",
                         'DELETE FROM booking_payment_voids WHERE payment_id=:id'):
            with self.assertRaises((sqlite3.IntegrityError,DBAPIError)):
                with self.db.connect() as c:
                    execute_sql(c,mutation,(pid,))
        self.assertEqual(self.clients[0].post(path,data=data).status_code,409)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM reservation_history WHERE reservation_id=:id AND event_type='BOOKING_PAYMENT_VOIDED'",(rid,)),1)
        response=self.clients[0].post(f'/operations/reservations/{rid}/payments/{replacement}/correct',
            data=dict(data,replacement_amount='',reason='Duplicate receipt'),follow_redirects=False)
        self.assertEqual(response.status_code,303,response.text)
        self.assertEqual(booking_financials(self.db,self.cid,bid)['paid'],0)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE id=:id',(rid,)),'CONFIRMED')
        self.assertEqual(self.scalar('SELECT s.system_code FROM bookings b JOIN booking_status_definitions s ON s.id=b.workflow_status_id AND s.company_id=b.company_id WHERE b.id=:id',(bid,)),'PAYMENT_PENDING')
        # Full refund after corrections uses effective receipts, not the original sum.
        response=self.clients[0].post(f'/operations/reservations/{rid}/cancel',data={
            'csrf':self.csrf(),'reason':'No receipt remains','financial_note':'Nothing to return',
            'acknowledge':'yes','refund_decision':'full_refund','refund_amount':'999'},follow_redirects=False)
        self.assertEqual(response.status_code,303,response.text)
        self.assertEqual(self.scalar('SELECT refund_amount FROM booking_cancellations WHERE booking_id=:id',(bid,)),0)

    def test_payment_correction_races_audit_rollback_and_refund_guard(self):
        from online.webv1_booking_finance import booking_financials
        bid=self.book(self.enquiry())
        rid=self.scalar('SELECT id FROM reservations WHERE booking_id=:id',(bid,))
        pid=self.scalar('SELECT id FROM booking_payments WHERE booking_id=:id',(bid,))
        path=f'/operations/reservations/{rid}/payments/{pid}/correct'
        data={'csrf':self.csrf(),'reason':'Correct typo','acknowledge':'yes','replacement_amount':'100',
              'payment_date':'2038-05-01','payment_method_id':str(self.cash)}
        real=self.db.write_audit
        def fail(**kwargs):
            if kwargs.get('action')=='BOOKING_PAYMENT_VOIDED':raise RuntimeError('Injected history failure')
            return real(**kwargs)
        with patch.object(self.db,'write_audit',side_effect=fail):
            self.assertEqual(self.clients[0].post(path,data=data).status_code,500)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payment_voids'),0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payments WHERE booking_id=:id',(bid,)),1)
        self.assertEqual(booking_financials(self.db,self.cid,bid)['paid'],200)
        self.clients[1].cookies.update(self.clients[0].cookies)
        responses=self.race([lambda client=client:client.post(path,data=data,follow_redirects=False) for client in self.clients])
        self.assertEqual(sorted(r.status_code for r in responses),[303,409])
        replacement=self.scalar('SELECT replacement_payment_id FROM booking_payment_voids WHERE payment_id=:id',(pid,))
        self.assertEqual(booking_financials(self.db,self.cid,bid)['paid'],100)
        cancel=self.clients[0].post(f'/operations/reservations/{rid}/cancel',data={
            'csrf':self.csrf(),'reason':'Cancelled','financial_note':'Refund all receipts',
            'acknowledge':'yes','refund_decision':'full_refund','refund_amount':'0'},follow_redirects=False)
        self.assertEqual(cancel.status_code,303)
        path=f'/operations/reservations/{rid}/payments/{replacement}/correct'
        response=self.clients[0].post(path,data=dict(data,replacement_amount='50'))
        self.assertEqual(response.status_code,400,response.text)
        self.assertIn('below an approved or completed refund',response.text)
        self.assertEqual(booking_financials(self.db,self.cid,bid)['paid'],100)
        # Equal-value correction remains possible after cancellation without reinstatement.
        response=self.clients[0].post(path,data=data,follow_redirects=False)
        self.assertEqual(response.status_code,303,response.text)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE id=:id',(rid,)),'CANCELLED')

    def test_complete_stored_price_breakdown_and_discounts(self):
        bid=self.book(self.enquiry())
        rid=self.scalar('SELECT id FROM reservations WHERE booking_id=:id',(bid,))
        aid=self.scalar('SELECT id FROM reservation_elements WHERE reservation_id=:id',(rid,))
        summary=self.clients[0].get(f'/operations/reservations/{rid}')
        self.assertIn('Price breakdown',summary.text)
        self.assertIn('No duration discount applied',summary.text)
        self.assertIn('No manual discount applied',summary.text)
        self.assertNotIn('Adult × 1 (€0.00)',summary.text)
        with self.db.connect() as c:
            execute_sql(c,"INSERT INTO setup_duration_discounts(company_id,name,min_nights,discount_type,discount_value,scope_type,element_id,active,created_at) VALUES (:tenant,'Three nights',3,'Percentage',10,'Element',:element,1,:created)",(self.cid,self.element,iso_now()))
        data=self.editor_payload(rid,aid,departure='2038-06-04')
        data.update(manual_discount='5',manual_discount_reason='Staff offer')
        response=self.clients[0].post(f'/operations/reservations/{rid}/edit',data=data,follow_redirects=False)
        self.assertEqual(response.status_code,303,response.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE id=:id',(rid,)),265)
        summary=self.clients[0].get(f'/operations/reservations/{rid}')
        for text in ('Duration discount','Three nights','-€30.00','Manual discount','Staff offer','-€5.00','€265.00'):
            self.assertIn(text,summary.text)
        self.assertNotIn('do not reconcile',summary.text)
        # Later Setup changes cannot rewrite the stored components.
        with self.db.connect() as c:
            execute_sql(c,'UPDATE setup_element_rates SET rate=999 WHERE company_id=:tenant AND element_id=:element',(self.cid,self.element))
        self.assertIn('€265.00',self.clients[0].get(f'/operations/reservations/{rid}').text)


    def test_full_http_journey_with_competing_writers(self):
        for index in range(2):
            self.prepare(index)
        responses = self.race([lambda index=index: self.hold(index) for index in range(2)])
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        winner = next(i for i, response in enumerate(responses) if response.status_code == 200)
        if winner:
            self.clients.reverse()
            self.contexts.reverse()
        hold_id = responses[winner].json()['hold']['id']
        response = self.clients[0].post('/availability/basket/customer',
            data=self.basket_payload(hold_id), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        reservation_id = int(re.search(r'/reservations/(\d+)', response.headers['location']).group(1))
        enquiry_id = int(self.scalar('SELECT enquiry_id FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, reservation_id)))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM enquiries WHERE company_id=:tenant', (self.cid,)), 1)
        rid = int(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry', (self.cid, enquiry_id)))
        allocation = int(self.scalar('SELECT id FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:reservation', (self.cid, rid)))
        # Both submissions originate from the same authorised payment screen.
        self.clients[1].cookies.update(self.clients[0].cookies)
        responses = self.race([lambda client=client: client.post(
            f'/operations/reservations/{rid}/confirm-payment', data=self.payment_payload(),
            follow_redirects=False) for client in self.clients])
        self.assertTrue(all(r.status_code == 303 for r in responses), [r.text for r in responses])
        self.assertEqual(sum('created=1' in r.headers['location'] for r in responses), 1)
        booking_id = int(self.scalar('SELECT id FROM bookings WHERE company_id=:tenant AND enquiry_id=:enquiry',
                                     (self.cid, enquiry_id)))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payments WHERE company_id=:tenant AND booking_id=:booking',
                                     (self.cid, booking_id)), 1)
        beid = int(self.scalar('SELECT id FROM booking_elements WHERE company_id=:tenant AND booking_id=:booking',
                              (self.cid, booking_id)))
        quote = amendment_quote(self.db, self.cid, booking_id, beid, '2038-06-01', '2038-06-04')
        preview = self.clients[0].post(f'/operations/reservations/{rid}/amend-preview', data={
            'csrf': self.csrf(), 'booking_element_id': beid, 'arrival_date': '2038-06-01',
            'departure_date': '2038-06-04', 'manual_discount': '0'})
        self.assertEqual(preview.status_code, 200, preview.text)
        response = self.clients[0].post(f'/operations/reservations/{rid}/amend-apply',
            data={'csrf': self.csrf(), 'quote': json.dumps(quote)}, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM bookings WHERE company_id=:tenant AND id=:booking',
                                     (self.cid, booking_id)), 300)
        calendar = self.clients[0].get('/availability/calendar-v2', params={
            'start': '2038-06-01', 'end': '2038-06-07', 'element_type': 'Camping'})
        self.assertEqual(calendar.status_code, 200)
        self.assertIn('Customer', calendar.text)
        self.assertIn(f'href="/operations/reservations/{rid}"', calendar.text)
        response = self.clients[0].post(f'/operations/reservations/{rid}/cancel', data={
            'csrf': self.csrf(), 'reason': 'Customer cancelled', 'refund_decision': 'full_refund',
            'refund_amount': '200', 'financial_note': 'Approved cash refund', 'acknowledge': 'yes'},
            follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        responses = self.race([lambda client=client: client.post(f'/operations/reservations/{rid}/refunds', data={
            'csrf': self.csrf(), 'amount': '150', 'refund_date': '2038-05-02', 'method': 'Cash',
            'reference': 'Refund receipt', 'acknowledge': 'yes'}, follow_redirects=False) for client in self.clients])
        self.assertEqual(sorted(r.status_code for r in responses), [303, 400])
        self.assertEqual(self.scalar('SELECT SUM(amount) FROM booking_refunds WHERE company_id=:tenant AND booking_id=:booking',
                                     (self.cid, booking_id)), 150)
        self.assertTrue(availability_state(self.db, self.cid, self.element, '2038-06-01', '2038-06-04')['available'])
        self.assertEqual(self.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND booking_id=:booking', (self.cid, booking_id)), rid)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservations WHERE company_id=:tenant', (self.cid,)), 1)
        self.assertEqual(self.scalar('SELECT id FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:reservation', (self.cid, rid)), allocation)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 'CANCELLED')
        self.assertEqual(self.scalar('SELECT total_amount FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, rid)), 300)
        self.assertEqual(self.scalar('SELECT total_amount FROM reservation_elements WHERE company_id=:tenant AND id=:allocation', (self.cid, allocation)), 300)
        for table in ('booking_payments', 'booking_refunds', 'booking_cancellations', 'booking_amendments'):
            self.assertEqual(self.scalar(f'SELECT COUNT(*) FROM {table} WHERE company_id=:tenant AND booking_id=:booking AND reservation_id=:reservation',
                                         (self.cid, booking_id, rid)), 1, table)
        for event in ('ENQUIRY_CREATED', 'BOOKING_CREATED', 'BOOKING_PAYMENT_RECORDED', 'BOOKING_AMENDED', 'BOOKING_CANCELLED', 'BOOKING_REFUND_RECORDED'):
            self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservation_history WHERE company_id=:tenant AND reservation_id=:reservation AND event_type=:event',
                                         (self.cid, rid, event)), 1, event)

        for action in ('BOOKING_CREATED','BOOKING_PAYMENT_RECORDED','BOOKING_AMENDED','BOOKING_CANCELLED','BOOKING_REFUND_RECORDED'):
            self.assertEqual(self.scalar("SELECT COUNT(*) FROM audit_log WHERE company_id=:tenant AND entity_type='booking' "
                'AND entity_id=:booking AND action=:action', (self.cid, str(booking_id), action)), 1, action)
        history = self.clients[0].get(f'/operations/reservations/{rid}')
        self.assertEqual(history.status_code, 200)
        self.assertIn('text/html', history.headers['content-type'])
        self.assertNotIn(f'action="/operations/bookings/{booking_id}/', history.text)
        with TestClient(self.app) as foreign:
            self.assertEqual(foreign.post('/login', data={'email': 'operator@riverside.test', 'password': 'Operator013!'}, follow_redirects=False).status_code, 303)
            self.assertEqual(foreign.get(f'/operations/reservations/{rid}').status_code, 404)
            self.assertEqual(foreign.post(f'/operations/reservations/{rid}/payments', data=self.payment_payload(), follow_redirects=False).status_code, 404)
        self.assertIn('Cancelled', history.text)
        self.assertIn('Refund', history.text)

    def test_multi_element_booking_has_one_payment_balance_and_keeps_guest_names(self):
        response = self.clients[0].post('/company/settings', data={'csrf': self.csrf(),
            'contact_email': 'race@example.test', 'phone': '0612345678', 'currency': 'GBP'}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        response = self.clients[0].post('/setup/payment-rules', data={
            'csrf': self.csrf(), 'deposit_type': 'percent', 'deposit_value': '25',
            'full_payment_threshold': '150', 'balance_due_days': '30'}, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        second = self.new_element('Pitch B')
        self.prepare(lead='Customer')
        first_hold = self.hold()
        self.assertEqual(first_hold.status_code, 200, first_hold.text)
        self.prepare(lead='Jones')
        second_hold = self.hold(element=second)
        self.assertEqual(second_hold.status_code, 200, second_hold.text)
        response = self.clients[0].post('/availability/basket/customer',
            data=self.basket_payload(first_hold.json()['hold']['id']), follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        reservation_id = int(re.search(r'/reservations/(\d+)', response.headers['location']).group(1))
        enquiry_id = int(self.scalar('SELECT enquiry_id FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, reservation_id)))
        response = self.clients[0].post(f'/operations/reservations/{reservation_id}/confirm-payment',
            data=dict(self.payment_payload(), amount='100'), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertIn(f'/operations/reservations/{reservation_id}', response.headers['location'])
        bid = int(self.scalar('SELECT booking_id FROM reservations WHERE company_id=:tenant AND id=:reservation', (self.cid, reservation_id)))
        with self.db.connect() as c:
            elements = execute_sql(c, 'SELECT id,element_id,lead_name,arrival_date,departure_date FROM booking_elements '
                'WHERE company_id=:tenant AND booking_id=:booking ORDER BY id', (self.cid, bid)).fetchall()
        self.assertEqual([element['lead_name'] for element in elements], ['Customer', 'Jones'])
        document=self.clients[0].get(f'/operations/reservations/{reservation_id}/documents')
        self.assertEqual(document.status_code,200)
        for text in ('Pitch B','Jones','Customer','GBP 400.00','GBP 100.00','GBP 300.00'):
            self.assertIn(text,document.text)

        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (self.cid,)), 1)
        self.assertEqual(self.scalar('SELECT currency FROM bookings WHERE company_id=:tenant AND id=:booking', (self.cid, bid)), 'GBP')
        self.assertEqual(self.scalar('SELECT SUM(amount) FROM booking_payments WHERE company_id=:tenant AND booking_id=:booking', (self.cid, bid)), 100)
        from online.webv1_booking_finance import booking_financials
        self.assertEqual(booking_financials(self.db, self.cid, bid),
                         {'total': 400, 'paid': 100, 'outstanding': 300})
        allocation = self.scalar('SELECT id FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:reservation AND element_id=:element',
                                 (self.cid, reservation_id, self.element))
        edit_url = f'/operations/reservations/{reservation_id}/edit'
        payload = self.editor_payload(reservation_id, allocation, departure='2038-06-04')
        response = self.clients[0].post(edit_url, data=payload, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(self.scalar('SELECT total_amount FROM bookings WHERE company_id=:tenant AND id=:booking', (self.cid, bid)), 500)
        self.assertEqual(self.scalar('SELECT departure_date FROM booking_elements WHERE company_id=:tenant AND id=:element',
            (self.cid, int(elements[1]['id']))), '2038-06-03')
        self.assertEqual(booking_financials(self.db, self.cid, bid),
                         {'total': 500, 'paid': 100, 'outstanding': 400})
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:id',
                                    (self.cid, reservation_id)), 'CONFIRMED')
        response = self.clients[0].post(f'/operations/reservations/{reservation_id}/payments',
            data=dict(self.payment_payload(), amount='400', reference='Final balance'), follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(booking_financials(self.db, self.cid, bid),
                         {'total': 500, 'paid': 500, 'outstanding': 0})
        status = self.scalar('SELECT s.system_code FROM bookings b JOIN booking_status_definitions s '
            'ON s.company_id=b.company_id AND s.id=b.workflow_status_id WHERE b.company_id=:tenant AND b.id=:id', (self.cid, bid))
        self.assertEqual(status, 'BALANCE_PAID')
        with self.db.connect() as c:
            payments = [dict(r) for r in execute_sql(c,
                'SELECT * FROM booking_payments WHERE company_id=:tenant AND booking_id=:id ORDER BY id', (self.cid, bid)).fetchall()]
        self.assertEqual(len(payments), 2)
        for element_id in (self.element, second):
            self.assertFalse(availability_state(self.db, self.cid, element_id, '2038-06-01', '2038-06-03')['available'])
        response = self.clients[0].post(f'/operations/reservations/{reservation_id}/cancel', data={
            'csrf': self.csrf(), 'reason': 'Multi-Element journey cancellation', 'refund_decision': 'no_refund',
            'refund_amount': '0', 'financial_note': 'No refund agreed in this test', 'acknowledge': 'yes'}, follow_redirects=False)
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND id=:id',
                                    (self.cid, reservation_id)), 'CANCELLED')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservations WHERE company_id=:tenant', (self.cid,)), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservation_elements WHERE company_id=:tenant AND reservation_id=:id',
                                    (self.cid, reservation_id)), 2)
        with self.db.connect() as c:
            self.assertEqual([dict(r) for r in execute_sql(c,
                'SELECT * FROM booking_payments WHERE company_id=:tenant AND booking_id=:id ORDER BY id', (self.cid, bid)).fetchall()], payments)
        self.assertEqual(booking_financials(self.db, self.cid, bid),
                         {'total': 500, 'paid': 500, 'outstanding': 0})
        for element_id in (self.element, second):
            self.assertTrue(availability_state(self.db, self.cid, element_id, '2038-06-01', '2038-06-04')['available'])
        summary = self.clients[0].get(f'/operations/reservations/{reservation_id}')
        self.assertEqual(summary.status_code, 200)
        for text in ('Customer', 'Jones', 'Cancelled', 'Multi-Element journey cancellation'):
            self.assertIn(text, summary.text)
        for event, expected in (('ENQUIRY_CREATED', 1), ('BOOKING_CREATED', 1),
                                ('BOOKING_PAYMENT_RECORDED', 2), ('BOOKING_AMENDED', 1), ('BOOKING_CANCELLED', 1)):
            self.assertEqual(self.scalar('SELECT COUNT(*) FROM reservation_history '
                'WHERE company_id=:tenant AND reservation_id=:id AND event_type=:event',
                (self.cid, reservation_id, event)), expected, event)
        self.assertEqual(self.clients[0].get(edit_url).status_code, 409)
        self.assertEqual(self.clients[0].post(edit_url, data=payload).status_code, 409)

    def test_competing_amendments_reject_a_superseded_preview(self):
        bid = self.book(self.enquiry())
        beid = int(self.scalar('SELECT id FROM booking_elements WHERE company_id=:tenant AND booking_id=:booking', (self.cid, bid)))
        quotes = [amendment_quote(self.db, self.cid, bid, beid, '2038-06-01', end)
                  for end in ('2038-06-04', '2038-06-05')]
        responses = self.race([lambda index=index: self.clients[index].post(f'/operations/bookings/{bid}/amend-apply',
            data={'csrf': self.csrf(index), 'quote': json.dumps(quotes[index])}, follow_redirects=False) for index in range(2)])
        self.assertTrue(all(response.status_code == 303 for response in responses))
        self.assertEqual(sum('Booking+amended' in response.headers['location'] for response in responses), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_amendments WHERE company_id=:tenant AND booking_id=:booking', (self.cid, bid)), 1)
        self.assertIn(self.scalar('SELECT total_amount FROM bookings WHERE company_id=:tenant AND id=:booking', (self.cid, bid)), (300, 400))

    def test_concurrent_reopening_reholds_only_one_enquiry(self):
        ids = []
        for _ in range(2):
            eid = self.enquiry()
            response = self.clients[0].post(f'/operations/enquiries/{eid}/release',
                data={'csrf': self.csrf()}, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            ids.append(eid)
        responses = self.race([lambda index=index: self.clients[index].post(f'/operations/enquiries/{ids[index]}/reopen',
            data={'csrf': self.csrf(index)}, follow_redirects=False) for index in range(2)])
        self.assertTrue(all(response.status_code == 303 for response in responses))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM enquiry_elements WHERE company_id=:tenant AND recovery_state='held'", (self.cid,)), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM enquiry_elements WHERE company_id=:tenant AND recovery_state='needs_replacement'", (self.cid,)), 1)

    def test_hold_and_enquiry_history_failures_leave_no_partial_allocations(self):
        self.prepare()
        original = self.db.write_audit
        def fail_hold(**kwargs):
            if kwargs['action'] == 'ELEMENT_HOLD_SAVED':
                raise RuntimeError('Injected hold history failure')
            return original(**kwargs)
        with patch.object(self.db, 'write_audit', side_effect=fail_hold):
            response = self.hold()
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant', (self.cid,)), 0)
        response = self.hold()
        self.assertEqual(response.status_code, 200, response.text)
        hold_id = response.json()['hold']['id']
        def fail_enquiry(**kwargs):
            if kwargs['action'] == 'ENQUIRY_CREATED':
                raise RuntimeError('Injected enquiry history failure')
            return original(**kwargs)
        with patch.object(self.db, 'write_audit', side_effect=fail_enquiry):
            response = self.clients[0].post('/availability/basket/customer',
                data=self.basket_payload(hold_id), follow_redirects=False)
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM enquiries WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant', (self.cid,)), 1)
        responses = self.race([lambda: self.clients[0].post('/availability/basket/customer',
            data=self.basket_payload(hold_id), follow_redirects=False) for _ in range(2)])
        self.assertEqual(sum('/operations/reservations/' in response.headers.get('location', '') for response in responses), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM enquiries WHERE company_id=:tenant', (self.cid,)), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant', (self.cid,)), 0)

    def test_hold_removal_cannot_delete_another_session_or_tenants_party(self):
        self.prepare()
        response = self.hold()
        self.assertEqual(response.status_code, 200, response.text)
        hid = response.json()['hold']['id']
        before = self.scalar('SELECT SUM(quantity) FROM hold_requirement_people WHERE company_id=:tenant AND hold_id=:hold', (self.cid, hid))
        self.assertEqual(before, 1)
        response = self.clients[1].post('/availability/basket/remove-view',
            data={'csrf': self.csrf(1), 'hold_id': hid}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.scalar('SELECT SUM(quantity) FROM hold_requirement_people WHERE company_id=:tenant AND hold_id=:hold', (self.cid, hid)), before)
        with TestClient(self.app) as foreign:
            self.assertEqual(foreign.post('/login', data={'email': 'operator@riverside.test',
                'password': 'Operator013!'}, follow_redirects=False).status_code, 303)
            context = self.db.session_context(foreign.cookies.get(COOKIE_NAME))
            response = foreign.post('/availability/basket/remove-view',
                data={'csrf': context['csrf_token'], 'hold_id': hid}, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
        self.assertEqual(self.scalar('SELECT SUM(quantity) FROM hold_requirement_people WHERE company_id=:tenant AND hold_id=:hold', (self.cid, hid)), before)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant AND id=:hold', (self.cid, hid)), 1)
        response = self.clients[0].post('/availability/basket/remove-view',
            data={'csrf': self.csrf(), 'hold_id': hid}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant AND id=:hold', (self.cid, hid)), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM hold_requirement_people WHERE company_id=:tenant AND hold_id=:hold', (self.cid, hid)), 0)

    def test_expired_hold_cleanup_is_tenant_scoped(self):
        with self.db.connect() as c:
            other = int(execute_sql(c, "SELECT id FROM companies WHERE name='Riverside Cabins'").fetchone()['id'])
            eid = int(insert_sql(c, "INSERT INTO setup_elements(company_id,name,element_type,pricing_method) "
                "VALUES (:tenant,'Foreign pitch','Camping','Per night')", (other,)).lastrowid)
            hid = int(insert_sql(c, 'INSERT INTO element_holds(company_id,element_id,session_token,arrival_date,departure_date,'
                'renewal_required_at,expires_at,created_at,updated_at) '
                "VALUES (:tenant,:element,'foreign','2038-06-01','2038-06-03',:renewal,:expiry,:created,:updated)",
                (other, eid, '2000-01-01', '2000-01-01', iso_now(), iso_now())).lastrowid)
        self.prepare()
        self.assertEqual(self.hold().status_code, 200)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant AND id=:hold', (other, hid)), 1)

    def test_history_failure_rolls_back_booking_payment_amendment_and_cancellation(self):
        enquiry_id = self.enquiry()
        original = self.db.write_audit
        def fail_action(action):
            def write(**kwargs):
                if kwargs['action'] == action:
                    raise RuntimeError('Injected history failure')
                return original(**kwargs)
            return patch.object(self.db, 'write_audit', side_effect=write)
        with fail_action('BOOKING_PAYMENT_RECORDED'):
            response = self.clients[0].post(f'/operations/enquiries/{enquiry_id}/confirm-payment',
                data=self.payment_payload(), follow_redirects=False)
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry', (self.cid, enquiry_id)), 'ENQUIRY_HELD')
        self.assertIsNone(self.scalar('SELECT booking_id FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry', (self.cid, enquiry_id)))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_payments WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertEqual(self.scalar('SELECT status FROM enquiries WHERE company_id=:tenant AND id=:enquiry',
                                     (self.cid, enquiry_id)), 'new')
        from online.webv1_operational_reservations import append_operational_history
        def fail_canonical_history(connection, event):
            if event['action'] == 'BOOKING_PAYMENT_RECORDED':
                raise RuntimeError('Injected canonical history failure after audit insert')
            return append_operational_history(connection, event)
        with patch('online.webv1_operational_reservations.append_operational_history', side_effect=fail_canonical_history):
            response = self.clients[0].post(f'/operations/enquiries/{enquiry_id}/confirm-payment',
                data=self.payment_payload(), follow_redirects=False)
            self.assertEqual(response.status_code, 500)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM bookings WHERE company_id=:tenant', (self.cid,)), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM audit_log WHERE company_id=:tenant AND action=:action',
                                     (self.cid, 'BOOKING_PAYMENT_RECORDED')), 0)
        self.assertEqual(self.scalar('SELECT state FROM reservations WHERE company_id=:tenant AND enquiry_id=:enquiry',
                                     (self.cid, enquiry_id)), 'ENQUIRY_HELD')
        self.clients[0].post('/setup/payment-rules',data={'csrf':self.csrf(),'deposit_type':'percent',
            'deposit_value':'25','full_payment_threshold':'150','balance_due_days':'30'},follow_redirects=False)
        confirmed=self.clients[0].post(f'/operations/enquiries/{enquiry_id}/confirm-payment',
            data=dict(self.payment_payload(),amount='100'),follow_redirects=False)
        self.assertEqual(confirmed.status_code,303)
        booking_id=self.scalar('SELECT booking_id FROM reservations WHERE enquiry_id=:id',(enquiry_id,))
        with fail_action('BOOKING_PAYMENT_RECORDED'):
            response = self.clients[0].post(f'/operations/bookings/{booking_id}/payments',
                data=dict(self.payment_payload(), amount='1'), follow_redirects=False)
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertEqual(self.scalar('SELECT SUM(amount) FROM booking_payments WHERE company_id=:tenant AND booking_id=:booking',
                                     (self.cid, booking_id)), 100)
        beid = int(self.scalar('SELECT id FROM booking_elements WHERE company_id=:tenant AND booking_id=:booking',
                              (self.cid, booking_id)))
        quote = amendment_quote(self.db, self.cid, booking_id, beid, '2038-06-01', '2038-06-04')
        with fail_action('BOOKING_AMENDED'):
            response = self.clients[0].post(f'/operations/bookings/{booking_id}/amend-apply',
                data={'csrf': self.csrf(), 'quote': json.dumps(quote)}, follow_redirects=False)
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertEqual(self.scalar('SELECT total_amount FROM bookings WHERE company_id=:tenant AND id=:booking',
                                     (self.cid, booking_id)), 200)
        with fail_action('BOOKING_CANCELLED'):
            response = self.clients[0].post(f'/operations/bookings/{booking_id}/cancel', data={
                'csrf': self.csrf(), 'reason': 'Customer cancelled', 'refund_decision': 'no_refund',
                'refund_amount': '0', 'financial_note': 'Retain payment', 'acknowledge': 'yes'}, follow_redirects=False)
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertNotEqual(self.scalar('SELECT status FROM bookings WHERE company_id=:tenant AND id=:booking',
                                        (self.cid, booking_id)), 'cancelled')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_cancellations WHERE company_id=:tenant', (self.cid,)), 0)
        response = self.clients[0].post(f'/operations/bookings/{booking_id}/cancel', data={
            'csrf': self.csrf(), 'reason': 'Customer cancelled', 'refund_decision': 'full_refund',
            'refund_amount': '200', 'financial_note': 'Approved refund', 'acknowledge': 'yes'}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        with fail_action('BOOKING_REFUND_RECORDED'):
            response = self.clients[0].post(f'/operations/bookings/{booking_id}/refunds', data={
                'csrf': self.csrf(), 'amount': '100', 'refund_date': '2038-05-02',
                'method': 'Cash', 'reference': 'Receipt', 'acknowledge': 'yes'}, follow_redirects=False)
            self.assertEqual(response.status_code, 500, response.headers.get('location', response.text))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM booking_refunds WHERE company_id=:tenant', (self.cid,)), 0)



if __name__ == '__main__':
    unittest.main(verbosity=2)
