from functools import wraps
from flask import session, redirect, url_for, render_template


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get('logged_in'):
            return redirect(url_for('auth.login'))
        return f(*args, **kwargs)
    return wrapper


def access_required(section):
    """Gate a route by section access.

    `section` is one of: 'shareholder', 'concall', 'ipo', or 'admin'.
    Section access is independent of admin status — admins must also have
    the matching `access_*` flag set in `universal.users`. This way the
    admin can revoke section access for a specific (admin) user.
    The `admin` section is the one place that depends on `is_admin`.
    """
    def decorator(f):
        @wraps(f)
        @login_required
        def wrapper(*args, **kwargs):
            if section == 'admin':
                if not session.get('user_is_admin'):
                    return render_template('access_denied.html', section='Admin'), 403
                return f(*args, **kwargs)

            flag_key = f'user_access_{section}'
            if not session.get(flag_key, False):
                return render_template('access_denied.html', section=section.title()), 403
            return f(*args, **kwargs)
        return wrapper
    return decorator
