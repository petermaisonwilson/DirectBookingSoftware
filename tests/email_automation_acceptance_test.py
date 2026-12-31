"""Deterministic scheduler acceptance on SQLite and genuine PostgreSQL."""
from datetime import datetime, timezone
import re
from unittest.mock import patch

from operational_concurrency_test import OperationalJourneyTests
from online.email_automation import run_cycle
from online.sql import execute_sql


def main():
    f=OperationalJourneyTests();f.setUp()
    try:
        client=f.clients[0];cid=f.cid;db=f.db;csrf=f.csrf()
        path='/setup/email-templates'
        # Fixture configuration only: permit a first partial payment.
        with db.connect() as c:
            execute_sql(c,'UPDATE payment_rules SET always_require_full_payment=0,deposit_type=:kind,deposit_value=50,balance_due_days=30 WHERE company_id=:tenant',('fixed',cid))
        enquiry=f.enquiry()
        rid=int(f.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(cid,enquiry)))
        url=f'/operations/reservations/{rid}/communications'
        default=dict(csrf=csrf,subject='Booking {{booking_reference}}',body='Hello {{customer_first_name}}',
            active='yes',auto_enabled='yes',auto_authorise='yes',auto_trigger='booking_confirmed',auto_timing='immediate',
            auto_days='0',auto_time='09:00',auto_timezone='UTC',auto_status='CONFIRMED',auto_payment='any',
            auto_repeat_days='0',copy_recipients='office@example.test')
        def create(name,**kw):
            data=dict(default,name=name,**kw)
            response=client.post(path,data=data,follow_redirects=False)
            assert response.status_code==303,response.text
            return re.search(r'edit=([a-f0-9]+)',response.headers['location']).group(1)
        assert client.post(path,data=dict(default,name='Unapproved',auto_authorise='')).status_code==400
        assert client.post(path,data=dict(default,name='Impossible',auto_timing='before')).status_code==400
        assert client.post(path,data=dict(default,name='Wrong field',body='{{payment_amount}}')).status_code==400
        old=create('No retrospective enquiry',auto_trigger='enquiry_created',auto_status='any')
        confirmation=create('Auto booking confirmation',active='')
        deposit=create('Auto deposit',auto_trigger='deposit_received',body='Deposit {{payment_amount}} received')
        balance=create('Auto balance',auto_trigger='balance_received',body='Balance {{payment_amount}} received')
        remind=create('Balance chaser',auto_trigger='arrival',auto_timing='before',auto_days='10',
            auto_payment='outstanding',auto_repeat_days='2')
        expired=create('Past due',auto_trigger='arrival',auto_timing='before',auto_days='12',auto_payment='outstanding')
        assert client.get(url,params={'template_id':confirmation}).status_code==404
        with patch('online.webv1_customer_communications.deliver',return_value=('accepted','Test transport accepted')) as transport:
            assert run_cycle(db,company_id=cid)==0 and transport.call_count==0
            converted=client.post(f'/operations/reservations/{rid}/confirm-payment',
                                  data=dict(f.payment_payload(),amount='50'),follow_redirects=False)
            assert converted.status_code==303,converted.text
            now=datetime.now(timezone.utc)
            # Two workers race on exactly the same event; one durable claim per rule.
            results=f.race([lambda:run_cycle(db,now,company_id=cid),lambda:run_cycle(db,now,company_id=cid)])
            assert sum(results)==2 and transport.call_count==2,results
            payloads=[x.args[1] for x in transport.call_args_list]
            assert {x['template_id'] for x in payloads}=={confirmation,deposit}
            assert all(x['send_mode']=='automatic' and x['copy_recipients']==['office@example.test'] for x in payloads)
            assert any('EUR 50.00' in x['message'] for x in payloads)
            assert run_cycle(db,now,company_id=cid)==0 and transport.call_count==2
            assert 'Automatic —' in client.get(url).text
            # A 10-day pre-arrival reminder is due on May 22, then every two days.
            def day(d):return datetime(2038,5,d,9,1,tzinfo=timezone.utc)
            assert run_cycle(db,day(21),company_id=cid)==0
            assert run_cycle(db,day(22),company_id=cid)==1 and transport.call_count==3
            assert run_cycle(db,day(22),company_id=cid)==0
            assert run_cycle(db,day(24),company_id=cid)==1 and transport.call_count==4
            # The missed old due date is visible, not sent late.
            assert f.scalar('SELECT COUNT(*) FROM email_automation_dispatches WHERE company_id=:tenant AND template_id=:template AND outcome=:outcome',(cid,expired,'expired'))==1
            paid=client.post(f'/operations/reservations/{rid}/payments',
                data=dict(f.payment_payload(),amount='150'),follow_redirects=False)
            assert paid.status_code==303,paid.text
            now=datetime.now(timezone.utc)
            assert run_cycle(db,now,company_id=cid)==1 and transport.call_count==5
            assert transport.call_args.args[1]['template_id']==balance
            assert run_cycle(db,day(26),company_id=cid)==0 and transport.call_count==5
            assert f.scalar('SELECT COUNT(*) FROM email_automation_dispatches WHERE company_id=:tenant AND template_id=:template',(cid,old))==0
            page=client.get(path).text
            assert 'Recent automatic sending results' in page and 'expired' in page and 'Test transport accepted' in page
            assert 'Auto balance' in client.get(url).text
        print('Automation opt-in, history, tenant-scoped claims, event and scheduled sends, repeat/stop and expiry passed:',db.dialect_name)
    finally:
        f.tearDown()


if __name__=='__main__':
    main()
