from functools import wraps

from flask import jsonify, redirect, render_template, request, session, url_for

from database import get_user_permissions
from . import bp
from . import model


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def get_perms():
    if session.get('is_admin'):
        return {'can_read': 1, 'can_add': 1, 'can_edit': 1, 'can_delete': 1}
    return get_user_permissions(session.get('user_id'), 'RP04')


@bp.route('/module/RP04/')
@login_required
def index():
    perms = get_perms()
    if not perms.get('can_read'):
        return render_template('no_access.html'), 403
    return render_template('rp04.html', username=session.get('username'), permissions=perms,
                           board=model.board())


@bp.route('/api/rp04/jaigarh-voyages', methods=['POST'])
def jaigarh_voyages():
    """Called every minute by tools/jaigarh_mbc_feed/watch.py on the Jaigarh server. No login
    session: the same bearer key as feed.py (Admin -> API Tokens -> Jaigarh MBC Feed Keys)."""
    import sap_inbound
    if not sap_inbound._verify_token(request.headers.get('Authorization'), scope='jaigarh_feed'):
        return jsonify({'error': 'Invalid or revoked feed key (generate one in Admin -> API Tokens)'}), 401
    n, err = model.receive(request.get_json(silent=True))
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'received': n})
