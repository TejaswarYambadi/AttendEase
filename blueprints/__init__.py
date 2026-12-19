"""AttendEase feature blueprints.

    main     /  and the app-wide error handlers
    auth     /login, /register, /logout
    student  /student/*
    teacher  /teacher/*
    admin    /admin/*  (url_prefix='/admin')
    account  /account, /account/password  (any signed-in user)
    notifications  /notifications  (any signed-in user; own notifications only)
    setup    /setup/*  first-run wizard; 404 once an active admin exists (M3-S5)
    admin_system  /admin/system, /admin/face-eval  (admin only; M3-S5)

The original blueprints keep their full paths (no url_prefix), so every URL is unchanged.
Endpoints are blueprint-qualified: url_for('auth.login'),
url_for('teacher.course_management'), ...
"""


def register_blueprints(app):
    """Attach every AttendEase blueprint to `app`."""
    from blueprints.account import bp as account_bp
    from blueprints.admin import bp as admin_bp
    from blueprints.admin_system import bp as admin_system_bp
    from blueprints.auth import bp as auth_bp
    from blueprints.main import bp as main_bp
    from blueprints.notifications import bp as notifications_bp
    from blueprints.setup import bp as setup_bp
    from blueprints.student import bp as student_bp
    from blueprints.teacher import bp as teacher_bp

    for bp in (main_bp, auth_bp, student_bp, teacher_bp, admin_bp, account_bp, notifications_bp,
               setup_bp, admin_system_bp):
        app.register_blueprint(bp)
