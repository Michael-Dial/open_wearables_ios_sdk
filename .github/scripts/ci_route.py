#!/usr/bin/env python3
"""Pick the runner a CI job should use: self-hosted first, hosted only when it must.

Distributed by `ci-policy/sync.py` into each repository as
`.github/scripts/ci_route.py` (policy rule 5: shared CI logic is a script copied
into each repository, never a call into another repository).

Why this exists: GitHub has no billing-aware `runs-on`. When an org's included
Actions minutes (or the artifact-storage pool) are used up and the spending limit
is $0, every job pinned to `ubuntu-latest` fails to start with
"The job was not started because recent account payments have failed or your
spending limit needs to be increased." Self-hosted runners are unmetered, so a
job routed here keeps working through that block.

The rule this implements: never burn metered minutes while a free runner is idle,
and never strand a job when the free pool is down.

Env in:
  RUNNER_STATUS_TOKEN  PAT that can read self-hosted runners (repo + org)   [required for status]
  BILLING_TOKEN        PAT with admin:org, for the usage API (optional)
  GITHUB_REPOSITORY    owner/repo                                           [required]
  PREFER               "self-hosted" (default) or "hosted"
  SELF_HOSTED_LABELS   JSON array, e.g. '["self-hosted","Linux","X64","proxmox","ci"]'
  HOSTED_LABEL         e.g. "ubuntu-latest" (default) or "macos-15"
  REQUIRE_IDLE         "true" -> any matching runner busy counts as unavailable
  ALLOWANCE_MINUTES    monthly included minute-equivalents (Free plan: 2000)
  MIN_FREE_MINUTES     reserve: route to self-hosted when fewer than this remain (default 200)
  ORG                  org login (defaults to the owner of GITHUB_REPOSITORY)

Env out (GITHUB_OUTPUT): target, labels, reason, minutes_used, minutes_left
"""
import json
import os
import sys
import urllib.error
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")

# GitHub meters hosted minutes at a multiplier per OS.
MULTIPLIER = {"linux": 1.0, "windows": 2.0, "macos": 10.0}
# Free plan: 2,000 minute-equivalents/month and a 500 MB artifact+packages pool
# (= 500 MB * 720 h = 360 GB-hours). Overridable by inputs.
DEFAULT_ALLOWANCE = 2000.0
STORAGE_ALLOWANCE_GBH = 360.0


def request(method, path, token, body=None):
    url = path if path.startswith("http") else API + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "token " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    req.add_header("User-Agent", "ci-route")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]
    except Exception as e:  # noqa: BLE001 - network faults must not fail the job
        return 0, str(e)


def emit(target, labels, reason, used=None, left=None, notes=()):
    out = os.environ.get("GITHUB_OUTPUT")
    payload = {
        "target": target,
        "labels": json.dumps(labels),
        "reason": reason,
        "minutes_used": "" if used is None else f"{used:.0f}",
        "minutes_left": "" if left is None else f"{left:.0f}",
    }
    if out:
        with open(out, "a") as fh:
            for k, v in payload.items():
                fh.write(f"{k}={v}\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"\n### CI runner: **{target}**\n\n")
            fh.write(f"- reason: {reason}\n")
            fh.write(f"- labels: `{json.dumps(labels)}`\n")
            if used is not None:
                fh.write(f"- metered minutes this cycle: **{used:.0f}** of {DEFAULT_ALLOWANCE:.0f}"
                         f" (left {left:.0f})\n")
            for n in notes:
                fh.write(f"- {n}\n")
    for n in notes:
        print(f"::notice::{n}")
    print(json.dumps(payload))
    return payload


def runner_state(owner, repo, token):
    """Return (online_idle, online_any, error) for runners carrying SELF_HOSTED_LABELS.

    Distinguishes "listing failed" from "no runner has those labels": a token that
    cannot read runners must never look like an offline pool, or the router silently
    falls back to billed runners.
    """
    want = {l.lower() for l in json.loads(os.environ.get(
        "SELF_HOSTED_LABELS", '["self-hosted","Linux","X64","proxmox","ci"]'))}
    require_idle = os.environ.get("REQUIRE_IDLE", "false").lower() == "true"
    by_id = {}
    tried = []
    for path in (f"/repos/{owner}/{repo}/actions/runners", f"/orgs/{owner}/actions/runners"):
        st, payload = request("GET", path + "?per_page=100", token)
        listed = payload.get("runners", []) if isinstance(payload, dict) else []
        tried.append(f"{path.split('/')[1]}={st}/{len(listed)}")
        if st != 200:
            continue
        for r in listed:
            labels = {l["name"].lower() for l in r.get("labels", [])}
            if want.issubset(labels):
                by_id[r["id"]] = r
    detail = " ".join(tried)
    if not by_id:
        if all(t.split("=")[1].startswith("200") for t in tried):
            return 0, 0, f"no runner carries every label {','.join(sorted(want))} ({detail})"
        return 0, 0, f"could not list runners: {detail} — the token is missing or lacks Self-hosted runners: read"
    online = [r for r in by_id.values() if r.get("status") == "online"]
    idle = [r for r in online if not r.get("busy")]
    if require_idle:
        return len(idle), len(online), None if idle else "matching runners online but all busy"
    return len(idle), len(online), None if online else "matching runners are all offline"


def billed(org, owner, token):
    """Month-to-date metered usage for this org, minute-equivalents and GB-hours.

    Public-repo minutes are free and never consume the allowance, so they are
    excluded by repo visibility. Returns (used, storage_gbh, error).
    """
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    st, payload = request(
        "GET", f"/organizations/{org}/settings/billing/usage?year={now.year}&month={now.month}&per_page=100",
        token)
    if st != 200 or not isinstance(payload, dict):
        return None, None, f"usage API HTTP {st}"
    items = payload.get("usageItems", [])

    # Which repos are public: only those minutes are unmetered.
    vis, page = {}, 1
    while True:
        st2, page_payload = request("GET", f"/orgs/{org}/repos?type=all&per_page=100&page={page}", token)
        if st2 != 200 or not isinstance(page_payload, list):
            break
        for r in page_payload:
            vis[r["name"]] = r["private"]
        if len(page_payload) < 100:
            break
        page += 1

    used = 0.0
    for it in items:
        sku = (it.get("sku") or "").lower()
        repo_name = it.get("repositoryName")
        if repo_name is None:  # org-level line, e.g. packages data transfer
            continue
        if not vis.get(repo_name, True):  # public repo -> free
            continue
        qty = it.get("quantity") or 0.0
        if "storage" in sku:
            continue
        for os_name, mult in MULTIPLIER.items():
            if os_name in sku:
                used += qty * mult
                break
    storage = sum((it.get("quantity") or 0.0) for it in items
                  if "storage" in (it.get("sku") or "").lower()
                  and "packages" not in (it.get("product") or "").lower()
                  and vis.get(it.get("repositoryName"), True))
    return used, storage, None


def main():
    repo_full = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo_full:
        emit("hosted", os.environ.get("HOSTED_LABEL", "ubuntu-latest"),
             "no GITHUB_REPOSITORY in env; defaulting to hosted")
        return 0
    owner, repo = repo_full.split("/", 1)
    org = os.environ.get("ORG") or owner
    hosted = os.environ.get("HOSTED_LABEL", "ubuntu-latest")
    prefer = os.environ.get("PREFER", "self-hosted").strip().lower()
    self_labels = json.loads(os.environ.get(
        "SELF_HOSTED_LABELS", '["self-hosted","Linux","X64","proxmox","ci"]'))
    allowance = float(os.environ.get("ALLOWANCE_MINUTES", DEFAULT_ALLOWANCE))
    reserve = float(os.environ.get("MIN_FREE_MINUTES", "200"))

    status_token = os.environ.get("RUNNER_STATUS_TOKEN") or ""
    used_fallback_token = False
    if not status_token:
        status_token = os.environ.get("GITHUB_TOKEN") or ""
        used_fallback_token = bool(status_token)
    idle, online, runner_err = (0, 0, "RUNNER_STATUS_TOKEN is not set")
    if status_token:
        idle, online, runner_err = runner_state(owner, repo, status_token)

    billing_token = os.environ.get("BILLING_TOKEN") or ""
    used = left = None
    billing_err = "BILLING_TOKEN is not set, so the minute budget is unknown"
    storage = None
    if billing_token:
        used, storage, billing_err = billed(org, owner, billing_token)

    notes = []
    notes.append("RUNNER_STATUS_TOKEN: " +
                 (f"present (len {len(status_token)})" if status_token else "MISSING"))
    if used_fallback_token:
        notes.append("using the job's GITHUB_TOKEN, which cannot list org runners — "
                     "pass RUNNER_STATUS_TOKEN to the called workflow")
    if billing_err and used is None:
        notes.append(f"budget: {billing_err}")
    else:
        left = allowance - used
        notes.append(f"billed usage this cycle: {used:.0f} minute-equivalents of {allowance:.0f} "
                     f"({left:.0f} left)")
        if storage is not None:
            notes.append(f"artifact storage: {storage:.0f} GB-hours of {STORAGE_ALLOWANCE_GBH:.0f} allowed")
    notes.append(f"self-hosted pool: {idle} idle / {online} online for "
                 f"{','.join(self_labels)}" + (f" ({runner_err})" if runner_err else ""))

    free_pool_ready = online > 0 if not os.environ.get("REQUIRE_IDLE", "").lower() == "true" else idle > 0
    if not runner_err:
        notes.append("runner availability: verified from the API")
    elif "could not list runners" in runner_err or "is not set" in runner_err:
        # No usable token. The router is itself running on the pool when
        # router_runner and self_hosted_labels are the same set, which proves at
        # least one such runner exists — so treat the pool as available rather
        # than spending money on a billed runner.
        router_labels = {l.lower() for l in json.loads(os.environ.get("ROUTER_LABELS", "[]"))}
        if router_labels and router_labels == {l.lower() for l in self_labels}:
            free_pool_ready = True
            notes.append("runner availability: not verifiable through the API, but this router job is "
                         "running on the pool, so at least one matching runner is online")
        else:
            notes.append("runner availability: unknown (no usable token); preferring the free pool anyway")
            free_pool_ready = True
        if os.environ.get("REQUIRE_IDLE", "").lower() == "true":
            notes.append("require_idle is set but idle state could not be read: two jobs sharing one "
                         "simulator set may collide until the router gets a working runner token")
    over_budget = used is not None and left <= reserve
    storage_over = storage is not None and storage >= STORAGE_ALLOWANCE_GBH

    if prefer == "self-hosted":
        if free_pool_ready:
            emit("self-hosted", self_labels,
                 "self-hosted pool has a free runner; hosted minutes are not spent", used, left, notes)
        else:
            notes.append(f"FALLBACK: {runner_err or 'no free self-hosted runner'}; using {hosted} "
                         "and spending metered minutes")
            emit("hosted", hosted, "self-hosted pool unavailable, fell back to " + hosted, used, left, notes)
        return 0

    # prefer == hosted: spend hosted minutes while the allowance lasts, then fall back.
    if over_budget or storage_over:
        if free_pool_ready:
            why = ("minute allowance used up" if over_budget else "artifact storage pool exhausted")
            notes.append(f"FALLBACK: {why}; routing to self-hosted so the job can start")
            emit("self-hosted", self_labels, why + ", fell back to self-hosted", used, left, notes)
        else:
            notes.append("allowance is used up AND no self-hosted runner is free; the job will likely be "
                         "refused with a billing error")
            emit("hosted", hosted, "no free runner to fall back to, staying on " + hosted, used, left, notes)
        return 0

    emit("hosted", hosted, "within the included allowance, using " + hosted, used, left, notes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
