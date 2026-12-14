"""Negative controls using copies of real gateway receipts. Does not contact the cluster."""
import argparse
import json
from pathlib import Path
import tempfile

from verify_recovery import SCENARIOS, verify_suite


def check(directory, image_id):
    baseline = verify_suite(directory, image_id)
    data = {mode: json.loads((directory / (mode + ".json")).read_bytes()) for mode in SCENARIOS}
    mutations = [
        ("restart", "namespace_removed", False),
        ("recipe", "image_id", "sha256:" + "0" * 64),
        ("restart", "recipe_execution.library_revision", "1" * 64),
        ("recipe", "recipe_execution.duplicate_rollback_generation_unchanged", False),
        ("recipe", "recipe_execution.policy_blocked_rollback_http", 200),
        ("restart", "namespace", data["recipe"]["namespace"]),
        ("restart", "recipe_execution.unapproved_http", 200),
        ("restart", "recipe_execution.original_spec_restored", False),
        ("restart", "recipe_execution.business_samples.1.assertions_passed", False),
        ("restart", "recipe_execution.business_samples.1.sample", 1),
        ("restart", "recipe_execution.run_id", data["recipe"]["recipe_execution"]["final_run"]),
        ("crashloop", "recipe_execution.restored_template_sha256", "changed"),
        ("crashloop", "baseline.samples.0.route_valid", False),
        ("image-pull", "approved_recovery.samples", []),
        ("image-pull", "recipe_execution.actions.0.status", "succeeded"),
        ("repull", "recipe_execution.unavailable.status", "succeeded"),
        ("repull", "recipe_execution.published.pulled_event", False),
        ("repull", "recipe_execution.published.image_id", "other"),
        ("repull", "approved_recovery.samples.0.at", data["repull"]["started"]),
    ]
    # An initial 502 is valid if and only if a later verification succeeded.
    first = data["recipe"]["recipe_execution"]["rechecks"][0]
    if first["recheck"]:
        mutations.append(("recipe", "recipe_execution.rechecks.0.recheck", []))
    else:
        mutations.append(("recipe", "recipe_execution.rechecks.0.initial", [502]))
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        for mode in data:
            name = mode + ".json"
            (root / name).write_bytes((directory / name).read_bytes())
        for mode, field, value in mutations:
            name = mode + ".json"
            original = (root / name).read_bytes()
            doc = obj = json.loads(original)
            *keys, last = field.split(".")
            for key in keys:
                obj = obj[int(key) if key.isdigit() else key]
            obj[last] = value
            (root / name).write_text(json.dumps(doc))
            try:
                verify_suite(root, image_id)
            except ValueError as exc:
                if not str(exc).startswith(mode + ":"):
                    raise
            else:
                raise RuntimeError(f"Accepted corrupted {mode} receipt at {field}")
            finally:
                (root / name).write_bytes(original)
        if verify_suite(root, image_id) != baseline:
            raise RuntimeError("Changed original receipts")
    return len(mutations)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--image-id", required=True)
    args = parser.parse_args()
    print(f"Rejected {check(args.directory, args.image_id)} invalid receipt sets")
