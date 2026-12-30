"""Exercise the real calendar UI in installed Chrome on the Windows CI runner."""
import re
import socket
import threading
import time
from urllib.request import urlopen

import uvicorn
from playwright.sync_api import sync_playwright
from operational_concurrency_test import OperationalJourneyTests
from online.app import COOKIE_NAME


def authorise_inline(page):
    label = page.locator('label.authorisation-check')
    checkbox = label.locator('input[type="checkbox"]')
    text = label.locator('span')
    box, caption = checkbox.bounding_box(), text.bounding_box()
    assert box and caption
    assert 0 <= caption['x'] - (box['x'] + box['width']) <= 12
    assert abs(box['y'] + box['height']/2 - caption['y'] - caption['height']/2) < 3
    assert box['width'] <= 24
    text.click()
    assert checkbox.is_checked()


def main():
    fixture = OperationalJourneyTests()
    fixture.setUp()
    server = None
    thread = None
    try:
        enquiry = fixture.enquiry()
        rid = fixture.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(fixture.cid,enquiry))
        aid = fixture.scalar('SELECT id FROM reservation_elements WHERE reservation_id=:id',(rid,))
        second = fixture.new_element('Browser additional pitch')
        third = fixture.new_element('Browser blocked pitch')
        unsuitable = fixture.new_element('Browser unsuitable pitch')
        fishing = fixture.new_element('Browser fishing peg')
        from online.sql import execute_sql
        with fixture.db.connect() as c:
            execute_sql(c,"INSERT INTO setup_element_types(company_id,name) VALUES (:tenant,'Fishing')",(fixture.cid,))
            execute_sql(c,"UPDATE setup_elements SET element_type='Fishing',pricing_method='Per day' WHERE company_id=:tenant AND id=:id",(fixture.cid,fishing))
            execute_sql(c,'UPDATE setup_person_limits SET min_count=1,max_count=1 WHERE company_id=:tenant AND element_id=:id',(fixture.cid,fishing))
            execute_sql(c,'UPDATE setup_occupancy SET max_total=1 WHERE company_id=:tenant AND element_id=:id',(fixture.cid,fishing))
            execute_sql(c,'UPDATE setup_occupancy SET max_total=0 WHERE company_id=:tenant AND element_id=:id',(fixture.cid,unsuitable))
        closure = fixture.clients[0].post('/setup/elements/availability/save',data={
            'csrf':fixture.csrf(),'element_id':third,'start_date':'2038-06-02',
            'end_date':'2038-06-03','reason':'Browser test closure'},follow_redirects=False)
        assert closure.status_code == 303
        sock = socket.socket()
        sock.bind(('127.0.0.1',0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(fixture.app,host='127.0.0.1',port=port,log_level='error'))
        thread = threading.Thread(target=server.run,kwargs={'sockets':[sock]},daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{port}'
        deadline = time.monotonic()+20
        while not server.started:
            if time.monotonic() > deadline: raise AssertionError('Browser test application did not start')
            time.sleep(.05)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome',headless=True)
            context = browser.new_context(viewport={'width':1440,'height':1000})
            context.add_cookies([{'name':COOKIE_NAME,'value':fixture.clients[0].cookies.get(COOKIE_NAME),'url':base}])
            page = context.new_page()
            errors = []
            page.on('pageerror',lambda error: errors.append(str(error)))
            # Empty Master Calendar selection must collect a name and party first.
            fixture.clients[0].post('/availability/new-booking',data={'csrf':fixture.csrf()},follow_redirects=False)
            page.goto(base+'/availability/calendar-v2?start=2038-06-14')
            page.locator(f'.element-row[data-element="{second}"] .date-pick[data-date="2038-06-14"]').click()
            page.wait_for_url(re.compile('/availability/start'))
            assert fixture.scalar('SELECT COUNT(*) FROM element_holds WHERE company_id=:tenant',(fixture.cid,)) == 0
            assert page.locator('[name="lead_name"]').input_value() == ''
            assert page.locator('[name="lead_name"]').get_attribute('required') is not None
            assert page.locator('[name="element_type"]').input_value() == 'Camping'
            page.locator('[name="lead_name"]').fill('Calendar Guest')
            page.locator('[name="arrival"]').fill('2038-06-14')
            page.locator('[name="departure"]').fill('2038-06-16')
            page.locator(f'[name="person_{fixture.person}"]').fill('2')
            page.get_by_role('button',name='SEARCH AVAILABILITY',exact=True).click()
            page.wait_for_url(re.compile('/availability/calendar-v2'))
            assert 'party-unsuitable' in page.locator(f'.element-row[data-element="{unsuitable}"]').get_attribute('class')
            row = page.locator(f'.element-row[data-element="{second}"]')
            # Requirements already supplied the dates, so use the offered range.
            # The RESERVE button intentionally covers those selected calendar cells.
            assert page.locator('#arrival-date').input_value() == '2038-06-14'
            assert page.locator('#departure-date').input_value() == '2038-06-16'
            assert row.locator('.selection-action').is_visible()
            row.locator('.selection-action').click()
            page.wait_for_load_state('networkidle')
            assert fixture.scalar('SELECT lead_name FROM element_holds WHERE company_id=:tenant',(fixture.cid,)) == 'Calendar Guest'
            page.get_by_role('link',name='Add New Element',exact=True).first.click()
            assert page.locator('[name="lead_name"]').input_value() == 'Calendar Guest'
            page.locator('[name="element_type"]').select_option('Fishing')
            quantity = page.locator(f'[name="person_{fixture.person}"]')
            assert quantity.input_value() == '1'
            assert quantity.get_attribute('max') == '1'
            assert quantity.evaluate('(input)=>input.checkValidity()')
            assert page.locator('[name="arrival"]').input_value() == '2038-06-14'
            assert page.locator('[name="departure"]').input_value() == '2038-06-16'
            page.get_by_role('button',name='SEARCH AVAILABILITY',exact=True).click()
            page.wait_for_url(re.compile('/availability/calendar-v2'))
            page.locator(f'.element-row[data-element="{fishing}"] .selection-action').click()
            page.wait_for_load_state('networkidle')
            assert fixture.scalar('SELECT p.quantity FROM hold_requirement_people p JOIN element_holds h ON h.id=p.hold_id AND h.company_id=p.company_id WHERE h.company_id=:tenant AND h.element_id=:element AND p.person_type_id=:person',(fixture.cid,second,fixture.person)) == 2
            assert fixture.scalar('SELECT p.quantity FROM hold_requirement_people p JOIN element_holds h ON h.id=p.hold_id AND h.company_id=p.company_id WHERE h.company_id=:tenant AND h.element_id=:element AND p.person_type_id=:person',(fixture.cid,fishing,fixture.person)) == 1
            fixture.clients[0].post('/availability/new-booking',data={'csrf':fixture.csrf()},follow_redirects=False)
            page.goto(base+f'/operations/reservations/{rid}/edit')
            assert f'edit_reservation={rid}' in page.url
            assert page.get_by_role('heading',name='Master Calendar',exact=True).count() == 1
            # The highlighted allocation opens calendar editing, never a new basket.
            page.locator('.cal-bar.reservation-focus a').first.click()
            page.wait_for_url(re.compile(f'edit_allocation={aid}'))
            row = page.locator(f'.element-row[data-element="{fixture.element}"]')
            row.locator('.date-pick[data-date="2038-06-01"]').click()
            row.locator('.date-pick[data-date="2038-06-02"]').click()
            row.locator('.selection-action').click()
            page.wait_for_url(re.compile('details=1'))
            assert page.locator('[name="arrival_date"]').input_value() == '2038-06-01'
            assert page.locator('[name="departure_date"]').input_value() == '2038-06-03'
            assert page.get_by_text('EDIT EVERYTHING',exact=True).count() == 0
            page.get_by_role('link',name='Back to Master Calendar').click()
            # Add via free calendar space, then submit the existing requirements form.
            page.get_by_role('link',name='Add New Element',exact=True).first.click()
            occupied = page.locator(f'.element-row[data-element="{fixture.element}"] .date-pick[data-date="2038-06-01"]')
            assert occupied.count() == 0
            row = page.locator(f'.element-row[data-element="{second}"]')
            row.locator('.date-pick[data-date="2038-06-01"]').click()
            row.locator('.date-pick[data-date="2038-06-02"]').click()
            row.locator('.selection-action').click()
            page.wait_for_url(re.compile('details=1'))
            assert int(page.locator('[name="element_id"]').input_value()) == second
            assert page.locator(f'[name="person_{fixture.person}"]').input_value() == '1'
            page.get_by_role('button',name='Save Element',exact=True).click()
            page.wait_for_url(re.compile(f'edit_reservation={rid}'))
            assert fixture.scalar('SELECT COUNT(*) FROM enquiry_elements WHERE enquiry_id=:id',(enquiry,)) == 2
            assert fixture.scalar('SELECT element_id FROM reservation_elements WHERE id=:id',(aid,)) == fixture.element
            page.get_by_role('link',name='Return to Enquiry',exact=True).click()
            page.wait_for_url(re.compile(f'/operations/reservations/{rid}$'))
            actions=page.locator('.enquiry-actions')
            confirm=actions.get_by_role('button',name='CONFIRM BOOKING',exact=True)
            release=actions.get_by_role('button',name='Release Enquiry',exact=True)
            assert confirm.bounding_box()['x'] < release.bounding_box()['x']
            assert actions.bounding_box()['y'] < page.get_by_role('heading',name='Customer',exact=True).bounding_box()['y']
            confirm.click()
            assert page.get_by_role('heading',name='Confirm Booking',exact=True).count() == 1
            assert fixture.scalar('SELECT COUNT(*) FROM bookings WHERE enquiry_id=:id',(enquiry,)) == 0
            page.goto(base+f'/availability/calendar-v2?edit_reservation={rid}')
            # Selecting endpoints around an occupied day must never offer a save.
            page.get_by_role('link',name='Add New Element',exact=True).first.click()
            dialogs = []
            def accept(dialog):
                dialogs.append(dialog.message)
                dialog.accept()
            page.on('dialog',accept)
            row = page.locator(f'.element-row[data-element="{third}"]')
            row.locator('.date-pick[data-date="2038-06-01"]').click()
            row.locator('.date-pick[data-date="2038-06-03"]').click()
            assert dialogs and 'not available for every day' in dialogs[-1]
            assert row.locator('.selection-action').is_hidden()
            # Review dates show the final service day for fishing, retaining the
            # exclusive boundary used by pricing and inventory after preview/save.
            from online.sql import execute_sql
            with fixture.db.connect() as c:
                execute_sql(c,"UPDATE setup_elements SET pricing_method='Per day' WHERE company_id=:tenant AND id=:id",(fixture.cid,fixture.element))
            page.goto(base+f'/operations/reservations/{rid}/edit?details=1&allocation_id={aid}&chosen_element={fixture.element}&arrival=2038-06-14&departure=2038-06-18')
            assert page.locator('[name="display_departure_date"]').input_value() == '2038-06-17'
            assert page.locator('[name="departure_date"]').input_value() == '2038-06-18'
            page.locator('[name="display_departure_date"]').fill('2038-06-16')
            page.get_by_role('button',name='Calculate provisional price',exact=True).click()
            assert page.locator('[name="display_departure_date"]').input_value() == '2038-06-16'
            assert page.locator('[name="departure_date"]').input_value() == '2038-06-17'
            page.get_by_role('button',name='Save Element',exact=True).click()
            page.wait_for_url(re.compile(f'edit_reservation={rid}'))
            assert fixture.scalar('SELECT departure_date FROM reservation_elements WHERE id=:id',(aid,)) == '2038-06-17'
            page.goto(base+f'/operations/reservations/{rid}/edit?details=1&allocation_id={aid}')
            assert page.locator('[name="display_departure_date"]').input_value() == '2038-06-16'
            page.get_by_role('link',name='Return to Enquiry',exact=True).click()
            summary=page.locator('main').inner_text()
            assert re.search(r'End date changed from \d{2}/\d{2}/2038 to 16/06/2038',summary)
            assert 'Departure: 16/06/2038' in summary
            # Real form submission: correct a receipt, then exercise all refund choices.
            bid = fixture.book(fixture.enquiry())
            finance_rid = fixture.scalar('SELECT id FROM reservations WHERE booking_id=:booking',(bid,))
            page.goto(base+f'/operations/reservations/{finance_rid}')
            payment_amount=page.locator('form[action$="/payments"] input[name="amount"]')
            assert payment_amount.is_disabled()
            assert payment_amount.get_attribute('max') == '0.00'
            assert page.get_by_role('button',name='Record Payment',exact=True).is_disabled()
            page.get_by_role('link',name='Void / Correct',exact=True).first.click()
            page.locator('[name="reason"]').fill('Browser payment typo')
            replacement=page.locator('[name="replacement_amount"]')
            assert replacement.get_attribute('max') == '200.00'
            replacement.fill('200.01')
            assert not replacement.evaluate('(input)=>input.checkValidity()')
            replacement.fill('150')
            page.locator('[name="payment_method_id"]').select_option(str(fixture.cash))
            page.locator('[name="reference"]').fill('Correct receipt')
            authorise_inline(page)
            page.get_by_role('button',name='Save Payment Correction',exact=True).click()
            page.wait_for_url(re.compile(rf'/operations/reservations/{finance_rid}\?'))
            assert 'Voided: Browser payment typo' in page.locator('main').inner_text()
            assert 'Outstanding: €50.00' in page.locator('main').inner_text()
            # Exercise the actual receipt-to-email journey and both independent fonts.
            page.goto(base+'/setup/presentation')
            page.locator('#system-font').select_option('Georgia')
            page.locator('#email-font').select_option('Verdana')
            page.get_by_role('button',name='Save font preferences').click()
            assert 'Georgia' in page.locator('html').evaluate('(el)=>getComputedStyle(el).fontFamily')
            receipt_id=fixture.scalar('SELECT MAX(id) FROM booking_payments WHERE reservation_id=:id',(finance_rid,))
            page.goto(base+f'/operations/reservations/{finance_rid}/documents?kind=payment&payment_id={receipt_id}')
            assert page.get_by_role('heading',name='Payment acknowledgement',exact=True).is_visible()
            assert 'Georgia' in page.locator('body').evaluate('(el)=>getComputedStyle(el).fontFamily')
            page.get_by_role('link',name='Email to customer').click()
            page.wait_for_url(re.compile('#compose-email
            assert 'Correct receipt' in message.input_value()
            assert page.locator('[name="recipient"]').input_value()=='race@example.test'
            assert 'Verdana' in message.evaluate('(el)=>getComputedStyle(el).fontFamily')
            assert abs(message.bounding_box()['width']-page.locator('form[action$="/preview"]').bounding_box()['width'])<3
            assert message.evaluate('(el)=>el.clientHeight / parseFloat(getComputedStyle(el).lineHeight)')>=10
            exact='Keep 2038-05-01 and &amp; exactly'
            message.fill(exact)
            page.get_by_role('button',name='Review email').click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            page.get_by_role('button',name='Cancel',exact=True).click()
            page.wait_for_url(re.compile('/communications'))
            page.get_by_text('Exact message and event history',exact=True).click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            assert not page.url.endswith('#compose-email')
            assert page.locator('#communication-history').bounding_box()['y'] < page.locator('#compose-email').bounding_box()['y']
            page.get_by_role('link',name='Compose current customer document',exact=True).click()
            page.wait_for_url(re.compile('kind=summary#compose-email
            payment_amount=page.locator('form[action$="/payments"] input[name="amount"]')
            assert payment_amount.get_attribute('max') == '50.00'
            payment_amount.fill('50.01')
            assert not payment_amount.evaluate('(input)=>input.checkValidity()')
            payment_amount.fill('50')
            assert payment_amount.evaluate('(input)=>input.checkValidity()')
            for index,decision in enumerate(('full_refund','partial_refund','no_refund')):
                if index:
                    bid = fixture.book(fixture.enquiry())
                    finance_rid = fixture.scalar('SELECT id FROM reservations WHERE booking_id=:booking',(bid,))
                page.goto(base+f'/operations/reservations/{finance_rid}/cancel')
                choice=page.locator('[name="refund_decision"]')
                amount=page.locator('[name="refund_amount"]')
                choice.select_option('full_refund')
                assert amount.input_value() == ('150.00' if index==0 else '200.00')
                assert amount.get_attribute('readonly') is not None
                choice.select_option('partial_refund')
                assert amount.input_value() == ''
                assert amount.get_attribute('readonly') is None
                amount.fill('50')
                assert amount.evaluate('(input)=>input.checkValidity()')
                choice.select_option('no_refund')
                assert amount.input_value() == '0.00'
                choice.select_option(decision)
                if decision=='partial_refund':amount.fill('50')
                page.locator('[name="reason"]').fill('Browser cancellation')
                page.locator('[name="financial_note"]').fill('Approved customer choice')
                authorise_inline(page)
                page.get_by_role('button',name='Confirm Permanent Cancellation',exact=True).click()
                page.wait_for_url(re.compile(rf'/operations/reservations/{finance_rid}\?'))
                assert 'Cancelled — permanent' in page.locator('main').inner_text()
                expected=(150,50,0)[index]
                assert fixture.scalar('SELECT refund_amount FROM booking_cancellations WHERE booking_id=:booking',(bid,)) == expected
                if index==0:
                    authorise_inline(page)  # Completed-refund settlement uses the same inline label.
                    page.locator('[name="acknowledge"]').uncheck()
            assert not errors, errors
            print('Chrome calendar reservation edit, add, occupied dates and range-gap safeguards passed.')
            browser.close()
    finally:
        if server: server.should_exit = True
        if thread: thread.join(timeout=10)
        fixture.tearDown()


if __name__ == '__main__':
    main()
))
            message=page.locator('#email-message')
            assert 'Correct receipt' in message.input_value()
            assert page.locator('[name="recipient"]').input_value()=='race@example.test'
            assert 'Verdana' in message.evaluate('(el)=>getComputedStyle(el).fontFamily')
            assert abs(message.bounding_box()['width']-page.locator('form[action$="/preview"]').bounding_box()['width'])<3
            assert message.evaluate('(el)=>el.clientHeight / parseFloat(getComputedStyle(el).lineHeight)')>=10
            exact='Keep 2038-05-01 and &amp; exactly'
            message.fill(exact)
            page.get_by_role('button',name='Review email').click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            page.get_by_role('button',name='Cancel',exact=True).click()
            page.wait_for_url(re.compile('/communications'))
            page.get_by_text('Exact message and event history',exact=True).click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            page.goto(base+f'/operations/reservations/{finance_rid}')
            payment_amount=page.locator('form[action$="/payments"] input[name="amount"]')
            assert payment_amount.get_attribute('max') == '50.00'
            payment_amount.fill('50.01')
            assert not payment_amount.evaluate('(input)=>input.checkValidity()')
            payment_amount.fill('50')
            assert payment_amount.evaluate('(input)=>input.checkValidity()')
            for index,decision in enumerate(('full_refund','partial_refund','no_refund')):
                if index:
                    bid = fixture.book(fixture.enquiry())
                    finance_rid = fixture.scalar('SELECT id FROM reservations WHERE booking_id=:booking',(bid,))
                page.goto(base+f'/operations/reservations/{finance_rid}/cancel')
                choice=page.locator('[name="refund_decision"]')
                amount=page.locator('[name="refund_amount"]')
                choice.select_option('full_refund')
                assert amount.input_value() == ('150.00' if index==0 else '200.00')
                assert amount.get_attribute('readonly') is not None
                choice.select_option('partial_refund')
                assert amount.input_value() == ''
                assert amount.get_attribute('readonly') is None
                amount.fill('50')
                assert amount.evaluate('(input)=>input.checkValidity()')
                choice.select_option('no_refund')
                assert amount.input_value() == '0.00'
                choice.select_option(decision)
                if decision=='partial_refund':amount.fill('50')
                page.locator('[name="reason"]').fill('Browser cancellation')
                page.locator('[name="financial_note"]').fill('Approved customer choice')
                authorise_inline(page)
                page.get_by_role('button',name='Confirm Permanent Cancellation',exact=True).click()
                page.wait_for_url(re.compile(rf'/operations/reservations/{finance_rid}\?'))
                assert 'Cancelled — permanent' in page.locator('main').inner_text()
                expected=(150,50,0)[index]
                assert fixture.scalar('SELECT refund_amount FROM booking_cancellations WHERE booking_id=:booking',(bid,)) == expected
                if index==0:
                    authorise_inline(page)  # Completed-refund settlement uses the same inline label.
                    page.locator('[name="acknowledge"]').uncheck()
            assert not errors, errors
            print('Chrome calendar reservation edit, add, occupied dates and range-gap safeguards passed.')
            browser.close()
    finally:
        if server: server.should_exit = True
        if thread: thread.join(timeout=10)
        fixture.tearDown()


if __name__ == '__main__':
    main()
))
            assert page.locator('[name="subject"]').input_value()
            assert page.locator('#compose-email').evaluate('(el)=>{const r=el.getBoundingClientRect();return r.top>=-2 && r.top<window.innerHeight}')
            page.get_by_role('link',name='Free-text email',exact=True).click()
            page.wait_for_url(re.compile('/communications#compose-email
            payment_amount=page.locator('form[action$="/payments"] input[name="amount"]')
            assert payment_amount.get_attribute('max') == '50.00'
            payment_amount.fill('50.01')
            assert not payment_amount.evaluate('(input)=>input.checkValidity()')
            payment_amount.fill('50')
            assert payment_amount.evaluate('(input)=>input.checkValidity()')
            for index,decision in enumerate(('full_refund','partial_refund','no_refund')):
                if index:
                    bid = fixture.book(fixture.enquiry())
                    finance_rid = fixture.scalar('SELECT id FROM reservations WHERE booking_id=:booking',(bid,))
                page.goto(base+f'/operations/reservations/{finance_rid}/cancel')
                choice=page.locator('[name="refund_decision"]')
                amount=page.locator('[name="refund_amount"]')
                choice.select_option('full_refund')
                assert amount.input_value() == ('150.00' if index==0 else '200.00')
                assert amount.get_attribute('readonly') is not None
                choice.select_option('partial_refund')
                assert amount.input_value() == ''
                assert amount.get_attribute('readonly') is None
                amount.fill('50')
                assert amount.evaluate('(input)=>input.checkValidity()')
                choice.select_option('no_refund')
                assert amount.input_value() == '0.00'
                choice.select_option(decision)
                if decision=='partial_refund':amount.fill('50')
                page.locator('[name="reason"]').fill('Browser cancellation')
                page.locator('[name="financial_note"]').fill('Approved customer choice')
                authorise_inline(page)
                page.get_by_role('button',name='Confirm Permanent Cancellation',exact=True).click()
                page.wait_for_url(re.compile(rf'/operations/reservations/{finance_rid}\?'))
                assert 'Cancelled — permanent' in page.locator('main').inner_text()
                expected=(150,50,0)[index]
                assert fixture.scalar('SELECT refund_amount FROM booking_cancellations WHERE booking_id=:booking',(bid,)) == expected
                if index==0:
                    authorise_inline(page)  # Completed-refund settlement uses the same inline label.
                    page.locator('[name="acknowledge"]').uncheck()
            assert not errors, errors
            print('Chrome calendar reservation edit, add, occupied dates and range-gap safeguards passed.')
            browser.close()
    finally:
        if server: server.should_exit = True
        if thread: thread.join(timeout=10)
        fixture.tearDown()


if __name__ == '__main__':
    main()
))
            message=page.locator('#email-message')
            assert 'Correct receipt' in message.input_value()
            assert page.locator('[name="recipient"]').input_value()=='race@example.test'
            assert 'Verdana' in message.evaluate('(el)=>getComputedStyle(el).fontFamily')
            assert abs(message.bounding_box()['width']-page.locator('form[action$="/preview"]').bounding_box()['width'])<3
            assert message.evaluate('(el)=>el.clientHeight / parseFloat(getComputedStyle(el).lineHeight)')>=10
            exact='Keep 2038-05-01 and &amp; exactly'
            message.fill(exact)
            page.get_by_role('button',name='Review email').click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            page.get_by_role('button',name='Cancel',exact=True).click()
            page.wait_for_url(re.compile('/communications'))
            page.get_by_text('Exact message and event history',exact=True).click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            page.goto(base+f'/operations/reservations/{finance_rid}')
            payment_amount=page.locator('form[action$="/payments"] input[name="amount"]')
            assert payment_amount.get_attribute('max') == '50.00'
            payment_amount.fill('50.01')
            assert not payment_amount.evaluate('(input)=>input.checkValidity()')
            payment_amount.fill('50')
            assert payment_amount.evaluate('(input)=>input.checkValidity()')
            for index,decision in enumerate(('full_refund','partial_refund','no_refund')):
                if index:
                    bid = fixture.book(fixture.enquiry())
                    finance_rid = fixture.scalar('SELECT id FROM reservations WHERE booking_id=:booking',(bid,))
                page.goto(base+f'/operations/reservations/{finance_rid}/cancel')
                choice=page.locator('[name="refund_decision"]')
                amount=page.locator('[name="refund_amount"]')
                choice.select_option('full_refund')
                assert amount.input_value() == ('150.00' if index==0 else '200.00')
                assert amount.get_attribute('readonly') is not None
                choice.select_option('partial_refund')
                assert amount.input_value() == ''
                assert amount.get_attribute('readonly') is None
                amount.fill('50')
                assert amount.evaluate('(input)=>input.checkValidity()')
                choice.select_option('no_refund')
                assert amount.input_value() == '0.00'
                choice.select_option(decision)
                if decision=='partial_refund':amount.fill('50')
                page.locator('[name="reason"]').fill('Browser cancellation')
                page.locator('[name="financial_note"]').fill('Approved customer choice')
                authorise_inline(page)
                page.get_by_role('button',name='Confirm Permanent Cancellation',exact=True).click()
                page.wait_for_url(re.compile(rf'/operations/reservations/{finance_rid}\?'))
                assert 'Cancelled — permanent' in page.locator('main').inner_text()
                expected=(150,50,0)[index]
                assert fixture.scalar('SELECT refund_amount FROM booking_cancellations WHERE booking_id=:booking',(bid,)) == expected
                if index==0:
                    authorise_inline(page)  # Completed-refund settlement uses the same inline label.
                    page.locator('[name="acknowledge"]').uncheck()
            assert not errors, errors
            print('Chrome calendar reservation edit, add, occupied dates and range-gap safeguards passed.')
            browser.close()
    finally:
        if server: server.should_exit = True
        if thread: thread.join(timeout=10)
        fixture.tearDown()


if __name__ == '__main__':
    main()
))
            assert page.locator('[name="subject"]').input_value()==''
            assert page.locator('#compose-email').evaluate('(el)=>{const r=el.getBoundingClientRect();return r.top>=-2 && r.top<window.innerHeight}')
            page.goto(base+f'/operations/reservations/{finance_rid}')
            payment_amount=page.locator('form[action$="/payments"] input[name="amount"]')
            assert payment_amount.get_attribute('max') == '50.00'
            payment_amount.fill('50.01')
            assert not payment_amount.evaluate('(input)=>input.checkValidity()')
            payment_amount.fill('50')
            assert payment_amount.evaluate('(input)=>input.checkValidity()')
            for index,decision in enumerate(('full_refund','partial_refund','no_refund')):
                if index:
                    bid = fixture.book(fixture.enquiry())
                    finance_rid = fixture.scalar('SELECT id FROM reservations WHERE booking_id=:booking',(bid,))
                page.goto(base+f'/operations/reservations/{finance_rid}/cancel')
                choice=page.locator('[name="refund_decision"]')
                amount=page.locator('[name="refund_amount"]')
                choice.select_option('full_refund')
                assert amount.input_value() == ('150.00' if index==0 else '200.00')
                assert amount.get_attribute('readonly') is not None
                choice.select_option('partial_refund')
                assert amount.input_value() == ''
                assert amount.get_attribute('readonly') is None
                amount.fill('50')
                assert amount.evaluate('(input)=>input.checkValidity()')
                choice.select_option('no_refund')
                assert amount.input_value() == '0.00'
                choice.select_option(decision)
                if decision=='partial_refund':amount.fill('50')
                page.locator('[name="reason"]').fill('Browser cancellation')
                page.locator('[name="financial_note"]').fill('Approved customer choice')
                authorise_inline(page)
                page.get_by_role('button',name='Confirm Permanent Cancellation',exact=True).click()
                page.wait_for_url(re.compile(rf'/operations/reservations/{finance_rid}\?'))
                assert 'Cancelled — permanent' in page.locator('main').inner_text()
                expected=(150,50,0)[index]
                assert fixture.scalar('SELECT refund_amount FROM booking_cancellations WHERE booking_id=:booking',(bid,)) == expected
                if index==0:
                    authorise_inline(page)  # Completed-refund settlement uses the same inline label.
                    page.locator('[name="acknowledge"]').uncheck()
            assert not errors, errors
            print('Chrome calendar reservation edit, add, occupied dates and range-gap safeguards passed.')
            browser.close()
    finally:
        if server: server.should_exit = True
        if thread: thread.join(timeout=10)
        fixture.tearDown()


if __name__ == '__main__':
    main()
))
            message=page.locator('#email-message')
            assert 'Correct receipt' in message.input_value()
            assert page.locator('[name="recipient"]').input_value()=='race@example.test'
            assert 'Verdana' in message.evaluate('(el)=>getComputedStyle(el).fontFamily')
            assert abs(message.bounding_box()['width']-page.locator('form[action$="/preview"]').bounding_box()['width'])<3
            assert message.evaluate('(el)=>el.clientHeight / parseFloat(getComputedStyle(el).lineHeight)')>=10
            exact='Keep 2038-05-01 and &amp; exactly'
            message.fill(exact)
            page.get_by_role('button',name='Review email').click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            page.get_by_role('button',name='Cancel',exact=True).click()
            page.wait_for_url(re.compile('/communications'))
            page.get_by_text('Exact message and event history',exact=True).click()
            assert page.locator('pre[data-exact-message]').inner_text()==exact
            page.goto(base+f'/operations/reservations/{finance_rid}')
            payment_amount=page.locator('form[action$="/payments"] input[name="amount"]')
            assert payment_amount.get_attribute('max') == '50.00'
            payment_amount.fill('50.01')
            assert not payment_amount.evaluate('(input)=>input.checkValidity()')
            payment_amount.fill('50')
            assert payment_amount.evaluate('(input)=>input.checkValidity()')
            for index,decision in enumerate(('full_refund','partial_refund','no_refund')):
                if index:
                    bid = fixture.book(fixture.enquiry())
                    finance_rid = fixture.scalar('SELECT id FROM reservations WHERE booking_id=:booking',(bid,))
                page.goto(base+f'/operations/reservations/{finance_rid}/cancel')
                choice=page.locator('[name="refund_decision"]')
                amount=page.locator('[name="refund_amount"]')
                choice.select_option('full_refund')
                assert amount.input_value() == ('150.00' if index==0 else '200.00')
                assert amount.get_attribute('readonly') is not None
                choice.select_option('partial_refund')
                assert amount.input_value() == ''
                assert amount.get_attribute('readonly') is None
                amount.fill('50')
                assert amount.evaluate('(input)=>input.checkValidity()')
                choice.select_option('no_refund')
                assert amount.input_value() == '0.00'
                choice.select_option(decision)
                if decision=='partial_refund':amount.fill('50')
                page.locator('[name="reason"]').fill('Browser cancellation')
                page.locator('[name="financial_note"]').fill('Approved customer choice')
                authorise_inline(page)
                page.get_by_role('button',name='Confirm Permanent Cancellation',exact=True).click()
                page.wait_for_url(re.compile(rf'/operations/reservations/{finance_rid}\?'))
                assert 'Cancelled — permanent' in page.locator('main').inner_text()
                expected=(150,50,0)[index]
                assert fixture.scalar('SELECT refund_amount FROM booking_cancellations WHERE booking_id=:booking',(bid,)) == expected
                if index==0:
                    authorise_inline(page)  # Completed-refund settlement uses the same inline label.
                    page.locator('[name="acknowledge"]').uncheck()
            assert not errors, errors
            print('Chrome calendar reservation edit, add, occupied dates and range-gap safeguards passed.')
            browser.close()
    finally:
        if server: server.should_exit = True
        if thread: thread.join(timeout=10)
        fixture.tearDown()


if __name__ == '__main__':
    main()
