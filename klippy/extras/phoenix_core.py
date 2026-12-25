"""Phoenix persistence and recovery planning; no Klipper dependencies.

Copyright (C) 2026 Phoenix for Klipper contributors
SPDX-License-Identifier: GPL-3.0-or-later
"""
import copy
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
GENERATION_ONLY = ("file", "config_hash", "motion_config", "objects", "checkpoints")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def file_identity(path, root):
    path, root = Path(path).resolve(), Path(root).resolve()
    relative = path.relative_to(root)
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return {"relative_path": relative.as_posix(), "size": path.stat().st_size,
            "sha256": sha.hexdigest()}


def verify_file(identity, root, offset):
    path = (Path(root) / identity["relative_path"]).resolve()
    if file_identity(path, root) != identity:
        raise ValueError("G-code file changed; recovery refused")
    if not isinstance(offset, int) or not 0 <= offset < identity["size"]:
        raise ValueError("Resume offset is outside the file")
    with path.open("rb") as stream:
        if offset:
            stream.seek(offset - 1)
            if stream.read(1) != b"\n":
                raise ValueError("Resume offset is not a complete line boundary")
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


def without_tracks(point):
    """Only the newest checkpoint needs its raw motion queue. Never edits the point."""
    evidence = point.get("motion_evidence") or {}
    if "tracks" not in evidence:
        return point
    evidence = {key: value for key, value in evidence.items() if key != "tracks"}
    return dict(point, motion_evidence=dict(evidence, tracks_pruned=True))


class Journal:
    """Two checksummed generations, each continued by a log of small records.

    journal-N.json   the whole job, replaced atomically, the slots in turn
    points-N.log     one sealed line per later checkpoint, appended and synced
    mesh-<id>.json   a bed mesh, written once and referred to by its id

    A line repeats every small entry of the job, so a lost line costs one
    checkpoint and nothing else. A power cut can tear only the last line.
    Recovery motion has a separate durable fence.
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
        return dict(job, checkpoints=[without_tracks(p) for p in kept[:-1]] + kept[-1:], **newest["state"])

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

    def fence_motion(self):
        atomic_write(self.fence, canonical({"reason": "Recovery preparation moved axes"}))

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

    threading.Thread(target=work, name="phoenix-startup-io", daemon=True).start()
    result, error = completion.wait()
    if error is not None:
        raise error
    return result


MOTION_KEYS = ("rotation_distance", "microsteps", "full_steps_per_rotation", "gear_ratio",
               "step_pin", "dir_pin", "position_min", "position_max")
# Recovery homes X and Y again, so their homing origin must match too. Z is
# never homed during recovery, and Z_OFFSET_APPLY_ENDSTOP rewrites its endstop.
XY_HOME_KEYS = ("position_endstop", "homing_positive_dir", "endstop_pin")


def motion_settings(settings):
    """Config that changes what a recorded machine position means.

    Macros, heaters, fans, sensors and other modules may change between the
    power loss and recovery; kinematics and stepper geometry must not.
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
    job["config_hash"] = measure("config_hash", lambda: digest(settings))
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


def recovery_plan(latest, selected, clearance, park, limits, max_z=None):
    """Current position ALWAYS comes from latest, never the selected older point.

    All positions are machine/toolhead coordinates, not G-code coordinates.
    Lift above both endpoints and the tallest point printed so far (max_z, for
    sequential prints), traverse at clearance, then descend separately. Near
    the Z limit the clearance shrinks, never below MIN_CLEARANCE.
    """
    validate_snapshot(latest)
    validate_snapshot(selected)
    if not math.isfinite(clearance) or clearance <= 0:
        raise ValueError("Clearance must be positive")
    current = latest["machine_position"][:3]
    target = selected["machine_position"][:3]
    top = max(current[2], target[2])
    if max_z is not None:
        if not math.isfinite(max_z):
            raise ValueError("Invalid recorded print height")
        top = max(top, max_z)
    room = limits[1][2] - top
    effective = min(clearance, room)
    if effective < min(clearance, MIN_CLEARANCE):
        raise ValueError("lift exceeds Z travel limits: only %.2f mm above the print" % max(room, 0.))
    safe_z = top + effective
    points = {"assumed": current, "lift": [current[0], current[1], safe_z],
              "park": [park[0], park[1], safe_z],
              "above_target": [target[0], target[1], safe_z], "target": target}
    for label, point in points.items():
        for axis, value in enumerate(point):
            if not math.isfinite(value) or not limits[0][axis] <= value <= limits[1][axis]:
                raise ValueError("%s exceeds %s travel limits" % (label, "XYZ"[axis]))
    points["clearance"] = effective
    points["clearance_reduced"] = effective < clearance
    return points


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


# Analysis is deliberately separate from motion authorization. These functions
# consume scheduled trajectories, never motor measurements.
def phase_position(phase, print_time):
    """Evaluate one constant-acceleration trapq phase (XYZ or nominal E)."""
    values = [phase[k] for k in ("time", "duration", "velocity", "acceleration")]
    values += list(phase["start"]) + list(phase["direction"]) + [print_time]
    if not all(math.isfinite(v) for v in values) or phase["duration"] < 0:
        raise ValueError("Invalid trajectory phase")
    if len(phase["start"]) != len(phase["direction"]) or not phase["start"]:
        raise ValueError("Invalid trajectory dimensions")
    t = max(0., min(phase["duration"], print_time - phase["time"]))
    distance = phase["velocity"] * t + .5 * phase["acceleration"] * t * t
    return [p + r * distance for p, r in zip(phase["start"], phase["direction"])]


def trajectory_envelope(phases, window, clock_error=0., mechanical_bounds=None):
    """Union every intersecting phase, including internal velocity-zero extrema.

    Uncovered times are unknown, not extrapolated. mechanical_bounds=None means
    there is NO physical bound, even when the planned envelope is very narrow.
    All times belong to one uninterrupted MCU print-time epoch.
    """
    if (len(window) != 2 or not all(math.isfinite(v) for v in window)
            or window[0] > window[1] or not math.isfinite(clock_error) or clock_error < 0):
        raise ValueError("Invalid interruption window")
    lo, hi = window[0] - clock_error, window[1] + clock_error
    points, covered, candidates = [], [], []
    for phase in sorted(phases, key=lambda p: p["time"]):
        phase_position(phase, phase["time"])  # Validate even nonintersecting input.
        a, b = max(lo, phase["time"]), min(hi, phase["time"] + phase["duration"])
        if a > b:
            continue
        times = [a, b]
        if phase["acceleration"]:
            turning = phase["time"] - phase["velocity"] / phase["acceleration"]
            if a < turning < b:
                times.append(turning)
        points.extend(phase_position(phase, t) for t in times)
        covered.append((a, b))
        if phase.get("segment") is not None:
            candidates.append(phase["segment"])
    cursor = lo
    complete = bool(covered)
    for a, b in covered:
        if a > cursor + 1e-9:
            complete = False
        cursor = max(cursor, b)
    complete = complete and cursor >= hi - 1e-9
    if not points:
        return {"complete": False, "planned_bounds": None, "physical_bounds": None,
                "estimate": None, "candidates": [], "window": [lo, hi]}
    dim = len(points[0])
    if any(len(p) != dim for p in points):
        raise ValueError("Mixed trajectory dimensions")
    bounds = [[min(p[i] for p in points), max(p[i] for p in points)] for i in range(dim)]
    physical = None
    if mechanical_bounds is not None:
        if (len(mechanical_bounds) != dim or any(not math.isfinite(v) or v < 0 for v in mechanical_bounds)):
            raise ValueError("Invalid mechanical error bounds")
        if complete:
            physical = [[a - e, b + e] for (a, b), e in zip(bounds, mechanical_bounds)]
    return {"complete": complete, "planned_bounds": bounds if complete else None,
            "physical_bounds": physical, "estimate": [(a+b)/2 for a, b in bounds] if complete else None,
            "candidates": sorted(set(candidates)), "window": [lo, hi]}


def match_segments(segments, bounds, offset_range=None, time_window=None, kind=None,
                   direction=None, layer=None, sequence_range=None):
    """Keep ALL possible intersections of a line segment with a position box.

    Supplied constraints must be evidence-backed; no nearest-point tie breaking.
    Repeated visits, pure E retracts and Z hops remain distinct sequence IDs.
    Coordinate frame must match the evidence (no implicit mesh/offset conversion).
    """
    if not bounds or any(len(b) != 2 or not all(math.isfinite(v) for v in b) or b[0] > b[1] for b in bounds):
        raise ValueError("Invalid position bounds")
    matches = []
    for s in segments:
        if s.get("state_supported") is False:
            continue
        if offset_range and not (s["offset"] <= offset_range[1] and s["end_offset"] >= offset_range[0]):
            continue
        if sequence_range and not sequence_range[0] <= s["id"] <= sequence_range[1]:
            continue
        if kind and s["kind"] != kind or layer is not None and s.get("layer") != layer:
            continue
        if time_window and "time" in s and (s["time"] > time_window[1] or s["end_time"] < time_window[0]):
            continue
        delta = [b-a for a, b in zip(s["start"], s["end"])]
        if direction and sum(a*b for a, b in zip(delta, direction)) < 0:
            continue
        a, b = 0., 1.
        for i, (low, high) in enumerate(bounds):
            if not delta[i]:
                if not low <= s["start"][i] <= high:
                    a, b = 1., 0.
                    break
            else:
                u, v = (low-s["start"][i])/delta[i], (high-s["start"][i])/delta[i]
                a, b = max(a, min(u, v)), min(b, max(u, v))
        if a <= b:
            matches.append({"id": s["id"], "offset": s["offset"], "end_offset": s["end_offset"],
                            "fraction": [a, b], "kind": s["kind"], "layer": s.get("layer"),
                            "previous": s["id"]-1, "next": s["id"]+1})
    return matches


def assess_evidence(evidence):
    """Evidence classes, not probabilities. High confidence never auto-starts."""
    unsafe = [key for key in ("file_changed", "config_changed", "storage_failed", "no_valid_checkpoint",
                              "axes_moved", "z_dropped", "collision", "epoch_mismatch", "state_unsupported")
              if evidence.get(key)]
    missing = [key for key in ("timing_complete", "stop_window_known", "physical_verified",
                               "extrusion_verified", "state_verified", "unique_segment", "within_tolerance")
               if evidence.get(key) is not True]
    level = "unsafe" if unsafe else "uncertain" if missing else "high"
    return {"class": level, "reasons": unsafe or missing, "automatic_resume": False,
            "action": "recovery_unavailable" if unsafe else "manual_verification" if missing else "confirm_resume"}


def infer_homing_origin(after, step_delta, step_distance, kinematics="cartesian"):
    """Research-only inverse displacement, never sent to SET_KINEMATIC_POSITION.

    step_delta is before_count - after_count within ONE continuous counter epoch.
    Counts are commanded steps; no guarantee that the motor executed them.
    """
    if kinematics not in ("cartesian", "corexy"):
        raise ValueError("Unsupported inverse kinematics")
    if any(len(v) != 3 for v in (after, step_delta, step_distance)):
        raise ValueError("Expected three motor axes")
    if not all(math.isfinite(v) for arr in (after, step_delta, step_distance) for v in arr):
        raise ValueError("Invalid homing observation")
    if any(d <= 0 for d in step_distance):
        raise ValueError("Invalid step distance")
    a, b, z = [d*s for d, s in zip(step_delta, step_distance)]
    delta = [(a+b)/2, (a-b)/2, z] if kinematics == "corexy" else [a, b, z]
    return [p+d for p, d in zip(after, delta)]


def capture_motion_evidence(printer, eventtime, limit=32):
    """Bounded read-only Klipper adapter. Never flushes lookahead or commands motion.

    Private extraction API is feature-detected. Its output has no exact SD-line
    attribution; a sampled offset is a command boundary, not an executed boundary.
    """
    result = {"schema": 1, "kind": "scheduled_not_measured", "host_monotonic": eventtime,
              "stop_time_known": False, "offset_mapping": "checkpoint_boundary_only"}
    try:
        report = printer.lookup_object("motion_report", None)
        mcu = printer.lookup_object("mcu", None)
        if report is None or mcu is None:
            result["unavailable"] = "motion_report or MCU unavailable"
            return result
        now = mcu.estimated_print_time(eventtime)
        result["estimated_print_time"] = now
        result["clock_error_bound"] = None  # clocksync regression is not a certified bound.
        import chelper
        ffi, lib = chelper.get_ffi()
        tracks = {}
        for name in ("toolhead", "extruder"):
            dump = report.dtrapqs.get(name)
            if dump is None:
                continue
            data = ffi.new("struct pull_move[%d]" % limit)
            count = lib.trapq_extract_old(dump.trapq, data, limit, max(0., now-5.), now+5.)
            records = []
            for i in range(count-1, -1, -1):
                m = data[i]
                phase = {"time": m.print_time, "duration": m.move_t,
                         "velocity": m.start_v, "acceleration": m.accel,
                         "start": [m.start_x, m.start_y, m.start_z],
                         "direction": [m.x_r, m.y_r, m.z_r]}
                # The journal refuses NaN and Infinity; drop the evidence, not the checkpoint.
                if not math.isfinite(phase["time"] + phase["duration"] + phase["velocity"]
                                     + phase["acceleration"] + sum(phase["start"] + phase["direction"])):
                    raise ValueError("trajectory contains invalid numbers")
                records.append(phase)
            tracks[name] = {"phases": records, "possibly_truncated": count == limit}
        result["tracks"] = tracks
    except Exception as exc:
        result = {"schema": 1, "kind": "scheduled_not_measured", "stop_time_known": False,
                  "unavailable": type(exc).__name__ + ": " + str(exc)}
    return result
