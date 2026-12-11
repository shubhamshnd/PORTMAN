"""Customer logins for the shared RP03 board (/rp03/share/).

Separate from Portbird users on purpose: a share login lives in session['rp03_share'] and never
sets session['user_id'], so it opens this one board and nothing else in Portbird. An admin makes
and switches off these logins from RP03. Every request re-checks is_active, so switching a login
off ends its access at the next click.
"""
import secrets
import time
from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

from database import get_db, get_cursor

MAX_FAILS, LOCK_S = 5, 15 * 60
_fails = {}   # ponytail: per-process lockout; move to the DB if the app runs as several processes


def _q(sql, args=(), one=False, write=False):
    conn = get_db()
    cur = get_cursor(conn)
    try:
        cur.execute(sql, args)
        out = (cur.fetchone() if one else cur.fetchall()) if cur.description else None
        if write:
            conn.commit()
        return out
    finally:
        conn.close()


def list_users():
    return [dict(r) for r in _q('''SELECT id, username, label, is_active, created_by, created_at,
                                          last_login_at, last_login_ip
                                   FROM rp03_share_users ORDER BY id''')]


def new_password():
    return secrets.token_urlsafe(9)


def create_user(username, label, password, created_by):
    username = (username or '').strip().lower()
    if not username or len(username) > 50 or not username.replace('.', '').replace('_', '').replace('-', '').isalnum():
        raise ValueError('Login ID: letters, digits, . _ - only (max 50)')
    if len(password or '') < 8:
        raise ValueError('Password must be at least 8 characters')
    if _q('SELECT 1 FROM rp03_share_users WHERE username = %s', [username], one=True):
        raise ValueError('Login ID "%s" already exists' % username)
    _q('''INSERT INTO rp03_share_users (username, password_hash, label, created_by)
          VALUES (%s, %s, %s, %s)''',
       [username, generate_password_hash(password), (label or '').strip() or None, created_by], write=True)
    return username


def set_active(user_id, active):
    _q('UPDATE rp03_share_users SET is_active = %s WHERE id = %s', [bool(active), user_id], write=True)


def reset_password(user_id, password):
    _q('UPDATE rp03_share_users SET password_hash = %s WHERE id = %s',
       [generate_password_hash(password), user_id], write=True)


def login(username, password, ip):
    """Returns (user dict, error)."""
    username = (username or '').strip().lower()
    n, since = _fails.get(username, (0, 0))
    if n >= MAX_FAILS and time.time() - since < LOCK_S:
        return None, 'Too many wrong attempts. Try again in 15 minutes.'
    row = _q('SELECT id, username, label, password_hash, is_active FROM rp03_share_users WHERE username = %s',
             [username], one=True)
    if not row or not row['is_active'] or not check_password_hash(row['password_hash'], password or ''):
        _fails[username] = (n + 1 if time.time() - since < LOCK_S else 1, time.time())
        return None, 'Wrong login ID or password.'
    _fails.pop(username, None)
    _q('UPDATE rp03_share_users SET last_login_at = %s, last_login_ip = %s WHERE id = %s',
       [datetime.now(), (ip or '')[:45], row['id']], write=True)
    return {'id': row['id'], 'username': row['username'], 'label': row['label']}, None


def still_active(user_id):
    row = _q('SELECT is_active FROM rp03_share_users WHERE id = %s', [user_id], one=True)
    return bool(row and row['is_active'])
