# SPDX-FileCopyrightText: 2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later
"""A chain's runs: one version of its steps, in test mode (build and report) or
release mode, with a row per step and cell saying what it waits for or became.
A chain has at most one running run; starting one checks its version again."""

from . import chains, db, events, schedules

MODES = ("test",)                            # release comes with its checks
TRIGGERS = ("manual",)                       # time and watch come with the triggers
RUNNING, WAITING = "running", "waiting"


def cell(key):
  """(platform, variant) of a cell's name (schedules.cell_key): platforms have no space."""
  platform, _, variant = key.partition(" ")
  return platform, variant


def start(conn, cid, user, mode="test", trigger="manual"):
  """A new run of the chain's latest version, every step and cell waiting; None
  when there is no chain, Invalid when it cannot run now."""
  if mode not in MODES:
    raise chains.Invalid("mode: one of %s" % ", ".join(MODES))
  if trigger not in TRIGGERS:
    raise chains.Invalid("trigger: one of %s" % ", ".join(TRIGGERS))
  now = db.now_ms()
  with db.transaction(conn):
    ch = chains.get(conn, cid)
    if ch is None:
      return None
    busy = conn.execute("SELECT id FROM chain_runs WHERE chain_id = ? AND state = ?",
                        (ch["id"], RUNNING)).fetchone()
    if busy:
      raise chains.Invalid("run %d of this chain is still running" % busy["id"])
    v = ch["latest"]
    try:
      chains.check(conn, v["steps"])             # a schedule may have changed since
    except chains.Invalid as e:
      raise chains.Invalid("version %d no longer holds: %s" % (v["version"], e))
    rid = conn.execute("INSERT INTO chain_runs (chain_id, version, mode, trigger, started_by,"
                       " created_ms) VALUES (?, ?, ?, ?, ?, ?)",
                       (ch["id"], v["version"], mode, trigger, user, now)).lastrowid
    for st in v["steps"]:
      for key in st["cells"]:
        conn.execute("INSERT INTO chain_run_steps (run_id, step, platform, variant, state, schedule_id,"
                     " created_ms, updated_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (rid, st["name"]) + cell(key) + (WAITING, st["schedule"], now, now))
    events.append(conn, "chain.run_started", "chain:%d" % ch["id"], events.Actor("person", user),
                  {"run": rid, "version": v["version"], "mode": mode, "trigger": trigger,
                   "for_communities": chains.communities(conn, v["steps"])})
  return get(conn, rid)


def get(conn, rid):
  """A run with its steps (by step order of its version, then cell and attempt), or None."""
  r = conn.execute("SELECT * FROM chain_runs WHERE id = ?", (int(rid),)).fetchone()
  if r is None:
    return None
  order = {st["name"]: i for i, st in enumerate(chains.version(conn, r["chain_id"], r["version"])["steps"])}
  rows = [dict(s, cell=schedules.cell_key(s["platform"], s["variant"]))
          for s in conn.execute("SELECT * FROM chain_run_steps WHERE run_id = ?", (r["id"],))]
  rows.sort(key=lambda s: (order[s["step"]], s["cell"], s["attempt"]))
  return dict(r, steps=rows)


def listing(conn, cid, limit=50):
  """A chain's runs, newest first, without their steps."""
  rows = conn.execute("SELECT * FROM chain_runs WHERE chain_id = ? ORDER BY id DESC LIMIT ?",
                      (int(cid), max(1, min(int(limit), 500))))
  return [dict(r) for r in rows]
