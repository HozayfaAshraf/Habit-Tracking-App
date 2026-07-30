"""
Optional one-time setup script.

Habits are fully private and user-created now: anyone can add their own
habits (with their own name, color, and penalty) from the /habits page the
moment they sign up. This script no longer seeds anything — it just makes
sure the database tables exist, which app.py already does on its own too.
"""

from app import app, db

with app.app_context():
    db.create_all()
    print("Database tables ready. Sign up at /register and add your own habits at /habits.")
