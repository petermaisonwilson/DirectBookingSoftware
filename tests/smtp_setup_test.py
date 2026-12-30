"""Persistent protected SMTP configuration, roles, test actions and isolation."""
import json
import os
import re
import socket
import sys
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from operational_concurrency_test import OperationalJourneyTests
from online.app import COOKIE_NAME
from online.smtp_secrets import decrypt_password, encrypt_password, SecretUnavailable
from online.smtp_settings import saved_settings, _public_socket
from online.webv1_customer_communications import delivery_config
from online.webv1_smtp_settings import PATH
from online.sql import execute_sql


def main():
    fixture=OperationalJourneyTests()
    fixture.setUp()
    try:
        db=fixture.db
        cid=fixture.cid
        client=fixture.clients[0]
        other=TestClient(fixture.app)
        customer=TestClient(fixture.app)
        supervisor=TestClient(fixture.app)
        for c,email,pw in [(other,'operator@riverside.test','Operator013!'),
                            (customer,'customer@forestview.test','Customer013!'),
                            (supervisor,'supervisor@directbooking.test','Supervisor013!')]:
            assert c.post('/login',data=dict(email=email,password=pw),follow_redirects=False).status_code==303
        def ctx(c):
            return db.session_context(c.cookies.get(COOKIE_NAME))
        othercid=int(ctx(other)['company_id'])
        key=Fernet.generate_key().decode()
        secret='Test-only credential & <never show>'
        config=dict(csrf=fixture.csrf(),client_id=str(cid),revision='',host='smtp.example.test',
                    port='465',tls_mode='implicit',sender='sender@example.test',username='user@example.test',password=secret)
        def row(company):
            with db.connect() as c:
                return saved_settings(c,company)
        def post(c,path,data,status):
            response=c.post(path,data=data,follow_redirects=False)
            assert response.status_code==status,(response.status_code,response.text)
            assert secret not in response.text
            return response
        with patch.dict(os.environ,DBS_SMTP_ENCRYPTION_KEY=key,DBS_SMTP_CONFIG_JSON='{}'):
            assert 'Email Configuration' in client.get('/setup').text
            assert client.get(PATH).status_code==200
            assert customer.get(PATH).status_code==403
            assert supervisor.get(PATH).status_code==403
            post(customer,PATH,config,403)
            post(client,PATH,dict(config,csrf='bad'),403)
            post(client,PATH,dict(config,client_id=str(othercid)),409)
            post(client,PATH,dict(config,host='127.0.0.1'),400)
            post(client,PATH,dict(config,port='25'),400)
            post(client,PATH,config,303)
            saved=row(cid)
            assert saved and saved['password_ciphertext'].startswith('fernet:')
            assert secret not in saved['password_ciphertext']
            assert decrypt_password(db,cid,saved['password_ciphertext'])==secret
            try:
                decrypt_password(db,othercid,saved['password_ciphertext'])
                raise AssertionError('Cross-client credential accepted')
            except SecretUnavailable:
                pass
            page=client.get(PATH)
            assert page.status_code==200 and secret not in page.text and saved['password_ciphertext'] not in page.text
            assert saved['sender'] in page.text and 'delivery disabled' in page.text
            assert row(othercid) is None and saved['sender'] not in other.get(PATH).text
            assert delivery_config(cid,db) is None
            # A disabled saved row must override a previous environment identity.
            with patch.dict(os.environ,DBS_SMTP_CONFIG_JSON=json.dumps({str(cid):dict(config,enabled='1')})):
                assert delivery_config(cid,db) is None
            # No stale or cross-tenant submission and no reusing the password with a new host.
            post(client,PATH,dict(config,password='',host='different.example.test',revision=saved['revision']),400)
            post(client,PATH,dict(config,revision='stale'),409)
            # Supervision must be explicitly scoped to the current tenant.
            post(supervisor,f'/support/start/{othercid}',dict(csrf=ctx(supervisor)['csrf_token']),303)
            assert saved['sender'] not in supervisor.get(PATH).text
            post(supervisor,PATH,dict(config,csrf=ctx(supervisor)['csrf_token']),409)
            post(supervisor,f'/support/start/{cid}',dict(csrf=ctx(supervisor)['csrf_token']),303)
            assert saved['sender'] in supervisor.get(PATH).text
            # Test only the saved identity, still disabled for customer emails.
            request=dict(csrf=fixture.csrf(),client_id=str(cid),revision=saved['revision'],nonce=uuid4().hex)
            with patch('online.webv1_smtp_settings.open_authenticated') as connect:
                post(client,PATH+'/test-connection',request,303)
                assert connect.call_count==1 and connect.call_args.args[0]['password']==secret
                post(client,PATH+'/test-connection',request,303)
                assert connect.call_count==1
            assert 'Authenticated TLS connection passed. No email was sent.' in client.get(PATH).text
            request.update(nonce=uuid4().hex,recipient='test@example.test',confirm='yes')
            with patch('online.webv1_smtp_settings.deliver',return_value=('accepted','Test sink accepted')) as transport:
                post(client,PATH+'/send-test',dict(request,confirm='no'),400)
                post(client,PATH+'/send-test',request,303)
                post(client,PATH+'/send-test',request,303)
                assert transport.call_count==1
                assert transport.call_args.kwargs['config']['password']==secret
                assert transport.call_args.args[1]['recipient']=='test@example.test'
            assert 'Test sink accepted' in client.get(PATH).text
            enabled=dict(config,revision=saved['revision'],enabled='1',password='')
            post(client,PATH,enabled,303)
            assert delivery_config(cid,db)['sender']==saved['sender']
            assert row(cid)['password_ciphertext']==saved['password_ciphertext']
            assert delivery_config(othercid,db) is None
            # Wrong hosted key fails closed rather than exposing or replacing the secret.
            with patch.dict(os.environ,DBS_SMTP_ENCRYPTION_KEY=Fernet.generate_key().decode()):
                assert delivery_config(cid,db) is None
                assert 'credentials unavailable' in client.get(PATH).text
            with db.connect() as c:
                audits=execute_sql(c,"SELECT before_json,after_json FROM audit_log WHERE company_id=:cid AND action LIKE 'SMTP_%'",(cid,)).fetchall()
            assert audits and all(secret not in str(a['before_json'])+str(a['after_json']) and saved['password_ciphertext'] not in str(a['before_json'])+str(a['after_json']) for a in audits)
            # Public SMTP checks reject loopback and mixed public/private DNS
            # before any network socket can be opened.
            def record(ip):
                return (socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,465))
            for ips in [['127.0.0.1'],['8.8.8.8','192.168.1.1']]:
                with patch('online.smtp_settings.socket.getaddrinfo',return_value=[record(ip) for ip in ips]),patch('online.smtp_settings.socket.socket') as sock:
                    try:
                        _public_socket('smtp.example.test',465,1,None)
                        raise AssertionError('Private network permitted')
                    except OSError:
                        pass
                    assert sock.call_count==0
        # The Windows local path needs no environment key or plaintext key file.
        if sys.platform=='win32' and db.is_sqlite:
            with patch.dict(os.environ,DBS_SMTP_ENCRYPTION_KEY=''):
                protected=encrypt_password(db,cid,secret)
                assert protected.startswith('dpapi:') and secret not in protected
                assert decrypt_password(db,cid,protected)==secret
                try:
                    decrypt_password(db,othercid,protected)
                    raise AssertionError('Wrong tenant DPAPI credential accepted')
                except SecretUnavailable:
                    pass
        print('SMTP Setup permissions, encrypted credentials, explicit test actions, audit and isolation passed:',db.dialect_name)
    finally:
        fixture.tearDown()


if __name__=='__main__':
    main()
