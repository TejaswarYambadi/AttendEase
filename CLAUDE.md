# AttendEase: Claude Code project instructions

AttendEase is a face-recognition attendance system: Flask 3, Flask-SQLAlchemy (`DATABASE_URL` env var, default SQLite at `instance/attendance.db`), Flask-Login, OpenCV YuNet face detection + SFace embeddings (cosine match, Fernet-encrypted templates under `FACE_DATA_KEY`), Jinja templates with vanilla JS/CSS.

| Area | Files |
|---|---|
| App entry / config | `main.py`, `app.py` |
| Routes | `blueprints/` (`main`, `auth`, `student`, `teacher`, `admin` at `/admin`, `admin_system` (Admin › System, Face evaluation), `setup` (first-run `/setup` wizard), `account`, `notifications`; endpoints are qualified, e.g. `url_for('teacher.course_management')`), registered via `routes.py` |
| Shared route helpers | `utils/http.py`, `utils/decorators.py` (`role_required`, `admin_required`, `teacher_required`, `student_required`), `utils/audit.py` (`record()` hook) |
| Data model | `models.py` |
| Schema migrations | `migrations/` (Flask-Migrate; baseline `0001_baseline`), see `docs/DATABASE.md` |
| Face detection / matching | `face/` (engine, models, crypto, quality), `services/face_enrollment.py`, `services/face_recognition.py`, `docs/FACE_RECOGNITION.md` |
| UI | `templates/` (`base.html` app shell, `auth_base.html` public pages, `components/` macros, `student/`, `teacher/`, `admin/`), `static/css/tokens.css` + `app.css`, `static/js/` (`ui.js` helpers), pinned assets in `static/vendor/` (see `VERSIONS.md`) |

There is no test suite, no `.gitignore`, and no linter config yet. `.env` and `instance/attendance.db` are tracked in git (a known open issue: do not read, print or commit secrets from `.env`).

## BMAD is the default development team for this project

BMAD Method v7 is installed globally (`~/.claude/skills/bmad*`), with shared config in `C:\Users\Admin\_bmad\config.toml`. Planning artifacts go to `C:\Users\Admin\_bmad-output\`, never into this repo. Name every BMAD container or run for this project with an `attendease` slug (for example `initiative-attendease-reports`) so it stays separate from other projects in the shared output folder.

For every request, classify it first, then act. Do not ask which skill to use; pick it, state your choice in one line, and do the work.

### 1. Classify the request

| Size | Signals | Route |
|---|---|---|
| **Trivial** | Typo, copy change, CSS tweak, config value, one-line fix | Edit directly. No skill, no plan. |
| **Small** | One bounded change: a bug fix, one route, one template, one function, even across a couple of files | `bmad-build` (plan, code, review, verify in one run) |
| **Medium** | One cohesive feature made of several stories (an epic) | Full workflow below, epic level |
| **Large** | Two or more coupled capabilities, new subsystem, schema or auth redesign | Full workflow below, initiative level |
| **Question / analysis only** | "How does X work", "what's wrong with Y", "review this" | Analysis or validation skills; no code changes |

When unsure between two sizes, pick the smaller one and promote it if coupling appears.

### 2. Who does what

Invoke these with the Skill tool.

| Role | Skill | Use for |
|---|---|---|
| Analyst (Mary) | `bmad-agent-analyst` | Requirements, briefs, business case, clarifying what is actually wanted |
| Codebase analysis | `bmad-deep-recon` (repo research) | Understanding existing code, "how does X work here", tech-debt and risk discovery |
| Product Manager (John) | `bmad-agent-pm` | PRDs and product planning for medium and large features |
| UX Designer (Sally) | `bmad-agent-ux-designer` | UI/UX, page flows, template and frontend design, UI audits |
| Architect (Winston) | `bmad-agent-architect` | Backend, database schema, APIs, face-recognition pipeline design, security review, ADRs |
| Product Owner (Sofia) | `bmad-agent-po` | Slicing PRDs into epics and stories, ticket board, replanning when requirements change |
| Developer | `bmad-build` | Implementing one story or change end to end. Use `bmad-agent-dev` (Amelia) only for advice on build or review depth or a blocked build |
| QA | `bmad-qa-generate-e2e-tests` | API and end-to-end tests for working features. No harness exists yet, so propose one (pytest + Flask test client) and get approval before adding it |
| Code review | `bmad-code-review` | Independent multi-reviewer review of a change, branch or commit |
| Epic close | `bmad-retrospective` | When every story in an epic is built |

Skip a role when it adds nothing. For example, a backend-only feature has no UX phase and a pure UI restyle has no architecture phase.

### 3. Full workflow (medium and large)

Run the phases in order, in this session, and carry each phase's output into the next:

1. **Analysis:** `bmad-deep-recon` on the affected code, plus `bmad-agent-analyst` when the requirement itself is unclear.
2. **Planning:** `bmad-agent-pm` writes the PRD (epic-level for medium, initiative-level for large).
3. **Design:** `bmad-agent-ux-designer` when the feature touches templates, JS or user flows.
4. **Architecture:** `bmad-agent-architect` when the feature touches models, routes/APIs, the face-recognition pipeline, auth or data storage.
5. **Slicing:** `bmad-agent-po` breaks the plan into stories.
6. **Implementation:** `bmad-build` once per story.
7. **Testing and validation:** `bmad-qa-generate-e2e-tests` for new behaviour, then `bmad-code-review` on the combined change; `bmad-retrospective` when the epic is done.

At each phase boundary, give a 2–3 line summary of what the phase produced and where it was saved, then continue. Stop and wait only for the approvals listed in section 5. If context gets heavy, say so and suggest continuing the next phase in a fresh chat.

### 4. Execution rules

- **Do the work.** When the user asks for a change, make it. Don't stop at a recommendation unless they asked only for advice.
- **Read before writing.** Open every file you will change, plus its callers, before editing. Follow the existing patterns in `routes.py`, `models.py` and the templates; don't refactor beyond the task.
- **Preserve behaviour.** Existing student and teacher flows (login, registration, face registration, attendance marking, dashboards, reports) must keep working. After changing code, run the app or the relevant checks and report what you verified and what you could not.
- **Keep changes minimal and scoped.** No drive-by reformatting or dependency upgrades.
- Include error handling in new code. Write short, meaningful comments.
- Commit or push only when the user asks.

### 5. Ask for approval first

Stop, explain the change, its risk and its rollback, and wait for an explicit yes before any of these:

- **Destructive actions:** deleting files, dropping or altering tables or columns, deleting or overwriting `instance/attendance.db` or any data, `git reset`/force-push/history rewrites, removing dependencies.
- **Security-sensitive changes:** authentication, sessions, password handling, roles and permissions, `.env` or secrets, CSRF/CORS, file uploads, and anything that stores, transmits or deletes face images or face encodings (biometric personal data).
- **Major architectural decisions:** schema changes and migrations, a new framework or database, replacing the face-recognition approach, new external services, a new test or build toolchain, any change to the project structure.

Whenever you notice a security issue, flag it, even if it is outside the task. Don't fix it without approval.
