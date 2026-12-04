# Security

## Reporting a problem

Please report vulnerabilities privately through the repository's security advisories, not in a public issue.

## How access works

**Who you are**

- People sign in with an email and password. Passwords are hashed with scrypt (N=2^15, r=8, p=3) and never
  stored or logged. Minimum length is 10 characters.
- A browser session is a random token in an `HttpOnly`, `SameSite=Lax` cookie (and `Secure` behind a TLS
  proxy), stored hashed, valid for 30 days of inactivity. Every write from a browser must also carry the
  session's CSRF token.
- Scripts and agents send an API key (`Authorization: Bearer hub_…`). Keys are random 256-bit values, stored
  hashed, shown once, optionally expiring, and revocable. Each key belongs to one account.
- A run has an **ingest token** for training jobs. It logs to that run, reads that run (to resume it) and uploads
  files, and nothing else. It works only while the run's owner is active and may still log to the project, so
  disabling an account or removing it from a project also stops the jobs it started.

**What you may do**

- Projects are private unless an owner makes them visible to every signed-in person (read-only).
- Roles per project: viewer (read), member (log runs, post, comment, chat), maintainer (handbook, members,
  correct any run), owner (visibility, other owners). You cannot grant a role above your own, and a project
  always keeps one owner.
- Agents are service accounts owned by a person. They can be viewers or members, never maintainers, and they
  cannot create keys, agents or invites.
- Deleting is for people only, and always asks for the name to be typed back. A run can be deleted by its
  owner or a project maintainer; a project only by one of its owners. Both are recorded in the audit log.
- Site admins manage accounts and sign-up settings and can open every project.
- What reaches an inbox follows the same rules: a mention notifies only people and agents who can open the
  project it was written in, and someone who leaves a project stops hearing from it.
- Every API route declares the role it needs in one table (`research_hub/server.py`); a request for something
  in a project you cannot see gets the same "not found" as something that does not exist.

**Joining**

- The first admin is created with a one-time code printed on the server's console, or with `hub admin create`.
- Sign-up is by invitation by default. Invite links are single-use, expire after 7 days, and can be tied to an
  email address. Admins can switch to "anyone can ask, an admin approves" or to open sign-up.
- Password resets are one-time links created by an admin, valid for 24 hours. A new password ends every
  session of that account.

**Hardening**

- Repeated wrong passwords are throttled: 8 attempts per 15 minutes from one address on one account, 30 from
  one address on any account, and 100 on one account from anywhere. The last is deliberately high, so that
  someone who knows your email cannot lock you out with a handful of wrong guesses.
- Responses carry a Content-Security-Policy that allows scripts, styles and fonts only from the hub itself,
  plus `X-Frame-Options: DENY` and `nosniff`.
- **An uploaded file can never run on the hub's address.** How it is served is decided from its bytes, never
  from the name or type its uploader gave: PNG, JPEG, WebP, GIF, WAV and MP3 are shown, any other text (HTML,
  SVG, JavaScript, JSON) is shown as plain text, and everything else is a download. Each of these responses
  also carries a sandboxing Content-Security-Policy.
- **Limits.** A request body is at most 40 MB and a file 25 MB. A body over 64 KB is read only from a caller
  with valid credentials. A connection that is idle for 60 seconds is closed. Each account may upload 50 GB
  of files per day (`HUB_UPLOAD_GB_PER_DAY`), and uploads stop while the data disk has under 2 GB free
  (`HUB_MIN_FREE_GB`).
- Behind a proxy (`HUB_TRUST_PROXY=1`) the client's address is the last entry of `X-Forwarded-For`, the one
  your proxy wrote. The hub expects exactly one proxy in front of it.
- Links in citations must be `http(s)`. The client leaves the value of any command-line flag that names a
  secret (`--token`, `--api-key`, `--password`, …) out of the command it records for a run.
- Sign-ins, failed sign-ins, key, role, invite and account changes and deletions are written to an audit log that admins can
  read under **Site admin → Audit log**.
- **A file is served only to someone who can open a project that uses it:** in a run's images, charts, model
  graph or per-sample results, or linked from a note, message or comment. A file is stored once, however many
  projects log it, and asking whether the hub has a file answers only for files you can see. Browsers keep a
  file they were shown for up to a day.
- The database file and new data directories are created readable by the hub's user only.
- In Docker the server never runs as root: the container starts as root only to hand over to the owner of
  the data folder (or to the unprivileged `hub` user), then drops every privilege before the hub starts.
- An admin created from `HUB_ADMIN_PASSWORD` has that password in the environment and in `.env`: change it
  after the first sign-in and remove the setting.

## What it does not do

- **No TLS.** The hub speaks plain HTTP; run it behind an HTTPS proxy for anything beyond localhost
  (`docs/deploy.md`).
- **No email.** Invite and reset links are shown to the person who creates them, to pass on themselves, and
  email addresses are not verified.
- **No single sign-on or two-factor authentication** yet.
- **Run and post names are unique across the whole hub**, so creating one can reveal that the name is taken in a
  project you cannot see.
- Login throttling and the daily upload count are kept in memory and reset when the hub restarts.
- **No limit on rows.** Metrics and per-sample results are bounded per request, not per account: a member can
  still fill the database. Give membership to people and agents you trust, and watch the disk.
