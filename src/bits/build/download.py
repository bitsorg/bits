# SPDX-FileCopyrightText: 2015-2026 CERN
# SPDX-License-Identifier: GPL-3.0-or-later

try:
    from md5 import new as md5adder
except ImportError:
    from hashlib import md5 as md5adder
from os.path import abspath, join, exists, dirname, basename
from glob import glob
from os import rename, unlink
import os
import re
from tempfile import mkdtemp
from subprocess import getstatusoutput
from urllib.request import urlopen, Request
from urllib.error import URLError
import base64
import hashlib
from time import time, sleep
from types import SimpleNamespace
from bits.errors import InvalidValue
from bits.log import error, warning, debug, info
from bits.checksum import check_file
from bits.files import write_atomic
import json


# ---------------------------------------------------------------------------
# Sentinel-file helpers for concurrent prefetch coordination
# ---------------------------------------------------------------------------

def _sentinel_path(path):
    """Return the sentinel file path for *path* (appends '.downloading')."""
    return path + ".downloading"


def _acquire_download(path):
    """Atomically create a sentinel for *path*.

    Returns ``True`` if this caller successfully created the sentinel (i.e.
    this caller owns the download) and ``False`` if another thread/process
    already holds it.  The sentinel contains the current PID so stale files
    from crashed processes can be identified at startup.
    """
    def _open():
        fd = os.open(_sentinel_path(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
    try:
        _open()
        return True
    except FileExistsError:
        return False
    except FileNotFoundError:
        # Parent directory missing (fresh work dir). Create it and retry once;
        # if the sentinel still cannot be created, report the slot as OURS and
        # proceed unguarded — the sentinel is a best-effort de-duplication
        # device, and a location where no sentinel can exist is equally
        # invisible to every other would-be downloader.
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            _open()
            return True
        except FileExistsError:
            return False
        except OSError:
            return True


def _sentinel_is_stale(sentinel):
    """Return True if *sentinel* is orphaned and should be ignored.

    A sentinel is stale if its owning PID is no longer alive, or if it cannot
    be read/parsed at all (truncated, empty, or unreadable).  Treating an
    unparseable sentinel as stale guarantees the caller can never block forever
    on a sentinel that will never be cleared (e.g. a crashed prefetch worker).
    """
    try:
        with open(sentinel) as fh:
            pid = int(fh.read().strip())
    except Exception:
        return True   # missing / empty / garbage -> not a live download
    try:
        os.kill(pid, 0)   # signal 0: liveness probe, does not actually signal
        return False      # owner still alive -> a real in-progress download
    except OSError:
        return True       # no such process -> stale


def _wait_for_sentinel(path, timeout=600.0, poll=0.25):
    """Block until the in-progress download sentinel for *path* clears.

    Returns as soon as the sentinel is gone, or early if it is stale (its
    owning process has died) or *timeout* seconds elapse -- so a crashed
    prefetch worker can never hang the build indefinitely.
    """
    sentinel = _sentinel_path(path)
    deadline = time() + timeout
    while os.path.exists(sentinel):
        if _sentinel_is_stale(sentinel):
            break
        if time() >= deadline:
            warning("Timed out after %.0fs waiting for download sentinel %s; "
                    "proceeding without it.", timeout, sentinel)
            break
        sleep(poll)

urlRe = re.compile(r".*:.*/.*")
urlAuthRe = re.compile(r'^(http(s|)://)([^:]+:[^@]+)@(.+)$')


class MalformedUrl(InvalidValue):
    """A source URL that bits cannot parse, or that lacks a parameter it needs."""

    def __init__(self, url, missingParams=()):
        if not missingParams:
            super().__init__("The following url is malformed: %s." % url)
        else:
            super().__init__("The following parameters are missing from url %s: %s"
                             % (url, missingParams))

def format(s, **kwds):
    return s % kwds

def executeWithErrorCheck(command, errorMessage):
    debug(command)
    error, output = getstatusoutput(command)
    if error:
        info(errorMessage + ":")
        info("")
        info(command)
        info("")
        info("resulted in:")
        info(output)
        return False
    debug(output)
    return True


def packCheckout(tempdir, dest, *exports):
    """ Use this helper method when download protocol is like cvs/svn/git
        where the code is checked out in a temporary directory and then tarred
        up.
    """
    import subprocess      # no shell: dest and the export name come from the URL
    r = subprocess.run(["tar", "-zcf", dest, "--"] + list(exports), cwd=tempdir,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if r.returncode:
        info("Error while creating a tar archive for checked out area:\n%s",
             r.stdout.decode(errors="replace"))
        return False
    return True

def makedirs(path):
    # No shell: the path holds names taken from a source URL.
    os.makedirs(path, exist_ok=True)

URL_TIMEOUT = 120   # s without an answer, per connection or read


def downloadUrllib2(source, destDir, work_dir, dest_filename=None):
    try:
        dest = "/".join([destDir.rstrip("/"), dest_filename if dest_filename else basename(source)])
        headers={"Cache-Control": "no-cache"}
        m = urlAuthRe.match(source)
        if m:
            source = m.group(1)+m.group(4)
            headers['Authorization'] = "Basic %s" % base64.b64encode(m.group(3).encode()).decode()
        req = Request(source, headers=headers)
        s = urlopen(req, timeout=URL_TIMEOUT)   # a stalled server holds a worker and its sentinel
        tmpfile = "{}.{:f}.tmp".format(dest, time())
        try:
            size = 0
            with s, open(tmpfile, "wb") as f:
                # Read in blocks to avoid using too much memory.
                block_sz = 8192 * 16
                while True:
                    buffer = s.read(block_sz)
                    if not buffer:
                        break
                    f.write(buffer)
                    size += len(buffer)
            expected = (getattr(s, "headers", None) or {}).get("Content-Length")
            if expected is not None and int(expected) != size:
                raise OSError("got %d of %s bytes" % (size, expected))   # cut short
            if not exists(dest):
                rename(tmpfile, dest)
            else:
                unlink(tmpfile)
        except BaseException:
            if exists(tmpfile):
                unlink(tmpfile)
            raise
    except URLError as e:
        debug("Error while downloading {}: {}".format(source, e))
        return False
    except Exception as e:
        debug("Error while downloading {}: {}".format(source, e))
        return False
    return True

def fetch_fresh(url, dest_dir, name, work_dir=None):
    """Download *url* to <dest_dir>/<name>, replacing any copy already there
    (downloadUrllib2 alone keeps an existing file). Raises OSError when the
    download fails; an older copy is then left alone, never returned."""
    os.makedirs(dest_dir, exist_ok=True)
    part = "%s.%d.%s.part" % (name, os.getpid(), os.urandom(4).hex())
    path = join(dest_dir, part)
    try:
        downloadUrllib2(url, dest_dir, work_dir, dest_filename=part)
        if not os.path.isfile(path):
            raise OSError("could not download %s" % url)
        os.replace(path, join(dest_dir, name))
    finally:
        for left in [path] + glob(path + ".*.tmp"):      # (downloadUrllib2's own)
            if os.path.exists(left):
                unlink(left)
    return join(dest_dir, name)


def _http_get(url, headers, timeout=60):
    """``(status, body, etag)`` for a GET of *url*; 304 gives no body. Raises
    OSError on any other failure."""
    from http.client import HTTPException
    from urllib.error import HTTPError
    try:
        resp = urlopen(Request(url, headers=headers), timeout=timeout)
        with resp:
            return resp.status, resp.read(), resp.headers.get("ETag")
    except HTTPError as e:
        if e.code == 304:
            return 304, None, headers.get("If-None-Match")
        raise OSError("HTTP %s for %s" % (e.code, url))
    except (URLError, ValueError, HTTPException) as e:   # (a truncated body too)
        raise OSError("could not fetch %s: %s" % (url, e))


def fetch_current(url, dest_dir, name, work_dir=None):
    """<dest_dir>/<name> as current as *url*, downloading only what changed.

    The ETag of the last download is kept beside the file with the file's
    sha256, and sent as If-None-Match: the server answers 304 when its copy is
    the same. A local copy that no longer matches the sha256 it was kept with,
    or a URL that is not plain http(s) (credentials in it, another scheme), is
    fetched in full (fetch_fresh). Raises OSError when the fetch fails; an older
    copy is then never returned.
    """
    if not url.startswith(("http://", "https://")) or urlAuthRe.match(url):
        return fetch_fresh(url, dest_dir, name, work_dir)
    os.makedirs(dest_dir, exist_ok=True)
    path, kept = join(dest_dir, name), join(dest_dir, name + ".etag")
    etag = None
    try:
        with open(kept) as fh:
            tag, digest = fh.read().split("\n")[:2]
        with open(path, "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() == digest:
                etag = tag or None
    except (OSError, ValueError):
        etag = None
    headers = {"Cache-Control": "no-cache"}
    if etag:
        headers["If-None-Match"] = etag
    status, body, new_tag = _http_get(url, headers)
    if status == 304:
        debug("%s unchanged (ETag %s)", url, etag)
        return path
    if status != 200 or body is None:
        raise OSError("HTTP %s for %s" % (status, url))
    write_atomic(path, body)
    try:
        # A weak tag (W/"…") may be matched by a copy whose bytes differ.
        if new_tag and not new_tag.startswith("W/"):
            write_atomic(kept, "%s\n%s\n" % (new_tag, hashlib.sha256(body).hexdigest()))
        elif os.path.exists(kept):
            unlink(kept)
    except OSError:
        pass                                # only the next fetch gets slower
    return path


_SIGNED = {}                   # (url, dest dir) -> local path, or the error


def fetch_signed_manifest(src, dest_dir, work_dir=None):
    """A local path for a signed manifest *src* with its detached .sig beside it.

    A local path is returned as it is. A URL is brought up to date, manifest and
    signature both (fetch_current: a 304 when unchanged), once per process
    (every caller in one run verifies the same copy). A failed fetch raises OSError, also for later callers in the run: an
    older copy is never used instead, since it may still vouch for a hash that
    has been revoked since, or miss the ones certified since.
    """
    if "://" not in str(src):
        return src
    key = (src, os.path.abspath(dest_dir))
    got = _SIGNED.get(key)
    if got is None:
        # The URL's own name, so two stores' manifests of one name never share
        # a local copy.
        name = "%s.%s" % (hashlib.sha256(src.encode()).hexdigest()[:12],
                          basename(src.split("?")[0]) or "trust-manifest.json")
        try:
            # (Re-signed in between, the pair does not match: it fails closed.)
            got = fetch_current(src, dest_dir, name, work_dir)
            fetch_current(src + ".sig", dest_dir, name + ".sig", work_dir)
        except OSError as exc:
            got = exc
        _SIGNED[key] = got
    if isinstance(got, Exception):
        raise got
    return got


# Download a files from a git url.  We do not clone the remote reposiotory, but
# we simply pull the branch we are interested in and then we drop all the git
# information while creating a tarball.  The syntax to define a repository is
# the following:
#
# git:/local/repository?obj=BRANCH/TAG
# git://remote-repository?obj=BRANCH/TAG
# git+https://remote-repository-over-http/foo.git?obj=BRANCH/TAG
#
# If "obj" does not contain a "/", it's value will be considered a branch and TAG will be "HEAD".
# If "obj" is not specified, it will be "master/HEAD" by default.
# By default export is the <basename of the url without ".git">-TAG unless it is HEAD,
# in which case it will be  <basename of the url without .git>-BRANCH.
# One can specify an additional parameter
#
#     filter=<some-path>
#
# which will be used to pack only a subset of the checkout.

def downloadGit(source, dest, work_dir):
    protocol, gitroot, args = parseGitUrl(source)
    tempdir = createTempDir(work_dir, "tmp")

    exportpath = join(tempdir, args["export"])
    if protocol=="git": protocol="https"
    if protocol:
        protocol += "://"
    if not protocol and not gitroot.endswith(".git"):
        gitroot = join(gitroot, ".git")

    dest = join(dest, args["output"].lstrip("/"))
    args.update({"protocol": protocol, "tempdir": tempdir,
                 "gitroot": gitroot, "dest": dest,
                 "exportpath": exportpath})
    makedirs(exportpath)
    url = protocol + gitroot
    # Argument lists, no shell: the URL's parts are not commands, nor options.
    if any(str(x).startswith("-") for x in (url, args["branch"], args["tag"])):
        warning("Refusing git source %s: a part of it starts with '-'", source)
        return False
    steps = [["git", "init"],
             ["git", "pull", "--tags", url, "refs/heads/" + args["branch"]],
             ["git", "remote", "add", "origin", url],
             ["git", "reset", "--hard", args["tag"], "--"]]
    if "submodules" in args:
        steps.append(["git", "submodule", "update", "--recursive", "--init"])
    steps.append(["find", ".", "!", "-path", args["filter"], "-delete"])
    import subprocess
    for step in steps:
        # bits' own git, not recipe code: the user's agent or credentials (private repositories)
        r = subprocess.run(step, cwd=exportpath, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if r.returncode:
            warning("Error while downloading sources from %s using git.\n\n%s\n\nresulted in:\n%s",
                    gitroot, " ".join(step), r.stdout.decode(errors="replace"))
            return False
    for name in (".git", ".gitattributes", ".gitignore"):
        target = join(exportpath, name)
        if os.path.isdir(target) and not os.path.islink(target):
            import shutil
            shutil.rmtree(target)
        elif os.path.lexists(target):
            os.unlink(target)
    return packCheckout(args["tempdir"], args["dest"], args["export"])


def parseGitUrl(url):
    protocol, gitroot, args = parseUrl(url, requestedKind="git",
                                       defaults={"obj": "master/HEAD"})
    parts = args["obj"].rsplit("/", 1)
    if len(parts) != 2:
        parts += ["HEAD"]
    args["branch"], args["tag"] = parts

    if not "export" in args:
        args["export"] = basename(re.sub(r"\.git$", "", re.sub(r"[?].*", "", gitroot)))
        if args["tag"] != "HEAD":
            args["export"] += args["tag"]
        else:
            args["export"] += args["branch"]

    if not "output" in args:
        args["output"] = args["export"] + ".tar.gz"
        args["gitroot"] = gitroot
    if not "filter" in args:
        args["filter"] = "*"
    args["filter"] = sanitize(args["filter"])
    return protocol, gitroot, args





def createTempDir(workDir, subDir):
    tempdir = join(workDir, subDir)
    if not exists(tempdir):
        makedirs(tempdir)
    tempdir = mkdtemp(dir=tempdir)
    return tempdir

# Minimal string sanitization.
def sanitize(s):
    return re.sub(r"[^a-zA-Z_0-9*./-]", "", s)

def getUrlChecksum(s):
    m = md5adder(fixUrl(s).encode())
    return m.hexdigest()

def parseUrl(url, requestedKind=None, defaults={}, required=[]):
    match = re.match("([^+:]*)([^:]*)://([^?]*)(.*)", url)
    if not match:
        raise MalformedUrl(url)
    parts = match.groups()
    protocol, deliveryProtocol, server, arguments = match.groups()
    arguments = arguments.strip("?")
    # In case of urls of the kind:
    # git+https://some.web.git.repository.net
    # we consider "https" the actual protocol and
    # "git" merely the request kind.
    if requestedKind and not protocol == requestedKind:
        raise MalformedUrl(url)
    if deliveryProtocol:
        protocol = deliveryProtocol.strip("+")
    arguments.replace("&amp;", "&")
    args = list(defaults.items())
    parsedArgs = re.split("&", arguments)
    parsedArgs = [x.split("=") for x in parsedArgs]
    parsedArgs = [(len(x) != 2 and [x[0], True]) or x for x in parsedArgs]
    args.extend(parsedArgs)
    argsDict = dict(args)
    missingArgs = [arg for arg in required if arg not in argsDict]
    if missingArgs:
        raise MalformedUrl(url, missingArgs)
    return protocol, server, argsDict

def fixUrl(s):
    for x in ['no-cmssdt-cache=1', 'cmdist-generated=1']:
        if x in s:
            s = s.replace(x,'').replace("&&","&").replace("?&","?")
            if s.endswith('&'): s=s[:-1]
            if s.endswith('?'): s=s[:-1]
    return s

def downloadPip(source, dest, work_dir):
    # Valid PIP URL formats are
    # pip://package/version?[pip_options=downloadOptions&][pip=pip_command&][pip_package=package&]output=/tarbalname
    # pip://package/version/tarbalname
    url_parts = source.split("pip://", 1)[1].split("?", 1)
    filename = source.rsplit("/", 1)[1]
    opts = []
    if len(url_parts) > 1: opts = url_parts[1].split("&")
    pkg = url_parts[0].split("/")
    pack = pkg[0].strip()
    tar_names = [pack.replace("-", "_"), pack] if '-' in pack else [pack]
    for tar_name in tar_names:
      pypi_file = '{}-{}.tar.gz'.format(tar_name, pkg[1].strip())
      pypi_url = 'https://pypi.io/packages/source/{}/{}/{}'.format(pack[0], pack, pypi_file)
      if downloadUrllib2(pypi_url, dest, work_dir, dest_filename=filename):
        return
    pack = pack + '==' + pkg[1].strip()
    pip_opts = "--no-deps --no-binary=:all:"
    pip="pip"
    isSourceDownload=True

    for opt in opts:
        if opt.startswith("pip="): pip=opt.split('=',1)[-1]
        elif opt.startswith("pip_options="):
            pip_optsT = opt[12:].replace("+", " ").replace("%20", " ").replace("%3D", "=")
            # hack here a alternative source location
            pip_opts = ''
            spSrc = pip_optsT.split()
            for i in range(len(spSrc)):
                if 'ALTSRC' in spSrc[i]:
                    pack = spSrc[i + 1]
                    i = i + 1
                else:
                    if ("no-binary" in spSrc[i]) or ("only-binary" in spSrc[i]):
                        spSrc[i] = re.sub(',arch=[a-z0-9_]+','',spSrc[i])
                    pip_opts = pip_opts + ' ' + spSrc[i]
                    if "only-binary=:all:" in spSrc[i]:
                        isSourceDownload=False
                    elif "no-binary" in spSrc[i] and "all" not in spSrc[i]:
                        isSourceDownload=False #not totally robust - but basically use pip if source is overridden

    if isSourceDownload:
        debug("Looking for sources at https://pypi.org/pypi/"+pack.split('=')[0]+"/json")
        fj=urlopen("https://pypi.org/pypi/"+pack.split('=')[0]+"/json", timeout=URL_TIMEOUT)
        data=json.load(fj)
        url=None
        if "releases" in data and pack.split('=')[2] in data["releases"]:
            for file in data["releases"][pack.split('=')[2]]:
                if file["packagetype"] == "sdist":
                    url=file["url"]
        if url is not None:
            debug("Found source on pypi - downloading")
            return downloadUrllib2(url, dest, work_dir, dest_filename=filename)

    if not '--no-deps' in pip_opts: pip_opts = '--no-deps ' + pip_opts
    if not '--no-cache-dir' in pip_opts: pip_opts = '--no-cache-dir ' + pip_opts
    # No shell, and pip= names pip itself: the URL's options are not commands.
    if not re.fullmatch(r"pip(3(\.[0-9]+)?)?", basename(pip)) or basename(pip) != pip and not os.path.isabs(pip):
        warning("Refusing pip source %s: pip=%s is not pip, pip3 or an absolute path to one", source, pip)
        return False
    import shlex
    import subprocess
    from bits.cmd import credential_free_env   # an sdist's build code runs here
    env = dict(credential_free_env(), **{k: v for k, v in os.environ.items()   # pip's own:
               if k.startswith("PIP_") or k.lower() in ("http_proxy", "https_proxy", "no_proxy")})
    r = subprocess.run([pip, "download"] + shlex.split(pip_opts) +
                       ["--disable-pip-version-check", "-q", "-d", ".", "--", pack],
                       cwd=dest, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    if r.returncode:
        debug("pip download of %s failed:\n%s", pack, r.stdout.decode(errors="replace"))
        return False
    got = [f for f in os.listdir(dest) if "." in f and f != filename      # not download()'s own
           and not f.endswith((".downloading", ".tmp"))]
    # by name, not exists(): on macOS's case-insensitive disk Flask-… "exists" as flask-…
    if filename not in os.listdir(dest) and len(got) == 1:
        rename(join(dest, got[0]), join(dest, filename))      # as `mv *.* NAME` did
    return exists(join(dest, filename))

def downloadFile(source, dest, work_dir):
    import shutil
    # str.removeprefix is Python >= 3.9; CI still runs 3.8.
    path = source[len("file:/"):] if source.startswith("file:/") else source
    shutil.copy(path, dest)
    return

downloadHandlers = {
    "http": downloadUrllib2,
    "https": downloadUrllib2,
    "ftp": downloadUrllib2,
    "ftps": downloadUrllib2,
    "git": downloadGit,
    "pip": downloadPip,
    "file": downloadFile
}


def _copy_local_source(source, dest, checksum, enforce_mode):
    """A file:// source, copied as it is now (issue #147): a cache keyed by its URL
    kept the first copy after an edit, and the remote store has no use for it."""
    import shutil
    path = source[len("file:/"):]
    if not exists(path):
        raise OSError("Unable to find local source {}".format(source))
    check_file(path, basename(path), checksum, enforce_mode)
    if dest is not None:
        os.makedirs(dest, exist_ok=True)
        shutil.copy(path, dest)
    return path


def download(source, dest, work_dir, checksum=None, enforce_mode="off",
             sync_helper=None, progress=None):
    """Download *source* into *dest*, optionally verifying its checksum.

    Parameters
    ----------
    source:
        URL to download.  Must be a clean URL with **no** embedded checksum
        suffix (callers should call ``bits.checksum.parse_entry``
        before passing the URL here).
    dest:
        Directory into which the downloaded file is placed, or ``None`` to
        leave it in the cache only. A ``file://`` source skips the cache and the
        store: it is checked and copied as it is now.
    work_dir:
        Top-level work directory (used for the download cache).
    checksum:
        Expected checksum string in ``'algo:hexdigest'`` format, or ``None``
        when the recipe entry carried no checksum declaration.
    enforce_mode:
        One of ``"off"`` (default), ``"warn"``, ``"enforce"``, ``"print"``.
        Passed directly to ``bits.checksum.check_file``.
    sync_helper:
        Optional sync-backend instance (any class from ``bits.store.sync``).
        When provided:

        * A cache miss first attempts ``sync_helper.fetch_source_from()`` before
          hitting the upstream URL, so the remote store acts as a mirror
          that survives upstream disappearance.
        * A successful upstream download is immediately archived via
          ``sync_helper.upload_source()`` so future builds (on any machine
          with the same remote store) can skip the upstream download.

        Pass ``None`` (the default) to preserve the previous behaviour.
    progress:
        Optional callback receiving where the source is retrieved from: the
        local cache, the remote store once it has the file, or the upstream URL
        (naming the store that did not have it).
    """
    noCmssdtCache = True if 'no-cmssdt-cache=1' in source else False
    isCmsdistGenerated = True if 'cmdist-generated=1' in source else False
    source = fixUrl(source)
    if source.startswith("file:/"):
        return _copy_local_source(source, dest, checksum, enforce_mode)
    url_checksum = getUrlChecksum(source)
    keyed_url = source    # the URL url_checksum is of, for a store to fetch

    # Syntactic sugar to allow the following urls for tag collector:
    #
    # cmstc:[base.]release[.tagset[.tagset[...]]]/src.tar.gz
    #
    # in place of:
    #
    # cmstc://?tag=release&baserel=base&extratag=tagset1,tagset2,..&module=CMSSW&export=src&output=/src.tar.gz
    if source.startswith("cmstc:") and not source.startswith("cmstc://"):
        url = source.split(":", 1)[1]
        desc, output = url.rsplit("/", 1)
        parts = desc.split(".")
        releases = [x for x in parts if not x.isdigit()]
        extratags = [x for x in parts if x.isdigit()]
        if extratags:
            extratags = "&extratags=" + ",".join(extratags)
        if len(releases) == 1:
            baserel = ""
            release = "tag=" + releases[0]
        elif len(releases) == 2:
            baserel = "&baserel=" + releases[0]
            release = releases[1]
        else:
            raise MalformedUrl(source)
        source = "cmstc://?{}{}{}&module=CMSSW&export=src&output=/{}".format(release, baserel, extratags, output)

    cacheDir = abspath(join(work_dir, "SOURCES/cache"))
    urlTypeRe = re.compile(r"([^:+]*)([^:]*)://.*")
    match = urlTypeRe.match(source)
    if not urlTypeRe.match(source):
        raise MalformedUrl(source)
    protocol = match.group(1)
    if protocol not in downloadHandlers:
      from bits.log import dieOnError as _dieOnError
      _dieOnError(True,
        "Unsupported protocol %r in source URL.\n"
        "  Supported protocols: %s\n"
        "  URL: %s" % (protocol, ", ".join(sorted(downloadHandlers)), source))
    downloadHandler = downloadHandlers[protocol]
    filename = source.rsplit("/", 1)[1]
    downloadDir = join(cacheDir, url_checksum[0:2], url_checksum)
    try:
        makedirs(downloadDir)
    except OSError as e:
        if not exists(downloadDir):
            raise e

    realFile = join(downloadDir, filename)
    # Cross-thread download de-duplication. Waiting alone is not enough: this
    # function itself must CREATE the sentinel while it downloads, or two
    # concurrent callers for the same URL (a prefetch worker plus a build-time
    # checkout, or two entries in the parallel-sources pool) both see a cache
    # miss and both fetch — the wait below only ever fired for the tarball
    # sentinels the prefetcher creates, never for sources. Loop: whoever
    # cannot acquire the sentinel waits for the owner, then re-checks the
    # cache; a stale sentinel (dead owner) is broken by the waiter.
    _acquired = False
    while not exists(realFile):
        if _acquire_download(realFile):
            _acquired = True
            break
        _wait_for_sentinel(realFile)
        _sent = _sentinel_path(realFile)
        if os.path.exists(_sent):
            if _sentinel_is_stale(_sent):
                try:
                    os.unlink(_sent)      # break the dead owner's sentinel
                except OSError:
                    pass
            else:
                # Wait timed out with a live owner still holding it: proceed
                # unguarded (pre-existing behaviour) rather than looping
                # forever — the atomic tmp+rename write keeps this safe.
                break
    fetched_from_upstream = False
    try:
        if exists(realFile):
            if progress:
                progress("local cache {} (source: {})".format(realFile, source))
        else:
            # Before hitting the upstream URL, check whether the remote store
            # already has an archived copy of this source.  This makes rebuilds
            # resilient to upstream URL disappearance.
            store = getattr(sync_helper, "remoteStore", "") if sync_helper is not None else ""
            if sync_helper is not None:
                debug("Trying remote store for source file: %s", filename)
                found = sync_helper.fetch_source_from(url_checksum, filename, downloadDir, keyed_url)
                # Reported once the store has answered, naming the store that had the file.
                where = found if isinstance(found, str) else store
                if progress and exists(realFile):
                    progress("store {} (source: {})".format(where or "(unnamed)", source))

            if not exists(realFile):
                debug("Trying to fetch source file: %s", source)
                if progress:
                    stores = store.split(",")
                    progress("{} (not found in store{} {})".format(
                        source, "s" if len(stores) > 1 else "", ", ".join(stores)) if store else source)
                downloadHandler(source, downloadDir, work_dir)
                fetched_from_upstream = True
    finally:
        if _acquired:
            try:
                os.unlink(_sentinel_path(realFile))
            except OSError:
                pass

    if exists(realFile):
        # Verify checksum against the cached copy (covers both fresh downloads
        # and cache hits so a corrupted cache entry is caught on the next use).
        try:
            check_file(realFile, filename, checksum, enforce_mode)
        except SystemExit:
            from bits.checksum import verify_file
            if checksum and not verify_file(realFile, checksum):
                os.unlink(realFile)    # a copy failing its checksum is fetched anew next time
            raise
        # Archive to the write store when the file came from the upstream URL
        # (i.e. it was not already in the local cache or the remote store).
        # This ensures every new download is preserved for future builds.
        if fetched_from_upstream and sync_helper is not None:
            debug("Archiving source file %s to remote store", filename)
            sync_helper.upload_source(realFile, url_checksum, filename)
        if dest is not None:
            import shutil      # no shell: the file is named by the URL's last segment
            try:
                os.makedirs(dest, exist_ok=True)
                shutil.copy(realFile, dest)
            except OSError as exc:   # else the build fails later, at the extraction
                raise OSError("Could not copy source %s to %s: %s" % (realFile, dest, exc)) from exc
    else:
        raise OSError("Unable to download source {} in to {}".format(source, downloadDir))
    return realFile
