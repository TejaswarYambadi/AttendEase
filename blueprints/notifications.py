"""In-app notifications (M2-S6): /notifications for every signed-in user.

Every query is scoped to the signed-in user, so a notification is visible
(and can be marked read) only by its recipient; anyone else gets a 404.
A context processor gives every template `unread_notifications`.
"""
import logging

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import SQLAlchemyError

from extensions import db
from models import Notification, utcnow
from services.notifications import is_safe_link, unread_count

logger = logging.getLogger(__name__)

bp = Blueprint('notifications', __name__, url_prefix='/notifications')

PER_PAGE = 20


@bp.app_context_processor
def inject_unread_count():
    """Unread badge count for the navigation (0 when signed out or on a DB error)."""
    if not current_user.is_authenticated:
        return {'unread_notifications': 0}
    try:
        return {'unread_notifications': unread_count(current_user.id)}
    except SQLAlchemyError:
        # e.g. 0006 not applied yet: keep every page rendering.
        logger.exception("Could not count unread notifications for user %s", current_user.id)
        return {'unread_notifications': 0}


def _own_or_404(notification_id):
    note = Notification.query.filter_by(id=notification_id, user_id=current_user.id).first()
    if note is None:
        abort(404)
    return note


@bp.route('')
@login_required
def index():
    page = request.args.get('page', 1, type=int) or 1
    pagination = (Notification.query.filter_by(user_id=current_user.id)
                  .order_by(Notification.created_at.desc(), Notification.id.desc())
                  .paginate(page=max(page, 1), per_page=PER_PAGE, error_out=False))
    return render_template('notifications/index.html', pagination=pagination, notifications=pagination.items)


@bp.route('/<int:notification_id>/read', methods=['POST'])
@login_required
def mark_read(notification_id):
    """Mark one notification read; with open=1, then follow its (internal) link."""
    note = _own_or_404(notification_id)
    if note.read_at is None:
        note.read_at = utcnow()
        try:
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            logger.exception("Error marking notification %s read", notification_id)
            flash('Could not update this notification. Please try again.', 'danger')
            return redirect(url_for('notifications.index'))
    if request.form.get('open') == '1' and is_safe_link(note.link):
        return redirect(note.link)
    return redirect(url_for('notifications.index'))


@bp.route('/read-all', methods=['POST'])
@login_required
def mark_all_read():
    try:
        updated = (Notification.query
                   .filter(Notification.user_id == current_user.id, Notification.read_at.is_(None))
                   .update({Notification.read_at: utcnow()}, synchronize_session=False))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.exception("Error marking all notifications read for user %s", current_user.id)
        flash('Could not update your notifications. Please try again.', 'danger')
        return redirect(url_for('notifications.index'))
    if updated:
        flash(f"Marked {updated} notification{'' if updated == 1 else 's'} as read.", 'success')
    return redirect(url_for('notifications.index'))
