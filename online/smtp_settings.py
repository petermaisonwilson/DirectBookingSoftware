"""Client-owned SMTP configuration and network boundary."""
import ipaddress
import re
import socket
import smtplib
import ssl
from email.headerregistry import Address

from .smtp_secrets import decrypt_password, SecretUnavailable
from .sql import execute_sql


def email_address(value):
    value=str(value or '').strip()
    if len(value)>254 or '\r' in value or '\n' in value:
        raise ValueError('Enter one valid email address')
    try:
        addr=Address(addr_spec=value)
        if not addr.username or not addr.domain or '.' not in addr.domain:
            raise ValueError()
    except Exception:
        raise ValueError('Enter one valid email address') from None
    return addr.addr_spec


def validate_settings(data):
    host=str(data.get('host','')).strip().lower().rstrip('.')
    if len(host)>253 or not re.fullmatch(r'(?=.+\.)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+',host):
        raise ValueError('Enter the public SMTP hostname, not a URL or IP address.')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError('Enter a public SMTP hostname, not an IP address.')
    mode=data.get('tls_mode')
    if mode not in ('implicit','starttls'):
        raise ValueError('Choose SSL/TLS or STARTTLS.')
    port=int(data.get('port','0'))
    if (mode,port) not in (('implicit',465),('starttls',587)):
        raise ValueError('Use SSL/TLS on port 465 or STARTTLS on port 587.')
    username=str(data.get('username','')).strip()
    if not username or len(username)>320 or '\n' in username or '\r' in username:
        raise ValueError('Enter the SMTP username.')
    return dict(host=host,port=port,tls_mode=mode,sender=email_address(data.get('sender')),
                username=username,enabled=int(data.get('enabled')=='1'))


def saved_settings(connection,cid):
    row=execute_sql(connection,'SELECT * FROM company_smtp_settings WHERE company_id=:cid',(cid,)).fetchone()
    return dict(row) if row is not None else None


def public_config(database,cid,row,*,allow_disabled=False):
    if row is None or (not row['enabled'] and not allow_disabled):
        return None
    config=validate_settings(dict(row,enabled=str(row['enabled'])))
    config['password']=decrypt_password(database,cid,row['password_ciphertext'])
    config['public_only']=True
    config['revision']=row['revision']
    return config


def audit_settings(row):
    if not row:
        return None
    return {key:row[key] for key in ('host','port','tls_mode','sender','username','enabled','revision')}


def _public_socket(host,port,timeout,source_address):
    # Resolve once, reject private/special addresses, connect to the validated
    # numeric address. TLS still verifies the original hostname.
    records=socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)
    if not records:
        raise OSError('SMTP hostname not resolved')
    for record in records:
        address=ipaddress.ip_address(record[4][0])
        if not address.is_global or address.is_multicast or address.is_reserved:
            raise OSError('Only public SMTP services are permitted')
    last_error=None
    for family,kind,proto,_,endpoint in records:
        connection=socket.socket(family,kind,proto)
        connection.settimeout(timeout)
        try:
            if source_address:
                connection.bind(source_address)
            connection.connect(endpoint)
            return connection
        except OSError as exc:
            last_error=exc
            connection.close()
    raise OSError('SMTP connection failed') from last_error


class PublicSMTP(smtplib.SMTP):
    def _get_socket(self,host,port,timeout):
        return _public_socket(host,port,timeout,self.source_address)


class PublicSMTPSSL(smtplib.SMTP_SSL):
    def _get_socket(self,host,port,timeout):
        raw=_public_socket(host,port,timeout,self.source_address)
        try:
            return self.context.wrap_socket(raw,server_hostname=host)
        except Exception:
            raw.close()
            raise


def close_smtp(server):
    if server is not None:
        try:
            server.quit()
        except (OSError,smtplib.SMTPException):
            pass
        finally:
            server.close()


def open_authenticated(config):
    """Connect only using certificate-verified TLS, then authenticate."""
    tls=ssl.create_default_context()
    server=None
    try:
        if config.get('tls_mode','implicit')=='starttls':
            cls=PublicSMTP if config.get('public_only') else smtplib.SMTP
            server=cls(config['host'],config['port'],timeout=15)
            server.ehlo()
            server.starttls(context=tls)
            server.ehlo()
        else:
            cls=PublicSMTPSSL if config.get('public_only') else smtplib.SMTP_SSL
            server=cls(config['host'],config['port'],timeout=15,context=tls)
        server.login(config['username'],config['password'])
        return server
    except Exception:
        close_smtp(server)
        raise
