#!/usr/bin/env python3
"""FoamGUI - a zero-dependency browser GUI for OpenFOAM.

Run it with:   python3 foamgui.py [case_directory]

It starts a small web server on your own machine (127.0.0.1 only), finds your
OpenFOAM installation, and opens the GUI in your browser. Nothing is installed
and nothing but the Python standard library is needed.
"""

import argparse
import glob
import hmac
import json
import os
import platform
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "0.1.0"
MAX_EDIT_BYTES = 2 * 1024 * 1024
POLL_CHUNK = 200 * 1024
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".config", "foamgui", "config.json")

# Where the common OpenFOAM distributions put their environment script.
BASHRC_GLOBS = [
    "/usr/lib/openfoam/openfoam*/etc/bashrc",      # openfoam.com packages
    "/opt/openfoam*/etc/bashrc",                   # openfoam.org packages
    "/opt/OpenFOAM/OpenFOAM-*/etc/bashrc",
    "/opt/OpenFOAM-*/etc/bashrc",
    "/usr/local/OpenFOAM/OpenFOAM-*/etc/bashrc",
    "/usr/local/openfoam*/etc/bashrc",
    "~/OpenFOAM/OpenFOAM-*/etc/bashrc",            # source builds
    "~/openfoam*/etc/bashrc",
    "/usr/share/openfoam/etc/bashrc",              # Debian/Ubuntu package
    "/Volumes/OpenFOAM*/OpenFOAM-*/etc/bashrc",    # macOS disk images
    "/Volumes/OpenFOAM-*/etc/bashrc",
]


class ApiError(Exception):
    pass


# --------------------------------------------------------------------------
# OpenFOAM installations
# --------------------------------------------------------------------------

def env_from_bashrc(bashrc):
    """Source an OpenFOAM bashrc in a clean bash and return the environment."""
    dump = "import os,sys,json; json.dump(dict(os.environ), sys.stdout)"
    # OpenFOAM's bashrc treats positional arguments as settings, so clear them.
    script = 'rc=$1 py=$2 code=$3; set --; source "$rc" >/dev/null 2>&1; exec "$py" -c "$code"'
    try:
        out = subprocess.run(
            ["bash", "-c", script, "foamgui", bashrc, sys.executable, dump],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, timeout=30)
        return json.loads(out.stdout.decode("utf-8", "replace"))
    except Exception:
        return None


def make_install(env, bashrc):
    """Describe an environment as an install, or None if OpenFOAM is not in it."""
    exe = shutil.which("blockMesh", path=env.get("PATH", ""))
    if not exe:
        return None
    version = env.get("WM_PROJECT_VERSION", "")
    root = env.get("WM_PROJECT_DIR", "")
    if not version:
        version = "version unknown"
    where = root or os.path.dirname(exe)
    return {
        "key": os.path.realpath(exe),
        "label": "OpenFOAM %s  (%s)" % (version, where),
        "bashrc": bashrc,
        "env": env,
        "version": version,
    }


def detect_installs(extra_bashrc=None):
    installs, seen = [], set()

    def add(inst):
        if inst and inst["key"] not in seen:
            seen.add(inst["key"])
            installs.append(inst)
            return True
        return False

    candidates = []
    for item in [extra_bashrc, os.environ.get("FOAMGUI_BASHRC")]:
        if item:
            candidates.append(os.path.expanduser(item))
    # An already-sourced shell wins: it is what the user expects to be used.
    if extra_bashrc:
        env = env_from_bashrc(os.path.expanduser(extra_bashrc))
        add(make_install(env, extra_bashrc) if env else None)
    sourced = bool(os.environ.get("WM_PROJECT_DIR"))
    if sourced:
        add(make_install(dict(os.environ), None))
    for pattern in BASHRC_GLOBS:
        candidates.extend(sorted(glob.glob(os.path.expanduser(pattern)), reverse=True))
    for bashrc in candidates:
        if not os.path.isfile(bashrc):
            continue
        env = env_from_bashrc(bashrc)
        if env:
            add(make_install(env, bashrc))
    if not sourced:     # OpenFOAM merely on the PATH: use it if nothing better turned up
        add(make_install(dict(os.environ), None))
    return installs


def tutorials_dir(env):
    for cand in [env.get("FOAM_TUTORIALS"),
                 os.path.join(env.get("WM_PROJECT_DIR", "/nonexistent"), "tutorials"),
                 "/usr/share/doc/openfoam-examples/examples"]:
        if cand and os.path.isdir(cand):
            return cand
    return None


def is_case(path):
    return os.path.isfile(os.path.join(path, "system", "controlDict"))


def list_tutorials(root):
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        if is_case(dirpath):
            found.append(os.path.relpath(dirpath, root))
            dirnames[:] = []
        else:
            dirnames.sort()
    return found


# --------------------------------------------------------------------------
# Case helpers
# --------------------------------------------------------------------------

def read_text(path, limit=MAX_EDIT_BYTES):
    with open(path, "rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ApiError("File is larger than %d MB - too big to edit here." % (limit // 2 ** 20))
    if b"\0" in data:
        raise ApiError("This looks like a binary file and cannot be edited as text.")
    return data.decode("utf-8", "replace")


def strip_comments(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def dict_get(text, key):
    m = re.search(r"^\s*%s\s+([^;{}]+);" % re.escape(key), strip_comments(text), re.M)
    return m.group(1).strip() if m else None


def dict_set(text, key, value):
    pattern = re.compile(r"^([ \t]*%s[ \t]+)[^;{}\n]+;" % re.escape(key), re.M)
    if not pattern.search(text):
        raise ApiError("Could not find '%s' in the file - edit it by hand instead." % key)
    return pattern.sub(lambda m: m.group(1) + value + ";", text, count=1)


def is_time_dir(name):
    try:
        float(name)
        return True
    except ValueError:
        return False


def sort_key(name):
    try:
        return (0, float(name), name)
    except ValueError:
        return (1, 0.0, name.lower())


def clean_case(case, remove_mesh):
    removed = []
    for name in sorted(os.listdir(case)):
        path = os.path.join(case, name)
        isdir = os.path.isdir(path) and not os.path.islink(path)
        kill = False
        if isdir:
            if is_time_dir(name) and float(name) != 0:
                kill = True
            elif re.match(r"processor\d+$", name) or name in ("postProcessing", "dynamicCode", "VTK"):
                kill = True
        elif name.startswith("log.") or name == "log":
            kill = True
        if kill:
            if isdir:
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
            removed.append(name)
    poly = os.path.join(case, "constant", "polyMesh")
    if remove_mesh and os.path.isdir(poly):
        # Old cases keep blockMeshDict inside polyMesh: never delete that.
        for name in os.listdir(poly):
            if name.startswith("blockMeshDict"):
                continue
            path = os.path.join(poly, name)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
        if not os.listdir(poly):
            os.rmdir(poly)
        removed.append("constant/polyMesh")
    return removed


# --------------------------------------------------------------------------
# Running commands
# --------------------------------------------------------------------------

RE_TIME = re.compile(r"^Time = ([-+0-9.eE]+)s?\s*$")
RE_RESIDUAL = re.compile(r"Solving for ([\w.:]+), Initial residual = ([-+0-9.eE]+)")
MAX_ROWS = 20000


class Job:
    """One running (or finished) command, its log file and parsed residuals."""

    def __init__(self, name, cmd, cwd, env, logname):
        self.id = "%d" % (time.time() * 1000)
        self.name = name
        self.cmd = cmd
        self.cwd = cwd
        self.logname = logname
        self.logpath = os.path.join(cwd, logname)
        self.started = time.time()
        self.ended = None
        self.returncode = None
        self.stopped = False
        self.size = 0
        self.lock = threading.Lock()
        self.fields = []
        self.rows = []          # [time, {field: initial residual}]
        self.gen = 0            # bumps whenever rows are thinned out
        self.stride = 1
        self._step = 0
        self._current = None
        self._logfile = open(self.logpath, "wb")
        self.proc = subprocess.Popen(
            ["bash", "-c", cmd], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
        threading.Thread(target=self._pump, daemon=True).start()

    @property
    def running(self):
        return self.ended is None

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self._logfile.write(line)
                self._logfile.flush()
                self.size += len(line)
                self._parse(line)
        finally:
            self.returncode = self.proc.wait()
            self._logfile.close()
            self.ended = time.time()

    def _parse(self, raw):
        if not (raw.startswith(b"Time =") or b"Solving for" in raw):
            return
        line = raw.decode("utf-8", "replace")
        m = RE_TIME.match(line)
        if m:
            try:
                t = float(m.group(1))
            except ValueError:
                return
            with self.lock:
                self._step += 1
                self._current = None
                if self._step % self.stride == 0:
                    self._current = [t, {}]
                    self.rows.append(self._current)
                    if len(self.rows) > MAX_ROWS:
                        self.rows = self.rows[::2]
                        self.stride *= 2
                        self.gen += 1
            return
        m = RE_RESIDUAL.search(line)
        if m and self._current is not None:
            field = m.group(1)
            try:
                value = float(m.group(2))
            except ValueError:
                return
            with self.lock:
                if field not in self._current[1]:
                    self._current[1][field] = value
                    if field not in self.fields:
                        self.fields.append(field)

    def stop(self):
        if not self.running:
            return
        self.stopped = True
        try:
            pgid = os.getpgid(self.proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            return

        def force():
            time.sleep(4)
            if self.running:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
        threading.Thread(target=force, daemon=True).start()

    def read_output(self, offset):
        size = self.size
        skipped = False
        if offset > size or offset < 0:
            offset = 0
        if size - offset > 2 * POLL_CHUNK:
            offset = size - POLL_CHUNK
            skipped = True
        text = ""
        if size > offset:
            with open(self.logpath, "rb") as f:
                f.seek(offset)
                data = f.read(min(size - offset, POLL_CHUNK))
            offset += len(data)
            text = data.decode("utf-8", "replace")
        return text, offset, skipped

    def summary(self):
        end = self.ended or time.time()
        return {"id": self.id, "name": self.name, "cmd": self.cmd, "log": self.logname,
                "running": self.running, "rc": self.returncode, "stopped": self.stopped,
                "elapsed": round(end - self.started, 1), "case": self.cwd}


# --------------------------------------------------------------------------
# Application state and API
# --------------------------------------------------------------------------

class App:
    def __init__(self, installs, case, token):
        self.installs = installs
        self.active = 0 if installs else None
        self.case = case
        self.token = token
        self.job = None
        self.lock = threading.Lock()
        self._tutorials = {}
        self._openmpi = {}
        cfg = self._load_config()
        if case is None and cfg.get("case") and is_case(cfg["case"]):
            self.case = cfg["case"]
        if cfg.get("install"):
            for i, inst in enumerate(installs):
                if inst["key"] == cfg["install"]:
                    self.active = i

    # -- config ------------------------------------------------------------
    def _load_config(self):
        try:
            with open(CONFIG_PATH) as f:
                return json.load(f)
        except Exception:
            return {}

    def _save_config(self):
        try:
            os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
            data = {"case": self.case,
                    "install": self.install["key"] if self.active is not None else None}
            with open(CONFIG_PATH, "w") as f:
                json.dump(data, f)
        except OSError:
            pass

    # -- helpers -----------------------------------------------------------
    @property
    def install(self):
        if self.active is None:
            raise ApiError("No OpenFOAM installation selected.")
        return self.installs[self.active]

    def need_case(self):
        if not self.case or not os.path.isdir(self.case):
            raise ApiError("No case is open.")
        return self.case

    def resolve(self, rel):
        """Map a path inside the case to an absolute path, refusing escapes."""
        case = os.path.realpath(self.need_case())
        path = os.path.realpath(os.path.join(case, rel or ""))
        if path != case and not path.startswith(case + os.sep):
            raise ApiError("That path is outside the case directory.")
        return path

    def uses_openmpi(self):
        inst = self.install
        if inst["key"] not in self._openmpi:
            try:
                out = subprocess.run(["mpirun", "--version"], env=inst["env"], timeout=10,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL).stdout
                self._openmpi[inst["key"]] = b"Open MPI" in out or b"OpenRTE" in out
            except Exception:
                self._openmpi[inst["key"]] = False
        return self._openmpi[inst["key"]]

    def default_dest(self):
        env = self.installs[self.active]["env"] if self.active is not None else {}
        run = env.get("FOAM_RUN")
        if run and (os.path.isdir(run) or os.path.isdir(os.path.dirname(run))):
            return run
        return os.path.join(os.path.expanduser("~"), "foam-cases")

    def case_details(self):
        case = self.need_case()

        def has(*parts):
            return os.path.exists(os.path.join(case, *parts))

        def text_of(*parts):
            try:
                return read_text(os.path.join(case, *parts))
            except (OSError, ApiError):
                return ""

        control = text_of("system", "controlDict")
        decomp = text_of("system", "decomposeParDict")
        app = dict_get(control, "application")
        if not app and dict_get(control, "solver"):
            app = "foamRun"            # openfoam.org v11+ modular solvers
        nprocs = dict_get(decomp, "numberOfSubdomains")

        actions = []

        def act(ident, label, cmd, hint, primary=False):
            actions.append({"id": ident, "label": label, "cmd": cmd, "hint": hint,
                            "primary": primary})

        if has("system", "blockMeshDict") or has("constant", "polyMesh", "blockMeshDict"):
            act("blockMesh", "blockMesh", "blockMesh", "Build the block mesh")
        if has("system", "snappyHexMeshDict"):
            act("snappyHexMesh", "snappyHexMesh", "snappyHexMesh -overwrite",
                "Mesh around geometry")
        act("checkMesh", "checkMesh", "checkMesh", "Report mesh quality")
        if has("system", "setFieldsDict"):
            act("setFields", "setFields", "setFields", "Initialise fields")
        if app:
            act("solver", "Run " + app, app, "Run the solver on one core", True)
        if app and nprocs and nprocs.isdigit():
            n = int(nprocs)
            flags = ""
            if self.active is not None and self.uses_openmpi():
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    flags += " --allow-run-as-root"
                if n > (os.cpu_count() or 1):
                    flags += " --oversubscribe"
            act("decomposePar", "decomposePar", "decomposePar -force",
                "Split the case for a parallel run")
            act("parallel", "Run on %d cores" % n,
                "mpirun -np %d%s %s -parallel" % (n, flags, app),
                "Run the solver in parallel (decompose first)", True)
            act("reconstructPar", "reconstructPar", "reconstructPar",
                "Merge the parallel results")
        if has("Allrun"):
            act("Allrun", "./Allrun", "bash ./Allrun", "Run the case's own script")

        return {
            "path": case, "name": os.path.basename(case), "application": app,
            "actions": actions,
            "settings": {
                "startFrom": dict_get(control, "startFrom"),
                "endTime": dict_get(control, "endTime"),
                "deltaT": dict_get(control, "deltaT"),
                "writeInterval": dict_get(control, "writeInterval"),
                "nprocs": nprocs,
            },
        }

    # -- API endpoints (each takes the request body and returns a dict) -----
    def api_state(self, _):
        return {
            "version": VERSION,
            "installs": [{"id": i, "label": inst["label"]} for i, inst in enumerate(self.installs)],
            "active": self.active,
            "case": self.case if self.case and is_case(self.case) else None,
            "home": os.path.expanduser("~"),
            "defaultDest": self.default_dest(),
        }

    def api_install_select(self, body):
        idx = int(body.get("id", -1))
        if not 0 <= idx < len(self.installs):
            raise ApiError("Unknown installation.")
        self.active = idx
        self._save_config()
        return self.api_state(None)

    def api_install_add(self, body):
        bashrc = os.path.expanduser((body.get("bashrc") or "").strip())
        if os.path.isdir(bashrc):
            bashrc = os.path.join(bashrc, "etc", "bashrc")
        if not os.path.isfile(bashrc):
            raise ApiError("No such file: %s" % bashrc)
        env = env_from_bashrc(bashrc)
        inst = make_install(env, bashrc) if env else None
        if not inst:
            raise ApiError("Sourcing %s did not put OpenFOAM (blockMesh) on the PATH." % bashrc)
        for i, existing in enumerate(self.installs):
            if existing["key"] == inst["key"]:
                self.active = i
                break
        else:
            self.installs.append(inst)
            self.active = len(self.installs) - 1
        self._save_config()
        return self.api_state(None)

    def api_browse(self, body):
        path = os.path.abspath(os.path.expanduser(body.get("path") or "~"))
        if not os.path.isdir(path):
            raise ApiError("Not a folder: %s" % path)
        dirs = []
        try:
            for name in os.listdir(path):
                full = os.path.join(path, name)
                if name.startswith(".") or not os.path.isdir(full):
                    continue
                dirs.append({"name": name, "case": is_case(full)})
        except OSError as e:
            raise ApiError(str(e))
        dirs.sort(key=lambda d: d["name"].lower())
        return {"path": path, "parent": os.path.dirname(path), "isCase": is_case(path),
                "dirs": dirs}

    def api_case_open(self, body):
        path = os.path.abspath(os.path.expanduser(body.get("path") or ""))
        if not is_case(path):
            raise ApiError("%s is not an OpenFOAM case (no system/controlDict)." % path)
        if self.job and self.job.running:
            raise ApiError("Stop the running command before switching case.")
        self.case = path
        self._save_config()
        return self.api_state(None)

    def api_case_info(self, _):
        return self.case_details()

    def api_tutorials(self, _):
        inst = self.install
        root = tutorials_dir(inst["env"])
        if not root:
            return {"root": None, "items": []}
        if root not in self._tutorials:
            self._tutorials[root] = list_tutorials(root)
        return {"root": root, "items": self._tutorials[root]}

    def api_tutorials_clone(self, body):
        root = tutorials_dir(self.install["env"])
        if not root:
            raise ApiError("This installation has no tutorials folder.")
        src = os.path.realpath(os.path.join(root, body.get("rel") or ""))
        if not src.startswith(os.path.realpath(root) + os.sep) or not is_case(src):
            raise ApiError("Unknown tutorial.")
        name = (body.get("name") or os.path.basename(src)).strip()
        if not re.match(r"^[\w.+-]+$", name):
            raise ApiError("Use only letters, numbers, dot, dash and underscore in the case name.")
        dest_dir = os.path.abspath(os.path.expanduser(body.get("dest") or self.default_dest()))
        dest = os.path.join(dest_dir, name)
        if os.path.exists(dest):
            raise ApiError("%s already exists - pick another name." % dest)
        try:
            os.makedirs(dest_dir, exist_ok=True)
            shutil.copytree(src, dest, symlinks=True)
            # Package-installed tutorials are read-only; make the copy editable.
            for dirpath, dirnames, filenames in os.walk(dest):
                for entry in dirnames + filenames:
                    full = os.path.join(dirpath, entry)
                    if not os.path.islink(full):
                        os.chmod(full, os.stat(full).st_mode | 0o200)
        except OSError as e:
            raise ApiError("Could not create the case: %s" % e)
        return self.api_case_open({"path": dest})

    def api_files_list(self, body):
        path = self.resolve(body.get("path"))
        if not os.path.isdir(path):
            raise ApiError("Not a folder.")
        entries = []
        for name in os.listdir(path):
            full = os.path.join(path, name)
            isdir = os.path.isdir(full)
            entries.append({"name": name, "dir": isdir,
                            "size": 0 if isdir else os.path.getsize(full) if os.path.exists(full) else 0})
        entries.sort(key=lambda e: (not e["dir"],) + sort_key(e["name"]))
        return {"entries": entries}

    def api_files_read(self, body):
        path = self.resolve(body.get("path"))
        if not os.path.isfile(path):
            raise ApiError("Not a file.")
        return {"path": body.get("path"), "content": read_text(path)}

    def api_files_write(self, body):
        path = self.resolve(body.get("path"))
        if not os.path.isfile(path):
            raise ApiError("Not a file.")
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(body.get("content", ""))
        return {"ok": True}

    def api_settings_set(self, body):
        case = self.need_case()
        targets = {"endTime": "controlDict", "deltaT": "controlDict",
                   "writeInterval": "controlDict", "startFrom": "controlDict",
                   "nprocs": "decomposeParDict"}
        changed = {}
        for key, value in (body.get("values") or {}).items():
            if key not in targets or value is None or value == "":
                continue
            value = str(value).strip()
            if not re.match(r"^[-+\w.]+$", value):
                raise ApiError("'%s' is not a valid value for %s." % (value, key))
            changed.setdefault(targets[key], []).append(
                ("numberOfSubdomains" if key == "nprocs" else key, value))
        for fname, edits in changed.items():
            path = os.path.join(case, "system", fname)
            text = read_text(path)
            new = text
            for key, value in edits:
                if dict_get(new, key) != value:
                    new = dict_set(new, key, value)
            if new != text:
                with open(path, "w", encoding="utf-8", newline="") as f:
                    f.write(new)
        return self.case_details()

    def api_run(self, body):
        case = self.need_case()
        inst = self.install
        with self.lock:
            if self.job and self.job.running:
                raise ApiError("'%s' is still running - stop it first." % self.job.name)
            action = body.get("action")
            if action:
                match = [a for a in self.case_details()["actions"] if a["id"] == action]
                if not match:
                    raise ApiError("That action is not available for this case.")
                cmd, name = match[0]["cmd"], match[0]["cmd"].split()[0]
                if action == "parallel":
                    name = self.case_details()["application"]
                logname = "log." + os.path.basename(name)
            else:
                cmd = (body.get("command") or "").strip()
                if not cmd:
                    raise ApiError("Type a command first.")
                name, logname = cmd.split()[0], "log.foamgui"
            try:
                self.job = Job(name, cmd, case, inst["env"], logname)
            except OSError as e:
                raise ApiError("Could not start: %s" % e)
        return {"job": self.job.summary()}

    def api_stop(self, _):
        if self.job:
            self.job.stop()
        return {"ok": True}

    def api_job(self, body):
        job = self.job
        if not job:
            return {"job": None}
        same = body.get("id") == job.id
        offset = int(body.get("offset") or 0) if same else 0
        text, offset, skipped = job.read_output(offset)
        with job.lock:
            start = int(body.get("rows") or 0) if same and body.get("gen") == job.gen else 0
            start = max(0, min(start, len(job.rows)))
            rows = [[r[0], dict(r[1])] for r in job.rows[start:]]
            res = {"gen": job.gen, "from": start, "rows": rows, "fields": list(job.fields)}
        return {"job": job.summary(), "out": text, "offset": offset, "skipped": skipped,
                "reset": not same, "res": res}

    def api_clean(self, body):
        case = self.need_case()
        if self.job and self.job.running:
            raise ApiError("Stop the running command before cleaning.")
        return {"removed": clean_case(case, bool(body.get("mesh")))}

    def api_paraview(self, _):
        case = self.need_case()
        env = self.install["env"]
        marker = os.path.basename(case) + ".foam"
        open(os.path.join(case, marker), "a").close()
        path = env.get("PATH", "")
        if shutil.which("paraview", path=path):
            cmd = ["paraview", marker]
        elif shutil.which("paraFoam", path=path):
            cmd = ["paraFoam", "-builtin"]
        else:
            raise ApiError("ParaView was not found on this machine. I created %s in the case "
                           "folder - open that file with ParaView." % marker)
        subprocess.Popen(cmd, cwd=case, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return {"ok": True, "file": marker}


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    app = None
    allowed_hosts = set()
    server_version = "FoamGUI/" + VERSION

    def log_message(self, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        # Guards against DNS-rebinding: only answer for names we expect.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
        return "*" in self.allowed_hosts or host in self.allowed_hosts

    def _token_ok(self, token):
        return bool(token) and hmac.compare_digest(str(token), self.app.token)

    def do_GET(self):
        url = urlparse(self.path)
        if not self._host_ok():
            return self._send(403, "Forbidden", "text/plain")
        if url.path == "/":
            token = (parse_qs(url.query).get("t") or [""])[0]
            if not self._token_ok(token):
                return self._send(403, "FoamGUI: open the full link printed in the terminal "
                                       "(it includes a private access key).", "text/plain")
            page = PAGE.replace("__TOKEN__", self.app.token).replace("__VERSION__", VERSION)
            return self._send(200, page, "text/html")
        self._send(404, "Not found", "text/plain")

    def do_POST(self):
        url = urlparse(self.path)
        if not self._host_ok() or not self._token_ok(self.headers.get("X-Token")):
            return self._send(403, {"error": "Forbidden"})
        name = url.path[len("/api/"):].replace("/", "_") if url.path.startswith("/api/") else ""
        func = getattr(self.app, "api_" + name, None) if re.match(r"^[a-z_]+$", name) else None
        if not func:
            return self._send(404, {"error": "Unknown endpoint"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            self._send(200, func(body))
        except ApiError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:  # keep the server alive, show the problem in the GUI
            self._send(500, {"error": "%s: %s" % (type(e).__name__, e)})


def open_browser(url):
    if "microsoft" in platform.release().lower():      # WSL: use the Windows browser
        for cmd in (["wslview", url], ["explorer.exe", url]):
            if shutil.which(cmd[0]):
                try:
                    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return
                except OSError:
                    pass
    try:
        webbrowser.open(url)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="FoamGUI - a browser GUI for OpenFOAM.")
    ap.add_argument("case", nargs="?", help="case directory to open (default: last one used)")
    ap.add_argument("--port", type=int, default=8642, help="port to listen on (default 8642)")
    ap.add_argument("--host", default="127.0.0.1",
                    help="address to listen on (default 127.0.0.1 = this machine only)")
    ap.add_argument("--bashrc", help="path to your OpenFOAM etc/bashrc if it is not found automatically")
    ap.add_argument("--no-browser", action="store_true", help="do not open a browser window")
    ap.add_argument("--version", action="version", version="FoamGUI " + VERSION)
    args = ap.parse_args()

    if not shutil.which("bash"):
        sys.exit("FoamGUI needs bash (OpenFOAM does too). On Windows, run it inside WSL.")

    case = None
    if args.case:
        case = os.path.abspath(os.path.expanduser(args.case))
        if not is_case(case):
            sys.exit("%s is not an OpenFOAM case (no system/controlDict)." % case)

    print("FoamGUI %s - looking for OpenFOAM..." % VERSION, flush=True)
    installs = detect_installs(args.bashrc)
    for inst in installs:
        print("  found " + inst["label"])
    if not installs:
        print("  none found. You can point FoamGUI at your etc/bashrc in the browser,\n"
              "  or restart with:  python3 foamgui.py --bashrc /path/to/OpenFOAM/etc/bashrc")

    app = App(installs, case, secrets.token_urlsafe(24))
    Handler.app = app
    Handler.allowed_hosts = {"localhost", "127.0.0.1", "::1"}
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        Handler.allowed_hosts = {"*"}

    server = None
    for port in [args.port] + list(range(args.port + 1, args.port + 20)) + [0]:
        try:
            server = ThreadingHTTPServer((args.host, port), Handler)
            break
        except OSError:
            continue
    if server is None:
        sys.exit("Could not open a port to listen on.")
    server.daemon_threads = True
    port = server.server_address[1]
    shown = "localhost" if args.host in ("127.0.0.1", "0.0.0.0") else args.host
    url = "http://%s:%d/?t=%s" % (shown, port, app.token)

    print("\nFoamGUI is running. Open this link in your browser:\n\n    %s\n" % url)
    remote = os.environ.get("SSH_CONNECTION") and not os.environ.get("DISPLAY")
    if remote:
        print("You seem to be on a remote machine. On your own computer run\n"
              "    ssh -L %d:localhost:%d %s@%s\n"
              "and then open the link above there.\n"
              % (port, port, os.environ.get("USER", "user"), socket.gethostname()))
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: listening on %s. Anyone who has the link can run commands "
              "as you.\n" % args.host)
    print("Press Ctrl+C here to quit.", flush=True)
    if not args.no_browser and not remote:
        threading.Timer(0.4, open_browser, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
        if app.job:
            app.job.stop()
        server.server_close()


# --------------------------------------------------------------------------
# The web page (kept in this file so the whole GUI is one download)
# --------------------------------------------------------------------------

PAGE = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FoamGUI</title>
<style>
:root {
  color-scheme: light;
  --bg: #f4f5f7; --panel: #ffffff; --panel2: #f9fafb; --border: #dcdfe4;
  --text: #191919; --muted: #666666; --accent: #1b64be; --accent-text: #ffffff;
  --hover: #eceff3; --sel: #dbe9fb; --danger: #c0392b; --ok: #1a7f37; --warn: #9a6700;
  --logbg: #fbfbfc;
  --s1: #257de0; --s2: #f47230; --s3: #00b894; --s4: #f2a600;
  --s5: #ee7fac; --s6: #008a17; --s7: #6a4ce2; --s8: #ec4647;
}
@media (prefers-color-scheme: dark) {
  :root {
    color-scheme: dark;
    --bg: #111214; --panel: #191919; --panel2: #1f2023; --border: #33353a;
    --text: #efefef; --muted: #9c9c9c; --accent: #338ced; --accent-text: #0b0d10;
    --hover: #26282c; --sel: #1d3654; --danger: #eb6263; --ok: #3fb950; --warn: #d29922;
    --logbg: #141517;
    --s1: #338ced; --s2: #e76624; --s3: #00a888; --s4: #d28e05;
    --s5: #e24d8b; --s6: #0aac23; --s7: #9887ef; --s8: #eb6263;
  }
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
html, body { height: 100%; margin: 0; }
body { font: 14px/1.4 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  background: var(--bg); color: var(--text); display: flex; flex-direction: column; }
button, input, select, textarea { font: inherit; color: inherit; }
button { background: var(--panel); border: 1px solid var(--border); border-radius: 6px;
  padding: 5px 11px; cursor: pointer; white-space: nowrap; }
button:hover:not(:disabled) { background: var(--hover); }
button:disabled { opacity: .45; cursor: default; }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-text); font-weight: 600; }
button.primary:hover:not(:disabled) { background: var(--accent); filter: brightness(1.1); }
button.danger { color: var(--danger); border-color: var(--danger); }
input[type=text], select { background: var(--panel); border: 1px solid var(--border);
  border-radius: 6px; padding: 5px 8px; min-width: 0; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
code, pre, textarea, .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace; }

header { display: flex; align-items: center; gap: 10px; padding: 8px 12px; flex-wrap: wrap;
  background: var(--panel); border-bottom: 1px solid var(--border); }
header h1 { font-size: 16px; margin: 0 6px 0 0; letter-spacing: .2px; }
header h1 span { color: var(--accent); }
#casePath { color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  flex: 1 1 160px; min-width: 0; direction: rtl; text-align: left; }
#install { max-width: 340px; flex: 0 1 auto; }

main { flex: 1; min-height: 0; display: grid; gap: 8px; padding: 8px;
  grid-template-columns: 230px minmax(0, 1fr) minmax(0, 1fr); }
.panel { background: var(--panel); border: 1px solid var(--border); border-radius: 8px;
  display: flex; flex-direction: column; min-height: 0; min-width: 0; overflow: hidden; }
.panel > h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .6px; color: var(--muted);
  margin: 0; padding: 8px 10px; border-bottom: 1px solid var(--border); display: flex;
  align-items: center; gap: 8px; min-height: 38px; }
.panel > h2 .grow { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.panel > h2 button { padding: 2px 8px; font-size: 12px; text-transform: none; letter-spacing: 0; }

#tree { overflow: auto; padding: 4px 0; flex: 1; }
.node { padding: 2px 8px; cursor: pointer; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; user-select: none; }
.node:hover { background: var(--hover); }
.node.sel { background: var(--sel); }
.node .tw { display: inline-block; width: 14px; color: var(--muted); }
.node.dir { font-weight: 600; }
.kids { margin-left: 14px; }

#editorName { text-transform: none; letter-spacing: 0; color: var(--text); font-size: 13px; }
#ed { flex: 1; border: 0; resize: none; padding: 10px; background: var(--panel); outline: none;
  font-size: 13px; line-height: 1.45; tab-size: 4; white-space: pre; overflow: auto; min-height: 0; }
.placeholder { color: var(--muted); padding: 24px; text-align: center; margin: auto; max-width: 420px; }

#runBody { display: flex; flex-direction: column; min-height: 0; flex: 1; }
.section { padding: 8px 10px; border-bottom: 1px solid var(--border); }
.row { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
.row + .row { margin-top: 8px; }
#cmd { flex: 1; }
.fields { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)) auto; gap: 6px; align-items: end; }
.fields label { font-size: 11px; color: var(--muted); display: flex; flex-direction: column; gap: 2px; }
.fields input { width: 100%; }
#status { font-size: 12px; padding: 2px 9px; border-radius: 999px; border: 1px solid var(--border);
  color: var(--muted); text-transform: none; letter-spacing: 0; white-space: nowrap; }
#status.run { color: var(--accent); border-color: var(--accent); }
#status.ok { color: var(--ok); border-color: var(--ok); }
#status.bad { color: var(--danger); border-color: var(--danger); }
.tabs { display: flex; gap: 2px; padding: 6px 10px 0; border-bottom: 1px solid var(--border); }
.tabs button { border: 0; border-bottom: 2px solid transparent; border-radius: 0; background: none;
  padding: 5px 10px; color: var(--muted); }
.tabs button.on { color: var(--text); border-bottom-color: var(--accent); font-weight: 600; }
#log { flex: 1; margin: 0; padding: 8px 10px; overflow: auto; background: var(--logbg);
  font-size: 12px; line-height: 1.4; white-space: pre-wrap; word-break: break-word; min-height: 0; }
#resid { flex: 1; min-height: 0; display: none; flex-direction: column; padding: 8px 10px; }
#legend { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 12px; min-height: 18px; }
#legend i { display: inline-block; width: 14px; height: 3px; border-radius: 2px; vertical-align: middle; margin-right: 5px; }
#chartWrap { flex: 1; min-height: 120px; position: relative; }
#chart { position: absolute; inset: 0; width: 100%; height: 100%; }
#chart text { fill: var(--muted); font-size: 11px; }
#chart .grid { stroke: var(--border); stroke-width: 1; }
#chart .cross { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 3 3; }
#tip { position: absolute; pointer-events: none; background: var(--panel); border: 1px solid var(--border);
  border-radius: 6px; padding: 6px 8px; font-size: 12px; display: none; white-space: nowrap;
  box-shadow: 0 2px 8px rgba(0,0,0,.18); z-index: 2; }
#tip i { display: inline-block; width: 10px; height: 3px; border-radius: 2px; vertical-align: middle; margin-right: 5px; }
#tip td { padding: 0 4px 0 0; } #tip td.v { text-align: right; padding-left: 10px; font-variant-numeric: tabular-nums; }

#toast { position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%); background: var(--panel);
  border: 1px solid var(--border); border-left: 4px solid var(--accent); border-radius: 6px;
  padding: 9px 14px; max-width: min(640px, 90vw); display: none; box-shadow: 0 4px 16px rgba(0,0,0,.25); z-index: 20; }
#toast.err { border-left-color: var(--danger); }

dialog { background: var(--panel); color: var(--text); border: 1px solid var(--border); border-radius: 10px;
  padding: 0; width: min(640px, 94vw); max-height: 86vh; }
dialog::backdrop { background: rgba(0,0,0,.45); }
dialog form, dialog .dlg { display: flex; flex-direction: column; max-height: 86vh; }
dialog h3 { margin: 0; padding: 12px 14px; border-bottom: 1px solid var(--border); font-size: 15px; }
dialog .body { padding: 12px 14px; overflow: auto; display: flex; flex-direction: column; gap: 8px; min-height: 0; }
dialog .foot { padding: 10px 14px; border-top: 1px solid var(--border); display: flex; gap: 8px; justify-content: flex-end; }
dialog label { font-size: 12px; color: var(--muted); display: flex; flex-direction: column; gap: 3px; }
.list { border: 1px solid var(--border); border-radius: 6px; overflow: auto; height: 300px; flex: none; }
.list div { padding: 4px 10px; cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.list div:hover { background: var(--hover); }
.list div.sel { background: var(--sel); }
.list .tag { font-size: 11px; color: var(--ok); border: 1px solid var(--ok); border-radius: 999px; padding: 0 6px; margin-left: 8px; }
.hint { color: var(--muted); font-size: 12px; }

#welcome { margin: auto; max-width: 560px; text-align: center; padding: 24px; }
#welcome h2 { margin: 0 0 6px; } #welcome p { color: var(--muted); }
#welcome .row { justify-content: center; margin-top: 16px; }
#noFoam { text-align: left; background: var(--panel); border: 1px solid var(--warn); border-radius: 8px; padding: 14px; margin-top: 18px; }
#noFoam input { flex: 1; }

@media (max-width: 980px) {
  body { height: auto; min-height: 100%; }
  main { grid-template-columns: 1fr; }
  .panel { min-height: 320px; max-height: 80vh; }
}
</style>
</head>
<body>
<header>
  <h1>Foam<span>GUI</span></h1>
  <select id="install" title="OpenFOAM installation to use"></select>
  <div id="casePath" class="mono"></div>
  <button id="btnOpen">Open case…</button>
  <button id="btnNew">New from tutorial…</button>
</header>

<div id="welcome" hidden>
  <h2>Welcome to FoamGUI</h2>
  <p>Set up, run and monitor OpenFOAM cases from your browser. Everything runs on this
     machine with your own OpenFOAM installation.</p>
  <div class="row" id="welcomeBtns">
    <button class="primary" id="wNew">Start from a tutorial case</button>
    <button id="wOpen">Open an existing case</button>
  </div>
  <div id="noFoam" hidden>
    <b>OpenFOAM was not found automatically.</b>
    <p class="hint">Enter the path to your OpenFOAM folder or its <code>etc/bashrc</code> file
      (for example <code>/opt/openfoam12/etc/bashrc</code>).</p>
    <div class="row"><input type="text" id="bashrcPath" class="mono" placeholder="/path/to/OpenFOAM/etc/bashrc">
      <button class="primary" id="bashrcAdd">Use this</button></div>
  </div>
</div>

<main id="main" hidden>
  <section class="panel">
    <h2><span class="grow">Case files</span><button id="treeRefresh" title="Reload the file list">↻</button></h2>
    <div id="tree"></div>
  </section>

  <section class="panel">
    <h2><span class="grow mono" id="editorName">No file open</span>
      <button id="edReload" disabled>Revert</button>
      <button id="edSave" class="primary" disabled title="Ctrl+S">Save</button></h2>
    <div class="placeholder" id="edEmpty">Pick a file on the left to view or edit it.<br><br>
      <span class="hint">Tip: <b>system/controlDict</b> sets the run time and solver,
      <b>system/blockMeshDict</b> the mesh, and the <b>0</b> folder the boundary conditions.</span></div>
    <textarea id="ed" spellcheck="false" hidden></textarea>
  </section>

  <section class="panel">
    <h2><span class="grow">Run</span><span id="status">idle</span></h2>
    <div id="runBody">
      <div class="section">
        <div class="row" id="actions"></div>
        <div class="row">
          <input type="text" id="cmd" class="mono" placeholder="Any other command, e.g. postProcess -func yPlus">
          <button id="cmdRun">Run</button>
          <button id="stop" class="danger" disabled>Stop</button>
        </div>
        <div class="row">
          <button id="clean" title="Delete results, logs and processor folders">Clean results…</button>
          <button id="paraview" title="Open the case in ParaView">Open in ParaView</button>
        </div>
      </div>
      <div class="section">
        <div class="fields">
          <label>End time<input type="text" id="sEnd" class="mono"></label>
          <label>Time step<input type="text" id="sDt" class="mono"></label>
          <label>Write interval<input type="text" id="sWrite" class="mono"></label>
          <label>Cores<input type="text" id="sNp" class="mono" title="numberOfSubdomains in system/decomposeParDict"></label>
          <button id="sApply" title="Write these values into controlDict / decomposeParDict">Apply</button>
        </div>
      </div>
      <div class="tabs">
        <button id="tabLog" class="on">Log</button>
        <button id="tabRes">Residuals</button>
      </div>
      <pre id="log" class="mono"></pre>
      <div id="resid">
        <div id="legend"></div>
        <div id="chartWrap"><svg id="chart" role="img" aria-label="Initial residuals over time"></svg><div id="tip"></div></div>
      </div>
    </div>
  </section>
</main>

<dialog id="dlgOpen"><div class="dlg">
  <h3>Open a case</h3>
  <div class="body">
    <div class="row"><input type="text" id="brPath" class="mono" style="flex:1"><button id="brGo">Go</button><button id="brUp">Up</button></div>
    <div class="list" id="brList"></div>
    <div class="hint" id="brHint"></div>
  </div>
  <div class="foot"><button id="brCancel">Cancel</button><button class="primary" id="brOpen" disabled>Open this folder</button></div>
</div></dialog>

<dialog id="dlgNew"><div class="dlg">
  <h3>New case from a tutorial</h3>
  <div class="body">
    <input type="text" id="tutFilter" placeholder="Search tutorials, e.g. cavity, pitzDaily, motorBike">
    <div class="list" id="tutList"></div>
    <div class="hint" id="tutHint"></div>
    <label>Create in folder<input type="text" id="tutDest" class="mono"></label>
    <label>Case name<input type="text" id="tutName" class="mono"></label>
  </div>
  <div class="foot"><button id="tutCancel">Cancel</button><button class="primary" id="tutCreate" disabled>Create case</button></div>
</div></dialog>

<dialog id="dlgClean"><div class="dlg">
  <h3>Clean results</h3>
  <div class="body">
    <div>This deletes all time folders except <b>0</b>, <code>processor*</code> folders,
      <code>postProcessing</code> and <code>log.*</code> files in this case. It cannot be undone.</div>
    <label style="flex-direction:row;align-items:center;gap:8px;color:var(--text);font-size:14px">
      <input type="checkbox" id="cleanMesh"> Also delete the mesh (constant/polyMesh)</label>
  </div>
  <div class="foot"><button id="cleanCancel">Cancel</button><button class="danger" id="cleanGo">Delete</button></div>
</div></dialog>

<div id="toast"></div>

<script>
"use strict";
const TOKEN = "__TOKEN__";
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

async function api(name, body) {
  let r;
  try {
    r = await fetch('/api/' + name, {method: 'POST', body: JSON.stringify(body || {}),
      headers: {'Content-Type': 'application/json', 'X-Token': TOKEN}});
  } catch (e) { throw new Error('Lost contact with FoamGUI. Is it still running in the terminal?'); }
  const data = await r.json().catch(() => ({error: 'Bad response from server'}));
  if (!r.ok) throw new Error(data.error || 'Request failed');
  return data;
}
let toastTimer;
function toast(msg, err) {
  const t = $('toast'); t.textContent = msg; t.className = err ? 'err' : ''; t.style.display = 'block';
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.style.display = 'none', err ? 8000 : 3500);
}
const fail = e => toast(e.message || String(e), true);

// ---------------------------------------------------------------- state
let S = {installs: [], active: null, case: null};
let info = null;

async function refreshState(st) {
  S = st || await api('state');
  const sel = $('install');
  sel.innerHTML = S.installs.map(i => `<option value="${i.id}">${esc(i.label)}</option>`).join('')
    || '<option>No OpenFOAM found</option>';
  if (S.active !== null) sel.value = S.active;
  sel.disabled = S.installs.length === 0;
  $('noFoam').hidden = S.installs.length > 0;
  $('btnNew').disabled = $('wNew').disabled = S.installs.length === 0;
  $('casePath').textContent = S.case ? '\u200e' + S.case : '';
  $('casePath').title = S.case || '';
  $('welcome').hidden = !!S.case;
  $('main').hidden = !S.case;
  document.title = S.case ? S.case.split('/').pop() + ' - FoamGUI' : 'FoamGUI';
  if (S.case) { await refreshInfo(); await loadTree(); }
}

async function refreshInfo(data) {
  info = data || await api('case/info');
  const box = $('actions');
  box.innerHTML = '';
  for (const a of info.actions) {
    const b = document.createElement('button');
    b.textContent = a.label; b.title = a.hint + '\n$ ' + a.cmd; b.dataset.action = a.id;
    if (a.primary) b.className = 'primary';
    b.onclick = () => run({action: a.id});
    box.appendChild(b);
  }
  const s = info.settings;
  const set = (id, v) => { const el = $(id); el.value = v || ''; el.disabled = v === null || v === undefined; el.dataset.orig = v || ''; };
  set('sEnd', s.endTime); set('sDt', s.deltaT); set('sWrite', s.writeInterval); set('sNp', s.nprocs);
  setBusy(busy);
}

$('install').onchange = e => api('install/select', {id: +e.target.value}).then(refreshState).catch(fail);
$('bashrcAdd').onclick = () => api('install/add', {bashrc: $('bashrcPath').value}).then(refreshState).catch(fail);

// ---------------------------------------------------------------- file tree
const openDirs = new Set(['']);
async function loadTree() { $('tree').innerHTML = ''; await renderDir('', $('tree')); }
async function renderDir(rel, container) {
  let data;
  try { data = await api('files/list', {path: rel}); } catch (e) { return fail(e); }
  container.innerHTML = '';
  if (!data.entries.length) container.innerHTML = '<div class="node hint">(empty)</div>';
  for (const e of data.entries) {
    const path = rel ? rel + '/' + e.name : e.name;
    const row = document.createElement('div');
    row.className = 'node' + (e.dir ? ' dir' : '') + (path === cur.path ? ' sel' : '');
    row.dataset.path = path; row.title = e.name;
    row.innerHTML = `<span class="tw">${e.dir ? (openDirs.has(path) ? '▾' : '▸') : ''}</span>${esc(e.name)}`;
    container.appendChild(row);
    if (e.dir) {
      const kids = document.createElement('div');
      kids.className = 'kids'; kids.hidden = !openDirs.has(path);
      container.appendChild(kids);
      if (openDirs.has(path)) renderDir(path, kids);
      row.onclick = () => {
        const open = kids.hidden; kids.hidden = !open;
        row.firstChild.textContent = open ? '▾' : '▸';
        if (open) { openDirs.add(path); renderDir(path, kids); } else openDirs.delete(path);
      };
    } else row.onclick = () => openFile(path);
  }
}
$('treeRefresh').onclick = loadTree;

// ---------------------------------------------------------------- editor
const cur = {path: null, saved: ''};
const dirty = () => cur.path !== null && $('ed').value !== cur.saved;
function markDirty() {
  $('edSave').disabled = $('edReload').disabled = !dirty();
  $('editorName').textContent = cur.path ? cur.path + (dirty() ? '  •' : '') : 'No file open';
}
async function openFile(path, force) {
  if (!force && dirty() && !confirm('Discard unsaved changes to ' + cur.path + '?')) return;
  try {
    const d = await api('files/read', {path});
    cur.path = path; cur.saved = d.content;
    $('ed').value = d.content; $('ed').hidden = false; $('edEmpty').hidden = true;
    $('ed').scrollTop = 0;
    document.querySelectorAll('#tree .node.sel').forEach(n => n.classList.remove('sel'));
    document.querySelectorAll('#tree .node').forEach(n => { if (n.dataset.path === path) n.classList.add('sel'); });
    markDirty();
  } catch (e) { fail(e); }
}
function closeFile() {
  cur.path = null; cur.saved = ''; $('ed').value = ''; $('ed').hidden = true; $('edEmpty').hidden = false; markDirty();
}
async function saveFile() {
  if (!dirty()) return true;
  try {
    const content = $('ed').value;
    await api('files/write', {path: cur.path, content});
    cur.saved = content; markDirty(); toast('Saved ' + cur.path);
    if (/^system\/(controlDict|decomposeParDict)$/.test(cur.path)) refreshInfo().catch(fail);
    return true;
  } catch (e) { fail(e); return false; }
}
$('ed').addEventListener('input', markDirty);
$('ed').addEventListener('keydown', e => {
  if (e.key === 'Tab' && !e.ctrlKey && !e.altKey && !e.metaKey) {
    e.preventDefault();
    const t = e.target, s = t.selectionStart;
    t.setRangeText('    ', s, t.selectionEnd, 'end'); markDirty();
  }
});
document.addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); saveFile(); }
});
$('edSave').onclick = saveFile;
$('edReload').onclick = () => { if (confirm('Throw away your changes to ' + cur.path + '?')) openFile(cur.path, true); };
window.addEventListener('beforeunload', e => { if (dirty()) { e.preventDefault(); e.returnValue = ''; } });

// ---------------------------------------------------------------- running
let busy = false;
const J = {id: null, offset: 0};
const R = {gen: -1, rows: [], fields: []};
function setBusy(b) {
  busy = b;
  document.querySelectorAll('#actions button').forEach(x => x.disabled = b);
  $('cmdRun').disabled = $('clean').disabled = $('sApply').disabled = b;
  $('stop').disabled = !b;
}
function setStatus(job) {
  const el = $('status');
  if (!job) { el.textContent = 'idle'; el.className = ''; return; }
  const t = job.elapsed < 60 ? job.elapsed.toFixed(0) + ' s' : (job.elapsed / 60).toFixed(1) + ' min';
  if (job.running) { el.textContent = job.name + ' running · ' + t; el.className = 'run'; }
  else if (job.stopped) { el.textContent = job.name + ' stopped'; el.className = 'bad'; }
  else if (job.rc === 0) { el.textContent = job.name + ' finished · ' + t; el.className = 'ok'; }
  else { el.textContent = job.name + ' failed (exit ' + job.rc + ')'; el.className = 'bad'; }
}
async function run(body) {
  if (busy) return;
  if (dirty() && !(await saveFile())) return;
  try {
    setBusy(true);
    await api('run', body);
    showTab('log');
    poll();
  } catch (e) { setBusy(false); fail(e); }
}
$('cmdRun').onclick = () => run({command: $('cmd').value});
$('cmd').addEventListener('keydown', e => { if (e.key === 'Enter') run({command: $('cmd').value}); });
$('stop').onclick = () => api('stop').catch(fail);

function appendLog(text, replace) {
  const log = $('log');
  const stick = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
  if (replace) log.textContent = '';
  if (text) log.appendChild(document.createTextNode(text));
  while (log.childNodes.length > 150) log.removeChild(log.firstChild);
  if (stick || replace) log.scrollTop = log.scrollHeight;
}
let pollTimer, polling = false;
async function poll() {
  clearTimeout(pollTimer);
  if (polling) return;
  polling = true;
  let next = 3000;
  try {
    const d = await api('job', {id: J.id, offset: J.offset, gen: R.gen, rows: Math.max(0, R.rows.length - 1)});
    if (d.job && d.job.case === S.case) {
      const wasBusy = busy;
      if (d.reset) { appendLog('$ ' + d.job.cmd + '\n', true); R.rows = []; R.fields = []; R.gen = -1; }
      if (d.skipped) appendLog('\n[... earlier output skipped, see ' + d.job.log + ' ...]\n');
      appendLog(d.out);
      J.id = d.job.id; J.offset = d.offset;
      if (d.res.gen !== R.gen || d.res.from < R.rows.length) R.rows.length = d.res.from;
      R.gen = d.res.gen; R.fields = d.res.fields;
      const before = R.rows.length;
      for (const r of d.res.rows) R.rows.push(r);
      if (d.res.rows.length || before !== R.rows.length) drawChart();
      setStatus(d.job);
      if (d.job.running) { next = 600; if (!busy) setBusy(true); }
      else if (wasBusy || d.reset) {
        setBusy(false);
        if (wasBusy) {
          appendLog('\n[' + (d.job.stopped ? 'stopped' : d.job.rc === 0 ? 'finished OK' : 'FAILED, exit code ' + d.job.rc)
            + ' after ' + d.job.elapsed + ' s — full log in ' + d.job.log + ']\n');
          loadTree(); refreshInfo().catch(() => {});
        }
      }
    }
  } catch (e) { $('status').textContent = 'disconnected'; $('status').className = 'bad'; next = 4000; }
  polling = false;
  pollTimer = setTimeout(poll, next);
}

function showTab(which) {
  $('tabLog').classList.toggle('on', which === 'log');
  $('tabRes').classList.toggle('on', which === 'res');
  $('log').style.display = which === 'log' ? '' : 'none';
  $('resid').style.display = which === 'res' ? 'flex' : 'none';
  if (which === 'res') drawChart();
}
$('tabLog').onclick = () => showTab('log');
$('tabRes').onclick = () => showTab('res');

$('sApply').onclick = () => {
  const values = {};
  for (const [id, key] of [['sEnd', 'endTime'], ['sDt', 'deltaT'], ['sWrite', 'writeInterval'], ['sNp', 'nprocs']]) {
    const el = $(id);
    if (!el.disabled && el.value.trim() !== el.dataset.orig) values[key] = el.value.trim();
  }
  if (!Object.keys(values).length) return toast('Nothing changed.');
  if (cur.path && /^system\/(controlDict|decomposeParDict)$/.test(cur.path) && dirty())
    return toast('Save or revert ' + cur.path + ' in the editor first.', true);
  api('settings/set', {values}).then(d => {
    refreshInfo(d); toast('Settings written.');
    if (cur.path && /^system\/(controlDict|decomposeParDict)$/.test(cur.path)) openFile(cur.path, true);
  }).catch(fail);
};

$('clean').onclick = () => { $('cleanMesh').checked = false; $('dlgClean').showModal(); };
$('cleanCancel').onclick = () => $('dlgClean').close();
$('cleanGo').onclick = () => api('clean', {mesh: $('cleanMesh').checked}).then(d => {
  $('dlgClean').close();
  toast(d.removed.length ? 'Removed: ' + d.removed.join(', ') : 'Nothing to clean.');
  loadTree();
}).catch(fail);
$('paraview').onclick = () => api('paraview').then(d => toast('Starting ParaView with ' + d.file + '…')).catch(fail);

// ---------------------------------------------------------------- residual chart
const NS = 'http://www.w3.org/2000/svg';
let chartGeom = null;
function fmt(v) { return v === undefined ? '–' : v.toExponential(2); }
function niceTicks(lo, hi, n) {
  const span = hi - lo, raw = span / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 5, 10].map(m => m * mag).find(s => span / s <= n) || 10 * mag;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-9; v += step) out.push(+v.toPrecision(12));
  return out;
}
function drawChart() {
  const svg = $('chart'), wrap = $('chartWrap');
  if ($('resid').style.display === 'none') return;
  const W = wrap.clientWidth, H = wrap.clientHeight;
  const fields = R.fields.slice(0, 8), rows = R.rows;
  $('legend').innerHTML = fields.map((f, i) => `<span><i style="background:var(--s${i + 1})"></i>${esc(f)}</span>`).join('')
    + (R.fields.length > 8 ? `<span class="hint">+${R.fields.length - 8} more not shown</span>` : '');
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  svg.innerHTML = ''; chartGeom = null; $('tip').style.display = 'none';
  let lo = Infinity, hi = -Infinity;
  for (const r of rows) for (const f of fields) { const v = r[1][f]; if (v > 0) { const l = Math.log10(v); if (l < lo) lo = l; if (l > hi) hi = l; } }
  if (!rows.length || lo === Infinity) {
    const t = document.createElementNS(NS, 'text');
    t.setAttribute('x', W / 2); t.setAttribute('y', H / 2); t.setAttribute('text-anchor', 'middle');
    t.textContent = 'Residuals appear here while a solver runs.';
    svg.appendChild(t); return;
  }
  lo = Math.floor(lo); hi = Math.ceil(hi); if (hi === lo) hi = lo + 1;
  const m = {l: 46, r: 12, t: 8, b: 34};
  let t0 = rows[0][0], t1 = rows[rows.length - 1][0]; if (t1 <= t0) t1 = t0 + 1;
  const X = t => m.l + (t - t0) / (t1 - t0) * (W - m.l - m.r);
  const Y = v => m.t + (hi - Math.log10(v)) / (hi - lo) * (H - m.t - m.b);
  const add = (tag, attrs, text) => { const el = document.createElementNS(NS, tag);
    for (const k in attrs) el.setAttribute(k, attrs[k]); if (text !== undefined) el.textContent = text; svg.appendChild(el); return el; };
  const dstep = Math.ceil((hi - lo) / 8);
  for (let d = hi; d >= lo; d -= dstep) {
    const y = m.t + (hi - d) / (hi - lo) * (H - m.t - m.b);
    add('line', {class: 'grid', x1: m.l, x2: W - m.r, y1: y, y2: y});
    add('text', {x: m.l - 6, y: y + 4, 'text-anchor': 'end'}, d === 0 ? '1' : '1e' + d);
  }
  for (const t of niceTicks(t0, t1, Math.max(2, Math.floor(W / 90)))) {
    add('text', {x: X(t), y: H - m.b + 15, 'text-anchor': 'middle'}, String(t));
  }
  add('text', {x: (m.l + W - m.r) / 2, y: H - 3, 'text-anchor': 'middle'}, 'Time');
  const stride = Math.ceil(rows.length / 1500);
  fields.forEach((f, i) => {
    let pts = '';
    for (let k = 0; k < rows.length; k += stride) {
      const v = rows[k][1][f];
      if (v > 0) pts += X(rows[k][0]).toFixed(1) + ',' + Y(v).toFixed(1) + ' ';
    }
    add('polyline', {points: pts, fill: 'none', stroke: `var(--s${i + 1})`, 'stroke-width': 2,
      'stroke-linejoin': 'round', 'stroke-linecap': 'round'});
  });
  const cross = add('line', {class: 'cross', y1: m.t, y2: H - m.b, x1: 0, x2: 0, visibility: 'hidden'});
  chartGeom = {m, W, H, t0, t1, X, cross, fields};
}
$('chartWrap').addEventListener('mousemove', e => {
  const g = chartGeom, tip = $('tip');
  if (!g || !R.rows.length) return;
  const box = $('chartWrap').getBoundingClientRect();
  const px = e.clientX - box.left;
  const t = g.t0 + (px - g.m.l) / (g.W - g.m.l - g.m.r) * (g.t1 - g.t0);
  let a = 0, b = R.rows.length - 1;
  while (b - a > 1) { const mid = (a + b) >> 1; if (R.rows[mid][0] < t) a = mid; else b = mid; }
  const row = R.rows[Math.abs(R.rows[a][0] - t) <= Math.abs(R.rows[b][0] - t) ? a : b];
  const x = g.X(row[0]);
  g.cross.setAttribute('x1', x); g.cross.setAttribute('x2', x); g.cross.setAttribute('visibility', 'visible');
  tip.innerHTML = `<b>Time ${row[0]}</b><table>` + g.fields.map((f, i) =>
    `<tr><td><i style="background:var(--s${i + 1})"></i>${esc(f)}</td><td class="v">${fmt(row[1][f])}</td></tr>`).join('') + '</table>';
  tip.style.display = 'block';
  const tw = tip.offsetWidth;
  tip.style.left = (x + 12 + tw > g.W ? x - 12 - tw : x + 12) + 'px';
  tip.style.top = Math.max(0, Math.min(e.clientY - box.top - 20, g.H - tip.offsetHeight)) + 'px';
});
$('chartWrap').addEventListener('mouseleave', () => {
  $('tip').style.display = 'none'; if (chartGeom) chartGeom.cross.setAttribute('visibility', 'hidden');
});
window.addEventListener('resize', drawChart);

// ---------------------------------------------------------------- open-case dialog
let brCur = null;
async function browse(path) {
  try {
    const d = await api('browse', {path});
    brCur = d; $('brPath').value = d.path;
    $('brList').innerHTML = d.dirs.map(x => `<div data-name="${esc(x.name)}">📁 ${esc(x.name)}${x.case ? '<span class="tag">case</span>' : ''}</div>`).join('')
      || '<div class="hint">No sub-folders here.</div>';
    $('brOpen').disabled = !d.isCase;
    $('brHint').textContent = d.isCase ? 'This folder is an OpenFOAM case.' :
      'Navigate to a case folder (one that contains system/controlDict).';
    $('brList').scrollTop = 0;
  } catch (e) { fail(e); }
}
$('brList').onclick = e => { const n = e.target.closest('[data-name]'); if (n) browse(brCur.path.replace(/\/$/, '') + '/' + n.dataset.name); };
$('brUp').onclick = () => browse(brCur.parent);
$('brGo').onclick = () => browse($('brPath').value);
$('brPath').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); browse($('brPath').value); } });
$('brCancel').onclick = () => $('dlgOpen').close();
function switchedCase(st) { closeFile(); openDirs.clear(); openDirs.add(''); $('log').textContent = ''; R.rows = []; R.fields = []; setStatus(null); return refreshState(st); }
$('brOpen').onclick = () => {
  if (dirty() && !confirm('Discard unsaved changes to ' + cur.path + '?')) return;
  api('case/open', {path: brCur.path}).then(st => { $('dlgOpen').close(); return switchedCase(st); }).catch(fail);
};
function showOpen() { $('dlgOpen').showModal(); browse(S.case ? S.case.replace(/\/[^/]*$/, '') || '/' : S.home); }
$('btnOpen').onclick = $('wOpen').onclick = showOpen;

// ---------------------------------------------------------------- tutorial dialog
let tuts = [], tutSel = null;
function drawTuts() {
  const words = $('tutFilter').value.toLowerCase().split(/\s+/).filter(Boolean);
  const hits = tuts.filter(t => words.every(w => t.toLowerCase().includes(w)));
  $('tutList').innerHTML = hits.slice(0, 400).map(t => `<div data-rel="${esc(t)}"${t === tutSel ? ' class="sel"' : ''}>${esc(t)}</div>`).join('')
    || '<div class="hint">No tutorials match.</div>';
  $('tutHint').textContent = hits.length + ' of ' + tuts.length + ' tutorial cases' + (hits.length > 400 ? ' (showing the first 400 — type to narrow down)' : '');
}
$('tutFilter').addEventListener('input', drawTuts);
$('tutList').onclick = e => {
  const n = e.target.closest('[data-rel]'); if (!n) return;
  tutSel = n.dataset.rel; $('tutName').value = tutSel.split('/').pop(); $('tutCreate').disabled = false; drawTuts();
};
$('tutCancel').onclick = () => $('dlgNew').close();
$('tutCreate').onclick = () => {
  if (dirty() && !confirm('Discard unsaved changes to ' + cur.path + '?')) return;
  api('tutorials/clone', {rel: tutSel, dest: $('tutDest').value, name: $('tutName').value})
    .then(st => { $('dlgNew').close(); toast('Case created in ' + st.case); return switchedCase(st); }).catch(fail);
};
async function showNew() {
  try {
    const d = await api('tutorials');
    if (!d.root) return toast('This OpenFOAM installation has no tutorials folder. Install the tutorials/examples package, or open an existing case.', true);
    tuts = d.items; tutSel = null; $('tutCreate').disabled = true; $('tutFilter').value = ''; $('tutName').value = '';
    $('tutDest').value = S.defaultDest; drawTuts(); $('dlgNew').showModal(); $('tutFilter').focus();
  } catch (e) { fail(e); }
}
$('btnNew').onclick = $('wNew').onclick = showNew;

refreshState().then(poll).catch(fail);
</script>
</body>
</html>
'''

if __name__ == "__main__":
    main()
