# Face recognition in AttendEase

This page covers how the face features work, what data they keep, their limits, and how to
measure and tune them on your own data. Database details are in [DATABASE.md](DATABASE.md).

> **Read this first.** No accuracy figure is claimed for AttendEase. The matching thresholds are
> defaults until you evaluate them on your institution's own images with `flask face-eval`.
> There is **no liveness detection**: a printed photo or a phone screen held up to the camera
> may be matched, so a teacher must supervise capture. Manual attendance is always available.

## How it works

1. **Engine.** OpenCV YuNet finds faces and OpenCV SFace turns a face into a 128-number
   embedding (the models come from OpenCV Zoo, are downloaded from Admin › System (or `flask face-models
   download`) and are checked against pinned SHA-256 hashes). Two embeddings are compared by cosine
   similarity, from -1 to 1: higher means more alike.
2. **Quality gates.** Each picture must contain exactly one clear face (detector score ≥ 0.9)
   that is at least 80 px on its short side. Otherwise the teacher sees a hint such as "Only one
   student at a time" and nothing is matched.
3. **Enrollment** (student, after informed consent): 3 samples that agree with each other are
   stored as 3 encrypted templates (`face_template`, Fernet under the face data key; see Privacy).
4. **Recognition** (teacher, during an open session): each webcam frame is compared with the
   templates of the students enrolled in that course who have enrolled a face. A student's score
   is the best of their 3 templates. Then:

   | Result | Rule | What happens |
   |---|---|---|
   | Matched (high confidence) | best ≥ `FACE_MATCH_THRESHOLD` **and** best − runner-up ≥ `FACE_MATCH_MARGIN` | Marked present (source `system`) |
   | Uncertain | best ≥ threshold, but the runner-up is within the margin | Nothing marked. The teacher picks **Confirm &lt;name&gt;** (source `manual-confirmed`) or **Not this student** |
   | No match | best < threshold, or nobody in the course has enrolled | Nothing marked; mark manually |
   | Quality | no face, several faces, face too small, unreadable picture | A hint; nothing marked |
   | Unavailable | no face data key or no verified models | "Face recognition unavailable — mark manually"; the manual table still works |

   With only one enrolled student there is no runner-up, so only the threshold applies.
5. **Rules that always hold.** A face mark (automatic or confirmed) never overrides a teacher's
   manual mark and never rewrites a record that is already present. An ended session refuses
   recognition (409); corrections then go through the manual table with a reason. Every mark
   writes an `attendance_change` row and an `audit_log` row in the same transaction.
   A teacher's confirmation is only accepted for one of the two candidates of that uncertain
   result, within 10 minutes, once.

### Template cache

Decrypted templates of a session's students are kept in the web process for up to 10 minutes,
so each frame does not decrypt every template again. Each frame still runs one small query (per
student: number of templates and newest id), so a withdrawal, re-enrollment or course change is
picked up on the next frame, also in other worker processes. The cache is dropped when the
session ends or is deleted and whenever a student enrolls or withdraws. While cached, the
embeddings are in server memory only, never on disk or in logs.

## Privacy

- **No images are stored.** Frames and enrollment pictures are processed in memory and dropped.
- Templates are encrypted at rest. Without the face data key they cannot be read.
- The key comes from `FACE_DATA_KEY` in the environment or, if that is unset, from the copy an
  administrator generated in **Admin › System** (stored in the `setting` table). **A key stored in
  the same database as the templates protects against little:** anyone with the database file or a
  backup can decrypt them. This is accepted for the SQLite / development phase; for production set
  `FACE_DATA_KEY` in the environment or a secrets manager (for example AWS Secrets Manager), restart,
  and use **Move key out of database** (it deletes the database copy only after the environment key
  has decrypted a stored template). The key is never shown after creation, logged or audited.
  **Generate key** is refused while any template or enrollment draft exists, because a new key would
  make them unreadable.
- `recognition_event` keeps one row per recognition attempt: session, teacher, outcome, quality
  code, best score and margin (3 decimals), the best and second student ids (only for matched,
  already-marked and uncertain outcomes), number of students compared, latency, and the teacher's
  resolution of an uncertain result. No image, embedding or template is in it. Rows are deleted
  with their session. The table grows with every frame the camera sends (about one a second
  while running), so plan a retention policy (see DATABASE.md).
- Students can withdraw at any time; their templates are deleted at once and they are no longer
  a candidate from the next frame.
- Teachers only see "Face enrolled: yes/no", and during recognition the name(s) and the score.

## Limits

- **No liveness detection.** Not provided, not claimed. Supervise capture. A managed option is
  AWS Rekognition Face Liveness (see below).
- **Thresholds are not validated.** `FACE_MATCH_THRESHOLD` = 0.363 is the reference value from
  the OpenCV Zoo SFace documentation; `FACE_MATCH_MARGIN` = 0.05 is a starting point. Neither
  has been measured on any AttendEase deployment.
- Accuracy depends on lighting, camera, pose, age changes, glasses and masks, and can differ
  between demographic groups. Only a measurement on your own population tells you how it behaves.
- One face at a time: a frame with two confident faces is refused.
- The legacy pixel "encodings" (`user.face_encoding`) and `face_utils.py` were removed (migration `0010_drop_legacy_face`).
  See "Legacy face crops" in [DATABASE.md](DATABASE.md).

## Evaluating and tuning the thresholds

Collect a labelled set of face pictures **with the consent of the people in it**, ideally taken
with the classroom camera and lighting:

```
eval-set/
  person-001/1.jpg  2.jpg  3.jpg ...
  person-002/1.jpg  2.jpg ...
  ...
```

At least 2 people with at least 2 pictures each; in practice use many people (dozens or more)
and several pictures each, taken on different days.

**From the web (Admin › Face evaluation):** zip the folder (one wrapping folder is fine) and upload
it (at most 50 MB; .jpg, .jpeg, .png, .bmp, .webp only). The ZIP is checked before anything is
extracted: unsafe paths (`..`, absolute or drive paths, links), encrypted entries, non-image files,
more than 2000 entries, more than 300 MB uncompressed or a suspicious compression ratio are
rejected with a message. Images are extracted under generated names into a temporary folder,
evaluated in a background job (the page shows progress) and deleted as soon as the run ends; the
report keeps aggregates only and is held in server memory for this session. Under the report,
**Apply thresholds** saves `FACE_MATCH_THRESHOLD` and `FACE_MATCH_MARGIN` to the `setting` table
(audited with old and new values); recognition uses them from the next frame. Values set in the
environment always win and cannot be changed from the page.

**From the command line** (optional):

```bash
flask face-eval eval-set/                   # report at the configured FACE_MATCH_THRESHOLD
flask face-eval eval-set/ --threshold 0.45  # report at another threshold
flask face-eval eval-set/ --csv sweep.csv   # also write the sweep (aggregate rates only)
```

It needs the face models but not `FACE_DATA_KEY`, and writes nothing except the optional CSV.
Pictures, embeddings, file names and folder names are never stored or printed.

What it reports:

- images found, used and skipped (by quality code). Skipped images are the **failure-to-acquire**
  rate and are not counted in FRR;
- genuine pairs (two pictures of the same person) and impostor pairs (different people);
- **FAR** (false accept rate) = impostor pairs scoring ≥ threshold ÷ impostor pairs;
- **FRR** (false reject rate) = genuine pairs scoring < threshold ÷ genuine pairs;
- both at your threshold and in a sweep from 0.20 to 0.70 in steps of 0.05, always with the
  counts behind each rate.

How to read it:

- The numbers hold **for that dataset only**. A count of 0 out of N pairs means the rate is
  probably below about 3/N, not that it is zero.
- The tool scores picture against picture. In a session a frame is compared with 3 templates
  and must also clear the margin, so behaviour in the classroom differs. Watch the
  `recognition_event` outcomes (matched / uncertain / no_match, and how often teachers reject
  uncertain results) after a change.
- Raising the threshold lowers FAR (fewer wrong students marked) and raises FRR (more students
  left for manual marking). Because a false accept marks the wrong student present, choose a
  threshold with a very low FAR and accept more manual work.
- Raising the margin sends more close calls to the teacher as "uncertain".

Save the chosen values in Admin › Face evaluation (no restart), or set them in the environment
and restart the app (the environment wins over saved values):

```
FACE_MATCH_THRESHOLD=0.45   # in (0, 1]; also used by the enrollment duplicate check
FACE_MATCH_MARGIN=0.08      # in [0, 1)
```

Invalid values stop the app at start-up with a clear message. Re-run the evaluation whenever the
camera, lighting or population changes. Keep the evaluation pictures as protected as any other
biometric data and delete them when the evaluation is done.

## AWS Rekognition as a managed alternative

The engine sits behind a small `FaceEngine` interface (`face/engine.py`), so a managed service
could replace it. Amazon Rekognition offers face search in collections and **Face Liveness**
(a guided video check against photos, screens and masks), which this app does not have.

Trade-offs to weigh before choosing it:

- **Cost:** pay per API call (each frame is a search call; Face Liveness is billed per check) plus
  face metadata storage per month. At one frame a second per active session the call count adds
  up quickly; sending frames only on demand or after local detection keeps it down. Check the
  current AWS pricing page for your region.
- **Privacy and compliance:** face images leave the premises and are processed by AWS in the
  chosen region. That needs a data processing agreement, an updated consent notice (bump
  `NOTICE_VERSION`), a decision on region and retention, and a way to delete a student's faces
  from the collection when they withdraw.
- **Operations:** IAM credentials, network dependency (recognition fails when the link is down;
  manual marking still works), and per-region service availability.
- **Accuracy:** still needs the same evaluation on your own data; a vendor's figures do not
  transfer to your cameras and population.

Switching would be an architecture decision that needs approval.
