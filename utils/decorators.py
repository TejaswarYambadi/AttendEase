"""Role-based access decorators.

Use them below `@login_required`: an anonymous user is sent to the login page
by Flask-Login first; a signed-in user with the wrong role is flashed a message
and redirected to the login page.
"""
from functools import wraps

from flask import abort, flash, redirect, url_for
from flask_login import current_user


def role_required(*roles, message='Access restricted.', forbid=False):
    """Allow the view only for signed-in users whose `role` is one of `roles`.

    forbid=True answers a signed-in user with the wrong role with a 403 page
    instead of the flash-and-redirect (anonymous users still go to login).
    """
    if not roles:
        raise ValueError('role_required needs at least one role')
    allowed = frozenset(roles)

    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if forbid and current_user.is_authenticated and current_user.role not in allowed:
                abort(403)
            if not current_user.is_authenticated or current_user.role not in allowed:
                flash(message, 'danger')
                return redirect(url_for('auth.login'))
            return f(*args, **kwargs)
        return decorated_function
    return decorator


# Admin pages: wrong role -> 403 (matrix A-2).
admin_required = role_required('admin', message='This page is only for administrators.',
                               forbid=True)


teacher_required = role_required('teacher', message='This page is only for teachers.')
student_required = role_required('student', message='This page is only for students.')
