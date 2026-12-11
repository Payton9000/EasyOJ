from flask import Blueprint
web_bp = Blueprint('web', __name__, template_folder='../templates')
from app.web import auth, contests, locale, problems
from app.web.admin import admin_bp
