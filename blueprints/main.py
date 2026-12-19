"""Landing page and the app-wide error handlers."""
import logging

from flask import Blueprint, jsonify, redirect, render_template, request, url_for
from flask_login import current_user

from extensions import db
from utils.http import _wants_json

logger = logging.getLogger(__name__)

bp = Blueprint('main', __name__)


@bp.route('/')
def index():
    if current_user.is_authenticated:
        if current_user.role == 'admin':
            return redirect(url_for('admin.dashboard'))
        elif current_user.role == 'teacher':
            return redirect(url_for('teacher.teacher_dashboard'))
        else:
            return redirect(url_for('student.student_dashboard'))
    return render_template('index.html')


# Error handlers (app-wide, not only for this blueprint's routes)
@bp.app_errorhandler(403)
def forbidden(e):
    if _wants_json():
        return jsonify({'success': False, 'message': 'You do not have access to this.'}), 403
    return render_template('403.html'), 403


@bp.app_errorhandler(404)
def page_not_found(e):
    if _wants_json():
        return jsonify({'success': False, 'message': 'We could not find that.'}), 404
    return render_template('404.html'), 404


@bp.app_errorhandler(413)
def request_too_large(e):
    # The body is never read or logged; only its declared size.
    logger.warning("Request too large: %s %s (Content-Length %s)",
                   request.method, request.path, request.content_length)
    if _wants_json():
        return jsonify({'success': False, 'message': 'That is too large. Please try a smaller picture.'}), 413
    return render_template('413.html'), 413


@bp.app_errorhandler(500)
def server_error(e):
    # Discard any half-finished transaction so the session is usable again.
    try:
        db.session.rollback()
    except Exception:
        logger.exception("Rollback failed while handling a server error")
    original = getattr(e, 'original_exception', None) or e
    logger.error("Unhandled error on %s %s", request.method, request.path,
                 exc_info=(type(original), original, original.__traceback__))
    if _wants_json():
        return jsonify({'success': False, 'message': 'Something went wrong. Please try again.'}), 500
    return render_template('500.html'), 500
