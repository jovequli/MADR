"""Verify archive A and create isolated inputs. Never runs a model or changes source.

Large inputs and executables are referenced via a whitespace-free symlink. This
is a read-only *usage policy*, not an OS-enforced read-only mount. All generated
soil, global, routing and model outputs belong to a brand-new work directory.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys

sys.dont_write_bytecode = True
BUNDLE = Path(__file__).resolve().parents[1]
STATIONS = {"XX": "xixian", "JJJ": "jiangjiaji", "ZK": "zhoukou",
            "WJB": "wangjiaba", "BB": "bengbu"}
PATH_KEYS = {"FORCING1", "SOIL", "VEGLIB", "VEGPARAM", "RESULT_DIR"}
PHYSICAL_PERIOD = {"STARTYEAR": "1980", "STARTMONTH": "1", "STARTDAY": "1",
                   "ENDYEAR": "1990", "ENDMONTH": "12", "ENDDAY": "31",
                   "FORCEYEAR": "1980", "FORCEMONTH": "1", "FORCEDAY": "1",
                   "FORCE_STEPS_PER_DAY": "8", "GRID_DECIMAL": "4"}


class StageError(RuntimeError):
    """Actionable fail-fast staging error; no implicit input substitution."""


def _helper():
    spec = importlib.util.spec_from_file_location("_bundle_readonly_preflight",
                                                 BUNDLE / "assets/preflight_server.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for b in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_model_path(value):
    if not value or any(c.isspace() for c in str(value)) or "#" in str(value):
        raise StageError("VIC/routing paths must contain no whitespace or #: " + str(value))
    return str(value)


def _json_new(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def _checked_bytes(root, entry):
    """Recheck small files at copy time, avoiding stale preflight-to-copy content."""
    path = root / entry["relative_path"]
    real = path.resolve(strict=True)
    if not _inside(real, root):
        raise StageError("Input symlink escapes server2-root: " + entry["relative_path"])
    data = real.read_bytes()
    if len(data) != entry["bytes"] or hashlib.sha256(data).hexdigest() != entry["archive_sha256"]:
        raise StageError("Input changed after preflight: " + entry["relative_path"])
    return data


def _one(entries, role, station=None):
    found = [e for e in entries if e["role"] == role and e.get("station") == station]
    if len(found) != 1:
        raise StageError(f"Expected one manifest role {role}/{station}, found {len(found)}")
    return found[0]


def _render_global(data, replacements):
    lines = data.decode("utf-8").splitlines(keepends=True)
    found, values, audit = set(), {}, []
    for i, line in enumerate(lines):
        noncomment = line.split("#", 1)[0].strip()
        if not noncomment:
            continue
        fields = noncomment.split(None, 1)
        if len(fields) != 2:
            raise StageError(f"Malformed global line {i + 1}")
        key, value = fields
        if key in PATH_KEYS:
            if key in found:
                raise StageError("Duplicate global path field " + key)
            found.add(key)
            new = _safe_model_path(replacements[key])
            comment = (" #" + line.split("#", 1)[1].rstrip("\r\n")) if "#" in line else ""
            newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            lines[i] = f"{key:<24}{new}{comment}{newline}"
            audit.append({"line": i + 1, "key": key, "old": value, "new": new})
        else:
            # No old absolute path or unexpected file option may survive unnoticed.
            if "/" in value or "\\" in value or any(x in key for x in ("FILE", "DIR")) and key != "OUTFILE":
                raise StageError(f"Unreviewed global file/path option {key} on line {i + 1}")
            values.setdefault(key, []).append(value.split()[0])
    if found != PATH_KEYS:
        raise StageError("Missing global paths: " + ", ".join(sorted(PATH_KEYS - found)))
    for key, expected in PHYSICAL_PERIOD.items():
        got = values.get(key, [])
        if len(got) != 1 or not got[0].isdigit() or str(int(got[0])) != expected:
            raise StageError(f"Unexpected simulation/forcing setting {key}={got}")
    return "".join(lines).encode("utf-8"), audit


def _render_routing(data, code):
    lines = data.decode("utf-8").splitlines(keepends=True)
    indices = [i for i, x in enumerate(lines) if x.strip() and not x.lstrip().startswith("#")]
    if len(indices) != 16:
        raise StageError(f"Unexpected {code} routing format: {len(indices)} values instead of 16")
    values = [lines[i].strip() for i in indices]
    if [values[i].lower() for i in (1, 3, 5, 7)] != [".false.", ".false.", ".true.", ".true."]:
        raise StageError("Unreviewed routing boolean layout for " + code)
    if values[11] != "4" or any(values[i].split() != ["1980", "01", "1990", "12"] for i in (13, 14)):
        raise StageError("Unexpected routing precision or period for " + code)
    replacement = {0: f"./{code}_direc.txt", 6: f"./{code}_xmask.txt", 8: f"./{code}_frac.txt",
                   9: f"./{code}_staloc.txt", 10: "./vic_in/huaihe_fluxes_",
                   12: "./rout_out/", 15: "./UH.all"}
    audit = []
    for index, new in replacement.items():
        i = indices[index]
        old = values[index]
        newline = "\r\n" if lines[i].endswith("\r\n") else "\n" if lines[i].endswith("\n") else ""
        lines[i] = new + newline
        audit.append({"line": i + 1, "value_index": index, "old": old, "new": new})
    # Remaining values are flags, numeric parameters, precision or dates only.
    for index in (2, 4):
        try:
            float(values[index])
        except ValueError as exc:
            raise StageError("Unexpected static velocity/diffusion in routing template") from exc
    return "".join(lines).encode("utf-8"), audit


def _forcing_prefix(root, entries, soil_entry, code):
    selected = [e for e in entries if e["role"] == "forcing" and e.get("station") == code]
    if not selected:
        raise StageError("No forcing in manifest for " + code)
    prefixes, coordinates = set(), set()
    for e in selected:
        match = re.fullmatch(r"(.+_)(-?\d+\.\d{4})_(-?\d+\.\d{4})", e["relative_path"])
        if not match:
            raise StageError("Unrecognized forcing coordinate filename: " + e["relative_path"])
        prefixes.add(match.group(1))
        coordinates.add((match.group(2), match.group(3)))
    active = []
    for line in _checked_bytes(root, soil_entry).decode("utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        fields = line.split()
        if int(fields[0]) == 1:
            active.append((f"{float(fields[2]):.4f}", f"{float(fields[3]):.4f}"))
    if len(prefixes) != 1 or len(coordinates) != len(selected) or set(active) != coordinates or len(active) != len(coordinates):
        raise StageError("Manifest forcing does not match active soil coordinates exactly: " + code)
    return next(iter(prefixes)), len(active)


def _check_host(results, env, allow_non_linux):
    errors = []
    for result in results:
        if not result["role"].startswith("binary_"):
            continue
        binary = result.get("binary", {})
        if not binary.get("expected_header_match"):
            errors.append(result["role"] + ": unexpected ELF header")
        if not allow_non_linux:
            for key in ("executable_permission", "linux_architecture_match",
                        "reference_interpreter_exists_on_host", "host_glibc_satisfies_reference"):
                if not binary.get(key):
                    errors.append(result["role"] + ": " + key + " failed")
            for lib, paths in binary.get("reference_library_candidates", {}).items():
                if not paths:
                    errors.append(result["role"] + ": missing runtime library " + lib)
    if env["os"] != "Linux" and not allow_non_linux:
        errors.append("Linux x86_64 is required; --allow-non-linux is only for non-executing preparation tests")
    if errors:
        raise StageError("Host compatibility check failed: " + "; ".join(errors))


def stage(server2_root, work_root, *, allow_non_linux=False, manifest_path=None):
    """Hash all reference inputs, then prepare a NEW work directory.

    `manifest_path` is a test/review hook; production uses the bundled locked
    reference. This never launches VIC/routing, tests the dynamic loader, or
    certifies runtime readiness. A Linux smoke run is a separate required step.
    """
    helper = _helper()
    try:
        source = Path(server2_root).expanduser().resolve(strict=True)
        if not source.is_dir():
            raise StageError("server2-root is not a directory")
        supplied = Path(work_root).expanduser()
        if supplied.exists() or supplied.is_symlink():
            raise StageError("work-root must be brand new; refusing an existing path")
        parent = supplied.parent.resolve(strict=True)
        work = parent / supplied.name
        if _inside(work, source) or _inside(source, work):
            raise StageError("work-root must be outside and separate from server2-root")
        _safe_model_path(work)
        manifest_file = Path(manifest_path) if manifest_path else BUNDLE / "reference_manifest.json"
        manifest = helper.load_manifest(manifest_file)
        entries = manifest["files"]
        if manifest.get("file_count") != len(entries):
            raise StageError("Manifest file_count does not match entries")
        env = helper.environment(source, parent)
        results = []
        for i, entry in enumerate(entries, 1):
            result = helper.inspect_file(source, entry, env)
            results.append(result)
            if i % 50 == 0:
                print(f"Verified {i}/{len(entries)} source files", file=sys.stderr)
        failures = [r for r in results if not r.get("archive_matches") or r.get("actual_bytes") != r["expected_bytes"]]
        if failures:
            detail = "; ".join(r["relative_path"] + " (" + r["status"] + ")" for r in failures[:12])
            raise StageError(f"Source identity failed for {len(failures)}/{len(entries)} files: " + detail)
        _check_host(results, env, allow_non_linux)
        overlays = manifest.get("working_overlays", [])
        if len(overlays) != 1 or overlays[0].get("station") != "BB" or overlays[0].get("role") != "routing_direc.txt":
            raise StageError("Manifest must specify exactly the authorized BB direction overlay")
        overlay = overlays[0]
        asset_rel = PurePosixPath(overlay["asset"])
        if asset_rel.is_absolute() or ".." in asset_rel.parts:
            raise StageError("Unsafe overlay asset path")
        # Assets are relative to the reference manifest, permitting synthetic tests.
        asset = (manifest_file.resolve().parent / str(asset_rel)).resolve(strict=True)
        if not _inside(asset, manifest_file.resolve().parent):
            raise StageError("Overlay asset escapes package")
        overlay_bytes = asset.read_bytes()
        overlay_sha = hashlib.sha256(overlay_bytes).hexdigest()
        bb_entry = _one(entries, "routing_direc.txt", "BB")
        if (overlay_sha != overlay["sha256"] or len(overlay_bytes) != overlay["bytes"]
                or overlay_sha != bb_entry.get("claude_target_sha256")):
            raise StageError("BB overlay hash/size differs from the verified Claude target")
        alias = work / "refs/server2"
        veglib = _one(entries, "veglib")
        plans = {}
        for code, basin in STATIONS.items():
            roles = {role: _one(entries, role, code) for role in (
                "soil", "global", "vegetation", "observation", "routing_global",
                "routing_direc.txt", "routing_xmask.txt", "routing_frac.txt", "routing_staloc.txt", "routing_UH.all")}
            prefix, cells = _forcing_prefix(source, entries, roles["soil"], code)
            base = work / "inputs" / code
            paths = {"FORCING1": str(alias / prefix), "SOIL": str(base / "soil.txt"),
                     "VEGLIB": str(alias / veglib["relative_path"]),
                     "VEGPARAM": str(alias / roles["vegetation"]["relative_path"]),
                     "RESULT_DIR": str(work / "outputs/template" / code / "vic_result")}
            global_bytes, global_audit = _render_global(_checked_bytes(source, roles["global"]), paths)
            routing_bytes, routing_audit = _render_routing(_checked_bytes(source, roles["routing_global"]), code)
            for entry in roles.values():
                _safe_model_path(alias / entry["relative_path"])
            plans[code] = (roles, paths, global_bytes, global_audit, routing_bytes, routing_audit, cells)
        model_paths = {}
        for role, key in (("binary_vic", "vic_exe"), ("binary_routing", "rout_exe")):
            model_paths[key] = _safe_model_path(alias / _one(entries, role)["relative_path"])
    except StageError:
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        raise StageError("Preflight refused: " + str(exc)) from exc

    # Only after successful source/asset/host/template checks is any output created.
    work.mkdir(mode=0o700, exist_ok=False)
    try:
        alias.parent.mkdir()
        try:
            alias.symlink_to(source, target_is_directory=True)
        except OSError as exc:
            raise StageError("Cannot create source alias. Use a Linux filesystem supporting symlinks and a new, whitespace-free work-root; source archive is unchanged.") from exc
        if alias.resolve(strict=True) != source:
            raise StageError("Source alias did not resolve to verified server2-root")
        staged = {"schema_version": 1, "created_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                  "server2_root": str(source), "work_root": str(work), "source_alias": str(alias),
                  "simulation_period": {"start_year": 1980, "end_year": 1990},
                  "evaluation_period": {"start_year": 1981, "end_year": 1990},
                  "stations": {}, "models": model_paths,
                  "source_manifest_sha256": _sha(manifest_file),
                  "preflight": {"full_sha_verified": True, "file_count": len(entries),
                    "bytes_verified": sum(r["actual_bytes"] for r in results),
                    "environment": env, "files": results,
                    "allow_non_linux": bool(allow_non_linux),
                    "linux_static_host_checks_passed": not allow_non_linux and env["os"] == "Linux",
                    "model_execution_validated": False, "dynamic_loader_test_performed": False,
                    "source_files_changed": False,
                    "reference_policy": "Shared source aliases are read-only by code policy, not an OS read-only mount. Revalidate before running; separate real Linux smoke test required."},
                  "overlays": [{**overlay, "source_archive_sha256": bb_entry["archive_sha256"],
                                "target_sha256": overlay_sha, "source_modified": False}]}
        staged["models"]["source_hashes"] = {e["role"]: e["archive_sha256"] for e in entries if e["role"].startswith("binary_")}
        for code, basin in STATIONS.items():
            roles, paths, global_data, global_audit, routing_data, routing_audit, cells = plans[code]
            base = work / "inputs" / code
            rout = base / "routing"
            rout.mkdir(parents=True)
            soil = base / "soil.txt"
            soil.write_bytes(_checked_bytes(source, roles["soil"]))
            global_file = base / "global.txt"
            global_file.write_bytes(global_data)
            (rout / "rout_global.txt").write_bytes(routing_data)
            for role in ("routing_direc.txt", "routing_xmask.txt", "routing_frac.txt", "routing_staloc.txt", "routing_UH.all"):
                entry = roles[role]
                content = overlay_bytes if code == "BB" and role == "routing_direc.txt" else _checked_bytes(source, entry)
                (rout / Path(entry["relative_path"]).name).write_bytes(content)
            (rout / "vic_in").mkdir()
            (rout / "rout_out").mkdir()
            Path(paths["RESULT_DIR"]).mkdir(parents=True)
            station_files = {str(p.relative_to(work)): _sha(p) for p in sorted(base.rglob("*")) if p.is_file()}
            staged["stations"][code] = {"station_code": code, "basin_name": basin,
                "soil_base": str(soil), "global_base": str(global_file),
                "obs_file": str(alias / roles["observation"]["relative_path"]),
                "rout_template_dir": str(rout), "forcing_prefix": paths["FORCING1"],
                "vegetation_file": paths["VEGPARAM"], "veglib_file": paths["VEGLIB"],
                "active_grid_count": cells, "forcing_file_count": cells,
                "input_sha256": station_files,
                "shared_source_inputs": [{"relative_path": e["relative_path"], "role": e["role"],
                    "sha256": e["archive_sha256"], "bytes": e["bytes"]} for e in entries
                    if e.get("station") == code and e["role"] in ("forcing", "vegetation", "observation")],
                "global_path_replacements": global_audit,
                "routing_path_replacements": routing_audit,
                "nonpath_physical_options_unchanged": True}
        _json_new(work / "staged_manifest.json", staged)
        with (work / "staged_manifest.sha256").open("x", encoding="ascii") as stream:
            stream.write(_sha(work / "staged_manifest.json") + "  staged_manifest.json\n")
        return staged
    except Exception as exc:
        # Never recursively delete a partially staged tree containing a source symlink.
        # A failed work directory is intentionally not reusable.
        try:
            _json_new(work / "staging_failed.json", {"error": str(exc), "source_files_changed": False,
                        "action": "Use a new work-root after resolving this error. No models were run."})
        except OSError:
            pass
        if isinstance(exc, StageError):
            raise
        raise StageError("Staging failed after work-root creation: " + str(exc)) from exc


def verify_staged(staged, *, manifest_path=None):
    """Read-only startup verification; no model execution or source mutation.

    Rehash every source dependency and every staged input once per job. The
    separate SHA sidecar binds the saved manifest without a self-reference.
    This detects drift, not hostile coordinated changes to package + sidecar.
    """
    helper = _helper()
    try:
        work = Path(staged["work_root"]).resolve(strict=True)
        _safe_model_path(work)
        snapshot = work / "staged_manifest.json"
        snapshot_sha = _sha(snapshot)
        expected_snapshot_sha = (work / "staged_manifest.sha256").read_text(encoding="ascii").split()[0]
        if snapshot_sha != expected_snapshot_sha or json.loads(snapshot.read_text(encoding="utf-8")) != staged:
            raise StageError("Staged manifest differs from its saved SHA snapshot")
        source = Path(staged["server2_root"]).resolve(strict=True)
        alias = Path(staged["source_alias"])
        if alias != work / "refs/server2" or not alias.is_symlink() or alias.resolve(strict=True) != source:
            raise StageError("Staged source alias changed")
        if _inside(work, source) or _inside(source, work):
            raise StageError("Staged work/source trees are not isolated")
        mf = Path(manifest_path) if manifest_path else BUNDLE / "reference_manifest.json"
        if _sha(mf) != staged["source_manifest_sha256"]:
            raise StageError("Reference manifest differs from staged snapshot")
        reference = helper.load_manifest(mf)
        entries = reference["files"]
        failures, hashes, total = [], [], 0
        for entry in entries:
            path = (source / entry["relative_path"]).resolve(strict=True)
            if not _inside(path, source) or not path.is_file():
                raise StageError("Source dependency escaped or disappeared: " + entry["relative_path"])
            size, digest = path.stat().st_size, _sha(path)
            if size != entry["bytes"] or digest != entry["archive_sha256"]:
                failures.append(entry["relative_path"])
            hashes.append([entry["relative_path"], digest])
            total += size
        if failures:
            raise StageError("Source inputs changed after staging: " + "; ".join(failures[:12]))
        if set(staged["stations"]) != set(STATIONS):
            raise StageError("Staged station set changed")
        staged_count = 0
        for code, station in staged["stations"].items():
            expected_names = {f"inputs/{code}/soil.txt", f"inputs/{code}/global.txt"}
            expected_names.update(f"inputs/{code}/routing/{name}" for name in
                ("rout_global.txt", f"{code}_direc.txt", f"{code}_xmask.txt", f"{code}_frac.txt", f"{code}_staloc.txt", "UH.all"))
            if set(station["input_sha256"]) != expected_names:
                raise StageError("Staged input inventory changed for " + code)
            for rel, expected in station["input_sha256"].items():
                raw_path = work / rel
                path = raw_path.resolve(strict=True)
                if raw_path.is_symlink() or not _inside(path, work / "inputs" / code):
                    raise StageError("Working input is no longer an independent file: " + rel)
                digest = _sha(path)
                if digest != expected:
                    raise StageError("Working input changed after staging: " + rel)
                hashes.append([rel, digest])
                staged_count += 1
            for role, key in (("soil", "soil_base"), ("global", "global_base")):
                basename = "soil.txt" if role == "soil" else "global.txt"
                if station[key] != str(work / "inputs" / code / basename):
                    raise StageError("Unexpected staged path for " + key)
            for role, key in (("observation", "obs_file"), ("vegetation", "vegetation_file")):
                if station[key] != str(alias / _one(entries, role, code)["relative_path"]):
                    raise StageError("Unexpected source reference for " + key)
            if station["rout_template_dir"] != str(work / "inputs" / code / "routing"):
                raise StageError("Unexpected staged routing template path")
        for role, key in (("binary_vic", "vic_exe"), ("binary_routing", "rout_exe")):
            if staged["models"][key] != str(alias / _one(entries, role)["relative_path"]):
                raise StageError("Unexpected model executable reference")
        return {"verified_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "source_file_count": len(entries), "source_bytes": total,
                "working_input_count": staged_count,
                "staged_manifest_sha256": snapshot_sha,
                "verification_digest": hashlib.sha256(json.dumps(hashes, separators=(",", ":")).encode()).hexdigest(),
                "model_execution_validated": False, "writes_performed": False}
    except StageError:
        raise
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, IndexError) as exc:
        raise StageError("Staged verification failed: " + str(exc)) from exc
