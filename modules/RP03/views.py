from functools import wraps

from flask import render_template, request, session, redirect, url_for, abort, jsonify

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
                           share_data=model.share_board(), is_admin=is_admin,
                           share_users=share.list_users() if is_admin else [],
                           share_link=request.url_root.rstrip('/') + url_for('RP03.share_board'),
                           share_secret=session.pop('rp03_share_secret', None),
                           share_error=session.pop('rp03_share_error', None))


@bp.route('/module/RP03/data')
@login_required
def board_data():
    if not get_perms().get('can_read'):
        return jsonify({'error': 'Forbidden'}), 403
    return jsonify(model.share_board(fresh=(request.args.get('fresh') == '1')))


def _apply_plan_update(payload, user, allowed_plan_fields):
    """Apply freeze toggles, shutdown updates, per-route berth updates, priority updates, and/or qty splits."""
    if 'freeze_action' in payload:
        act = str(payload.get('freeze_action') or '').strip().lower()
        if act not in ('freeze', 'unfreeze'):
            raise ValueError('freeze_action must be freeze or unfreeze')
        model.set_plan_freeze(act == 'freeze', user)
        return
    if payload.get('refresh_action') == 'reset':
        model.refresh_plan(user)
        return
    if 'delay_action' in payload or 'delay_type' in payload or 'delay_id' in payload:
        model.save_route_delay(payload, user)
        return
    if 'berth_id' in payload and payload.get('route_id') is not None and 'qty' not in payload:
        model.save_allocation_berth(payload, user)
        return
    if 'route_id' in payload or 'qty' in payload:
        model.save_route_allocation(payload, user)
    fields = [f for f in allowed_plan_fields if f in payload]
    if fields:
        model.save_plan(payload, user, fields)
    elif 'route_id' not in payload and 'qty' not in payload:
        model.save_plan(payload, user, [allowed_plan_fields[0]])


@bp.route('/module/RP03/assign', methods=['POST'])
@login_required
def assign():
    """RP03 staff/admin board is view-only; planning is restricted to /rp03/share/."""
    is_json = request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    msg = 'RP03 board is view-only; planning is only allowed via /rp03/share/.'
    if is_json:
        return jsonify({'error': msg}), 403
    return msg, 403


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
    return render_template('rp03_share.html', user=user, share_data=model.share_board())


@bp.route('/rp03/share/data')
def share_data():
    user = _share_user()
    if not user:
        return jsonify({'error': 'Unauthorized'}), 401
    return jsonify(model.share_board(fresh=(request.args.get('fresh') == '1')))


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
    is_json = request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if not user:
        if is_json:
            return jsonify({'error': 'Session expired'}), 401
        return redirect(url_for('RP03.share_board'))

    payload = request.get_json(silent=True) if request.is_json else request.form
    try:
        _apply_plan_update(payload, 'customer:' + user['username'], ('berth_id', 'priority'))
    except ValueError as exc:
        from flask import current_app
        current_app.logger.warning('RP03 share_plan 400 payload=%r err=%s', payload, exc)
        if is_json:
            return jsonify({'error': str(exc)}), 400
        return 'Invalid choice', 400

    if is_json:
        return jsonify({'ok': True, 'board': model.share_board()})
    return redirect(url_for('RP03.share_board') + '#t-%s-%s' % (payload.get('kind'), payload.get('trip_id')))
