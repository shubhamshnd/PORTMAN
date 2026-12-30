from functools import wraps
from flask import Blueprint, render_template, request, jsonify, session, redirect, url_for
from database import get_user_permissions
from . import model

bp = Blueprint('VSM01', __name__, template_folder='.')

MODULE_CODE = 'VSM01'
MODULE_INFO = {
    'code': MODULE_CODE,
    'name': 'Vessel Shifting Master',
    'table': 'vessel_shifting_master',
}


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def _get_perms():
    if session.get('is_admin'):
        return {'can_read': 1, 'can_add': 1, 'can_edit': 1, 'can_delete': 1}
    return get_user_permissions(session.get('user_id'), MODULE_CODE)


@bp.route('/module/VSM01/')
@login_required
def vsm01_index():
    perms = _get_perms()
    if not perms or not perms.get('can_read'):
        return render_template('no_access.html'), 403
    return render_template('vsm01.html', permissions=perms)


@bp.route('/api/module/VSM01/data')
@login_required
def vsm01_data():
    perms = _get_perms()
    if not perms or not perms.get('can_read'):
        return jsonify({'error': 'No read permission for VSM01'}), 403
    return jsonify({'rows': model.get_rows(), 'permissions': perms})


@bp.route('/api/module/VSM01/save', methods=['POST'])
@login_required
def vsm01_save():
    perms = _get_perms()
    if not (perms and (perms.get('can_edit') or perms.get('can_add'))):
        return jsonify({'error': 'No edit permission for VSM01'}), 403
    data = request.get_json(silent=True) or {}
    rows = data.get('rows')
    try:
        saved = model.save_rows(rows, username=session.get('username') or 'unknown')
    except (ValueError, TypeError) as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'ok': True, 'rows': saved})
