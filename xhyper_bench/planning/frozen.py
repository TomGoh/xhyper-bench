"""Persist a resolved plan together with the exact extensions that produced it."""

from ..files import digest, encoded, publish, read_json


def write_frozen_plan(path, plan, extensions):
    content = {**plan, "extensions": extensions}
    content["content_sha256"] = digest(encoded(content))
    publish(path, encoded(content))


def read_frozen_plan(path):
    plan = read_json(path)
    if not isinstance(plan, dict):
        raise ValueError("expected a resolved experiment plan")
    content = {k: v for k, v in plan.items() if k != "content_sha256"}
    if plan.get("content_sha256") != digest(encoded(content)):
        raise ValueError("resolved plan digest mismatch; expand the author input again")
    return plan
