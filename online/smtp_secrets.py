"""Tenant-bound authenticated SMTP secret encryption.

Hosted instances require an externally provisioned Fernet key. Local Windows
SQLite uses Windows DPAPI for the current Windows user, with no plaintext key
file. A missing/wrong key fails closed; no automatic recovery or fallback.
"""
import base64
import os
import sys
from cryptography.fernet import Fernet, InvalidToken


class SecretUnavailable(Exception):
    pass


def _dpapi(data,entropy,decrypt=False):
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_=[('cbData',wintypes.DWORD),('pbData',ctypes.POINTER(ctypes.c_ubyte))]

    def blob(value):
        buffer=(ctypes.c_ubyte*len(value)).from_buffer_copy(value)
        return Blob(len(value),buffer)

    source=blob(data)
    purpose=blob(entropy)
    out=Blob()
    crypt=ctypes.WinDLL('crypt32',use_last_error=True)
    kernel=ctypes.WinDLL('kernel32',use_last_error=True)
    kernel.LocalFree.argtypes=[ctypes.c_void_p]
    kernel.LocalFree.restype=ctypes.c_void_p
    # CRYPTPROTECT_UI_FORBIDDEN: no Windows dialog or user interaction.
    fn=crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    fn.argtypes=[ctypes.POINTER(Blob),ctypes.c_void_p,ctypes.POINTER(Blob),
                 ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(Blob)]
    fn.restype=wintypes.BOOL
    if not fn(ctypes.byref(source),None,ctypes.byref(purpose),None,None,1,ctypes.byref(out)):
        raise SecretUnavailable('Windows credential protection is unavailable.')
    try:
        return ctypes.string_at(out.pbData,out.cbData)
    finally:
        kernel.LocalFree(out.pbData)


def _purpose(cid):
    return f'DBS SMTP credential v1 client {int(cid)}:'.encode()


def _fernet():
    key=os.environ.get('DBS_SMTP_ENCRYPTION_KEY','')
    try:
        return Fernet(key.encode('ascii'))
    except (ValueError,TypeError):
        raise SecretUnavailable('SMTP encryption key is unavailable or invalid.') from None


def _local_windows(database):
    return sys.platform=='win32' and database.is_sqlite and not database.config.production


def encrypt_password(database,cid,password):
    payload=_purpose(cid)+password.encode('utf-8')
    if os.environ.get('DBS_SMTP_ENCRYPTION_KEY'):
        return 'fernet:'+_fernet().encrypt(payload).decode('ascii')
    if _local_windows(database):
        return 'dpapi:'+base64.b64encode(_dpapi(payload,_purpose(cid))).decode('ascii')
    raise SecretUnavailable('Provision the SMTP encryption key before saving credentials.')


def decrypt_password(database,cid,ciphertext):
    try:
        if ciphertext.startswith('fernet:'):
            clear=_fernet().decrypt(ciphertext.removeprefix('fernet:').encode('ascii'))
        elif ciphertext.startswith('dpapi:') and _local_windows(database):
            clear=_dpapi(base64.b64decode(ciphertext.removeprefix('dpapi:'),validate=True),_purpose(cid),True)
        else:
            raise SecretUnavailable('SMTP credential cannot be decrypted in this environment.')
        prefix=_purpose(cid)
        if not clear.startswith(prefix):
            raise SecretUnavailable('SMTP credential does not belong to this client.')
        return clear[len(prefix):].decode('utf-8')
    except (ValueError,InvalidToken,UnicodeError):
        raise SecretUnavailable('SMTP credential cannot be decrypted.') from None
