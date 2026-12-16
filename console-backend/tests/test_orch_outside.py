# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""The orchestrator's M4, second half: the outside copy of the audit chain."""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from console_backend import config
from console_backend.orch import db, events, outside

# The shared test vector of bits-services/audit-log/test_auditlog.py: the
# receiver's hash function must stay this one.
VECTOR = [
    ({"seq": 1, "ts_ms": 1760000000000, "kind": "worker.started", "subject": "worker",
      "actor_kind": "worker", "actor_id": "orchestrator", "cause": None,
      "payload": '{"schema":5,"note":"é"}'},
     "d8e5ed955e51314b180e89473c75025f3b81370fe49e9df3a8ce0d4b826fb264"),
    ({"seq": 2, "ts_ms": 1760000000001, "kind": "shadow.match", "subject": "certification:7",
      "actor_kind": "worker", "actor_id": "orchestrator", "cause": "action:3", "payload": "{}"},
     "1790c4478017c426a5d33654235a2a38f36a4eb22dacf545d9aec3b84c9db2e0"),
]


class FakeOutside:
    """The audit-log service's rules, in memory."""

    def __init__(self):
        self.rows = []

    def head(self):
        if not self.rows:
            return {"seq": 0, "hash": events.GENESIS, "count": 0}
        return {"seq": self.rows[-1]["seq"], "hash": self.rows[-1]["hash"]}

    def send(self, rows):
        for r in rows:
            seq = len(self.rows)
            if r["seq"] <= seq:
                if self.rows[r["seq"] - 1] != r:
                    return False, {"error": "event %d differs" % r["seq"], "head": self.head()}
                continue
            prev = self.rows[-1]["hash"] if self.rows else events.GENESIS
            if r["seq"] != seq + 1 or r["prev_hash"] != prev or events._digest(prev, r) != r["hash"]:
                return False, {"error": "does not link", "head": self.head()}
            self.rows.append(dict(r))
        return True, {"head": self.head()}

    def events(self, after, limit=1000):
        return [dict(r) for r in self.rows[after:after + limit]]


OFF = config.Settings(env={"BITS_ORCH_AUTO_RECOVER": "0"})     # a person recovers


class _DB(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.conn = db.connect(os.path.join(self.dir, "orch.db"))
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.out = FakeOutside()

    def add(self, n):
        for i in range(n):
            with db.transaction(self.conn):
                events.append(self.conn, "test.event", "s", events.WORKER, {"i": i})

    def kinds(self):
        return [e["kind"] for e in events.since(self.conn, limit=1000)]


class VectorTest(unittest.TestCase):
    def test_the_receiver_hashes_as_the_chain_does(self):
        prev = events.GENESIS
        for row, want in VECTOR:
            self.assertEqual(events._digest(prev, row), want)
            prev = want


class ShipTest(_DB):
    def test_events_are_sent_in_batches_after_the_outside_head(self):
        self.add(7)
        self.assertEqual(outside.ship(self.conn, self.out, batch=3), 7)
        self.assertEqual(self.out.head()["seq"], 7)
        self.assertEqual(outside.ship(self.conn, self.out), 0)
        self.add(2)
        self.assertEqual(outside.ship(self.conn, self.out), 2)
        self.assertEqual(outside.status(self.conn)["outside"]["seq"], 9)
        self.assertEqual(outside.verify(self.conn, self.out), (9, None))
        self.assertEqual(outside.ship(self.conn, None), 0)

    def test_a_rewritten_event_stops_shipping_until_cleared(self):
        self.add(3)
        outside.ship(self.conn, self.out)
        self.conn.execute("UPDATE events SET hash = ? WHERE seq = 3", ("f" * 64,))
        with self.assertLogs("bits_orchestrator.outside", "ERROR"):
            self.assertEqual(outside.ship(self.conn, self.out), 0)
        alarm = outside.status(self.conn)["alarm"]
        self.assertIn("event 3 changed", alarm["reason"])
        self.assertEqual(self.kinds().count("outside.diverged"), 1)
        n = self.out.head()["seq"]
        self.assertEqual(outside.ship(self.conn, self.out), 0)          # stays stopped
        self.assertEqual((self.out.head()["seq"], self.kinds().count("outside.diverged")), (n, 1))
        self.assertIn("differs", outside.verify(self.conn, self.out)[1])
        self.assertTrue(outside.clear(self.conn, "carol"))
        self.assertFalse(outside.clear(self.conn, "carol"))
        self.assertIn("outside.cleared", self.kinds())

    def test_the_outside_head_is_checked_against_this_chain(self):
        self.add(3)
        outside.ship(self.conn, self.out)
        self.out.rows[2]["hash"] = "e" * 64          # (the fake keeps it; the service would not)
        with self.assertLogs("bits_orchestrator.outside", "ERROR"):
            outside.ship(self.conn, self.out)
        self.assertIn("differs from the outside copy", outside.status(self.conn)["alarm"]["reason"])

    def test_an_edit_that_keeps_the_hashes_is_found_by_the_daily_walk(self):
        self.add(3)
        outside.ship(self.conn, self.out)
        self.conn.execute("UPDATE events SET payload = '{\"i\":7}' WHERE seq = 2")
        self.assertEqual(outside.ship(self.conn, self.out), 0)     # not seen by the quick check
        self.assertIsNone(outside.status(self.conn)["alarm"])
        self.conn.execute("UPDATE kv SET value = json_set(value, '$.full_ms', 0)"
                          " WHERE key = 'outside.verified'")
        with self.assertLogs("bits_orchestrator.outside", "ERROR"):
            outside.ship(self.conn, self.out)
        self.assertIn("breaks at event 2", outside.status(self.conn)["alarm"]["reason"])
        self.assertIn("differs", outside.verify(self.conn, self.out)[1])

    def test_an_outside_copy_that_lost_events(self):
        self.add(4)
        outside.ship(self.conn, self.out)
        del self.out.rows[2:]
        with self.assertLogs("bits_orchestrator.outside", "ERROR"):
            self.assertEqual(outside.ship(self.conn, self.out), 0)
        self.assertIn("went back from event 4 to 2", outside.status(self.conn)["alarm"]["reason"])
        outside.clear(self.conn, "carol")                   # it was re-seeded on purpose
        self.assertGreater(outside.ship(self.conn, self.out), 0)
        self.assertEqual(outside.verify(self.conn, self.out)[1], None)

    def test_batches_stay_under_the_services_body_limit(self):
        for i in range(6):
            with db.transaction(self.conn):
                events.append(self.conn, "big", "s", events.WORKER, {"x": "y" * 60000})
        sizes = []
        send = self.out.send
        self.out.send = lambda rows: (sizes.append(len(rows)), send(rows))[1]
        with patch.object(outside, "BATCH_BYTES", 130000):
            self.assertEqual(outside.ship(self.conn, self.out), 6)
        self.assertEqual(sizes, [2, 2, 2])

    def test_a_database_older_than_the_outside_copy(self):
        self.add(4)
        outside.ship(self.conn, self.out)
        self.conn.execute("DELETE FROM events WHERE seq > 2")      # restored from an old copy
        self.conn.execute("DELETE FROM kv WHERE key = 'outside.verified'")
        with self.assertLogs("bits_orchestrator.outside", "ERROR"):
            outside.ship(self.conn, self.out)
        self.assertIn("older copy", outside.status(self.conn)["alarm"]["reason"])
        # The alarm itself is the local event 3 now: not the outside one.
        self.assertIn("event 3 differs", outside.verify(self.conn, self.out)[1])

    def test_a_refused_batch_is_an_alarm(self):
        self.add(2)
        self.out.send = lambda rows: (False, {"error": "nope", "head": {"seq": 0}})
        with self.assertLogs("bits_orchestrator.outside", "ERROR"):
            self.assertEqual(outside.ship(self.conn, self.out), 0)
        self.assertIn("refused", outside.status(self.conn)["alarm"]["reason"])

    def test_verify_finds_a_broken_outside_chain(self):
        self.add(3)
        outside.ship(self.conn, self.out)
        self.out.rows[1]["payload"] = '{"i":9}'
        self.assertIn("own chain breaks at 2", outside.verify(self.conn, self.out)[1])


class RecoverTest(_DB):
    def restored(self):
        self.add(4)
        outside.ship(self.conn, self.out)
        self.conn.execute("DELETE FROM events WHERE seq > 2")      # restored from an old copy
        self.conn.execute("DELETE FROM kv WHERE key = 'outside.head'")

    def test_a_restored_database_gets_back_the_events_it_lacks(self):
        self.restored()
        self.assertEqual(outside.behind(self.conn, self.out), (2, 4))
        self.assertEqual(outside.recover(self.conn, self.out, "carol"), 2)
        self.assertEqual(events.verify(self.conn), (5, None))
        self.assertEqual(self.kinds()[-1], "outside.recovered")
        self.assertEqual(self.out.rows, [outside._row(r) for r in self.conn.execute(
            "SELECT * FROM events WHERE seq <= 4 ORDER BY seq")])
        self.assertEqual(outside.ship(self.conn, self.out), 1)      # and the chain goes on
        self.assertIsNone(outside.status(self.conn)["alarm"])
        self.assertIsNone(outside.behind(self.conn, self.out))
        self.assertEqual(outside.recover(self.conn, self.out, "carol"), 0)

    def test_the_set_is_brought_up_to_the_recovered_events(self):
        from console_backend.orch import certified
        a, b = b'{"build_id": "a", "packages": []}', b'{"build_id": "b", "packages": []}'
        with db.transaction(self.conn):
            certified.change(self.conn, add={"lcg/a.json": a})
        outside.ship(self.conn, self.out)
        copy = os.path.join(self.dir, "copy.db")
        self.conn.execute("VACUUM INTO ?", (copy,))               # the backup
        with db.transaction(self.conn):                          # a out, b in, since
            certified.change(self.conn, add={"lcg/b.json": b}, remove={"lcg/a.json"})
            events.append(self.conn, "mirror.pushed", "certified", events.WORKER,
                          {"version": 2, "commit": "c2", "added": 1, "removed": 1})
        outside.ship(self.conn, self.out)
        self.conn.close()
        self.conn = db.connect(copy)                             # restored
        with self.assertRaisesRegex(outside.OutsideError, "--mirror"):
            outside.recover(self.conn, self.out, "carol")        # b's bytes are not here
        mirror = os.path.join(self.dir, "mirror")
        os.makedirs(os.path.join(mirror, "manifests", "lcg"))
        with open(os.path.join(mirror, "manifests", "lcg", "b.json"), "wb") as fh:
            fh.write(b)
        self.conn.execute("INSERT INTO boms (sha256, body, size, first_ms) VALUES (?,?,?,0)",
                          (__import__("hashlib").sha256(b).hexdigest(), b, len(b)))
        with self.assertRaisesRegex(outside.OutsideError, "--mirror"):
            outside.recover(self.conn, self.out, "carol")        # held here is not enough
        self.assertGreater(outside.recover(self.conn, self.out, "carol", mirror=mirror), 0)
        live = [r[0] for r in self.conn.execute(
            "SELECT path FROM certified WHERE removed_version IS NULL")]
        self.assertEqual(live, ["lcg/b.json"])                   # a stays out
        self.assertEqual(list(json.loads(outside._kv(self.conn, "certify.decertified"))), ["a"])
        self.assertEqual((outside._kv(self.conn, "mirror.version"), certified.current(self.conn)[2]),
                         ("2", "c2"))                            # not pushed again
        self.assertEqual(certified.current(self.conn)[0], 2)
        with db.transaction(self.conn):                          # numbering goes on
            self.assertEqual(certified.change(self.conn, remove={"lcg/b.json"})[0], 3)

    def _set_history(self, before, after):
        """A database copied after *before*, the outside copy also after *after*;
        returns the restored copy's path."""
        before(self.conn)
        outside.ship(self.conn, self.out)
        copy = os.path.join(self.dir, "copy.db")
        self.conn.execute("VACUUM INTO ?", (copy,))
        after(self.conn)
        outside.ship(self.conn, self.out)
        self.conn.close()
        self.conn = db.connect(copy)

    def test_a_build_decertified_in_one_arch_only_is_blocked(self):
        from console_backend.orch import certified
        el9, el8 = (b'{"build_id": "B", "packages": [{"hash": "h", "tarball_sha256": "s",'
                    b' "effective_architecture": "%s"}]}' % a for a in (b"el9", b"el8"))

        def before(conn):
            with db.transaction(conn):
                certified.change(conn, add={"lcg/B.el9.json": el9, "lcg/B.el8.json": el8})

        def after(conn):
            with db.transaction(conn):
                certified.change(conn, remove={"lcg/B.el9.json"})
        self._set_history(before, after)
        outside.recover(self.conn, self.out, "carol")
        self.assertEqual(list(json.loads(outside._kv(self.conn, "certify.decertified"))), ["B"])

    def test_a_set_that_does_not_match_its_digest_is_not_recovered(self):
        from console_backend.orch import certified

        def after(conn):
            with db.transaction(conn):
                certified.change(conn, add={"lcg/a.json": b"{}"})
        self._set_history(lambda conn: None, after)
        mirror = os.path.join(self.dir, "mirror")
        os.makedirs(os.path.join(mirror, "manifests", "lcg"))
        with open(os.path.join(mirror, "manifests", "lcg", "a.json"), "wb") as fh:
            fh.write(b"{}")
        with patch.object(certified, "digest_of", return_value="forged"):
            with self.assertRaisesRegex(outside.OutsideError, "nothing recovered"):
                outside.recover(self.conn, self.out, "carol", mirror=mirror)
        self.assertEqual(certified.current(self.conn)[0], 0)

    def test_a_pipeline_given_up_on_is_followed_past(self):
        from console_backend.orch import certified

        def after(conn):
            certified._give_up(conn, 41, "c41", "test")
        self._set_history(lambda conn: None, after)
        outside.recover(self.conn, self.out, "carol")
        self.assertEqual(certified.followed(self.conn), 41)

    def test_an_outside_copy_that_does_not_link_gives_nothing(self):
        self.restored()
        self.out.rows[3]["payload"] = '{"i":99}'                     # edited outside
        with self.assertRaises(outside.OutsideError):
            outside.recover(self.conn, self.out, "carol")
        self.assertEqual(events.verify(self.conn), (2, None))

    def test_a_database_that_diverged_is_not_recovered(self):
        self.restored()
        with db.transaction(self.conn):                              # started on the old copy
            events.append(self.conn, "worker.started", "worker", events.WORKER, {})
        self.assertIsNone(outside.behind(self.conn, self.out))      # event 3 is not theirs
        self.assertEqual(outside.recover(self.conn, self.out, "carol"), 0)

    def test_the_worker_does_not_start_on_a_restored_database(self):
        from types import SimpleNamespace
        from console_backend.orch import worker
        self.restored()
        w = SimpleNamespace(outside=self.out, conn=self.conn, settings=OFF)
        with self.assertRaises(outside.OutsideError) as cm:
            worker.Worker._check_outside(w)
        self.assertIn("recover", str(cm.exception))
        self.assertEqual(events.verify(self.conn), (2, None))        # nothing appended
        with self.assertRaises(RuntimeError), db.transaction(self.conn):
            events.append(self.conn, "approval.created", "x", events.WORKER, {})  # the console
        outside.recover(self.conn, self.out, "carol")
        worker.Worker._check_outside(w)
        with db.transaction(self.conn):
            events.append(self.conn, "worker.started", "worker", events.WORKER, {})

    def _start(self, limit):
        from types import SimpleNamespace
        from console_backend.orch import worker
        s = config.Settings(env={"BITS_ORCH_AUTO_RECOVER": limit} if limit is not None else {})
        w = SimpleNamespace(outside=self.out, conn=self.conn, settings=s)
        w._take_back = lambda gap: worker.Worker._take_back(w, gap)
        worker.Worker._check_outside(w)

    def seen(self, n):
        for i in range(n):
            with db.transaction(self.conn):
                events.append(self.conn, "pipeline.seen", "pipeline:%d" % i, events.WORKER, {})

    def lost(self, n, kind="pipeline.seen", actor=events.WORKER, subject="pipeline:7"):
        """A power cut: the outside copy holds *n* events this database lost."""
        self.seen(2)
        for i in range(n):
            with db.transaction(self.conn):
                events.append(self.conn, kind, subject, actor, {"i": i})
        outside.ship(self.conn, self.out)
        self.conn.execute("DELETE FROM events WHERE seq > 2")
        self.conn.execute("DELETE FROM kv WHERE key = 'outside.head'")

    def test_the_worker_takes_back_what_a_power_cut_lost(self):
        self.seen(4)
        outside.ship(self.conn, self.out)
        self.conn.execute("DELETE FROM events WHERE seq > 3")       # the last commit lost
        with self.assertLogs("bits_orchestrator", "WARNING") as cm:
            self._start(None)                                        # the default: on
        self.assertIn("took back 1 event(s)", "".join(cm.output))
        self.assertEqual(events.verify(self.conn), (5, None))
        last = self.conn.execute("SELECT kind, actor_kind FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        self.assertEqual(tuple(last), ("outside.recovered", "worker"))
        with db.transaction(self.conn):                              # it records again
            events.append(self.conn, "worker.started", "worker", events.WORKER, {})
        self.assertEqual(outside.ship(self.conn, self.out), 2)

    def test_more_than_the_limit_stays_a_person_s(self):
        self.lost(2)
        for limit in ("1", "0"):
            with self.assertRaises(outside.OutsideError) as cm:
                self._start(limit)
            self.assertIn("with the worker stopped", str(cm.exception).lower())
            self.assertEqual(events.verify(self.conn), (2, None))    # nothing appended
        self.assertIn("2 events more, over the 1", self._why("1"))
        self.assertIn("BITS_ORCH_AUTO_RECOVER=0", self._why("0"))
        self._start("2")
        self.assertEqual(events.verify(self.conn), (5, None))

    def _why(self, limit):
        try:
            self._start(limit)
        except outside.OutsideError as e:
            return str(e)
        return ""

    def test_events_not_the_worker_s_own_stay_a_person_s(self):
        for kind, actor, subject in (("approval.used", events.WORKER, "approval:1"),
                                     ("certified.removed", events.WORKER, "certified"),
                                     ("pipeline.seen", events.Actor("person", "mallory"), "pipeline:7"),
                                     ("pipeline.seen", events.WORKER, "signatures"),   # the signing cap's
                                     ("worker.started", events.WORKER, "signatures")):
            self.setUp()
            self.lost(1, kind, actor, subject)
            with self.assertRaisesRegex(outside.OutsideError, "a person must look at"):
                self._start(None)
            self.assertEqual(events.verify(self.conn), (2, None), kind)

    def test_a_cause_or_a_pipeline_seen_before_stays_a_person_s(self):
        self.lost(1, subject="pipeline:7")
        r = self.out.rows[2]
        self.out.rows[2] = dict(r, cause="approval:1", hash=events._digest(r["prev_hash"], dict(r, cause="approval:1")))
        with self.assertRaisesRegex(outside.OutsideError, "a person must look at"):
            self._start(None)
        self.setUp()
        self.lost(1, subject="pipeline:7")
        with db.transaction(self.conn):                  # this database saw it already
            self.conn.execute("INSERT INTO pipelines (id, is_build, first_seen_ms) VALUES (7, 1, 0)")
        with self.assertRaisesRegex(outside.OutsideError, "pipeline.seen pipeline:7"):
            self._start(None)
        self.assertEqual(events.verify(self.conn), (2, None))
        self.setUp()
        self.lost(1, subject="pipeline:" + "9" * 30)     # no pipeline's id: refused, not a crash
        with self.assertRaisesRegex(outside.OutsideError, "a person must look at"):
            self._start(None)

    def test_an_event_larger_than_this_database_writes_is_not_taken(self):
        self.lost(1)
        r = self.out.rows[2]
        big = events._canonical({"i": "x" * events.MAX_PAYLOAD})
        self.out.rows[2] = dict(r, payload=big, hash=events._digest(r["prev_hash"], dict(r, payload=big)))
        with self.assertRaisesRegex(outside.OutsideError, "does not link"):
            self._start(None)
        self.assertEqual(events.verify(self.conn), (2, None))

    def test_events_from_the_future_stay_a_person_s(self):
        with patch.object(db, "now_ms", return_value=db.now_ms() + 86400000):
            self.lost(1)                                     # written "tomorrow"
        with self.assertRaisesRegex(outside.OutsideError, "a person must look at"):
            self._start(None)

    def test_a_pending_alarm_stays_a_person_s(self):
        self.lost(1)
        with db.transaction(self.conn):                  # as kept from before the cut
            self.conn.execute("INSERT INTO kv (key, value) VALUES (?, '{}')", (outside.ALARM,))
        with self.assertRaisesRegex(outside.OutsideError, "alarm is pending"):
            self._start(None)

    def test_a_set_gained_unattended_stays_a_person_s(self):
        from console_backend.orch import certified
        copy = os.path.join(self.dir, "copy.db")
        self.conn.execute("VACUUM INTO ?", (copy,))
        with db.transaction(self.conn):
            certified.change(self.conn, add={"lcg/a.json": b"{}"})
        outside.ship(self.conn, self.out)
        self.conn.close()
        self.conn = db.connect(copy)
        with self.assertRaisesRegex(outside.OutsideError, "a person must look at"):
            self._start(None)
        self.assertEqual(certified.current(self.conn)[0], 0)

    def test_an_outside_copy_that_does_not_link_is_not_taken_back(self):
        self.lost(2)
        self.out.rows[3]["payload"] = '{"i":99}'
        with self.assertRaisesRegex(outside.OutsideError, "does not link"):
            self._start(None)
        self.assertEqual(events.verify(self.conn), (2, None))

    def test_a_start_whose_outside_copy_is_no_longer_ahead_records_again(self):
        # NEGATIVE CONTROL: keep the mark when there is no gap and the append raises.
        from types import SimpleNamespace
        from console_backend.orch import worker
        self.restored()
        w = SimpleNamespace(outside=self.out, conn=self.conn, settings=OFF)
        with self.assertRaises(outside.OutsideError):
            worker.Worker._check_outside(w)
        r = dict(self.out.rows[1], payload='{"x":1}')      # ahead, but another chain: kept
        self.out.rows[1] = dict(r, hash=events._digest(r["prev_hash"], r))
        worker.Worker._check_outside(w)
        with self.assertRaises(RuntimeError), db.transaction(self.conn):
            events.append(self.conn, "worker.started", "worker", events.WORKER, {})
        del self.out.rows[2:]                         # the copy re-pointed: not ahead now
        with self.assertLogs("bits_orchestrator", "WARNING"):
            worker.Worker._check_outside(w)
        with db.transaction(self.conn):
            events.append(self.conn, "worker.started", "worker", events.WORKER, {})

    def test_signing_waits_for_a_comparison_after_start(self):
        from types import SimpleNamespace
        from console_backend.orch import worker
        s = config.Settings(env={"BITS_ORCH_AUDIT_URL": "http://audit-log:8443"})
        self.add(1)
        outside.ship(self.conn, self.out)
        self.assertIsNone(outside.sign_hold(self.conn, s))

        class Down:
            def head(self):
                raise outside.OutsideError("unreachable")
        with self.assertLogs("bits_orchestrator", "WARNING"):
            worker.Worker._check_outside(SimpleNamespace(outside=Down(), conn=self.conn, settings=OFF))
        self.assertIn("not been checked", outside.sign_hold(self.conn, s))

    def test_malformed_outside_events_are_not_imported(self):
        self.restored()
        r = dict(self.out.rows[2], actor_kind="nobody")
        r["hash"] = events._digest(r["prev_hash"], r)
        self.out.rows[2] = r
        self.out.rows[3] = dict(self.out.rows[3], prev_hash=r["hash"])
        self.out.rows[3]["hash"] = events._digest(r["hash"], self.out.rows[3])
        with self.assertRaises(outside.OutsideError):
            outside.recover(self.conn, self.out, "carol")
        self.assertEqual(events.verify(self.conn), (2, None))

    def test_signing_waits_for_the_outside_copy(self):
        s = config.Settings(env={"BITS_ORCH_AUDIT_URL": "http://audit-log:8443"})
        now = db.now_ms()
        self.assertIn("not been checked yet", outside.sign_hold(self.conn, s, now))
        self.add(1)
        outside.ship(self.conn, self.out)
        self.assertIsNone(outside.sign_hold(self.conn, s))
        self.assertIn("not been checked for", outside.sign_hold(self.conn, s, now + 11 * 60000))
        outside._alarm(self.conn, "rewritten", None)
        self.assertIn("diverged (rewritten)", outside.sign_hold(self.conn, s))
        self.assertIsNone(outside.sign_hold(self.conn, config.Settings(env={})))

    def test_certifying_without_an_outside_copy_is_said(self):
        bare = config.Settings(env={"BITS_ORCH_CERTIFY": "1"})
        self.assertIn("no outside audit copy", outside.status(self.conn, bare)["warning"])
        self.assertFalse(outside.status(self.conn, bare)["configured"])
        kept = config.Settings(env={"BITS_ORCH_CERTIFY": "1", "BITS_ORCH_AUDIT_URL": "http://audit-log:8443"})
        self.assertEqual((outside.status(self.conn, kept)["warning"], outside.status(self.conn, kept)["configured"]),
                         (None, True))
        self.assertIsNone(outside.missing(config.Settings(env={})))     # not certifying: nothing held


class FakeHTTP:
    def __init__(self, status, body):
        self.status, self.body, self.calls = status, body, []

    def request(self, method, url, headers, json, timeout, verify):
        self.calls.append((method, url, headers, json, verify))
        st, body = self.status, self.body

        class R:
            status_code = st

            def json(self):
                return body
        return R()


class ClientTest(unittest.TestCase):
    def test_settings_token_file_and_responses(self):
        self.assertIsNone(outside.Client.from_settings(config.Settings(env={})))
        with self.assertRaises(outside.OutsideError):
            outside.Client.from_settings(config.Settings(env={"BITS_ORCH_AUDIT_URL": "https://a"}))
        for url in ("http://cvmfs-bits-01.cern.ch:8443", "http://10.0.0.1:8443"):
            with self.assertRaises(outside.OutsideError):
                outside.Client.from_settings(config.Settings(env={"BITS_ORCH_AUDIT_URL": url,
                                                                  "BITS_ORCH_AUDIT_TOKEN": "t"}))
        c = outside.Client.from_settings(config.Settings(env={      # the service on this host
            "BITS_ORCH_AUDIT_URL": "http://audit-log:8443", "BITS_ORCH_AUDIT_TOKEN": "t"}))
        self.assertEqual(c.url, "http://audit-log:8443")
        with self.assertRaises(outside.OutsideError):
            outside.Client.from_settings(config.Settings(env={"BITS_ORCH_AUDIT_URL": "https://a",
                                                              "BITS_ORCH_AUDIT_TOKEN": "/nope"}))
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        tok = os.path.join(d, "t")
        with open(tok, "w") as fh:
            fh.write("sekrit\n")
        c = outside.Client.from_settings(config.Settings(env={
            "BITS_ORCH_AUDIT_URL": "https://cvmfs-bits-01:8443/", "BITS_ORCH_AUDIT_TOKEN": tok,
            "BITS_ORCH_AUDIT_CAFILE": "/ca.pem"}))
        c.http = FakeHTTP(409, {"error": "x", "head": {"seq": 1}})
        ok, data = c.send([{"seq": 1}])
        self.assertEqual((ok, data["head"]["seq"]), (False, 1))
        method, url, headers, body, verify = c.http.calls[0]
        self.assertEqual((method, url, headers["Authorization"], verify),
                         ("POST", "https://cvmfs-bits-01:8443/v1/events", "Bearer sekrit", "/ca.pem"))
        c.http = FakeHTTP(401, {"error": "a bearer token is required"})
        with self.assertRaises(outside.OutsideError):
            c.head()


if __name__ == "__main__":
    unittest.main()
