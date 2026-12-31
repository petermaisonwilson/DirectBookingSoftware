"""Real loopback SMTP with verified TLS; never sends or relays external mail.

Both database backends exercise the same HTTP approval path and provider events.
The disposable SMTP server owns no routing or delivery capability.
"""
import base64
from contextlib import contextmanager
from email import policy
from email.parser import BytesParser
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from operational_concurrency_test import OperationalJourneyTests
from online.sql import execute_sql
from online.webv1_customer_communications import delivery_config


class SinkHandler(socketserver.BaseRequestHandler):
    def handle(self):
        sink=self.server
        conn=self.request
        conn.settimeout(8)
        reader=None
        encrypted=False
        authenticated=False
        try:
            if sink.mode=='implicit':
                conn=sink.tls.wrap_socket(conn,server_side=True)
                encrypted=True
            reader=conn.makefile('rb')
            def reply(line):
                conn.sendall(line+b'\r\n')
            reply(b'220 loopback SMTP test sink')
            while True:
                line=reader.readline(65536)
                if not line:
                    return
                command=line.rstrip(b'\r\n')
                upper=command.upper()
                if upper.startswith(b'EHLO '):
                    reply(b'250-loopback')
                    if encrypted:
                        reply(b'250 AUTH PLAIN')
                    else:
                        reply(b'250 STARTTLS')
                elif upper==b'STARTTLS' and not encrypted:
                    reply(b'220 Begin TLS')
                    reader.close()
                    conn=sink.tls.wrap_socket(conn,server_side=True)
                    encrypted=True
                    reader=conn.makefile('rb')
                elif upper.startswith(b'AUTH PLAIN ') and encrypted:
                    auth=base64.b64decode(command.split(b' ',2)[2])
                    if auth==b'\x00loopback-user\x00loopback-password' and sink.behavior!='auth_reject':
                        authenticated=True
                        sink.authenticated+=1
                        reply(b'235 Authentication accepted')
                    else:
                        reply(b'535 Authentication refused')
                elif upper.startswith(b'MAIL FROM:') and authenticated:
                    sink.envelopes.append([command])
                    reply(b'250 Sender accepted')
                elif upper.startswith(b'RCPT TO:') and authenticated:
                    sink.envelopes[-1].append(command)
                    if sink.behavior=='copy_reject' and b'copy@example.test' in command.lower():
                        reply(b'550 Copy recipient refused')
                    else:
                        reply(b'250 Recipient accepted')
                elif upper==b'DATA' and authenticated:
                    reply(b'354 Send message')
                    body=[]
                    while True:
                        row=reader.readline(65536)
                        if not row:
                            return
                        if row==b'.\r\n':
                            break
                        body.append(row[1:] if row.startswith(b'..') else row)
                    sink.attempts.append(BytesParser(policy=policy.default).parsebytes(b''.join(body)))
                    if sink.behavior=='data_disconnect':
                        return
                    if sink.behavior=='data_reject':
                        reply(b'554 Message rejected')
                    else:
                        sink.accepted.append(sink.attempts[-1])
                        reply(b'250 Message accepted')
                elif upper==b'RSET':
                    reply(b'250 Reset')
                elif upper==b'QUIT':
                    if sink.behavior!='quit_disconnect':
                        reply(b'221 Closing')
                    return
                else:
                    reply(b'503 Unexpected command')
        except (OSError,ssl.SSLError):
            # Includes the deliberate certificate/connection failure tests.
            return
        finally:
            if reader is not None:
                reader.close()
            conn.close()


@contextmanager
def smtp_sink(tls,mode):
    with socketserver.TCPServer(('127.0.0.1',0),SinkHandler) as server:
        server.tls=tls
        server.mode=mode
        server.behavior='accept'
        server.authenticated=0
        server.envelopes=[]
        server.attempts=[]
        server.accepted=[]
        thread=Thread(target=server.serve_forever,daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=10)


def main():
    fixture=OperationalJourneyTests()
    fixture.setUp()
    try:
        enquiry=fixture.enquiry()
        rid=fixture.scalar('SELECT id FROM reservations WHERE company_id=:tenant AND enquiry_id=:id',(fixture.cid,enquiry))
        cid=fixture.cid
        client=fixture.clients[0]
        path=f'/operations/reservations/{rid}/communications'
        csrf=fixture.csrf()
        # Separate ID exists but has no configured provider; never fall back.
        other_cid=fixture.scalar('SELECT id FROM companies WHERE id<>:id',(cid,))
        message='Test-only approved text.\nLiteral &amp; and <markup>\n.Second line'
        subject='SMTP isolated acceptance 2038-05-01'
        recipient='recipient@example.test'
        sender='sender@example.test'

        def preview():
            r=client.post(path+'/preview',data=dict(csrf=csrf,kind='free',recipient=recipient,
                                                   subject=subject,message=message))
            assert r.status_code==200,r.text
            assert 'loopback-password' not in r.text and 'loopback-user' not in r.text
            return re.search(r'name="reference" value="([a-f0-9]+)"',r.text).group(1)

        def decide(ref,choice='send',status=303):
            r=client.post(path+'/decision',data=dict(csrf=csrf,reference=ref,decision=choice),follow_redirects=False)
            assert r.status_code==status,r.text
            return r

        def events(ref):
            with fixture.db.connect() as c:
                rows=execute_sql(c,'SELECT event_type,details_json FROM reservation_history WHERE company_id=:tenant AND reservation_id=:rid ORDER BY id',(cid,rid)).fetchall()
            return [(row['event_type'],json.loads(row['details_json'])['after']) for row in rows
                    if (json.loads(row['details_json']).get('after') or {}).get('reference')==ref]

        def result(ref,outcome,from_address=sender):
            trail=events(ref)
            assert [x[0] for x in trail]==['COMMUNICATION_PREVIEW','COMMUNICATION_APPROVED','COMMUNICATION_RESULT'],trail
            assert trail[0][1]['message']==message and trail[0][1]['subject']==subject
            assert trail[1][1]['sender']==from_address
            assert trail[2][1]['sender']==from_address and trail[2][1]['outcome']==outcome,trail
            assert trail[1][1]['message_id']==trail[2][1]['message_id']
            assert 'loopback-password' not in json.dumps(trail) and 'loopback-user' not in json.dumps(trail)

        with TemporaryDirectory() as temp:
            crt=Path(temp)/'loopback.crt'
            key=Path(temp)/'loopback.key'
            generated=subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes',
                '-days','1','-subj','/CN=127.0.0.1','-addext','subjectAltName=IP:127.0.0.1,DNS:smtp.example.test',
                '-addext','basicConstraints=critical,CA:TRUE','-keyout',str(key),'-out',str(crt)],
                capture_output=True,text=True)
            assert generated.returncode==0,generated.stderr
            tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(crt,key)
            for mode in ('implicit','starttls'):
                with smtp_sink(tls,mode) as sink:
                    config=dict(host='127.0.0.1',port=sink.server_address[1],tls_mode=mode,
                                sender=sender,username='loopback-user',password='loopback-password')
                    env=dict(DBS_SMTP_CONFIG_JSON=json.dumps({str(cid):config}),SSL_CERT_FILE=str(crt))
                    with patch.dict(os.environ,env):
                        assert delivery_config(other_cid) is None
                        assert delivery_config(cid)['sender']==sender
                        assert 'Configured sender: '+sender in client.get(path).text
                        cancelled=preview()
                        decide(cancelled,'cancel')
                        assert sink.authenticated==0
                        decide(cancelled)
                        assert sink.authenticated==0
                        ref=preview()
                        assert sink.authenticated==0
                        decide(ref)
                        result(ref,'accepted')
                        decide(ref)
                        assert sink.authenticated==1 and len(sink.accepted)==1
                        wire=sink.accepted[0]
                        assert wire['From']==sender and wire['To']==recipient and wire['Subject']==subject
                        assert wire['Message-ID']==f'<{ref}@example.test>'
                        assert wire.get_body(preferencelist=('plain',)).get_content().replace('\r\n','\n').rstrip('\n')==message
                        html=wire.get_body(preferencelist=('html',)).get_content()
                        assert '&amp;amp; and &lt;markup&gt;' in html
                        assert sink.envelopes[0][0].lower().startswith(b'mail from:<sender@example.test>')
                        assert sink.envelopes[0][1].lower().startswith(b'rcpt to:<recipient@example.test>')
                        history=client.get(path).text
                        assert sender in history and recipient in history and ref in history
                        assert 'Accepted by the mail provider; inbox delivery is not guaranteed.' in history
                        assert 'loopback-password' not in history
                        # Copy/resend creates a new approval and new SMTP Message-ID.
                        copied=client.get(path,params={'resend':ref})
                        assert copied.status_code==200 and len(sink.accepted)==1
                        assert subject in copied.text and 'Literal &amp;amp; and &lt;markup&gt;' in copied.text
                        renewed=preview()
                        decide(renewed)
                        assert len(sink.accepted)==2 and sink.accepted[-1]['Message-ID']!=wire['Message-ID']
                        result(renewed,'accepted')
                        # A sender change must invalidate the old preview.
                        stale=preview()
                        changed=dict(config,sender='changed@example.test')
                        with patch.dict(os.environ,DBS_SMTP_CONFIG_JSON=json.dumps({str(cid):changed})):
                            decide(stale,status=409)
                        assert len(events(stale))==1 and len(sink.accepted)==2
                        # Explicit SMTP authentication / DATA rejection, a lost
                        # DATA reply, and successful DATA followed by failed QUIT.
                        for behavior,outcome in [('auth_reject','not_sent'),('data_reject','not_sent'),
                                                 ('data_disconnect','uncertain'),('quit_disconnect','accepted')]:
                            sink.behavior=behavior
                            ref=preview()
                            decide(ref)
                            result(ref,outcome)
                            attempts=len(sink.attempts)
                            decide(ref)
                            assert len(sink.attempts)==attempts
                        assert len(sink.accepted)==3
                        # TLS must not accept an untrusted certificate or send credentials.
                        before=sink.authenticated
                        with patch.dict(os.environ,SSL_CERT_FILE=str(Path(temp)/'missing-ca.pem')):
                            ref=preview()
                            decide(ref)
                            result(ref,'not_sent')
                        assert sink.authenticated==before
            with patch.dict(os.environ,DBS_SMTP_CONFIG_JSON='{}'):
                ref=preview()
                decide(ref)
                result(ref,'not_sent',None)

            # Exercise the actual persisted Setup credential path through TLS.
            # Only the test's socket destination is redirected to the sink;
            # SMTP, certificate hostname verification, authentication and DATA
            # are real. Private-address rejection is separately tested.
            from cryptography.fernet import Fernet
            from online.webv1_smtp_settings import PATH
            from online.smtp_settings import saved_settings
            with smtp_sink(tls,'implicit') as sink:
                with patch.dict(os.environ,DBS_SMTP_CONFIG_JSON='{}',DBS_SMTP_ENCRYPTION_KEY=Fernet.generate_key().decode(),SSL_CERT_FILE=str(crt)), patch(
                    'online.smtp_settings._public_socket',side_effect=lambda host,port,timeout,source_address:socket.create_connection(('127.0.0.1',sink.server_address[1]),timeout)):
                    settings=dict(csrf=csrf,client_id=str(cid),revision='',host='smtp.example.test',port='465',tls_mode='implicit',
                                  sender=sender,username='loopback-user',password='loopback-password')
                    saved=client.post(PATH,data=settings,follow_redirects=False)
                    assert saved.status_code==303,saved.text
                    with fixture.db.connect() as c:
                        row=saved_settings(c,cid)
                    action=dict(csrf=csrf,client_id=str(cid),revision=row['revision'],nonce='a'*32)
                    assert client.post(PATH+'/test-connection',data=action,follow_redirects=False).status_code==303
                    assert sink.authenticated==1 and not sink.accepted
                    action.update(nonce='b'*32,recipient=recipient,confirm='yes')
                    assert client.post(PATH+'/send-test',data=action,follow_redirects=False).status_code==303
                    assert len(sink.accepted)==1 and sink.accepted[0]['Subject']=='DBS SMTP test'
                    assert delivery_config(cid,fixture.db) is None
                    settings.update(revision=row['revision'],enabled='1',password='')
                    assert client.post(PATH,data=settings,follow_redirects=False).status_code==303
                    ref=preview()
                    decide(ref)
                    result(ref,'accepted')
                    assert len(sink.accepted)==2 and sink.accepted[-1]['Message-ID']==f'<{ref}@example.test>'
                    from online.webv1_customer_communications import deliver
                    configured=delivery_config(cid,fixture.db)
                    payload=dict(recipient=recipient,subject='Test BCC',message='Isolated copy delivery',
                                 reference='bcc-test',copy_recipients=['copy@example.test'])
                    outcome,label=deliver(cid,payload,config=configured)
                    assert outcome=='accepted' and len(sink.accepted)==3
                    assert sink.accepted[-1]['Bcc'] is None
                    assert sink.accepted[-1]['To']==recipient
                    assert any(b'copy@example.test' in x.lower() for x in sink.envelopes[-1])
                    sink.behavior='copy_reject'
                    outcome,label=deliver(cid,dict(payload,reference='bcc-partial'),config=configured)
                    assert outcome=='accepted' and 'blind-copy recipients were refused' in label
                    assert len(sink.accepted)==4

        print('Real isolated SMTP TLS, STARTTLS, approval, rejection, uncertain outcome, sender audit and duplicate protection passed:',fixture.db.dialect_name)
    finally:
        fixture.tearDown()


if __name__=='__main__':
    main()
