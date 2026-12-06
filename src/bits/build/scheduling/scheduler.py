# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

# Standard library
import json
import threading
import traceback
from io import StringIO
from queue import Queue, PriorityQueue, Empty
from threading import Thread
from time import sleep

# Internal
from bits.log import warning
from bits.build.scheduling.resource_manager import ResourceManager

# Helper class to avoid conflict between result
# codes and quit state transition.
class _SchedulerQuitCommand:
  pass

def transition(what, from_list, to_list):
  try:
    from_list.remove(what)
  except ValueError as e:
    warning("%s not in source list", what)
    raise e
  to_list.append(what)

class Scheduler:
  # A simple job scheduler.
  # Workers queue is to specify to threads what to do. Results
  # queue is whatched by the master thread to wait for results
  # of workers computations.
  # All worker threads begin trying to fetch from the command queue (and are
  # therefore blocked).
  # Master thread does the scheduling and then sits waiting for results.
  # Scheduling implies iterating on the list of jobs and creates an entry
  # in the parallel queue for all the jobs which does not have any dependency
  # which is not done.
  # If a job has dependencies which did not build, move it do the failed queue.
  # Post an appropriate build command for all the new jobs which got added.
  # If there are jobs still to be done, post a reschedule job on the command queue
  # if there are no jobs left, post the "kill worker" task.
  # There is one, special, "final-job" which depends on all the scheduled jobs
  # either parallel or serial. This job is guaranteed to be executed last and
  # avoids having deadlocks due to all the queues having been disposed.
  def __init__(self, parallel_threads, log_delegate=None, build_stats=None, parallel_downloads=2,
               critical_path=True):
    self.workersQueue = PriorityQueue()
    self.resultsQueue = Queue()
    self.notifyQueue = Queue()
    self.rescheduleParallel = False
    self.jobs = {}
    self.pendingJobs = []
    self.runningJobs = []
    self.runningJobsCache = []
    self.doneJobs = []
    self.brokenJobs = []
    self.parallelThreads = parallel_threads+parallel_downloads
    self.logDelegate = log_delegate
    self.resourceManager = None
    self.runningJobsCount = {"build": 0, "fetch": 0, "download": 0, "max_build": parallel_threads, "max_download": parallel_downloads}
    self.errors = {}

    # Critical-path scheduling: order ready jobs by the longest (history-weighted)
    # path to the sink, so the build's long pole starts as early as its
    # dependencies allow. Default on; reduces to graph depth with no history.
    self.criticalPath = critical_path
    self._buildTimes = {}     # package -> recorded wall time (s), from build stats
    self._defaultCost = 1.0   # cold-start fallback weight (=> depth ordering)
    if build_stats:
      with open(build_stats) as ref:
        _stats = json.load(ref)
      self.resourceManager = ResourceManager(_stats, self)
      try:
        self._buildTimes = {p.lower(): float(v.get("time", 0) or 0)
                            for p, v in _stats.get("packages", {}).get("build", {}).items()}
        _dt = _stats.get("defaults", {}).get("time", [])
        if _dt and float(_dt[0]) > 0:
          self._defaultCost = float(_dt[0])
      except (AttributeError, TypeError, ValueError, KeyError):
        pass

    # Add a final job, which will depend on any spawned task so that we do not
    # terminate until we are completely done.
    self.finalJobDeps = []
    self.finalJobSpec = [self.run_serial, "final-job", self.finalJobDeps] + [self.__do_log, "Nothing else to be done, exiting."]
    self.resultsQueue.put((threading.current_thread(), self.finalJobSpec))
    self.jobs["final-job"] = {"scheduler": "serial", "deps": self.finalJobSpec, "spec": self.finalJobSpec}
    self.pendingJobs.append("final-job")

  def run(self):
    all_threads = []
    for i in range(self.parallelThreads):
      t = Thread(target=self.__create_worker())
      all_threads.append(t)
      t.daemon = True
      t.start()

    if self.criticalPath:
      # Weight ready jobs by their distance to the sink before the first
      # dispatch. Defensive: a failure here must never break the build, only
      # fall back to the registration-order priorities set in parallel().
      try:
        self.compute_critical_paths()
      except Exception as e:  # pylint: disable=broad-except
        self.debug("critical-path scheduling unavailable, using default order (%r)" % (e,))

    self.__do_reschedule_parallel()

    # Wait until all the workers are done.
    while self.parallelThreads:
      try:
        self.__do_notifications()
        try:
          # Bounded wait so the master never blocks indefinitely.  During
          # normal operation the final-job re-queues itself continuously, so
          # a timeout only elapses once there is nothing left to process --
          # at which point the liveness/termination check below runs.
          who, item = self.resultsQueue.get(timeout=1.0)
        except Empty:
          # No results this interval.  If every worker thread has exited
          # (e.g. an unexpected crash) we would otherwise hang here forever
          # waiting for a result that can never arrive, so fail any jobs
          # still pending/running and stop -- guaranteeing the build always
          # finishes and prints its summary.
          if not any(t.is_alive() for t in all_threads):
            self.__fail_stuck_jobs("worker thread exited before reporting completion")
            break
          continue
        item[0](*item[1:])
        sleep(0.1)
        if not any([True for t in all_threads if t.is_alive()]):
          break
      except KeyboardInterrupt:
        warning("Ctrl-c received, waiting for workers to finish")
        while self.workersQueue.full():
          self.workersQueue.get(False)
        self.shout(self.quit)

    # Prune the queue.
    self.__do_notifications ()
    while self.resultsQueue.full():
      item = self.resultsQueue.get()
      item[0](*item[1:])
    self.__do_notifications ()
    return

  # Create a worker.
  def __create_worker(self):
    def worker():
      while True:
        pri, task_id, item = self.workersQueue.get()
        try:
          result = item[0](*item[1:])
        except BaseException as e:
          # Catch BaseException (not just Exception) so that a task which
          # raises SystemExit -- e.g. via die_on_error -- or any other
          # BaseException is turned into a job-failure *result* instead of
          # silently killing this worker thread.  A dead worker would leave
          # its job stuck in runningJobs forever and prevent the scheduler
          # from ever reaching its termination condition (the build would
          # hang with no summary at the very end).
          s = StringIO()
          traceback.print_exc(file=s)
          result = s.getvalue() or ("task raised %r" % (e,))

        if isinstance(result, _SchedulerQuitCommand):
          self.notify_task_master(self.__release_worker)
          return
        self.debug(task_id + ":" + str(item[0]) + " done")
        self.notify_master(self.__update_job_status, task_id, result)
        if (task_id in self.jobs) and ("taskType" in self.jobs[task_id]):
          task_type = self.jobs[task_id]["taskType"]
          if self.resourceManager and task_type == "build":
            self.notify_master(self.resourceManager.release_resources_for_external, task_id)
        self.notify_master(self.__reschedule_parallel)
    return worker

  def __do_notifications(self):
    self.rescheduleParallel = False
    while self.notifyQueue.qsize():
      who, item = self.notifyQueue.get()
      item[0](*item[1:])
    if self.rescheduleParallel:
      self.__do_reschedule_parallel()

  def __release_worker(self):
    self.parallelThreads -= 1

  def parallel(self, task_id, deps, task_type, *spec):
    if task_id in self.jobs: return
    self.jobs[task_id] = {"taskType": task_type, "scheduler": "parallel", "deps": deps, "spec":spec, "priority": 1}
    if task_type in ["build", "download", "fetch"]:
      try:
        self.jobs[task_id]["priority"] = 100000 - spec[1].requiredBy
      except (AttributeError, IndexError):
        self.jobs[task_id]["priority"] = 1
    self.pendingJobs.append(task_id)
    self.finalJobDeps.append(task_id)

  def _job_cost(self, task_id):
    """Critical-path weight of a single job: its recorded build wall time (or
    the cold-start default) for build jobs; 0 for fetch/download/sentinel jobs,
    which act as zero-cost connectors in the DAG (cf. Ninja's phony edges)."""
    job = self.jobs.get(task_id, {})
    if job.get("taskType") != "build":
      return 0.0
    pkg = task_id.split(":", 1)[1] if ":" in task_id else task_id
    return self._buildTimes.get(pkg.lower(), self._defaultCost)   # stats keep the recipe spelling

  def compute_critical_paths(self):
    """Set each job's ``priority`` from the longest weighted path to the sink
    (its bottom level / remaining critical path), so the most schedule-critical
    ready jobs dispatch first. Ported from Ninja's critical-path scheduler:
    build-job weights are recorded wall times (``bits_build_stats.json``); with
    no history every build weighs the same and the weight reduces to graph
    depth. Larger weight => earlier dispatch; the scheduler dispatches by
    ascending priority (a min-heap / ``sorted``), so ``priority = -weight``.

    O(V+E): one DFS post-order (producers before consumers) then a single
    reverse-order relaxation. Iterative to stay safe on large stacks.
    """
    jobs = self.jobs

    # Real dependency ids for a job. Most jobs store deps as a list of task-id
    # strings; the synthetic "final-job" sentinel stores its serial *spec* here
    # (methods and nested lists), so keep only string ids that name a job — that
    # also correctly excludes the sentinel sink from the weight graph.
    def _deps(tid):
      return [d for d in jobs[tid].get("deps", ()) if isinstance(d, str) and d in jobs]

    # Producers-first topological order over the dependency edges.
    order = []
    visited = set()
    for root in jobs:
      if root in visited:
        continue
      stack = [(root, False)]
      while stack:
        tid, done = stack.pop()
        if done:
          order.append(tid)
          continue
        if tid in visited:
          continue
        visited.add(tid)
        stack.append((tid, True))
        for dep in _deps(tid):
          if dep not in visited:
            stack.append((dep, False))

    # weight[x] = cost(x) + max over consumers c of weight[c]. Initialise to the
    # job's own cost, then relax consumers -> producers in reverse topo order so
    # every consumer is final before its producers are updated.
    weight = {tid: self._job_cost(tid) for tid in jobs}
    for tid in reversed(order):
      w = weight[tid]
      for dep in _deps(tid):
        cand = w + self._job_cost(dep)
        if cand > weight[dep]:
          weight[dep] = cand
    for tid, job in jobs.items():
      job["priority"] = -weight.get(tid, 0.0)
    return weight

  # Does the rescheduling of tasks. Derived class should call it.
  def __reschedule_parallel(self):
    self.rescheduleParallel = True

  def __do_reschedule_parallel(self):
    parallel_jobs = [j for j in self.pendingJobs if self.jobs[j]["scheduler"] == "parallel"]

    # First of all clean up the pending parallel jobs from all those
    # which have broken dependencies.
    for task_id in parallel_jobs:
      broken_deps = [dep for dep in self.jobs[task_id]["deps"] if dep in self.brokenJobs]
      if not broken_deps:
        continue
      transition(task_id, self.pendingJobs, self.brokenJobs)
      self.errors[task_id] = "The following dependencies could not complete:\n%s" % "\n".join(broken_deps)

    # If no tasks left, quit. Notice we need to check also for serial jobs
    # since they might queue more parallel payloads.
    if not self.pendingJobs:
      self.shout(self.quit)
      self.notify_task_master(self.quit)
      return

    # Otherwise do another round of scheduling of all the tasks. In this
    # case we only queue parallel jobs to the parallel queue.
    if self.runningJobsCache != self.runningJobs:
      self.runningJobsCache = self.runningJobs[:]

    all_jobs =[]
    for task_id in parallel_jobs:
      pending_deps = [dep for dep in self.jobs[task_id]["deps"] if not dep in self.doneJobs]
      if pending_deps:
        continue
      all_jobs.append({"id": task_id, "priority": self.jobs[task_id]["priority"]})
    build_jobs =[]
    download_jobs = []
    force_jobs = []
    bld_count = self.runningJobsCount["max_build"]-self.runningJobsCount["build"]
    dwn_count = self.runningJobsCount["max_download"]-self.runningJobsCount["download"]
    for task in sorted(all_jobs, key=lambda k: k['priority']):
      task_id = task["id"]
      task_type = self.jobs[task_id]["taskType"]
      if task_type == "download":
        if dwn_count>0:
          download_jobs.append(task_id)
          dwn_count -= 1
      elif task_type == "build":
        if bld_count>0: #include all build jobs so that we can match those which can be run
          build_jobs.append(task_id)
      else:
        force_jobs.append(task_id)
    if bld_count>0 and build_jobs:
      if self.resourceManager:
        build_jobs = self.resourceManager.alloc_resources_for_externals(build_jobs, count=bld_count)
      else:
        build_jobs = build_jobs[:bld_count]
    for task_id in force_jobs + download_jobs + build_jobs:
      task_type = self.jobs[task_id]["taskType"]
      if task_type in self.runningJobsCount:
        self.runningJobsCount[task_type] += 1
      transition(task_id, self.pendingJobs, self.runningJobs)
      self.__schedule_parallel(task_id, self.jobs[task_id]["spec"], priority=self.jobs[task_id]["priority"])

  # Move every job that is still running or pending (except the sentinel
  # final-job) into the broken set with an explanatory error.  Called by the
  # master watchdog when all worker threads have exited unexpectedly, so that
  # scheduler.errors / scheduler.brokenJobs reflect the unfinished work and the
  # caller prints a complete summary instead of the build hanging.
  def __fail_stuck_jobs(self, reason):
    stuck = list(self.runningJobs) + [j for j in self.pendingJobs if j != "final-job"]
    for task_id in stuck:
      if task_id in self.runningJobs:
        transition(task_id, self.runningJobs, self.brokenJobs)
      elif task_id in self.pendingJobs:
        transition(task_id, self.pendingJobs, self.brokenJobs)
      self.errors.setdefault(task_id, reason)

  # Update the job with the result of running.
  def __update_job_status(self, task_id, error):
    if "taskType" in self.jobs[task_id]:
      task_type = self.jobs[task_id]["taskType"]
      if task_type in self.runningJobsCount:
        self.runningJobsCount[task_type] -= 1
    if not error:
      transition(task_id, self.runningJobs, self.doneJobs)
      return
    transition(task_id, self.runningJobs, self.brokenJobs)
    self.errors[task_id] = error

  # One task at the time.
  def __schedule_parallel(self, task_id, command_spec, priority=1):
    self.workersQueue.put((priority, task_id, command_spec))

  # Helper to enqueue commands for all the threads.
  def shout(self, *command_spec):
    for x in range(self.parallelThreads):
      self.__schedule_parallel("quit-" + str(x), command_spec)

  # Helper to enqueu replies to the master thread.
  def notify_task_master(self, *command_spec):
    self.resultsQueue.put((threading.current_thread(), command_spec))

  def notify_master(self, *command_spec):
    self.notifyQueue.put((threading.current_thread(), command_spec))

  def force_done(self, task_id):
    if task_id in self.doneJobs: return
    if not task_id in self.jobs: self.jobs[task_id]={}
    if not task_id in self.pendingJobs: self.pendingJobs.append(task_id)
    transition(task_id, self.pendingJobs, self.doneJobs)

  def serial(self, task_id, deps, *command_spec):
    if task_id in self.jobs: return
    spec = [self.run_serial, task_id, deps] + list(command_spec)
    self.resultsQueue.put((threading.current_thread(), spec))
    self.jobs[task_id] = {"scheduler": "serial", "deps": deps, "spec": spec}
    self.pendingJobs.append(task_id)
    self.finalJobDeps.append(task_id)

  def run_serial(self, task_id, deps, *command_spec):
    pending_deps = [dep for dep in deps if not dep in self.doneJobs]
    broken_deps = [dep for dep in deps if dep in self.brokenJobs]
    if broken_deps:
      #put back if there are other pending tasks
      if [dep for dep in pending_deps if not dep in broken_deps]:
        self.resultsQueue.put((threading.current_thread(), [self.run_serial, task_id, deps] + list(command_spec)))
        return
      transition(task_id, self.pendingJobs, self.brokenJobs)
      self.errors[task_id] = "The following dependencies could not complete:\n%s" % "\n".join(broken_deps)

      # Remember to do the scheduling again!
      self.notify_master(self.__reschedule_parallel)
      return

    # Put back the task on the queue, since it has pending dependencies.
    if pending_deps:
      self.resultsQueue.put((threading.current_thread(), [self.run_serial, task_id, deps] + list(command_spec)))
      return

    # No broken dependencies and no pending ones. Run the job.
    if not (task_id in self.doneJobs):
      transition(task_id, self.pendingJobs, self.runningJobs)
      try:
        result = command_spec[0](*command_spec[1:])
      except Exception:
        s = StringIO()
        traceback.print_exc(file=s)
        result = s.getvalue()
      self.__update_job_status(task_id, result)

    # Remember to do the scheduling again!
    self.notify_master(self.__reschedule_parallel)

  # Helper method to do logging:
  def log(self, s):
    if self.logDelegate:
      self.notify_master(self.logDelegate.info, s)
    else:
      self.__do_log(s)

  def debug(self, s):
    if self.logDelegate:
      self.notify_master(self.logDelegate.debug, s)
    else:
      self.__do_log(s)

  # Task which forces a worker to quit.
  def quit(self):
    self.debug("Requested to quit.")
    return _SchedulerQuitCommand()

  # Helper for printouts.
  def __do_log(self, s, level=0):
    print (s)

  def reschedule(self):
    self.notify_master(self.__reschedule_parallel)

