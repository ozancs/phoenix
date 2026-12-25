"""Phoenix persistence and recovery planning; no Klipper dependencies.

Copyright (C) 2026 Phoenix for Klipper contributors
SPDX-License-Identifier: GPL-3.0-or-later
"""
import copy
import functools
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import threading
import time

# Schema 1 (0.4.x) rewrites the whole job each time. Schema 2 continues it in a
# log that 0.4.x would overlook, so older versions must refuse the file.
SCHEMA = 2
READABLE_SCHEMAS = (1, 2)
# Records in a log before the job is written again as a whole.
LOG_LIMIT = 240
# Job entries that log lines leave out: fixed for the whole job, or large.
GENERATION_ONLY = ("file", "motion_config", "objects", "checkpoints")
# Seconds after its last change in which the hash of a file is not remembered.
JUST_WRITTEN = 2.


class HardStop(ValueError):
    """A reason why this print cannot be continued. Interfaces translate the code."""
    def __init__(self, code, text):
        super().__init__(text)
        self.code, self.text = code, text


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _read_sha256(path):
    sha = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


@functools.lru_cache(maxsize=4)
def _file_sha256(path, size, mtime_ns, inode):
    """The last three only tell versions of a file apart. An unchanged one is read once:
    the nozzle must not rest on the part while a large file is hashed again."""
    return _read_sha256(path)


def _sha256_of(path, info):
    # A file written a moment ago can change again without a new time on it.
    if abs(time.time_ns() - info.st_mtime_ns) < JUST_WRITTEN * 10**9:
        return _read_sha256(path)
    return _file_sha256(str(path), info.st_size, info.st_mtime_ns, info.st_ino)


def file_identity(path, root):
    path, root = Path(path).resolve(), Path(root).resolve()
    info = path.stat()
    return {"relative_path": path.relative_to(root).as_posix(), "size": info.st_size,
            "sha256": _sha256_of(path, info)}


def verify_file(identity, root, offset):
    """Path of the recorded file; a HardStop when printing cannot go on in it."""
    name = identity["relative_path"]
    path = (Path(root) / name).resolve()
    if not path.is_file():
        raise HardStop("file_missing", "%s is no longer on the printer." % name)
    if path.stat().st_size != identity["size"] or file_identity(path, root) != identity:
        raise HardStop("file_changed", "%s is not the file that was being printed." % name)
    if not isinstance(offset, int) or not 0 <= offset < identity["size"]:
        raise HardStop("record_invalid", "The saved position is outside the file.")
    with path.open("rb") as stream:
        if offset:
            stream.seek(offset - 1)
            if stream.read(1) != b"\n":
                raise HardStop("record_invalid", "The saved position is not at the start of a line.")
    return path


def seal(value):
    """One line of JSON behind its own checksum."""
    data = canonical(value)
    return hashlib.sha256(data).hexdigest().encode("ascii") + b" " + data


def unseal(line):
    checksum, _, data = line.partition(b" ")
    if hashlib.sha256(data).hexdigest().encode("ascii") != checksum:
        raise ValueError("Damaged record")
    return json.loads(data.decode("utf-8"))


def sync_directory(directory):
    """Make a created, renamed or removed file name survive a power cut."""
    if os.name == "posix":
        descriptor = os.open(str(directory), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def atomic_write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(str(temporary), str(path))
    sync_directory(path.parent)


class Journal:
    """Two checksummed generations, each continued by a log of small records.

    journal-N.json   the whole job, replaced atomically, the slots in turn
    points-N.log     one sealed line per later checkpoint, appended and synced
    mesh-<id>.json   a bed mesh, written once and referred to by its id

    A line repeats every small entry of the job, so a lost line costs one
    checkpoint and nothing else. A power cut can tear only the last line.
    The state of a running recovery is part of the job.
    """
    def __init__(self, directory):
        self.directory = Path(directory).expanduser()
        self.sequence = 0
        self.slot = 0
        self.fallback = False
        self.stored_meshes = set()
        self._forget_generation()
        self.load()

    @classmethod
    def replace_damaged(cls, directory):
        """Set unreadable generations aside so that a new print can be recorded."""
        for path in Path(directory).expanduser().glob("journal-?.json"):
            os.replace(str(path), str(path.with_suffix(".damaged")))
        return cls(directory)

    @property
    def fence(self):
        """0.4.x left this file when a recovery was interrupted after its lift."""
        return self.directory / "recovery-in-progress.json"

    def _generation(self, slot):
        return self.directory / ("journal-%d.json" % slot)

    def _log(self, slot):
        return self.directory / ("points-%d.log" % slot)

    def _mesh(self, mesh_id):
        return self.directory / ("mesh-%s.json" % mesh_id)

    def _forget_generation(self):
        # The next write is a whole job: a log may end in a half-written line.
        self.base, self.known_points, self.logged = None, set(), 0

    def load(self):
        self._forget_generation()
        valid, invalid = {}, 0
        for slot in (0, 1):
            path = self._generation(slot)
            if not path.exists():
                continue
            try:
                envelope = json.loads(path.read_text(encoding="utf-8"))
                body = envelope["body"]
                if body["schema"] not in READABLE_SCHEMAS or digest(body) != envelope["sha256"]:
                    raise ValueError("Invalid journal checksum or version")
                if (type(body.get("sequence")) is not int or body["sequence"] < 1
                        or not isinstance(body.get("payload"), dict)):
                    raise ValueError("Invalid journal generation or payload")
                valid[slot] = body
            except (ValueError, KeyError, TypeError):
                invalid += 1
        self.fallback = bool(invalid)
        if not valid:
            if invalid:
                raise ValueError("No valid Phoenix journal; preserve files for diagnosis")
            return None
        self.slot = max(valid, key=lambda slot: valid[slot]["sequence"])
        self.sequence = valid[self.slot]["sequence"]
        return self._load_meshes(self._replay(valid[self.slot]["payload"]))

    def _replay(self, job):
        """Apply the log records written after this generation, from both logs.

        When the newest generation is damaged, the older one plus both logs
        still leads to the newest checkpoint.
        """
        records = []
        for slot in (0, 1):
            path = self._log(slot)
            for line in path.read_bytes().splitlines() if path.exists() else ():
                try:
                    record = unseal(line)
                except ValueError:
                    continue
                if record["state"]["id"] == job.get("id") and record["sequence"] > self.sequence:
                    records.append(record)
        if not records:
            return job
        records.sort(key=lambda record: record["sequence"])
        points = {point["id"]: point for point in job["checkpoints"]}
        for record in records:
            points.update((point["id"], point) for point in record["points"])
        newest = records[-1]
        self.sequence = newest["sequence"]
        kept = [points[key] for key in newest["order"] if key in points]
        return dict(job, checkpoints=kept, **newest["state"])

    def _load_meshes(self, job):
        if "mesh_ids" not in job:
            return job
        job, meshes = dict(job), {}
        for mesh_id in job.pop("mesh_ids"):
            try:
                meshes[mesh_id] = unseal(self._mesh(mesh_id).read_bytes())
            except (OSError, ValueError):
                continue  # Checkpoints that need it report the missing mesh.
        self.stored_meshes = set(meshes)
        return dict(job, meshes=meshes)

    def _store_meshes(self, job):
        """Write meshes not yet on disk. Returns a copy of the job with only their
        ids: the caller goes on changing its own job."""
        if "meshes" not in job:
            return dict(job)
        for mesh_id, record in job["meshes"].items():
            if mesh_id not in self.stored_meshes:
                atomic_write(self._mesh(mesh_id), seal(record))
                self.stored_meshes.add(mesh_id)
        stored = {key: value for key, value in job.items() if key != "meshes"}
        return dict(stored, mesh_ids=sorted(job["meshes"]))

    def save(self, job):
        """Write the whole job as the next generation."""
        self._forget_generation()
        stored = self._store_meshes(job)
        slot, sequence = 1 - self.slot, self.sequence + 1
        body = {"schema": SCHEMA, "sequence": sequence, "payload": stored}
        atomic_write(self._generation(slot), canonical({"body": body, "sha256": digest(body)}))
        self.slot, self.sequence, self.base = slot, sequence, stored
        self.known_points = {point["id"] for point in job["checkpoints"]} if "id" in job else set()

    def record(self, job):
        """Save the newest state of a job: one appended line whenever that is enough."""
        base = self.base
        if (base is None or self.logged >= LOG_LIMIT or "id" not in job
                or job["id"] != base.get("id") or job.get("objects") != base.get("objects")):
            return self.save(job)
        stored = self._store_meshes(job)
        points = [point for point in job["checkpoints"] if point["id"] not in self.known_points]
        line = seal({"sequence": self.sequence + 1, "points": points,
                     "order": [point["id"] for point in job["checkpoints"]],
                     "state": {key: value for key, value in stored.items() if key not in GENERATION_ONLY}})
        try:
            self._append(line)
        except Exception:
            self._forget_generation()
            raise
        self.sequence += 1
        self.logged += 1
        self.known_points = {point["id"] for point in job["checkpoints"]}

    def _append(self, line):
        # The first line replaces what an earlier generation left in this slot;
        # until then those records are ignored by their sequence number.
        path = self._log(self.slot)
        with path.open("ab" if self.logged else "wb") as stream:
            stream.write(line + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        if not self.logged:
            sync_directory(self.directory)

    def terminal(self, phase):
        # Both slots become tombstones: a corrupt newest slot cannot resurrect a job.
        for _ in range(2):
            self.save({"phase": phase, "checkpoints": []})
        for pattern in ("points-?.log", "mesh-*.json"):
            for path in self.directory.glob(pattern):
                path.unlink()
        self.stored_meshes = set()

    def clear_fence(self):
        if self.fence.exists():
            self.fence.unlink()
            sync_directory(self.directory)


class JournalWriter:
    """Coalesce pending samples; never fsync on the motion reactor's timer path."""
    def __init__(self, journal):
        self.journal = journal
        self.error = None  # Why the newest write failed; None once one succeeds.
        self.pending = queue.Queue(maxsize=1)
        self.thread = threading.Thread(target=self._run, name="phoenix-journal", daemon=True)
        self.thread.start()

    def submit(self, job):
        """Queue the job as it is now. Costs the reactor one shallow copy.

        The writer reads checkpoints, meshes and other entries while the print
        goes on: replace an entry to change it, never edit it in place.
        """
        view = {key: copy.copy(value) for key, value in job.items()}
        try:
            self.pending.get_nowait()
            self.pending.task_done()
        except queue.Empty:
            pass
        self.pending.put_nowait(view)

    def _run(self):
        while True:
            job = self.pending.get()
            try:
                self.journal.record(job)
                self.error = None
            except Exception as exc:
                self.error = str(exc)
            finally:
                self.pending.task_done()

    def drain(self):
        """Wait until the writer is idle, whether or not its last write worked."""
        self.pending.join()

    def flush(self):
        self.drain()
        if self.error:
            raise ValueError("Phoenix storage failed: " + self.error)


def run_disk_task(reactor, task):
    """Wait cooperatively; only pure disk/Python work may run in this worker.

    Klipper completion.wait yields its greenlet to the reactor. Event.wait/join
    on the reactor thread would reintroduce the scheduling stall we avoid here.
    """
    completion = reactor.completion()

    def work():
        try:
            outcome = (task(), None)
        except Exception as exc:
            outcome = (None, exc)
        reactor.async_complete(completion, outcome)

    threading.Thread(target=work, name="phoenix-disk", daemon=True).start()
    result, error = completion.wait()
    if error is not None:
        raise error
    return result


MOTION_KEYS = ("rotation_distance", "microsteps", "full_steps_per_rotation", "gear_ratio",
               "step_pin", "dir_pin", "position_min", "position_max")
# Recovery homes X and Y again, so their homing origin matters too. Z is never
# homed during recovery, and Z_OFFSET_APPLY_ENDSTOP rewrites its endstop.
XY_HOME_KEYS = ("position_endstop", "homing_positive_dir", "endstop_pin")


def motion_settings(settings):
    """Config that changes what a recorded machine position means.

    Recovery compares it and warns; macros, heaters, fans, sensors and other
    modules are not part of it.
    """
    result = {"kinematics": (settings.get("printer") or {}).get("kinematics")}
    for section, values in settings.items():
        if section.startswith("stepper_") and isinstance(values, dict):
            keys = MOTION_KEYS + (XY_HOME_KEYS if section[8:9] in ("x", "y") else ())
            kept = {key: values[key] for key in keys if key in values}
            if kept:
                result[section] = kept
    return json.loads(canonical(result).decode("ascii"))


def initialize_recording(writer, journal, path, root, metadata, settings, replace, timings):
    """Disk transaction on a worker, with the sampling producer stopped.

    No printer/reactor/G-code APIs here. Do not publish recording until both
    generations are durable. An older job is invalidated before replacing it.
    """
    def measure(name, operation):
        start = time.monotonic()
        try:
            return operation()
        finally:
            timings[name + "_ms"] = round((time.monotonic()-start)*1000., 3)

    measure("writer_drain", writer.drain)
    writer.error = None
    if replace:
        measure("old_recovery_close", lambda: journal.terminal("replaced"))
    job = dict(metadata)
    job["file"] = measure("file_hash", lambda: file_identity(path, root))
    job["motion_config"] = motion_settings(settings)
    measure("journal_slot_1", lambda: journal.save(job))
    measure("journal_slot_2", lambda: journal.save(job))
    measure("fence_clear", journal.clear_fence)
    return job


def validate_snapshot(snapshot):
    position = snapshot["machine_position"]
    if len(position) != 4 or not all(math.isfinite(v) for v in position):
        raise ValueError("Invalid machine coordinates")
    state = snapshot["gcode_state"]
    for name in ("base_position", "last_position", "homing_position"):
        if len(state[name]) != 4 or not all(math.isfinite(v) for v in state[name]):
            raise ValueError("Unsupported coordinate state")
    for name in ("speed", "speed_factor", "extrude_factor"):
        if not math.isfinite(state[name]) or state[name] <= 0:
            raise ValueError("Invalid feed/extrusion state")


MIN_CLEARANCE = 1.0


def recovery_plan(current, selected, clearance, park, limits, print_top):
    """Waypoints in machine/toolhead coordinates, not G-code coordinates.

    current is where the head is assumed to be, never the selected older point.
    Lift above the head and above the tallest point printed so far (print_top),
    travel there, then descend separately. Near the Z limit the clearance
    shrinks, never below MIN_CLEARANCE. Without a park point the head stays
    where the lift or the homing left it.
    """
    validate_snapshot(selected)
    if not all(math.isfinite(v) for v in list(current) + [print_top]):
        raise ValueError("Invalid recorded position")
    current, target = list(current[:3]), list(selected["machine_position"][:3])
    top = max(target[2], print_top)
    safe_z = max(current[2], min(max(top, current[2]) + clearance, limits[1][2]))
    room = safe_z - top
    if room < min(clearance, MIN_CLEARANCE):
        raise HardStop("no_room", "There is not enough Z travel left to lift the nozzle: only %.2f mm "
                                  "above the print." % max(room, 0.))
    for axis, name in enumerate("XYZ"):
        if not limits[0][axis] <= target[axis] <= limits[1][axis]:
            raise HardStop("out_of_range", "The saved %s position (%.2f) is outside the travel limits "
                                           "of the printer." % (name, target[axis]))
    return {"assumed": current, "lift": current[:2] + [safe_z],
            "park": list(park or current[:2]) + [safe_z],
            "above_target": target[:2] + [safe_z], "target": target,
            "clearance": room, "clearance_reduced": room < clearance}


def demo_plan(current, limits, clearance):
    """Empty-bed demonstration waypoints, bounded by actual machine limits."""
    low, high = [list(edge)[:3] for edge in limits]
    if (len(current) < 3 or len(low) != 3 or len(high) != 3
            or not all(math.isfinite(v) for v in list(current[:3]) + low + high)
            or not math.isfinite(clearance) or clearance <= 0):
        raise ValueError("Invalid printer travel limits")
    span = [hi - lo for lo, hi in zip(low, high)]
    if any(value <= 0 for value in span):
        raise ValueError("Printer travel range is empty")
    if any(not low[i] <= current[i] <= high[i] for i in range(3)):
        raise ValueError("Current position is outside the printer travel limits")
    margin = min(clearance, span[2] * .1)
    origin = [low[0] + span[0] * .6, low[1] + span[1] * .55,
              low[2] + min(max(10., margin * 2), span[2] * .3)]
    initial_z = min(max(current[2], origin[2]) + margin, high[2])
    travel_z = origin[2] + margin
    return {"initial_lift": [current[0], current[1], initial_z],
            "initial_above": [origin[0], origin[1], initial_z], "origin": origin,
            "lift": [origin[0], origin[1], travel_z],
            "park": [low[0] + span[0] * .1, low[1] + span[1] * .1, travel_z],
            "above_origin": [origin[0], origin[1], travel_z]}
