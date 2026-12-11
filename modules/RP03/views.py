from functools import wraps

from flask import render_template, request, session, redirect, url_for, abort

from database import get_user_permissions
from . import bp
from . import model
from . import share


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        if not session.get('is_admin'):
            abort(403)
        return f(*args, **kwargs)
    return decorated


def get_perms():
    if session.get('is_admin'):
        return {'can_read': 1, 'can_add': 1, 'can_edit': 1, 'can_delete': 1}
    return get_user_permissions(session.get('user_id'), 'RP03')


# ── Staff board ───────────────────────────────────────────────────────────────
@bp.route('/module/RP03/')
@login_required
def index():
    perms = get_perms()
    if not perms.get('can_read'):
        return render_template('no_access.html'), 403
    is_admin = bool(session.get('is_admin'))
    return render_template('rp03.html', username=session.get('username'), permissions=perms,
                           board=model.board(), is_admin=is_admin,
                           share_users=share.list_users() if is_admin else [],
                           share_link=request.url_root.rstrip('/') + url_for('RP03.share_board'),
                           share_secret=session.pop('rp03_share_secret', None),
                           share_error=session.pop('rp03_share_error', None))


@bp.route('/module/RP03/assign', methods=['POST'])
@login_required
def assign():
    """Berth for one trip. Route and priority belong to the customer's shared page.
    RP03's own table — nothing here touches the LDUD or MBC operational records."""
    if not get_perms().get('can_edit'):
        return render_template('no_access.html'), 403
    try:
        model.save_plan(request.form, session.get('username'), ['berth_id'])
    except ValueError:
        return 'Invalid assignment', 400
    return redirect(url_for('RP03.index'))


# ── Customer logins (admin) ───────────────────────────────────────────────────
@bp.route('/module/RP03/share/users', methods=['POST'])
@admin_required
def share_create():
    pw = request.form.get('password') or share.new_password()
    try:
        login_id = share.create_user(request.form.get('username'), request.form.get('label'),
                                     pw, session.get('username'))
        session['rp03_share_secret'] = {'username': login_id, 'password': pw}
    except ValueError as e:
        session['rp03_share_error'] = str(e)
    return redirect(url_for('RP03.index') + '#share')


@bp.route('/module/RP03/share/users/<int:user_id>/active', methods=['POST'])
@admin_required
def share_active(user_id):
    share.set_active(user_id, request.form.get('active') == '1')
    return redirect(url_for('RP03.index') + '#share')


@bp.route('/module/RP03/share/users/<int:user_id>/password', methods=['POST'])
@admin_required
def share_password(user_id):
    pw = share.new_password()
    share.reset_password(user_id, pw)
    session['rp03_share_secret'] = {'username': request.form.get('username', ''), 'password': pw}
    return redirect(url_for('RP03.index') + '#share')


# ── Customer shared board (no Portbird login) ─────────────────────────────────
def _share_user():
    u = session.get('rp03_share')
    if u and share.still_active(u['id']):
        return u
    session.pop('rp03_share', None)
    return None


@bp.route('/rp03/share/')
def share_board():
    user = _share_user()
    if not user:
        return render_template('rp03_share.html', user=None, error=session.pop('rp03_share_login_error', None))
    return render_template('rp03_share.html', user=user, board=model.board())


@bp.route('/rp03/share/login', methods=['POST'])
def share_login():
    user, err = share.login(request.form.get('username'), request.form.get('password'),
                            request.headers.get('X-Forwarded-For') or request.remote_addr)
    if err:
        session['rp03_share_login_error'] = err
    else:
        session['rp03_share'] = user
    return redirect(url_for('RP03.share_board'))


@bp.route('/rp03/share/logout')
def share_logout():
    session.pop('rp03_share', None)
    return redirect(url_for('RP03.share_board'))


@bp.route('/rp03/share/plan', methods=['POST'])
def share_plan():
    user = _share_user()
    if not user:
        return redirect(url_for('RP03.share_board'))
    try:
        model.save_plan(request.form, 'customer:' + user['username'], ['route_id', 'priority'])
    except ValueError:
        return 'Invalid choice', 400
    return redirect(url_for('RP03.share_board') + '#t-%s-%s' % (request.form.get('kind'), request.form.get('trip_id')))
