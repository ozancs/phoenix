"""Offline trajectory analysis for the simulations. Not used by the Klipper module.

These functions consume scheduled trajectories, never motor measurements.
"""
import math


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
