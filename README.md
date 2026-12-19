# AttendEase

Face-recognition attendance for courses: students, teachers and administrators, built with
Flask, SQLAlchemy (SQLite by default, PostgreSQL via `DATABASE_URL`) and OpenCV.

## Getting started (web)

No command line is needed beyond starting the app.

1. Install the dependencies into a virtual environment and start the app:

   ```bash
   python main.py
   ```

   With no `DATABASE_URL`, data is stored in SQLite at `instance/attendance.db`; an empty or
   out-of-date database is migrated automatically at start-up (after a backup, see
   [docs/DATABASE.md](docs/DATABASE.md)).
2. The console prints a one-time line `Setup code: XXXX-XXXX-XXXX`. Open the app in the browser:
   every page leads to **/setup** until the first administrator exists.
3. In the setup wizard: enter the setup code, name your institution, optionally **enable face
   recognition** (one click downloads the face models and generates the face data key), and
   create the administrator account. Then sign in.
4. Everything else is in the app: users and courses under **Admin**, migrations, backups, face
   models and the face data key under **Admin › System**, and accuracy measurement and threshold
   tuning under **Admin › Face evaluation**.

The `flask` CLI commands in `cli.py` (`init-db`, `create-admin`, `face-models`, `face-key`,
`face-eval`) remain available as optional alternatives.

**Before using real data:** read the security note on the face data key in
[docs/FACE_RECOGNITION.md](docs/FACE_RECOGNITION.md). Storing the key in the database is meant for
the SQLite / development phase only.
