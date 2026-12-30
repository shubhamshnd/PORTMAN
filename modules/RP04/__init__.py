from flask import Blueprint

MODULE_INFO = {
    'code': 'RP04',
    'name': 'Jaigarh Sail Planner'
}

bp = Blueprint('RP04', __name__, template_folder='.')

from . import views
