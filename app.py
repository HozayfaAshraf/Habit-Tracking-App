from calendar import monthrange
from datetime import date, timedelta
import os
from flask import Flask, render_template, request, url_for, redirect, flash, jsonify, abort
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import UniqueConstraint
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user,
    login_required, current_user
)
from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)

app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///habits.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# In production, set a real SECRET_KEY via an environment variable instead of
# relying on the dev fallback below (see README for how to do this).
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-password-secret-key')

db = SQLAlchemy(app)

login_manager = LoginManager(app)
login_manager.login_view = 'login'


# ---------- MODELS ----------

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    balance = db.Column(db.Float, default=0.0)  # EGP owed from missed habits
    # last day that has already been checked for missed-habit penalties
    last_penalty_check = db.Column(db.Date, default=date.today)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Habit(db.Model):
    """A habit belongs to exactly one user. Nothing about it is shared by
    default — sharing individual habits with friends is opt-in via HabitShare."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    color = db.Column(db.String(9), default="#3b82f6")
    goal_type = db.Column(db.String(20), default='daily')
    target_per_day = db.Column(db.Integer, default=1)
    penalty_amount = db.Column(db.Float, default=0.0, nullable=False)
    created_at = db.Column(db.Date, default=date.today)

    __table_args__ = (
        # Unique per user, not globally — two different people can both have a "Reading" habit.
        UniqueConstraint('user_id', 'name', name='_user_habit_name_uc'),
    )

    owner = db.relationship('User', foreign_keys=[user_id])


class Checkin(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    habit_id = db.Column(db.Integer, db.ForeignKey('habit.id'), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    date = db.Column(db.Date, nullable=False)
    __table_args__ = (
        UniqueConstraint('habit_id', 'user_id', 'date', name='_habit_user_date_uc'),
    )


class HabitShare(db.Model):
    """Grants one specific friend read-only visibility into one specific habit."""
    id = db.Column(db.Integer, primary_key=True)
    habit_id = db.Column(db.Integer, db.ForeignKey('habit.id'), nullable=False)
    friend_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    __table_args__ = (
        UniqueConstraint('habit_id', 'friend_id', name='_habit_friend_share_uc'),
    )

    friend = db.relationship('User', foreign_keys=[friend_id])


class FriendRequest(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    requester_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    addressee_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(20), default='pending')  # 'pending' or 'accepted'
    __table_args__ = (
        UniqueConstraint('requester_id', 'addressee_id', name='_requester_addressee_uc'),
    )

    requester = db.relationship('User', foreign_keys=[requester_id])
    addressee = db.relationship('User', foreign_keys=[addressee_id])


# Cascades so deleting a Habit cleans up everything that points at it — no
# orphaned rows left behind to collide with a reused id later.
Habit.checkins = db.relationship('Checkin', backref='habit', cascade="all, delete-orphan", lazy=True)
Habit.shares = db.relationship('HabitShare', backref='habit', cascade="all, delete-orphan", lazy=True)

with app.app_context():
    db.create_all()


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


# ---------- HELPERS ----------

def get_streak(habit_id, user_id, today):
    checkins = Checkin.query.filter_by(habit_id=habit_id, user_id=user_id).all()
    has = {c.date for c in checkins}
    s = 0
    d = today

    if today not in has and (today - timedelta(days=1)) in has:
        d = today - timedelta(days=1)

    while d in has:
        s += 1
        d -= timedelta(days=1)

    return s


def get_friends(user_id):
    """Returns the list of User objects who are ACCEPTED friends of this user."""
    accepted = FriendRequest.query.filter(
        FriendRequest.status == 'accepted',
        db.or_(
            FriendRequest.requester_id == user_id,
            FriendRequest.addressee_id == user_id,
        )
    ).all()

    friend_ids = set()
    for fr in accepted:
        other_id = fr.addressee_id if fr.requester_id == user_id else fr.requester_id
        friend_ids.add(other_id)

    if not friend_ids:
        return []

    return User.query.filter(User.id.in_(friend_ids)).all()


def are_friends(user_id_a, user_id_b):
    return FriendRequest.query.filter(
        FriendRequest.status == 'accepted',
        db.or_(
            db.and_(FriendRequest.requester_id == user_id_a, FriendRequest.addressee_id == user_id_b),
            db.and_(FriendRequest.requester_id == user_id_b, FriendRequest.addressee_id == user_id_a),
        )
    ).first() is not None


def get_balance_breakdown(user):
    """
    Returns (breakdown, total) where breakdown is a list of dicts, one per
    habit that's currently contributing to the balance:
        {habit_id, name, color, missed_days, penalty_amount, amount}
    sorted by amount owed (highest first). Habits with nothing owed are left
    out. This is the single source of truth for balance math — both the
    dashboard breakdown and the running total are derived from it, so they
    can never disagree with each other.
    """
    today = date.today()
    yesterday = today - timedelta(days=1)

    habits = Habit.query.filter_by(user_id=user.id).all()
    breakdown = []
    total = 0.0

    for h in habits:
        if not h.penalty_amount:
            continue  # no penalty configured for this habit, nothing to charge

        start = h.created_at or yesterday
        if start > yesterday:
            continue  # habit didn't exist for any day that's already over

        checked_dates = {
            c.date for c in Checkin.query.filter_by(habit_id=h.id, user_id=user.id).all()
        }

        missed_days = 0
        d = start
        while d <= yesterday:
            if d not in checked_dates:
                missed_days += 1
            d += timedelta(days=1)

        amount = missed_days * h.penalty_amount
        total += amount

        if amount > 0:
            breakdown.append({
                "habit_id": h.id,
                "name": h.name,
                "color": h.color,
                "missed_days": missed_days,
                "penalty_amount": h.penalty_amount,
                "amount": amount,
            })

    breakdown.sort(key=lambda row: row["amount"], reverse=True)
    return breakdown, total


def recalculate_balance(user):
    """
    Fully recomputes how much the user owes, from scratch, based on the
    CURRENT state of their check-ins. Unlike an incremental "only look at new
    days" approach, this can never drift out of sync: if you go back and
    check or uncheck a past day, the very next call reflects that correctly.
    Today is never penalized, since the day isn't over yet.
    """
    _, total = get_balance_breakdown(user)

    if user.balance != total:
        user.balance = total
        db.session.add(user)
        db.session.commit()

    return total


# ---------- AUTH ROUTES ----------

@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        confirm = request.form.get('confirm', '')

        if not username or not password:
            flash('Username and password are required.', 'error')
            return redirect(url_for('register'))

        if password != confirm:
            flash('Passwords do not match.', 'error')
            return redirect(url_for('register'))

        if User.query.filter_by(username=username).first():
            flash('That username is already taken.', 'error')
            return redirect(url_for('register'))

        user = User(username=username)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()

        login_user(user)
        flash('Account created! Add your first habit to get started.', 'success')
        return redirect(url_for('habits'))

    return render_template('register.html')


@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))

    if request.method == 'POST':
        username = request.form['username']
        password = request.form['password']
        user = User.query.filter_by(username=username).first()

        if user and user.check_password(password):
            login_user(user)
            return redirect(url_for('index'))

        flash('Invalid username or password.', 'error')
        return redirect(url_for('login'))

    return render_template('login.html')


@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))


# ---------- MAIN ROUTES ----------

@app.route('/')
@login_required
def index():
    balance_breakdown, balance_total = get_balance_breakdown(current_user)
    if current_user.balance != balance_total:
        current_user.balance = balance_total
        db.session.add(current_user)
        db.session.commit()

    today = date.today()
    days = [today - timedelta(days=i) for i in reversed(range(7))]

    my_habits = Habit.query.filter_by(user_id=current_user.id).order_by(Habit.created_at.asc()).all()

    my_checkins = Checkin.query.filter(
        Checkin.user_id == current_user.id,
        Checkin.date >= days[0],
    ).all()
    check_map = {(c.habit_id, c.date) for c in my_checkins}

    streaks = {h.id: get_streak(h.id, current_user.id, today) for h in my_habits}

    # Habits friends have chosen to share with me
    shares = HabitShare.query.filter_by(friend_id=current_user.id).all()
    shared_habit_ids = [s.habit_id for s in shares]
    shared_habits = (
        Habit.query.filter(Habit.id.in_(shared_habit_ids)).order_by(Habit.created_at.desc()).all()
        if shared_habit_ids else []
    )

    shared_done_today = set()
    shared_streaks = {}
    if shared_habits:
        todays_checkins = Checkin.query.filter(
            Checkin.habit_id.in_(shared_habit_ids),
            Checkin.date == today,
        ).all()
        shared_done_today = {c.habit_id for c in todays_checkins}
        for h in shared_habits:
            shared_streaks[h.id] = get_streak(h.id, h.user_id, today)

    return render_template(
        'index.html',
        habits=my_habits,
        days=days,
        check_map=check_map,
        streaks=streaks,
        shared_habits=shared_habits,
        shared_done_today=shared_done_today,
        shared_streaks=shared_streaks,
        current_user=current_user,
        balance_breakdown=balance_breakdown,
        balance_total=balance_total,
    )


@app.route('/habits')
@login_required
def habits():
    my_habits = Habit.query.filter_by(user_id=current_user.id).order_by(Habit.created_at.desc()).all()
    my_friends = get_friends(current_user.id)

    habit_ids = [h.id for h in my_habits]
    shares = HabitShare.query.filter(HabitShare.habit_id.in_(habit_ids)).all() if habit_ids else []
    shared_with = {}
    for s in shares:
        shared_with.setdefault(s.habit_id, set()).add(s.friend_id)

    return render_template('habits.html', habits=my_habits, friends=my_friends, shared_with=shared_with)


def _parse_penalty(raw_penalty):
    """Returns (amount, error_message). error_message is None on success."""
    raw_penalty = (raw_penalty or '0').strip()
    try:
        amount = float(raw_penalty) if raw_penalty else 0.0
        if amount < 0:
            raise ValueError
        return amount, None
    except ValueError:
        return None, 'Penalty must be zero or a positive number.'


@app.route('/habits/create', methods=['POST'])
@login_required
def create_habit():
    name = request.form.get('name', '').strip()
    color = request.form.get('color', '#3b82f6')

    if not name:
        flash('Habit name is required.', 'error')
        return redirect(url_for('habits'))

    penalty_amount, error = _parse_penalty(request.form.get('penalty'))
    if error:
        flash(error, 'error')
        return redirect(url_for('habits'))

    if Habit.query.filter_by(user_id=current_user.id, name=name).first():
        flash(f'You already have a habit named "{name}".', 'error')
        return redirect(url_for('habits'))

    try:
        new_habit = Habit(user_id=current_user.id, name=name, color=color, penalty_amount=penalty_amount)
        db.session.add(new_habit)
        db.session.commit()
        flash('Habit created successfully!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error creating habit: {str(e)}', 'error')

    return redirect(url_for('habits'))


@app.route('/habits/<int:habit_id>/update', methods=['POST'])
@login_required
def update_habit(habit_id):
    habit = Habit.query.get_or_404(habit_id)
    if habit.user_id != current_user.id:
        abort(403)

    name = request.form.get('name', '').strip()
    color = request.form.get('color', habit.color)

    if not name:
        flash('Habit name is required.', 'error')
        return redirect(url_for('habits'))

    penalty_amount, error = _parse_penalty(request.form.get('penalty'))
    if error:
        flash(error, 'error')
        return redirect(url_for('habits'))

    if name != habit.name and Habit.query.filter_by(user_id=current_user.id, name=name).first():
        flash(f'You already have a habit named "{name}".', 'error')
        return redirect(url_for('habits'))

    habit.name = name
    habit.color = color
    habit.penalty_amount = penalty_amount
    db.session.commit()
    flash('Habit updated.', 'success')
    return redirect(url_for('habits'))


@app.route('/habits/<int:habit_id>/delete', methods=["POST"])
@login_required
def delete_habit(habit_id):
    habit = Habit.query.get_or_404(habit_id)
    if habit.user_id != current_user.id:
        abort(403)

    db.session.delete(habit)  # cascades to its checkins and shares
    db.session.commit()
    flash("Habit deleted", "success")
    return redirect(url_for('habits'))


@app.route('/habits/<int:habit_id>/share/toggle', methods=['POST'])
@login_required
def toggle_habit_share(habit_id):
    habit = Habit.query.get_or_404(habit_id)
    if habit.user_id != current_user.id:
        return jsonify({"ok": False, "error": "Not authorized"}), 403

    friend_id = request.form.get('friend_id', type=int)
    if not friend_id or not are_friends(current_user.id, friend_id):
        return jsonify({"ok": False, "error": "That user isn't your friend"}), 400

    existing = HabitShare.query.filter_by(habit_id=habit_id, friend_id=friend_id).first()
    if existing:
        db.session.delete(existing)
        shared = False
    else:
        db.session.add(HabitShare(habit_id=habit_id, friend_id=friend_id))
        shared = True

    db.session.commit()
    return jsonify({"ok": True, "shared": shared})


# ---------- FRIEND ROUTES ----------

@app.route('/friends')
@login_required
def friends():
    my_friends = get_friends(current_user.id)
    incoming = FriendRequest.query.filter_by(addressee_id=current_user.id, status='pending').all()
    outgoing = FriendRequest.query.filter_by(requester_id=current_user.id, status='pending').all()
    return render_template('friends.html', friends=my_friends, incoming=incoming, outgoing=outgoing)


@app.route('/friends/request', methods=['POST'])
@login_required
def send_friend_request():
    username = request.form.get('username', '').strip()
    target = User.query.filter_by(username=username).first()

    if not target:
        flash('No user with that username.', 'error')
    elif target.id == current_user.id:
        flash("You can't add yourself as a friend.", 'error')
    else:
        existing = FriendRequest.query.filter(
            db.or_(
                db.and_(FriendRequest.requester_id == current_user.id, FriendRequest.addressee_id == target.id),
                db.and_(FriendRequest.requester_id == target.id, FriendRequest.addressee_id == current_user.id),
            )
        ).first()

        if existing:
            flash('A friend request already exists with this user.', 'error')
        else:
            fr = FriendRequest(requester_id=current_user.id, addressee_id=target.id, status='pending')
            db.session.add(fr)
            db.session.commit()
            flash(f'Friend request sent to {target.username}.', 'success')

    return redirect(url_for('friends'))


@app.route('/friends/<int:req_id>/accept', methods=['POST'])
@login_required
def accept_friend_request(req_id):
    fr = FriendRequest.query.get_or_404(req_id)

    if fr.addressee_id != current_user.id:
        flash('Not authorized.', 'error')
        return redirect(url_for('friends'))

    fr.status = 'accepted'
    db.session.commit()
    flash('Friend request accepted!', 'success')
    return redirect(url_for('friends'))


@app.route('/friends/<int:req_id>/remove', methods=['POST'])
@login_required
def remove_friend_request(req_id):
    fr = FriendRequest.query.get_or_404(req_id)

    if fr.addressee_id != current_user.id and fr.requester_id != current_user.id:
        flash('Not authorized.', 'error')
        return redirect(url_for('friends'))

    db.session.delete(fr)
    db.session.commit()
    flash('Removed.', 'success')
    return redirect(url_for('friends'))


@app.route('/friends/unfriend/<int:user_id>', methods=['POST'])
@login_required
def unfriend(user_id):
    fr = FriendRequest.query.filter(
        FriendRequest.status == 'accepted',
        db.or_(
            db.and_(FriendRequest.requester_id == current_user.id, FriendRequest.addressee_id == user_id),
            db.and_(FriendRequest.requester_id == user_id, FriendRequest.addressee_id == current_user.id),
        )
    ).first()

    if fr:
        db.session.delete(fr)
        # Unfriending also revokes any habit shares between the two of them,
        # in either direction, so a stale share can't linger after the fact.
        my_habit_ids = [h.id for h in Habit.query.filter_by(user_id=current_user.id).all()]
        their_habit_ids = [h.id for h in Habit.query.filter_by(user_id=user_id).all()]

        if my_habit_ids:
            HabitShare.query.filter(
                HabitShare.habit_id.in_(my_habit_ids), HabitShare.friend_id == user_id
            ).delete(synchronize_session=False)
        if their_habit_ids:
            HabitShare.query.filter(
                HabitShare.habit_id.in_(their_habit_ids), HabitShare.friend_id == current_user.id
            ).delete(synchronize_session=False)

        db.session.commit()
        flash('Friend removed.', 'success')

    return redirect(url_for('friends'))


@app.route("/toggle", methods=["POST"])
@login_required
def toggle_checkin():
    hid = int(request.form["habit_id"])
    d = date.fromisoformat(request.form["date"])
    uid = current_user.id  # you can only ever toggle YOUR OWN checkin

    habit = Habit.query.get_or_404(hid)
    if habit.user_id != current_user.id:
        return jsonify({"ok": False, "error": "Not authorized"}), 403

    if d != date.today():
        return jsonify({"ok": False, "error": "Only today's check-in can still be changed — past days are locked."}), 400

    existing = Checkin.query.filter_by(habit_id=hid, user_id=uid, date=d).first()

    if existing:
        db.session.delete(existing)
        status = False
    else:
        checkin = Checkin(habit_id=hid, user_id=uid, date=d)
        db.session.add(checkin)
        status = True

    db.session.commit()

    new_streak = get_streak(hid, uid, date.today())
    new_balance = recalculate_balance(current_user)

    return jsonify({"ok": True, "checked": status, "streak": new_streak, "balance": new_balance})


@app.route("/analytics")
@login_required
def analytics():
    habits = Habit.query.filter_by(user_id=current_user.id).order_by(Habit.name.asc()).all()
    return render_template('analytics.html', habits=habits, today=date.today())


@app.route("/analytics.json")
@login_required
def analytics_json():
    today = date.today()
    days = [today - timedelta(days=i) for i in reversed(range(7))]
    labels = [d.strftime("%a") for d in days]
    # Only counts the logged-in user's own check-ins
    counts = [
        Checkin.query.filter(Checkin.date == d, Checkin.user_id == current_user.id).count()
        for d in days
    ]
    return jsonify({"labels": labels, "data": counts})


@app.route("/analytics/calendar.json")
@login_required
def analytics_calendar_json():
    today = date.today()
    year = request.args.get("year", type=int) or today.year
    month = request.args.get("month", type=int) or today.month
    habit_id = request.args.get("habit_id", type=int)

    # Clamp to a sane range so bad query params can't blow up date()
    month = min(max(month, 1), 12)

    first_day = date(year, month, 1)
    days_in_month = monthrange(year, month)[1]
    last_day = date(year, month, days_in_month)

    all_habits = Habit.query.filter_by(user_id=current_user.id).order_by(Habit.name.asc()).all()
    habits_in_scope = [h for h in all_habits if h.id == habit_id] if habit_id else all_habits

    checkins = Checkin.query.filter(
        Checkin.user_id == current_user.id,
        Checkin.date >= first_day,
        Checkin.date <= last_day,
    ).all()
    if habit_id:
        checkins = [c for c in checkins if c.habit_id == habit_id]

    checkins_by_day = {}
    for c in checkins:
        checkins_by_day.setdefault(c.date, set()).add(c.habit_id)

    days_payload = []
    for i in range(days_in_month):
        d = date(year, month, i + 1)
        active_habits = [h for h in habits_in_scope if not h.created_at or h.created_at <= d]
        total = len(active_habits)
        done = len(checkins_by_day.get(d, set()) & {h.id for h in active_habits})
        days_payload.append({
            "date": d.isoformat(),
            "day": d.day,
            "weekday": d.weekday(),  # Monday = 0 .. Sunday = 6
            "done": done,
            "total": total,
            "is_future": d > today,
            "is_today": d == today,
        })

    # Month navigation targets (also gives the frontend everything it needs, no client-side date math)
    prev_month_date = first_day - timedelta(days=1)
    next_month_date = last_day + timedelta(days=1)

    return jsonify({
        "year": year,
        "month": month,
        "month_name": first_day.strftime("%B"),
        "first_weekday": first_day.weekday(),
        "days": days_payload,
        "habits": [{"id": h.id, "name": h.name, "color": h.color} for h in all_habits],
        "selected_habit_id": habit_id,
        "prev": {"year": prev_month_date.year, "month": prev_month_date.month},
        "next": {"year": next_month_date.year, "month": next_month_date.month},
        "is_current_month": (year, month) == (today.year, today.month),
    })


if __name__ == '__main__':
    app.run(debug=True)
