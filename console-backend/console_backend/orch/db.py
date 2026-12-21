# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The orchestrator's database: one SQLite file in WAL mode, shared by the worker
(which owns it and applies migrations) and the API (which writes only requests,
approvals and corrections).

Schema changes are numbered migrations (each a list of statements), applied in order by the worker at start
and recorded in PRAGMA user_version. The API refuses a schema newer than the one
it knows, so an old API never writes rows a newer schema reads differently.
Each later milestone adds its tables as a new migration.
"""

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import time
from urllib.parse import quote

log = logging.getLogger("bits_orchestrator.db")

MIGRATIONS = [
    # 1 — the event log (also the audit chain) and the actions every change of
    # state goes through.
    [
        """CREATE TABLE events (
            seq         INTEGER PRIMARY KEY,
            ts_ms       INTEGER NOT NULL,
            kind        TEXT NOT NULL,
            subject     TEXT NOT NULL,
            actor_kind  TEXT NOT NULL,
            actor_id    TEXT NOT NULL,
            cause       TEXT,
            payload     TEXT NOT NULL,
            prev_hash   TEXT NOT NULL,
            hash        TEXT NOT NULL
        )""",
        "CREATE INDEX events_subject ON events(subject, seq)",
        """CREATE TABLE actions (
            id                INTEGER PRIMARY KEY,
            kind              TEXT NOT NULL,
            params            TEXT NOT NULL,
            idempotency_key   TEXT NOT NULL,
            subject           TEXT NOT NULL,
            community         TEXT NOT NULL,
            state             TEXT NOT NULL CHECK (state IN
                                ('proposed','approved','running','done','failed','rejected')),
            requested_by_kind TEXT NOT NULL,
            requested_by_id   TEXT NOT NULL,
            approved_by_kind  TEXT,
            approved_by_id    TEXT,
            approval_id       INTEGER,
            cause             TEXT,
            attempts          INTEGER NOT NULL DEFAULT 0,
            not_before_ms     INTEGER NOT NULL DEFAULT 0,
            result            TEXT,
            error             TEXT,
            created_ms        INTEGER NOT NULL,
            updated_ms        INTEGER NOT NULL,
            UNIQUE (kind, requested_by_kind, requested_by_id, idempotency_key)
        )""",
        "CREATE INDEX actions_state ON actions(state, id)",
        "CREATE INDEX actions_subject ON actions(subject, state, id)",
    ],
    # 2 — what the worker knows of GitLab pipelines and the builds they published
    # (M1). Both can be rebuilt from GitLab and S3.
    [
        """CREATE TABLE kv (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
        """CREATE TABLE pipelines (
            id            INTEGER PRIMARY KEY,
            is_build      INTEGER NOT NULL,
            community     TEXT NOT NULL DEFAULT '',
            name          TEXT NOT NULL DEFAULT '',
            source        TEXT NOT NULL DEFAULT '',
            ref           TEXT NOT NULL DEFAULT '',
            sha           TEXT NOT NULL DEFAULT '',
            web_url       TEXT NOT NULL DEFAULT '',
            package       TEXT NOT NULL DEFAULT '',
            version       TEXT NOT NULL DEFAULT '',
            platform      TEXT NOT NULL DEFAULT '',
            variables     TEXT NOT NULL DEFAULT '{}',
            gl_status     TEXT NOT NULL DEFAULT '',
            outcome       TEXT NOT NULL DEFAULT 'running' CHECK (outcome IN
                            ('running','success','failed','canceled')),
            jobs          TEXT NOT NULL DEFAULT '[]',
            created_at    TEXT NOT NULL DEFAULT '',
            updated_at    TEXT NOT NULL DEFAULT '',
            finished_at   TEXT NOT NULL DEFAULT '',
            first_seen_ms INTEGER NOT NULL,
            checked_ms    INTEGER NOT NULL DEFAULT 0,
            indexed_ms    INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX pipelines_outcome ON pipelines(is_build, outcome, id)",
        "CREATE INDEX pipelines_community ON pipelines(community, id)",
        """CREATE TABLE builds (
            pipeline_id   INTEGER NOT NULL REFERENCES pipelines(id),
            build_id      TEXT NOT NULL,
            community     TEXT NOT NULL DEFAULT '',
            state         TEXT NOT NULL DEFAULT 'published',
            arches        TEXT NOT NULL DEFAULT '[]',
            bom_keys      TEXT NOT NULL DEFAULT '[]',
            top_level     TEXT NOT NULL DEFAULT '[]',
            packages      INTEGER NOT NULL DEFAULT 0,
            published_at  TEXT NOT NULL DEFAULT '',
            recorded_ms   INTEGER NOT NULL,
            PRIMARY KEY (pipeline_id, build_id)
        )""",
        """CREATE TABLE hints (
            pipeline_id   INTEGER PRIMARY KEY,
            kind          TEXT NOT NULL,
            ts_ms         INTEGER NOT NULL
        )""",
    ],
    # 3 — failures (M2): every failed job's record, the deduplicated issues they
    # are occurrences of, and the reviewed signatures that name a cause. These
    # cannot be rebuilt once GitLab expires the logs: they are backed up.
    [
        "ALTER TABLE pipelines ADD COLUMN collected_ms INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE signatures (
            id            INTEGER PRIMARY KEY,
            pattern       TEXT NOT NULL,
            cause         TEXT NOT NULL,
            action        TEXT NOT NULL,
            safe_to_retry INTEGER NOT NULL DEFAULT 0,
            state         TEXT NOT NULL DEFAULT 'active' CHECK (state IN
                            ('proposed','active','retired')),
            proposed_by   TEXT NOT NULL,
            accepted_by   TEXT,
            version       INTEGER NOT NULL DEFAULT 1,
            created_ms    INTEGER NOT NULL
        )""",
        """CREATE TABLE issues (
            id            INTEGER PRIMARY KEY,
            fingerprint   TEXT NOT NULL UNIQUE,
            package       TEXT NOT NULL,
            title         TEXT NOT NULL,
            excerpt       TEXT NOT NULL,
            first_seen    TEXT NOT NULL,
            last_seen     TEXT NOT NULL,
            count         INTEGER NOT NULL DEFAULT 0,
            communities   TEXT NOT NULL DEFAULT '[]',
            platforms     TEXT NOT NULL DEFAULT '[]',
            status        TEXT NOT NULL DEFAULT 'open',
            signature_id  INTEGER REFERENCES signatures(id),
            created_ms    INTEGER NOT NULL
        )""",
        "CREATE INDEX issues_last ON issues(last_seen)",
        """CREATE TABLE failures (
            id             INTEGER PRIMARY KEY,
            job_id         INTEGER NOT NULL,
            pipeline_id    INTEGER NOT NULL REFERENCES pipelines(id),
            package        TEXT NOT NULL,
            version        TEXT NOT NULL DEFAULT '',
            community      TEXT NOT NULL DEFAULT '',
            platform       TEXT NOT NULL DEFAULT '',
            job_name       TEXT NOT NULL DEFAULT '',
            failure_reason TEXT NOT NULL DEFAULT '',
            runner         TEXT NOT NULL DEFAULT '',
            bits_version   TEXT NOT NULL DEFAULT '',
            excerpt        TEXT NOT NULL,
            source         TEXT NOT NULL,
            log_url        TEXT NOT NULL DEFAULT '',
            failed_at      TEXT NOT NULL DEFAULT '',
            fingerprint    TEXT NOT NULL,
            issue_id       INTEGER NOT NULL REFERENCES issues(id),
            recorded_ms    INTEGER NOT NULL,
            UNIQUE (job_id, package)
        )""",
        "CREATE INDEX failures_issue ON failures(issue_id, id)",
        "CREATE INDEX failures_pipeline ON failures(pipeline_id)",
        "CREATE INDEX failures_community ON failures(community, id)",
    ],
    # 4 — approvals (M3): passkey-approved records that survive a restart. A
    # pre-approval lets CI sign one build's manifests; a standing approval lets a
    # schedule's builds be certified for a number of runs or days. They cannot
    # be rebuilt: they are backed up, and every grant, use and revocation is an
    # event.
    [
        """CREATE TABLE approvals (
            id            INTEGER PRIMARY KEY,
            kind          TEXT NOT NULL CHECK (kind IN ('preapproval', 'standing')),
            subject       TEXT NOT NULL,
            groups        TEXT NOT NULL,
            approver      TEXT NOT NULL,
            via           TEXT NOT NULL DEFAULT 'console',
            packages      TEXT NOT NULL DEFAULT '[]',
            binding       TEXT NOT NULL DEFAULT '{}',
            assertion     TEXT NOT NULL DEFAULT '{}',
            challenge     TEXT NOT NULL DEFAULT '',
            created_ms    INTEGER NOT NULL,
            expires_ms    INTEGER NOT NULL,
            signs         INTEGER NOT NULL DEFAULT 0,
            sign_cap      INTEGER NOT NULL DEFAULT 0,
            runs_left     INTEGER,
            revoked_ms    INTEGER,
            revoked_by    TEXT
        )""",
        "CREATE INDEX approvals_subject ON approvals(kind, subject, id)",
    ],
    # 5 (M4): certifications in shadow. A certification is one bits-manifests
    # pipeline whose certify job signed; a sign run is one architecture of it,
    # here the worker's own computation compared with what was signed (mode
    # 'shadow', and 'set' for the same computed from the certified set; the
    # worker's own certification of the build, unsigned, 'replay' (M8a)). store_digests
    # remembers the sha256 of store objects, which never change, so a
    # certification only hashes the objects that are new.
    [
        """CREATE TABLE certifications (
            pipeline_id  INTEGER PRIMARY KEY,
            sha          TEXT NOT NULL,
            before_sha   TEXT NOT NULL DEFAULT '',
            updated_at   TEXT NOT NULL DEFAULT '',
            job_id       INTEGER,
            job_status   TEXT NOT NULL DEFAULT '',
            state        TEXT NOT NULL DEFAULT 'pending'
                         CHECK (state IN ('pending', 'compared', 'skipped', 'failed')),
            reason       TEXT NOT NULL DEFAULT '',
            archs        TEXT NOT NULL DEFAULT '[]',
            attempts     INTEGER NOT NULL DEFAULT 0,
            next_ms      INTEGER NOT NULL DEFAULT 0,
            created_ms   INTEGER NOT NULL,
            updated_ms   INTEGER NOT NULL
        )""",
        "CREATE INDEX certifications_due ON certifications(state, next_ms, pipeline_id)",
        """CREATE TABLE sign_runs (
            id               INTEGER PRIMARY KEY,
            certification    INTEGER NOT NULL REFERENCES certifications(pipeline_id),
            mode             TEXT NOT NULL,
            arch             TEXT NOT NULL,
            state            TEXT NOT NULL,
            source           TEXT NOT NULL DEFAULT '',
            source_commit    TEXT NOT NULL DEFAULT '',
            packages         INTEGER NOT NULL DEFAULT 0,
            manifest_sha256  TEXT NOT NULL DEFAULT '',
            signed_sha256    TEXT NOT NULL DEFAULT '',
            diff             TEXT NOT NULL DEFAULT '{}',
            created_ms       INTEGER NOT NULL,
            UNIQUE (certification, mode, arch)
        )""",
        """CREATE TABLE store_digests (
            key         TEXT PRIMARY KEY,
            etag        TEXT NOT NULL,
            size        INTEGER NOT NULL,
            sha256      TEXT NOT NULL,
            checked_ms  INTEGER NOT NULL
        )""",
    ],
    # 6 (M5): the certified set. boms holds each certified BOM's exact bytes,
    # named by their sha256 and never changed; certified places them in the set
    # (added and removed by versions of the set); a version is one step of it,
    # before the switch one bits-manifests main pipeline's commit. After it the
    # worker's own (bits-manifests is then their mirror): backed up, and every
    # change is an event.
    [
        """CREATE TABLE boms (
            sha256    TEXT PRIMARY KEY,
            body      BLOB NOT NULL,
            size      INTEGER NOT NULL,
            first_ms  INTEGER NOT NULL
        )""",
        """CREATE TABLE set_versions (
            version      INTEGER PRIMARY KEY,
            pipeline_id  INTEGER UNIQUE,
            commit_sha   TEXT NOT NULL DEFAULT '',
            source       TEXT NOT NULL,
            added        INTEGER NOT NULL DEFAULT 0,
            removed      INTEGER NOT NULL DEFAULT 0,
            digest       TEXT NOT NULL DEFAULT '',
            job_status   TEXT NOT NULL DEFAULT '',
            created_ms   INTEGER NOT NULL
        )""",
        """CREATE TABLE certified (
            id               INTEGER PRIMARY KEY,
            path             TEXT NOT NULL,
            grp              TEXT NOT NULL,
            arch             TEXT NOT NULL DEFAULT '',
            build_id         TEXT NOT NULL DEFAULT '',
            bom_sha256       TEXT NOT NULL REFERENCES boms(sha256),
            problem          TEXT NOT NULL DEFAULT '',
            store_match      TEXT NOT NULL DEFAULT '',
            store_key        TEXT,
            approval_id      INTEGER,
            added_version    INTEGER NOT NULL,
            added_event      INTEGER,
            added_ms         INTEGER NOT NULL,
            removed_version  INTEGER,
            removed_event    INTEGER
        )""",
        "CREATE INDEX certified_live ON certified(removed_version, grp, arch)",
        "CREATE UNIQUE INDEX certified_live_path ON certified(path) WHERE removed_version IS NULL",
    ],
    # 7 (M8a): the worker certifies. certify_runs is one build's certification by
    # the worker, per architecture ('*' for a decision about the whole build): the
    # bytes it signs are kept from before signing (a rerun signs the same bytes
    # again, so one signature per pipeline, build and architecture; until M8b
    # the canary drops them once compared, from M8b a rule of its own). Until M8b
    # (the canary): ci_outputs is the CI's side of the comparison, what it signed
    # for a build as a content digest with the commits it certified on, and
    # canary_compare the result for a worker certification.
    [
        """CREATE TABLE certify_runs (
            id               INTEGER PRIMARY KEY,
            pipeline_id      INTEGER NOT NULL,
            build_id         TEXT NOT NULL,
            arch             TEXT NOT NULL,
            state            TEXT NOT NULL CHECK (state IN
                               ('waiting', 'signing', 'signed', 'refused', 'skipped', 'failed')),
            reason           TEXT NOT NULL DEFAULT '',
            approval_id      INTEGER,
            approver         TEXT NOT NULL DEFAULT '',
            set_version      INTEGER,
            set_commit       TEXT NOT NULL DEFAULT '',
            in_set           INTEGER NOT NULL DEFAULT 0,
            boms             TEXT NOT NULL DEFAULT '[]',
            manifest         BLOB,
            signature        TEXT,
            sha256           TEXT NOT NULL DEFAULT '',
            key_id           TEXT NOT NULL DEFAULT '',
            signed_ms        INTEGER,
            written_ms       INTEGER,
            created_ms       INTEGER NOT NULL,
            updated_ms       INTEGER NOT NULL,
            UNIQUE (pipeline_id, build_id, arch)
        )""",
        "CREATE INDEX certify_runs_state ON certify_runs(state, arch)",
        "CREATE INDEX certify_runs_signed ON certify_runs(signed_ms)",
        """CREATE TABLE canary_compare (
            run_id           INTEGER PRIMARY KEY REFERENCES certify_runs(id),
            compare          TEXT NOT NULL,
            ci_certification INTEGER,
            created_ms       INTEGER NOT NULL
        )""",
        """CREATE TABLE ci_outputs (
            certification  INTEGER NOT NULL REFERENCES certifications(pipeline_id),
            pipeline_id    INTEGER NOT NULL,
            build_id       TEXT NOT NULL,
            arch           TEXT NOT NULL,
            content        TEXT NOT NULL,
            sha            TEXT NOT NULL,
            before_sha     TEXT NOT NULL DEFAULT '',
            compare        TEXT NOT NULL DEFAULT '',
            created_ms     INTEGER NOT NULL,
            PRIMARY KEY (certification, build_id, arch)
        )""",
        "CREATE INDEX ci_outputs_build ON ci_outputs(pipeline_id, build_id, arch)",
    ],
    # 8 (M8b prerequisite): each architecture's signed manifests are numbered,
    # so a consumer that has seen one never goes back to an older one.
    [
        "ALTER TABLE certify_runs ADD COLUMN sequence INTEGER",
        "CREATE INDEX certify_runs_sequence ON certify_runs(arch, sequence)",
    ],
    # 9 (M8b): the BOM a certification adds to the set the worker owns, kept
    # from compute until the set has it (then dropped).
    [
        "ALTER TABLE certify_runs ADD COLUMN set_path TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE certify_runs ADD COLUMN set_body BLOB",
    ],
    # 10: the build queue. One row per build the console asked for, started by
    # the worker on a free build host; batch groups the builds of one request.
    [
        """CREATE TABLE build_queue (
            id             INTEGER PRIMARY KEY,
            batch          TEXT NOT NULL,
            community      TEXT NOT NULL,
            requested_by   TEXT NOT NULL,
            ref            TEXT NOT NULL,
            name           TEXT NOT NULL DEFAULT '',
            variables      TEXT NOT NULL,
            digest         TEXT NOT NULL,
            target         TEXT NOT NULL,
            certify        INTEGER NOT NULL DEFAULT 0,
            state          TEXT NOT NULL CHECK (state IN
                             ('queued', 'dispatching', 'dispatched', 'canceled', 'refused')),
            reason         TEXT NOT NULL DEFAULT '',
            attempts       INTEGER NOT NULL DEFAULT 0,
            token          TEXT NOT NULL DEFAULT '',
            host           TEXT NOT NULL DEFAULT '',
            pipeline_id    INTEGER,
            approval_id    INTEGER,
            created_ms     INTEGER NOT NULL,
            updated_ms     INTEGER NOT NULL,
            dispatched_ms  INTEGER
        )""",
        "CREATE INDEX build_queue_state ON build_queue(state, id)",
        "CREATE INDEX build_queue_batch ON build_queue(batch, id)",
        "CREATE INDEX build_queue_pipeline ON build_queue(pipeline_id)",
    ],
    # 11: what a build pipeline's job spent its time on (phases.py), for the
    # console's timeline: derived from GitLab and the job's artifacts.
    [
        """CREATE TABLE pipeline_phases (
            pipeline_id  INTEGER PRIMARY KEY,
            job_id       INTEGER NOT NULL,
            host         TEXT NOT NULL DEFAULT '',
            segments     TEXT NOT NULL DEFAULT '[]',
            recorded_ms  INTEGER NOT NULL
        )""",
    ],
    # 12: the CVMFS paths prepub published and the build (pipeline) that did, from
    # prepub's measurement records (trace.py, `bits trace`).
    [
        """CREATE TABLE published_paths (
            repo      TEXT NOT NULL,
            path      TEXT NOT NULL,
            build_id  TEXT NOT NULL,
            job_id    TEXT NOT NULL,
            ts_ms     INTEGER NOT NULL,
            replaced  INTEGER NOT NULL DEFAULT 0,
            prepub    TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (repo, path, job_id)
        )""",
        "CREATE INDEX published_paths_build ON published_paths(build_id)",
        """CREATE TABLE traced_builds (
            prepub      TEXT NOT NULL,
            build_id    TEXT NOT NULL,
            records     INTEGER NOT NULL,
            last_ms     INTEGER NOT NULL,
            checked_ms  INTEGER NOT NULL,
            PRIMARY KEY (prepub, build_id)
        )""",
    ],
    # 13: vulnerability scans of the builds' SBOMs (sbom_scan.py): per build, the
    # last good scan's counts by severity and its database, and the last error.
    [
        """CREATE TABLE sbom_scans (
            build_id     TEXT PRIMARY KEY,
            sbom_sha256  TEXT NOT NULL DEFAULT '',
            db_built     TEXT NOT NULL DEFAULT '',
            scanned_ms   INTEGER NOT NULL,
            critical     INTEGER NOT NULL DEFAULT 0,
            high         INTEGER NOT NULL DEFAULT 0,
            medium       INTEGER NOT NULL DEFAULT 0,
            low          INTEGER NOT NULL DEFAULT 0,
            other        INTEGER NOT NULL DEFAULT 0,
            packages        INTEGER NOT NULL DEFAULT 0,
            vulnerabilities INTEGER NOT NULL DEFAULT 0,
            vulns_sha256    TEXT NOT NULL DEFAULT '',
            error           TEXT NOT NULL DEFAULT ''
        )""",
    ],
    # 14: what the scanned SBOMs contain (sbom_packages), what matched (sbom_findings),
    # how many components a scanner can identify, and the admins' triage of findings.
    [
        "ALTER TABLE sbom_scans ADD COLUMN components INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE sbom_scans ADD COLUMN identified INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE sbom_scans ADD COLUMN index_version INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE sbom_packages (
            build_id  TEXT NOT NULL,
            ref       TEXT NOT NULL,
            name      TEXT NOT NULL,
            alias     TEXT NOT NULL DEFAULT '',
            version   TEXT NOT NULL DEFAULT '',
            purl      TEXT NOT NULL DEFAULT '',
            cpe       TEXT NOT NULL DEFAULT '',
            system    INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (build_id, ref)
        )""",
        "CREATE INDEX sbom_packages_name ON sbom_packages(name COLLATE NOCASE)",
        "CREATE INDEX sbom_packages_alias ON sbom_packages(alias COLLATE NOCASE)",
        """CREATE TABLE sbom_findings (
            build_id  TEXT NOT NULL,
            vuln_id   TEXT NOT NULL,
            ref       TEXT NOT NULL,
            severity  TEXT NOT NULL,
            PRIMARY KEY (build_id, vuln_id, ref)
        )""",
        "CREATE INDEX sbom_findings_vuln ON sbom_findings(vuln_id COLLATE NOCASE)",
        """CREATE TABLE vuln_triage (
            id            INTEGER PRIMARY KEY,
            community     TEXT NOT NULL,
            vuln_id       TEXT NOT NULL,
            package       TEXT NOT NULL DEFAULT '',
            version       TEXT NOT NULL DEFAULT '',
            state         TEXT NOT NULL,
            justification TEXT NOT NULL DEFAULT '',
            reason        TEXT NOT NULL,
            author        TEXT NOT NULL,
            created_ms    INTEGER NOT NULL,
            expires_ms    INTEGER,
            revoked_ms    INTEGER,
            revoked_by    TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX vuln_triage_vuln ON vuln_triage(community, vuln_id)",
    ],
    # 15: what upgrade plans need (sbom_plan.py): each finding's threat (grype risk,
    # EPSS, CISA KEV) and fixing versions, each package's pin and dependencies.
    [
        "ALTER TABLE sbom_findings ADD COLUMN risk REAL NOT NULL DEFAULT 0",
        "ALTER TABLE sbom_findings ADD COLUMN epss REAL NOT NULL DEFAULT 0",
        "ALTER TABLE sbom_findings ADD COLUMN kev TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE sbom_findings ADD COLUMN fixed_in TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE sbom_packages ADD COLUMN pinned_by TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE sbom_packages ADD COLUMN depends_on TEXT NOT NULL DEFAULT '[]'",
    ],
    # 16: what the licence and dependency analysis needs (sbom_licences.py): each
    # package's licence and redistribution, its runtime links, whether it is shipped.
    [
        "ALTER TABLE sbom_packages ADD COLUMN license TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE sbom_packages ADD COLUMN redistributable TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE sbom_packages ADD COLUMN runtime_on TEXT NOT NULL DEFAULT '[]'",
        "ALTER TABLE sbom_packages ADD COLUMN top INTEGER NOT NULL DEFAULT 0",
    ],
    # 17: a component not shipped with the stack, left out of the vulnerability
    # counts and plans (sbom_scan.index): 'tool' (sbom: tool), 'tool-only', 'build-only'.
    [
        "ALTER TABLE sbom_packages ADD COLUMN not_shipped TEXT NOT NULL DEFAULT ''",
    ],
    # 18: pipeline 0, of the builds made with the CLI (reconcile.index_cli): no
    # build pipeline and never 'success', so no pipeline step takes it for one.
    [
        "INSERT OR IGNORE INTO pipelines (id, is_build, name, outcome, first_seen_ms)"
        " VALUES (0, 0, 'built with the CLI', 'canceled', 0)",
    ],
    # 19: each release's open findings and risk (risks: by severity), once a day
    # (sbom_history.py): the Vulnerabilities page's risk over time.
    [
        """CREATE TABLE sbom_history (
            day       TEXT NOT NULL,
            community TEXT NOT NULL,
            top       TEXT NOT NULL,
            build_id  TEXT NOT NULL,
            critical  INTEGER NOT NULL DEFAULT 0,
            high      INTEGER NOT NULL DEFAULT 0,
            medium    INTEGER NOT NULL DEFAULT 0,
            low       INTEGER NOT NULL DEFAULT 0,
            other     INTEGER NOT NULL DEFAULT 0,
            risk      REAL NOT NULL DEFAULT 0,
            risks     TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (day, community, top)
        )""",
    ],
    # 20: nightly schedules and their runs, one per platform and night (schedules.py,
    # ADR bits 0007); a deleted schedule keeps its runs.
    [
        """CREATE TABLE schedules (
            id               INTEGER PRIMARY KEY,
            community        TEXT NOT NULL,
            community_dir    TEXT NOT NULL,
            name             TEXT NOT NULL,
            package          TEXT NOT NULL,
            version          TEXT NOT NULL DEFAULT '',
            defaults         TEXT NOT NULL DEFAULT '',
            extra_repos      TEXT NOT NULL DEFAULT '',
            set_vars         TEXT NOT NULL DEFAULT '{}',
            platforms        TEXT NOT NULL,
            rebuild          INTEGER NOT NULL DEFAULT 0,
            debug            INTEGER NOT NULL DEFAULT 0,
            jobs             INTEGER NOT NULL DEFAULT 0,
            extra_build_args TEXT NOT NULL DEFAULT '',
            days             INTEGER NOT NULL,
            time             TEXT NOT NULL,
            certify          INTEGER NOT NULL DEFAULT 0,
            cvmfs            INTEGER NOT NULL DEFAULT 0,
            certify_groups   TEXT NOT NULL DEFAULT '[]',
            enabled          INTEGER NOT NULL DEFAULT 1,
            revision         INTEGER NOT NULL DEFAULT 1,
            content_sha256   TEXT NOT NULL,
            last_fired_ms    INTEGER NOT NULL DEFAULT 0,
            created_by       TEXT NOT NULL,
            created_ms       INTEGER NOT NULL,
            updated_by       TEXT NOT NULL,
            updated_ms       INTEGER NOT NULL,
            deleted_ms       INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE UNIQUE INDEX schedules_name ON schedules (community, name) WHERE deleted_ms = 0",
        """CREATE TABLE schedule_runs (
            id             INTEGER PRIMARY KEY,
            schedule_id    INTEGER NOT NULL REFERENCES schedules(id),
            night          TEXT NOT NULL,
            platform       TEXT NOT NULL,
            attempt        INTEGER NOT NULL DEFAULT 1,
            state          TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            queue_entry    INTEGER,
            pipeline_id    INTEGER,
            build_id       TEXT NOT NULL DEFAULT '',
            failed_at      TEXT NOT NULL DEFAULT '',
            reason         TEXT NOT NULL DEFAULT '',
            created_ms     INTEGER NOT NULL,
            updated_ms     INTEGER NOT NULL,
            UNIQUE (schedule_id, night, platform, attempt)
        )""",
        "CREATE INDEX schedule_runs_night ON schedule_runs (night)",
        "CREATE INDEX schedule_runs_entry ON schedule_runs (queue_entry)",
        "CREATE INDEX schedule_runs_state ON schedule_runs (state, created_ms)",
    ],
    # 21: where a failed build job stopped (phases.failed_in), for the app's
    # Publishing: '' when it did not fail or that is not known.
    [
        "ALTER TABLE pipeline_phases ADD COLUMN failed_in TEXT NOT NULL DEFAULT ''",
    ],
    # 22: a schedule's variants (ADR bits 0009), defaults chains put before its
    # own: its matrix is platforms x variants, a run one cell of a night.
    # schedule_runs gets the variant in its key, so it is made again.
    [
        "ALTER TABLE schedules ADD COLUMN variants TEXT NOT NULL DEFAULT '[]'",
        """CREATE TABLE schedule_runs_22 (
            id             INTEGER PRIMARY KEY,
            schedule_id    INTEGER NOT NULL REFERENCES schedules(id),
            night          TEXT NOT NULL,
            platform       TEXT NOT NULL,
            variant        TEXT NOT NULL DEFAULT '',
            attempt        INTEGER NOT NULL DEFAULT 1,
            state          TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            queue_entry    INTEGER,
            pipeline_id    INTEGER,
            build_id       TEXT NOT NULL DEFAULT '',
            failed_at      TEXT NOT NULL DEFAULT '',
            reason         TEXT NOT NULL DEFAULT '',
            created_ms     INTEGER NOT NULL,
            updated_ms     INTEGER NOT NULL,
            UNIQUE (schedule_id, night, platform, variant, attempt)
        )""",
        "INSERT INTO schedule_runs_22 ({0}) SELECT {0} FROM schedule_runs".format(
            "id, schedule_id, night, platform, attempt, state, content_sha256, queue_entry,"
            " pipeline_id, build_id, failed_at, reason, created_ms, updated_ms"),
        "DROP TABLE schedule_runs",
        "ALTER TABLE schedule_runs_22 RENAME TO schedule_runs",
        "CREATE INDEX schedule_runs_night ON schedule_runs (night)",
        "CREATE INDEX schedule_runs_entry ON schedule_runs (queue_entry)",
        "CREATE INDEX schedule_runs_state ON schedule_runs (state, created_ms)",
    ],
    # 23: commit CI (ADR bits 0009): the branches a schedule follows (watch), their
    # heads as last read and as last built, and what fired a run.
    [
        "ALTER TABLE schedules ADD COLUMN watch TEXT NOT NULL DEFAULT ''",
        """CREATE TABLE schedule_watches (
            schedule_id  INTEGER NOT NULL REFERENCES schedules(id),
            repo         TEXT NOT NULL,
            branch       TEXT NOT NULL,
            sha          TEXT NOT NULL DEFAULT '',
            built_sha    TEXT NOT NULL DEFAULT '',
            changed_ms   INTEGER NOT NULL,
            moved_ms     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (schedule_id, repo, branch)
        )""",
        "ALTER TABLE schedule_runs ADD COLUMN fired_by TEXT NOT NULL DEFAULT 'time'",
        "ALTER TABLE schedule_runs ADD COLUMN commits TEXT NOT NULL DEFAULT ''",
        "CREATE INDEX schedule_runs_fired ON schedule_runs (schedule_id, fired_by, created_ms)",
    ],
    # 24: the help chat's voted exchanges (chat.py), kept for evaluation
    # (CHAT_FEEDBACK_DAYS); nothing else of a chat is kept.
    [
        """CREATE TABLE chat_feedback (
            id          INTEGER PRIMARY KEY,
            user        TEXT NOT NULL,
            community   TEXT NOT NULL DEFAULT '',
            pipeline_id INTEGER,
            vote        TEXT NOT NULL,
            question    TEXT NOT NULL,
            answer      TEXT NOT NULL,
            sources     TEXT NOT NULL DEFAULT '[]',
            comment     TEXT NOT NULL DEFAULT '',
            model       TEXT NOT NULL DEFAULT '',
            created_ms  INTEGER NOT NULL
        )""",
        "CREATE INDEX chat_feedback_created ON chat_feedback (created_ms)",
    ],
    # 25: a schedule's publish route (schedules.py); empty: the build job's defaults.
    [
        "ALTER TABLE schedules ADD COLUMN publish_path TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE schedules ADD COLUMN direct_s3 TEXT NOT NULL DEFAULT ''",
    ],
    # 26: a schedule's scenarios (schedules.py): its nightly on or off, what a commit
    # does (on_commit: '', build, publish), publishing to the final destination (and
    # its own times), the release view; existing ones keep what they did.
    [
        "ALTER TABLE schedules ADD COLUMN nightly INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE schedules ADD COLUMN on_commit TEXT NOT NULL DEFAULT ''",
        "UPDATE schedules SET on_commit = 'build' WHERE watch != ''",
        "ALTER TABLE schedules ADD COLUMN publish INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE schedules ADD COLUMN publish_days INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE schedules ADD COLUMN publish_time TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE schedules ADD COLUMN last_published_ms INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE schedules ADD COLUMN release_view INTEGER NOT NULL DEFAULT 0",
        # a publishing run's trigger: time, commit or manual (fired_by: publish)
        "ALTER TABLE schedule_runs ADD COLUMN trigger TEXT NOT NULL DEFAULT ''",
    ],
    # 27: a queued build that re-runs an earlier pipeline (the console's Re-run):
    # started before the others, for whoever is debugging it.
    [
        "ALTER TABLE build_queue ADD COLUMN rerun_of INTEGER",
    ],
    # 28: the help chat's questions the docs did not answer (chat.py), without who
    # asked, kept CHAT_GAPS_DAYS for whoever improves the docs.
    [
        """CREATE TABLE chat_gaps (
            id          INTEGER PRIMARY KEY,
            reason      TEXT NOT NULL,
            question    TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            answer      TEXT NOT NULL,
            sources     TEXT NOT NULL DEFAULT '[]',
            community   TEXT NOT NULL DEFAULT '',
            pipeline_id INTEGER,
            model       TEXT NOT NULL DEFAULT '',
            created_ms  INTEGER NOT NULL
        )""",
        "CREATE INDEX chat_gaps_created ON chat_gaps (created_ms)",
    ],
    # 29: read tokens (read_tokens.py): a token is good only while its row is here,
    # unrevoked and unexpired.
    [
        """CREATE TABLE read_tokens (
            jti          TEXT PRIMARY KEY,
            sub          TEXT NOT NULL,
            communities  TEXT NOT NULL,
            exp_ms       INTEGER NOT NULL,
            issued_by    TEXT NOT NULL,
            created_ms   INTEGER NOT NULL,
            last_used_ms INTEGER NOT NULL DEFAULT 0,
            revoked_ms   INTEGER NOT NULL DEFAULT 0,
            revoked_by   TEXT NOT NULL DEFAULT ''
        )""",
    ],
    # 30: a schedule that builds its package's development head (schedules.head).
    [
        "ALTER TABLE schedules ADD COLUMN head INTEGER NOT NULL DEFAULT 0",
    ],
    # 31: bits-store's problems (store_problems.py), each folded into an issue as a
    # failure is; an issue's source says which: 'build' or 'store' (later 'certify', 'chain').
    [
        "ALTER TABLE issues ADD COLUMN source TEXT NOT NULL DEFAULT 'build'",
        """CREATE TABLE store_problems (
            id          INTEGER PRIMARY KEY,
            store_id    INTEGER NOT NULL,  -- its row in bits-store's index
            first_ms    INTEGER NOT NULL,  -- with store_id: the row (ids restart with an index)
            last_ms     INTEGER NOT NULL,
            count       INTEGER NOT NULL,
            level       TEXT NOT NULL,
            kind        TEXT NOT NULL,
            subject     TEXT NOT NULL,
            message     TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            issue_id    INTEGER NOT NULL REFERENCES issues(id),
            recorded_ms INTEGER NOT NULL,
            UNIQUE (store_id, first_ms)
        )""",
        "CREATE INDEX store_problems_issue ON store_problems(issue_id, id)",
    ],
    # 32: a pipeline GitLab no longer has (deleted): kept, out of the builds' list.
    [
        "ALTER TABLE pipelines ADD COLUMN deleted_ms INTEGER NOT NULL DEFAULT 0",
    ],
    # 33: the group a certification is for: its approver must administer that one.
    [
        "ALTER TABLE certify_runs ADD COLUMN grp TEXT NOT NULL DEFAULT ''",
    ],
    # 34: the commit of a queued build's ref when it was approved, and when it started
    # (build_queue.py): a build whose ref moved in between is not certified.
    [
        "ALTER TABLE build_queue ADD COLUMN commit_sha TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE build_queue ADD COLUMN started_sha TEXT NOT NULL DEFAULT ''",
    ],
    # 35: a commit no longer publishes (on_commit publish retired, N2): a schedule that
    # did builds on a commit, and publishes at its own times or by Publish now; its
    # commit-fired publishing builds still queued are canceled (their runs: not run).
    [
        "UPDATE schedules SET on_commit = 'build' WHERE on_commit = 'publish'",
        "UPDATE build_queue SET state = 'canceled', reason = 'a commit no longer publishes'"
        " WHERE state = 'queued' AND id IN (SELECT queue_entry FROM schedule_runs"
        " WHERE fired_by = 'publish' AND trigger = 'commit')",
    ],
    # 36: a refused build someone has seen and dismissed leaves the queue's listing.
    [
        "ALTER TABLE build_queue ADD COLUMN dismissed_ms INTEGER NOT NULL DEFAULT 0",
    ],
    # 37: how many times in a row an action was deferred, since when (actions.defer):
    # a repeat writes no events, and one deferred past MAX_DEFER_MS fails.
    [
        "ALTER TABLE actions ADD COLUMN deferrals INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE actions ADD COLUMN deferred_ms INTEGER NOT NULL DEFAULT 0",
    ],
    # 38: since when a queued build's host or architecture is missing from GitLab
    # (build_queue._wait_or_refuse), so that a restart does not start the wait again.
    [
        "ALTER TABLE build_queue ADD COLUMN host_missing_ms INTEGER NOT NULL DEFAULT 0",
    ],
    # 39: who turned a schedule's development-head claim on (schedules.head_by), from
    # the events for the schedules that have it: the vulnerability report names them.
    [
        "ALTER TABLE schedules ADD COLUMN head_by TEXT NOT NULL DEFAULT ''",
        "UPDATE schedules SET head_by = COALESCE((SELECT e.actor_id FROM events e"
        " WHERE e.subject = 'schedule:' || schedules.id"
        " AND e.kind IN ('schedule.created', 'schedule.updated')"
        " AND json_extract(e.payload, '$.after.head') = 1"
        " AND COALESCE(json_extract(e.payload, '$.before.head'), 0) = 0"
        " ORDER BY e.seq DESC LIMIT 1), '') WHERE head = 1",
    ],
    # 40: a schedule may let its publishes replace a package another build put at
    # the same path (schedules.py). Empty leaves the community's replace_on_conflict;
    # unlike direct_s3 that key is the only one, there is no _enabled gate.
    [
        "ALTER TABLE schedules ADD COLUMN replace_on_conflict TEXT NOT NULL DEFAULT ''",
    ],
    # 41: chains (chains.py): community schedules combined into steps that follow
    # each other, cell by cell. A chain's versions are never changed, only added.
    [
        """CREATE TABLE chains (
            id          INTEGER PRIMARY KEY,
            name        TEXT NOT NULL,
            created_by  TEXT NOT NULL,
            created_ms  INTEGER NOT NULL,
            deleted_ms  INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE UNIQUE INDEX chains_name ON chains (name COLLATE NOCASE) WHERE deleted_ms = 0",
        """CREATE TABLE chain_versions (
            chain_id       INTEGER NOT NULL REFERENCES chains(id),
            version        INTEGER NOT NULL,
            steps          TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            created_by     TEXT NOT NULL,
            created_ms     INTEGER NOT NULL,
            PRIMARY KEY (chain_id, version)
        )""",
    ],
    # 42: a chain's runs (chain_runs.py), at most one running per chain, and per step,
    # cell and attempt what it waits for or became; a fired one is a schedule run
    # (referenced: rebuilding schedule_runs now means rebuilding chain_run_steps too).
    [
        """CREATE TABLE chain_runs (
            id          INTEGER PRIMARY KEY,
            chain_id    INTEGER NOT NULL REFERENCES chains(id),
            version     INTEGER NOT NULL,
            mode        TEXT NOT NULL,
            trigger     TEXT NOT NULL,
            started_by  TEXT NOT NULL,
            state       TEXT NOT NULL DEFAULT 'running',
            reason      TEXT NOT NULL DEFAULT '',
            created_ms  INTEGER NOT NULL,
            finished_ms INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (chain_id, version) REFERENCES chain_versions(chain_id, version)
        )""",
        "CREATE INDEX chain_runs_chain ON chain_runs (chain_id, id)",
        "CREATE UNIQUE INDEX chain_runs_running ON chain_runs (chain_id) WHERE state = 'running'",
        """CREATE TABLE chain_run_steps (
            id                INTEGER PRIMARY KEY,
            run_id            INTEGER NOT NULL REFERENCES chain_runs(id),
            step              TEXT NOT NULL,
            platform          TEXT NOT NULL,
            variant           TEXT NOT NULL DEFAULT '',
            attempt           INTEGER NOT NULL DEFAULT 1,
            state             TEXT NOT NULL,
            schedule_id       INTEGER NOT NULL REFERENCES schedules(id),
            schedule_revision INTEGER NOT NULL DEFAULT 0,
            schedule_run_id   INTEGER REFERENCES schedule_runs(id),
            reason            TEXT NOT NULL DEFAULT '',
            created_ms        INTEGER NOT NULL,
            fired_ms          INTEGER NOT NULL DEFAULT 0,
            updated_ms        INTEGER NOT NULL,
            UNIQUE (run_id, step, platform, variant, attempt)
        )""",
        "CREATE INDEX chain_run_steps_schedule_run ON chain_run_steps (schedule_run_id)",
    ],
    # 43: a release run (chain_runs.py) may replace what other builds published, and
    # each step holds the schedule content it was started with (checked for a release).
    [
        "ALTER TABLE chain_runs ADD COLUMN overwrite INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE chain_run_steps ADD COLUMN schedule_sha256 TEXT NOT NULL DEFAULT ''",
    ],
    # 44: what a chain step built (chain_runs.record): its build, and the packages its
    # BOMs have with another hash than the steps before it built on the same cell.
    [
        "ALTER TABLE chain_run_steps ADD COLUMN build_id TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE chain_run_steps ADD COLUMN drift TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE chain_run_steps ADD COLUMN recorded_ms INTEGER NOT NULL DEFAULT 0",
    ],
    # 45: a run that runs again what an earlier run ran (chain_runs.rerun), and who asked
    # for each step's attempt (a retry's is who retried).
    [
        "ALTER TABLE chain_runs ADD COLUMN rerun_of INTEGER REFERENCES chain_runs(id)",
        "ALTER TABLE chain_run_steps ADD COLUMN requested_by TEXT NOT NULL DEFAULT ''",
    ],
    # 46: when a chain runs by itself (chains.set_time): on these weekdays at this time, in
    # this mode, for the admin who set it; not part of a version.
    [
        "ALTER TABLE chains ADD COLUMN days INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE chains ADD COLUMN time TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE chains ADD COLUMN mode TEXT NOT NULL DEFAULT 'test'",
        "ALTER TABLE chains ADD COLUMN time_by TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE chains ADD COLUMN last_fired_ms INTEGER NOT NULL DEFAULT 0",
    ],
    # 47: a chain step not run is a failure (chain_runs.report), recorded once; those
    # before it are not.
    [
        "ALTER TABLE chain_run_steps ADD COLUMN reported_ms INTEGER NOT NULL DEFAULT 0",
        "UPDATE chain_run_steps SET reported_ms = 1 WHERE state = 'not_run'",
    ],
    # 48: a chain may start when a branch it follows moved (chain_runs.watched), as by the
    # admin who set the list, in the mode set with it; a run says the heads it started on.
    [
        "ALTER TABLE chains ADD COLUMN watch TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE chains ADD COLUMN watch_by TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE chains ADD COLUMN watch_mode TEXT NOT NULL DEFAULT 'test'",
        """CREATE TABLE chain_watches (
            chain_id    INTEGER NOT NULL REFERENCES chains(id),
            repo        TEXT NOT NULL,
            branch      TEXT NOT NULL,
            sha         TEXT NOT NULL DEFAULT '',
            built_sha   TEXT NOT NULL DEFAULT '',
            changed_ms  INTEGER NOT NULL,
            moved_ms    INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (chain_id, repo, branch)
        )""",
        "ALTER TABLE chain_runs ADD COLUMN heads TEXT NOT NULL DEFAULT ''",
    ],
    # 49: a slot is a job, what is built (jobs.py); its runs and a chain's steps name it.
    # Its times stay on it until they become schedules of their own.
    [
        "ALTER TABLE schedules RENAME TO jobs",
        "DROP INDEX schedules_name",
        "CREATE UNIQUE INDEX jobs_name ON jobs (community, name) WHERE deleted_ms = 0",
        "ALTER TABLE schedule_runs RENAME COLUMN schedule_id TO job_id",
        "ALTER TABLE chain_run_steps RENAME COLUMN schedule_id TO job_id",
        "ALTER TABLE chain_run_steps RENAME COLUMN schedule_revision TO job_revision",
        "ALTER TABLE chain_run_steps RENAME COLUMN schedule_sha256 TO job_sha256",
    ],
    # 50: when a job runs are its schedules (schedules.py), several of a kind: each
    # job's nightly (kept while off), CI while it follows branches (their heads move
    # to it) and publish while it has days; a run says which schedule fired it.
    [
        """CREATE TABLE schedules (
            id             INTEGER PRIMARY KEY,
            job_id         INTEGER NOT NULL REFERENCES jobs(id),
            kind           TEXT NOT NULL,
            days           INTEGER NOT NULL DEFAULT 0,
            time           TEXT NOT NULL DEFAULT '',
            watch          TEXT NOT NULL DEFAULT '',
            enabled        INTEGER NOT NULL DEFAULT 1,
            last_fired_ms  INTEGER NOT NULL DEFAULT 0,
            created_by     TEXT NOT NULL,
            created_ms     INTEGER NOT NULL,
            updated_by     TEXT NOT NULL,
            updated_ms     INTEGER NOT NULL,
            deleted_ms     INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX schedules_job ON schedules (job_id)",
        "INSERT INTO schedules (job_id, kind, days, time, enabled, last_fired_ms, created_by, created_ms,"
        " updated_by, updated_ms) SELECT id, 'nightly', days, time, nightly, last_fired_ms, updated_by,"
        " updated_ms, updated_by, updated_ms FROM jobs WHERE deleted_ms = 0",
        "INSERT INTO schedules (job_id, kind, watch, enabled, created_by, created_ms, updated_by, updated_ms)"
        " SELECT id, 'ci', watch, on_commit = 'build', updated_by, updated_ms, updated_by, updated_ms FROM jobs"
        " WHERE deleted_ms = 0 AND watch != ''",
        "INSERT INTO schedules (job_id, kind, days, time, last_fired_ms, created_by, created_ms, updated_by,"
        " updated_ms) SELECT id, 'publish', publish_days, publish_time, last_published_ms, updated_by, updated_ms,"
        " updated_by, updated_ms FROM jobs WHERE deleted_ms = 0 AND publish = 1 AND publish_days != 0",
        """CREATE TABLE schedule_watches_50 (
            schedule_id  INTEGER NOT NULL REFERENCES schedules(id),
            repo         TEXT NOT NULL,
            branch       TEXT NOT NULL,
            sha          TEXT NOT NULL DEFAULT '',
            built_sha    TEXT NOT NULL DEFAULT '',
            changed_ms   INTEGER NOT NULL,
            moved_ms     INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (schedule_id, repo, branch)
        )""",
        "INSERT INTO schedule_watches_50 SELECT s.id, w.repo, w.branch, w.sha, w.built_sha, w.changed_ms,"
        " w.moved_ms FROM schedule_watches w JOIN schedules s ON s.job_id = w.schedule_id AND s.kind = 'ci'",
        "DROP TABLE schedule_watches",
        "ALTER TABLE schedule_watches_50 RENAME TO schedule_watches",
        "ALTER TABLE schedule_runs ADD COLUMN schedule_id INTEGER REFERENCES schedules(id)",
        "ALTER TABLE jobs DROP COLUMN days",
        "ALTER TABLE jobs DROP COLUMN time",
        "ALTER TABLE jobs DROP COLUMN nightly",
        "ALTER TABLE jobs DROP COLUMN watch",
        "ALTER TABLE jobs DROP COLUMN on_commit",
        "ALTER TABLE jobs DROP COLUMN publish_days",
        "ALTER TABLE jobs DROP COLUMN publish_time",
        "ALTER TABLE jobs DROP COLUMN last_fired_ms",
        "ALTER TABLE jobs DROP COLUMN last_published_ms",
    ],
    # 51: a pipeline's (chain's) time and the branches it follows are schedules too,
    # each with its mode and who set it (its runs go as them); their heads move to
    # schedule_watches. The table is rebuilt, its rows and ids kept.
    [
        "PRAGMA defer_foreign_keys = ON",
        "CREATE TABLE schedules_50 AS SELECT * FROM schedules",
        "DROP TABLE schedules",
        """CREATE TABLE schedules (
            id             INTEGER PRIMARY KEY,
            job_id         INTEGER REFERENCES jobs(id),
            chain_id       INTEGER REFERENCES chains(id),
            kind           TEXT NOT NULL,
            days           INTEGER NOT NULL DEFAULT 0,
            time           TEXT NOT NULL DEFAULT '',
            watch          TEXT NOT NULL DEFAULT '',
            mode           TEXT NOT NULL DEFAULT '',
            set_by         TEXT NOT NULL DEFAULT '',
            enabled        INTEGER NOT NULL DEFAULT 1,
            last_fired_ms  INTEGER NOT NULL DEFAULT 0,
            created_by     TEXT NOT NULL,
            created_ms     INTEGER NOT NULL,
            updated_by     TEXT NOT NULL,
            updated_ms     INTEGER NOT NULL,
            deleted_ms     INTEGER NOT NULL DEFAULT 0,
            CHECK ((job_id IS NULL) != (chain_id IS NULL))
        )""",
        "INSERT INTO schedules (id, job_id, kind, days, time, watch, enabled, last_fired_ms, created_by, created_ms,"
        " updated_by, updated_ms, deleted_ms) SELECT id, job_id, kind, days, time, watch, enabled, last_fired_ms,"
        " created_by, created_ms, updated_by, updated_ms, deleted_ms FROM schedules_50",
        "DROP TABLE schedules_50",
        "CREATE INDEX schedules_job ON schedules (job_id)",
        "CREATE INDEX schedules_chain ON schedules (chain_id)",
        "INSERT INTO schedules (chain_id, kind, days, time, mode, set_by, last_fired_ms, created_by, created_ms,"
        " updated_by, updated_ms) SELECT id, 'nightly', days, time, mode, time_by, last_fired_ms, created_by,"
        " created_ms, time_by, created_ms FROM chains WHERE deleted_ms = 0 AND days != 0",
        "INSERT INTO schedules (chain_id, kind, watch, mode, set_by, created_by, created_ms, updated_by, updated_ms)"
        " SELECT id, 'ci', watch, watch_mode, watch_by, created_by, created_ms, watch_by, created_ms FROM chains"
        " WHERE deleted_ms = 0 AND watch != ''",
        "INSERT INTO schedule_watches SELECT s.id, w.repo, w.branch, w.sha, w.built_sha, w.changed_ms, w.moved_ms"
        " FROM chain_watches w JOIN schedules s ON s.chain_id = w.chain_id AND s.kind = 'ci'",
        "DROP TABLE chain_watches",
        "DELETE FROM kv WHERE key IN ('chain_watches.checked_ms', 'chain_watches.failed')",
        "ALTER TABLE chains DROP COLUMN days",
        "ALTER TABLE chains DROP COLUMN time",
        "ALTER TABLE chains DROP COLUMN mode",
        "ALTER TABLE chains DROP COLUMN time_by",
        "ALTER TABLE chains DROP COLUMN last_fired_ms",
        "ALTER TABLE chains DROP COLUMN watch",
        "ALTER TABLE chains DROP COLUMN watch_by",
        "ALTER TABLE chains DROP COLUMN watch_mode",
    ],
    # 52: a pipeline (chain) owns its jobs, each copied from a community's job
    # (derived_from; derived_sha256: the hash of what it took, jobs._template_sha256);
    # job names are unique per community, and per pipeline and community. Existing
    # pipelines get their copies.
    [
        "ALTER TABLE jobs ADD COLUMN chain_id INTEGER REFERENCES chains(id)",
        "ALTER TABLE jobs ADD COLUMN derived_from INTEGER REFERENCES jobs(id)",
        "ALTER TABLE jobs ADD COLUMN derived_sha256 TEXT NOT NULL DEFAULT ''",
        "DROP INDEX jobs_name",
        "CREATE UNIQUE INDEX jobs_name ON jobs (community, name) WHERE deleted_ms = 0 AND chain_id IS NULL",
        "CREATE UNIQUE INDEX jobs_chain_name ON jobs (chain_id, community, name)"
        " WHERE deleted_ms = 0 AND chain_id IS NOT NULL",
        lambda conn: _pipelines_own_jobs(conn),
    ],
    # 53: a step names its job as "job" (it was "schedule"); every version rewritten, its
    # hash as chains.content_sha256.
    [
        lambda conn: _steps_name_jobs(conn),
    ],
    # 54: the host a queued build waits for while it is online (a pipeline step: that of
    # the step it builds on), else any of its architecture (build_queue.dispatch).
    [
        "ALTER TABLE build_queue ADD COLUMN prefer_host TEXT NOT NULL DEFAULT ''",
    ],
    # 55: a workflow's build-only mode is "development" (it was "test"): its schedules,
    # runs and their builds' trigger. Events keep what they said.
    [
        "UPDATE schedules SET mode = 'development' WHERE mode = 'test'",
        "UPDATE chain_runs SET mode = 'development' WHERE mode = 'test'",
        "UPDATE schedule_runs SET trigger = 'development' WHERE fired_by = 'chain' AND trigger = 'test'",
    ],
    # 56: a build's tests (bits build --run-tests): its job's bits-tests.json, summed up
    # (phases.tests_of), beside its timeline.
    [
        "ALTER TABLE pipeline_phases ADD COLUMN tests TEXT NOT NULL DEFAULT ''",
    ],
    # 57: a workflow's goals (chains.check_goals), versioned with its steps; the goal a
    # run builds and a schedule's runs start with ('' = none: the jobs as they are).
    [
        "ALTER TABLE chain_versions ADD COLUMN goals TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE chain_runs ADD COLUMN goal TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE schedules ADD COLUMN goal TEXT NOT NULL DEFAULT ''",
    ],
    # 58: the builds recorded in a period, for a workflow's host activity (chain_runs.host_activity).
    [
        "CREATE INDEX pipeline_phases_recorded ON pipeline_phases(recorded_ms)",
    ],
    # 59: who stopped a running workflow run: its builds the queue would start again are not (chain_runs.stop).
    [
        "ALTER TABLE chain_runs ADD COLUMN stopped_by TEXT NOT NULL DEFAULT ''",
    ],
]


def _steps_name_jobs(conn):
  for v in conn.execute("SELECT chain_id, version, steps FROM chain_versions").fetchall():
    steps = [{("job" if k == "schedule" else k): x for k, x in st.items()} for st in json.loads(v["steps"])]
    text = json.dumps(steps, sort_keys=True, separators=(",", ":"))
    conn.execute("UPDATE chain_versions SET steps = ?, content_sha256 = ? WHERE chain_id = ? AND version = ?",
                 (json.dumps(steps), hashlib.sha256(text.encode()).hexdigest(), v["chain_id"], v["version"]))


def _pipelines_own_jobs(conn):
  """Migration 52: each pipeline gets its own copy of every live job its versions
  name, and its versions name the copies (hashes as chains.content_sha256 and
  jobs._template_sha256 were then)."""
  took = ("package", "version", "defaults", "extra_repos", "set_vars", "platforms", "variants", "rebuild", "debug",
          "jobs", "extra_build_args", "certify", "cvmfs", "certify_groups", "publish", "publish_path", "direct_s3",
          "replace_on_conflict", "release_view")
  cols = ", ".join(("community", "community_dir", "name", "content_sha256", "created_by", "created_ms",
                    "updated_by", "updated_ms") + took)
  for ch in conn.execute("SELECT id FROM chains WHERE deleted_ms = 0").fetchall():
    copies = {}
    for v in conn.execute("SELECT version, steps FROM chain_versions WHERE chain_id = ?", (ch["id"],)).fetchall():
      steps = json.loads(v["steps"])
      for st in steps:
        sid = st["schedule"]
        if sid not in copies:
          r = conn.execute("SELECT %s FROM jobs WHERE id = ? AND deleted_ms = 0" % ", ".join(took), (sid,)).fetchone()
          sha = r and hashlib.sha256(json.dumps(list(r)).encode()).hexdigest()
          copies[sid] = conn.execute(
              "INSERT INTO jobs (%s, chain_id, derived_from, derived_sha256) SELECT %s, ?, id, ?"
              " FROM jobs WHERE id = ?" % (cols, cols), (ch["id"], sha, sid)).lastrowid if r else sid
        st["schedule"] = copies[sid]
      text = json.dumps(steps, sort_keys=True, separators=(",", ":"))
      conn.execute("UPDATE chain_versions SET steps = ?, content_sha256 = ? WHERE chain_id = ? AND version = ?",
                   (json.dumps(steps), hashlib.sha256(text.encode()).hexdigest(), ch["id"], v["version"]))

SCHEMA_VERSION = len(MIGRATIONS)


class SchemaError(Exception):
  pass


class LockedError(Exception):
  """Another worker holds the database lock."""


def now_ms():
  return int(time.time() * 1000)


def connect(path, create=True, busy_ms=10000, threads=False):
  """A connection with the settings both processes rely on. Autocommit mode:
  writes happen only inside `transaction()`. With create=False a missing file
  is an error instead of a new empty database. *threads*: usable from other
  threads, which the caller then serialises."""
  if create:
    conn = sqlite3.connect(path, timeout=10, isolation_level=None,
                           check_same_thread=not threads)
  else:
    conn = sqlite3.connect("file:%s?mode=rw" % quote(path), uri=True,
                           timeout=10, isolation_level=None, check_same_thread=not threads)
  conn.row_factory = sqlite3.Row
  conn.execute("PRAGMA journal_mode=WAL")
  conn.execute("PRAGMA synchronous=FULL")    # a commit survives a power cut, as the audit copy's does
  conn.execute("PRAGMA foreign_keys=ON")
  conn.execute("PRAGMA busy_timeout=%d" % int(busy_ms))
  return conn


@contextlib.contextmanager
def transaction(conn):
  """BEGIN IMMEDIATE: take the write lock up front, so two writers serialise
  instead of one failing mid-transaction, and the event chain reads a stable
  last hash."""
  conn.execute("BEGIN IMMEDIATE")
  try:
    yield conn
    conn.execute("COMMIT")
  except BaseException:
    # SQLite may already have rolled back (disk full, I/O error); never let
    # a second error hide the first, nor leave the write lock held.
    if conn.in_transaction:
      try:
        conn.execute("ROLLBACK")
      except sqlite3.Error:
        pass
    raise


def version(conn):
  return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn):
  """Apply every migration newer than the database. Worker only."""
  have = version(conn)
  if have > SCHEMA_VERSION:
    raise SchemaError("database schema %d is newer than this code (%d)"
                      % (have, SCHEMA_VERSION))
  for n in range(have, SCHEMA_VERSION):
    with transaction(conn):
      for stmt in MIGRATIONS[n]:
        stmt(conn) if callable(stmt) else conn.execute(stmt)
      conn.execute("PRAGMA user_version=%d" % (n + 1))
  return SCHEMA_VERSION


def check(conn):
  """For the API: the schema must be one this code knows, and present."""
  have = version(conn)
  if have > SCHEMA_VERSION:
    raise SchemaError("database schema %d is newer than this code (%d)"
                      % (have, SCHEMA_VERSION))
  if have < SCHEMA_VERSION:
    raise SchemaError("database schema %d is older than this code (%d): the "
                      "worker has not migrated it yet" % (have, SCHEMA_VERSION))


def open_checked(path, busy_ms=10000):
  """For the API: an existing database the worker has migrated."""
  try:
    conn = connect(path, create=False, busy_ms=busy_ms)
  except sqlite3.OperationalError as e:
    raise SchemaError("cannot open %s (%s): has the worker started?" % (path, e))
  try:
    check(conn)
  except Exception:
    conn.close()
    raise
  return conn


def private_dir(directory, ours=False):
  """*directory* 0700: the database and its copies hold the set's BOMs and the approvals
  the certifier relies on. Created so; an existing one is changed only when *ours* (no
  other use), else a warning."""
  created = not os.path.isdir(directory)
  os.makedirs(directory, mode=0o700, exist_ok=True)
  mode = os.stat(directory).st_mode & 0o777
  if mode & 0o077 and (created or ours):
    try:
      os.chmod(directory, 0o700)
      return
    except OSError as e:
      log.warning("%s is mode %o and cannot be made 0700: %s", directory, mode, e)
  elif mode & 0o077:
    log.warning("%s is mode %o: make it 0700 (chmod 700 %s)", directory, mode, directory)


def backup(conn, directory, keep=7, now=None):
  """Copy the database to *directory*/orch-<YYYYMMDD>.db once a day (SQLite's
  online backup: consistent while in use), keeping the newest *keep*. Returns
  the file written, or None when today's copy exists."""
  day = time.strftime("%Y%m%d", time.gmtime(now or time.time()))
  target = os.path.join(directory, "orch-%s.db" % day)
  if os.path.exists(target):
    return None
  private_dir(directory, ours=True)     # BITS_ORCH_BACKUP_DIR: the copies' alone
  tmp = target + ".part"
  dst = sqlite3.connect(tmp)
  try:
    conn.backup(dst)
  finally:
    dst.close()
  os.replace(tmp, target)
  old = sorted(f for f in os.listdir(directory) if f.startswith("orch-") and f.endswith(".db"))
  for f in old[:-keep] if keep > 0 else []:
    os.remove(os.path.join(directory, f))
  return target


@contextlib.contextmanager
def worker_lock(path):
  """Exclusive, non-blocking lock beside the database: a second worker exits
  instead of running the same steps twice. Released when the process dies."""
  fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
  try:
    try:
      fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
      raise LockedError("another worker holds %s.lock" % path)
    yield
  finally:
    os.close(fd)
