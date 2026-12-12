#!/usr/bin/env python3
"""Contract tests for .github/workflows/release-macos.yml.

scripts/test-tag-gate.sh proves the gate rejects what it must reject. This file proves the
WORKFLOW still runs it in the one position where that matters, and that no publishing step can
slip past the verification-only guard. Those are properties of the YAML, not of any script, and
they are exactly the kind that a reviewer's eye stops catching in an 800-line file.

Every check is deny-by-default. A pattern that matches nothing FAILS rather than passes silently:
a contract test that quietly stops recognising the notarization step would report success over a
workflow that notarizes unguarded, which is the same failure mode the gate itself warns about.

Run: python3 scripts/test-workflow-contract.py
"""

import re
import shlex
import sys
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github/workflows/release-macos.yml"

# In YAML 1.1 the bare key `on` is the BOOLEAN True, not the string "on". Every parse of a
# GitHub workflow has to know this; indexing d["on"] raises KeyError and looks like a missing
# trigger.
ON_KEY = True

# The guard. Written as a regex so `! inputs.verify_only` with a space also counts, and so a
# near-miss like `inputs.verify_only == false` does NOT.
GUARD_RE = re.compile(r"!\s*inputs\.verify_only")

# Side-effecting work, keyed by category, detected from the step's own shell body rather than
# from its name — a step can be renamed, but it cannot notarize without calling notarytool.
# Every category must match at least one step (see check_side_effects).
SIDE_EFFECTS = {
    "sign": re.compile(r"codesign\s+--force"),
    "archive": re.compile(r"xcodebuild\s+archive|-exportArchive"),
    "notarize": re.compile(r"notarytool\s+submit|stapler\s+staple"),
    "upload": re.compile(r"gh release (create|upload)"),
    "appcast": re.compile(r"generate_appcast"),
    "homebrew": re.compile(r"Casks/"),
    "site_dispatch": re.compile(r"/dispatches|scripts/site-dispatch\.sh"),
    "git_push": re.compile(r"git push"),
    "credentials": re.compile(r"security create-keychain|security import"),
}

GATE_STEP_NAME = "Public tag release gate"

PASS = 0
FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  ok    {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}")
        for line in str(detail).splitlines():
            print(f"        {line}")


def load():
    text = WORKFLOW.read_text()
    return text, yaml.safe_load(text)


def step_label(i, step):
    return f"[{i}] {step.get('name') or step.get('uses') or '?'}"


# --------------------------------------------------------------------------- inputs
def check_inputs(wf):
    call = (wf.get(ON_KEY) or {}).get("workflow_call")
    check("the workflow is workflow_call (reusable)", isinstance(call, dict), wf.get(ON_KEY))
    inputs = (call or {}).get("inputs") or {}

    for name, want_type in (("whats_new_path", "string"), ("release_tag", "string"),
                            ("verify_only", "boolean")):
        spec = inputs.get(name)
        check(f"input {name!r} exists", spec is not None, sorted(inputs))
        if spec is None:
            continue
        check(f"input {name!r} is type {want_type}", spec.get("type") == want_type, spec)

    # Defaults are the compatibility contract: the four existing callers pass neither, so
    # verify_only must default to publishing and whats_new_path must default to the empty
    # string the gate then rejects (rather than to some path that happens to exist).
    vo = inputs.get("verify_only") or {}
    check("verify_only defaults to false (omitting it publishes, as today)",
          vo.get("default") is False, vo)
    wn = inputs.get("whats_new_path") or {}
    check("whats_new_path defaults to '' so an unset caller fails the gate loudly",
          wn.get("default") == "", wn)


# --------------------------------------------------------------------------- checkouts
def check_scripts_checkout(text, steps):
    hits = [(i, s) for i, s in enumerate(steps)
            if str(s.get("uses", "")).startswith("actions/checkout")
            and (s.get("with") or {}).get("path") == ".release-ci"]
    check("the release-CI scripts checkout exists (path: .release-ci)", len(hits) == 1, hits)
    if len(hits) != 1:
        return
    with_ = hits[0][1]["with"]

    ref = str(with_.get("ref", ""))
    repo = str(with_.get("repository", ""))
    check("scripts checkout ref uses job.workflow_sha", "job.workflow_sha" in ref, ref)
    check("scripts checkout repository uses job.workflow_repository",
          "job.workflow_repository" in repo, repo)
    # A hardcoded owner/repo silently keeps working while the workflow is moved or forked, and
    # then checks out somebody else's scripts.
    check("scripts checkout repository is not a hardcoded owner/repo",
          "${{" in repo and "teddychan/" not in repo, repo)
    # Scoped to ${{ }} expressions so the comment that RECORDS this mistake may keep naming it.
    undocumented = [e for e in re.findall(r"\$\{\{.*?\}\}", text, re.S)
                    if "github.job_workflow_sha" in e or "github.job_workflow_ref" in e]
    check("no expression uses the undocumented github.job_workflow_sha/_ref",
          not undocumented, "\n".join(undocumented))

    # An undefined context renders empty and actions/checkout treats an empty ref as the default
    # branch, so something must refuse to continue BEFORE the checkout runs.
    idx = hits[0][0]
    earlier = "\n".join((s.get("run") or "") for s in steps[:idx])
    check("an earlier step fails loudly when either resolves empty",
          "WORKFLOW_SHA" in earlier and "WORKFLOW_REPOSITORY" in earlier and "exit 1" in earlier,
          "no preceding step asserts job.workflow_sha / job.workflow_repository are non-empty")


def check_source_checkout(steps):
    hits = [(i, s) for i, s in enumerate(steps)
            if str(s.get("uses", "")).startswith("actions/checkout")
            and (s.get("with") or {}).get("path") is None]
    check("the caller's source checkout exists", len(hits) == 1, hits)
    if len(hits) != 1:
        return
    with_ = hits[0][1]["with"] or {}
    # Required by `git rev-list --count HEAD` build numbers AND by the gate's preceding-tag
    # lookup: fetch-depth 0 is what fetches every v* tag regardless of the ref below.
    check("the source checkout keeps fetch-depth: 0", with_.get("fetch-depth") == 0, with_)
    ref = str(with_.get("ref", ""))
    check("the source checkout resolves release_tag to a tag ref, not the branch head",
          "inputs.release_tag" in ref and "refs/tags/" in ref, ref or "(no ref: builds the branch head)")


# --------------------------------------------------------------------------- the gate
def check_gate(steps):
    idxs = [i for i, s in enumerate(steps) if s.get("name") == GATE_STEP_NAME]
    check(f"the {GATE_STEP_NAME!r} step exists", len(idxs) == 1, [s.get("name") for s in steps])
    if len(idxs) != 1:
        return None
    gate = steps[idxs[0]]
    env = gate.get("env") or {}
    for var in ("REF_NAME", "REF_TYPE", "RELEASE_TAG", "WHATS_NEW_PATH", "VERIFY_ONLY"):
        check(f"the gate is passed {var}", var in env, sorted(env))
    check("the gate runs the checked-out script, not an inline copy",
          "tag-gate.sh" in (gate.get("run") or ""), gate.get("run"))
    check("the gate is unguarded: no input can opt out of it",
          gate.get("if") is None, gate.get("if"))
    return idxs[0]


# --------------------------------------------------------------------------- guards
def check_side_effects(steps, gate_idx):
    found = {}
    for i, step in enumerate(steps):
        run = step.get("run") or ""
        for category, pattern in SIDE_EFFECTS.items():
            if pattern.search(run):
                found.setdefault(category, []).append(i)

    # Deny-by-default: a category that matches nothing means the detector went blind, not that
    # the workflow stopped doing it.
    for category in SIDE_EFFECTS:
        check(f"a {category} step is still recognised", category in found,
              f"no step's run: matches {SIDE_EFFECTS[category].pattern!r} — "
              "either the step was removed or this test has gone blind")

    for category, idxs in sorted(found.items()):
        for i in idxs:
            step = steps[i]
            label = f"{category}: {step_label(i, step)}"
            if gate_idx is not None:
                check(f"the gate precedes {label}", i > gate_idx,
                      f"gate at {gate_idx}, step at {i}")
            check(f"verify-only guard on {label}", bool(GUARD_RE.search(str(step.get("if") or ""))),
                  f"if: {step.get('if')!r}")


def check_credential_starvation(steps):
    """Second, independent layer: a guarded step must also be denied its credentials.

    If someone deletes an `if:` the step still cannot publish, because the token it needs
    renders as the empty string and the step's own "not set" branch fires.
    """
    leaks = []
    checked = 0
    for i, step in enumerate(steps):
        for var, value in (step.get("env") or {}).items():
            value = str(value)
            if "secrets." not in value and "github.token" not in value:
                continue
            checked += 1
            if not GUARD_RE.search(value):
                leaks.append(f"{step_label(i, step)} env {var}: {value}")
    check("some step actually passes a secret (the check has something to check)", checked > 0,
          "no env value references secrets. or github.token")
    check("every secret/token is withheld when verify_only is true", not leaks, "\n".join(leaks))


# --------------------------------------------------------------------------- injection
def check_no_run_interpolation(steps):
    """No ${{ }} inside a run: block — every value arrives through env:.

    A `${{ inputs.x }}` spliced into a shell body is textual substitution before bash ever sees
    it, so a caller's input can close the quote and run its own commands. release_tag is the
    sharp one: it comes from a workflow_dispatch field, not from the caller's checked-in YAML.
    """
    leaks = []
    for i, step in enumerate(steps):
        for expr in re.findall(r"\$\{\{[^}]*\}\}", step.get("run") or ""):
            leaks.append(f"{step_label(i, step)}: {expr}")
    check("no step interpolates an expression into its run: body", not leaks, "\n".join(leaks))


def main():
    if not WORKFLOW.exists():
        print(f"missing {WORKFLOW}")
        return 1
    text, wf = load()
    print("release-macos.yml contract")

    jobs = wf.get("jobs") or {}
    check("the workflow has exactly one job", len(jobs) == 1, sorted(jobs))
    steps = (jobs.get("build") or {}).get("steps") or []
    check("job 'build' has steps", bool(steps), sorted(jobs))
    if not steps:
        return 1

    check_inputs(wf)
    check_source_checkout(steps)
    check_scripts_checkout(text, steps)
    gate_idx = check_gate(steps)
    check_side_effects(steps, gate_idx)
    check_credential_starvation(steps)
    check_no_run_interpolation(steps)
    check_secrets_are_optional(wf)
    check_build_offset_wiring(wf, steps)
    check_bundle_inputs_wiring(wf, steps)
    check_launch_agents_wiring(wf, steps)
    check_appcast_mirror_wiring(wf, steps)
    check_whats_new_export_wiring(text, steps, gate_idx)
    check_changelog_notes_wiring(steps)
    check_site_dispatch_fails_loudly(steps)
    check_cask_gates_the_site_dispatch(steps)
    check_cask_bump_cannot_silently_no_op(steps)
    check_tap_token_preflight(steps, gate_idx)
    check_keykey_install_txt(steps)

    print()
    print(f"{PASS} passed, {FAIL} failed")
    if FAIL:
        return 1
    print("All workflow-contract tests passed.")
    return 0



def check_secrets_are_optional(wf):
    """No workflow_call secret may be `required: true`.

    GitHub enforces required secrets at workflow STARTUP, before any step or `if:` is evaluated,
    so a caller using `secrets: inherit` from a repo with no signing secrets cannot even BEGIN a
    verification-only run. Dragon Sample App's first dispatch died as `startup_failure` in two
    seconds with no log explaining it. A verification run is meant to need no signing secret at
    all, and that is only expressible in this block.

    A real release is still protected: the gate runs first, then signing receives an empty value
    and hard-fails, before notarization, upload, appcast, Homebrew and the site dispatch — each
    separately guarded.
    """
    secrets = (wf.get(ON_KEY) or {}).get("workflow_call", {}).get("secrets") or {}
    check("workflow_call declares secrets", bool(secrets), list(secrets))
    for name, spec in sorted(secrets.items()):
        required = (spec or {}).get("required")
        check(f"secret {name} is optional", required is not True, f"required={required}")


def check_build_offset_wiring(wf, steps):
    """Every step that reads BUILD_NUMBER_OFFSET must receive it via `env:`.

    Wired by hand across three build front-ends, which is exactly the kind of edit that gets one
    of them. A step reading an unset BUILD_NUMBER_OFFSET silently falls back to offset 0 — and a
    zero offset in the app that needs one produces a CFBundleVersion BELOW the shipped build, so
    Sparkle stops offering updates. Silent, and only visible to users.
    """
    ins = (wf.get(ON_KEY) or {}).get("workflow_call", {}).get("inputs") or {}
    check("build_number_offset input exists", "build_number_offset" in ins, sorted(ins)[:5])
    readers = [s for s in steps if "BUILD_NUMBER_OFFSET" in (s.get("run") or "")]
    check("some step reads BUILD_NUMBER_OFFSET", bool(readers), len(readers))
    for s in readers:
        check(f"step '{s.get('name')}' gets BUILD_NUMBER_OFFSET via env",
              "BUILD_NUMBER_OFFSET" in (s.get("env") or {}), sorted((s.get("env") or {})))


def check_bundle_inputs_wiring(wf, steps):
    """The swiftpm assembly reads Info.plist / AppIcon.icns from ONE resolved directory.

    It used to read them from the SwiftPM working directory, which quietly required every caller to
    keep its bundle inputs beside `Package.swift`. DragonKit CONFORMANCE §R16 moves them to `App/`
    at the repo root, so `swiftpm_bundle_inputs_directory` says where they are.

    Two failure modes, both silent, both pinned here. An empty default is the compatibility
    contract: the four existing callers pass nothing, and any other default would redirect all of
    them at once to a directory that may not exist. And a later edit adding a bare `cp Info.plist`
    back — the spelling every one of these lines had until this change — would resurrect the
    coupling for that one file only, which no test would otherwise see because the *other* reads
    still work. So every read in the step must be path-qualified.
    """
    ins = (wf.get(ON_KEY) or {}).get("workflow_call", {}).get("inputs") or {}
    spec = ins.get("swiftpm_bundle_inputs_directory")
    check("input 'swiftpm_bundle_inputs_directory' exists", spec is not None, sorted(ins)[:5])
    if spec is not None:
        check("...and defaults to '' so an unmigrated caller keeps today's behaviour",
              spec.get("default") == "", spec)
    assemble = [s for s in steps if "Assemble .app bundle [swiftpm]" in (s.get("name") or "")]
    check("the swiftpm assembly step is still named as this test expects", len(assemble) == 1,
          [s.get("name") for s in steps][:8])
    for step in assemble:
        check("assembly gets BUNDLE_INPUTS_DIRECTORY via env",
              "BUNDLE_INPUTS_DIRECTORY" in (step.get("env") or {}), sorted(step.get("env") or {}))
        # Comments and the `::error::` message name the file in prose; only commands matter.
        bare = [line.strip() for line in (step.get("run") or "").splitlines()
                if not line.lstrip().startswith(("#", "echo"))
                and re.search(r"(?<![/\w])(?:Info\.plist|AppIcon\.icns)", line)]
        check("every bundle-input read in the assembly is path-qualified", not bare, bare)


def check_launch_agents_wiring(wf, steps):
    inputs = (wf.get(ON_KEY) or {}).get("workflow_call", {}).get("inputs") or {}
    spec = inputs.get("swiftpm_launch_agents_dir") or {}
    check("LaunchAgent packaging is opt-in", spec.get("default") == "" and spec.get("required") is False, spec)
    names = [s.get("name") for s in steps]
    assembly = "Assemble .app bundle [swiftpm]"
    signing = "Sign (Developer ID + hardened runtime) [swiftpm]"
    ordered = assembly in names and signing in names and names.index(assembly) < names.index(signing)
    check("SwiftPM assembly precedes signing", ordered, names)
    if assembly not in names:
        return
    step = steps[names.index(assembly)]
    env = (step.get("env") or {}).get("SWIFTPM_LAUNCH_AGENTS_DIR")
    check("assembly reads the LaunchAgent input via env", env == "${{ inputs.swiftpm_launch_agents_dir }}", env)
    run = step.get("run") or ""
    check("assembly skips LaunchAgents when the input is empty", 'if [ -n "$SWIFTPM_LAUNCH_AGENTS_DIR" ]; then' in run)
    check("assembly embeds LaunchAgents in Contents/Library/LaunchAgents", bool(re.search(
        r'^ *cp .* "\$APP/Contents/Library/LaunchAgents/"$', run, re.MULTILINE)))


def check_appcast_mirror_wiring(wf, steps):
    """The appcast may be published to a second, legacy destination during a feed migration.

    MAC-APP-RELEASE-LIFECYCLE.md requires migrating a feed "by mirroring the old and new locations
    until installed versions have moved to the app-owned URL". With one destination that was
    impossible: repointing appcast_repo at the app's own repo STOPS publishing to the site, and
    every already-installed copy reads its SUFeedURL from there — so it silently stops seeing
    updates, which is invisible until a user complains.

    Deny-by-default, like everything else here. Each assertion names a way the wiring could be
    present in the YAML and still not mirror anything.
    """
    ins = (wf.get(ON_KEY) or {}).get("workflow_call", {}).get("inputs") or {}
    spec = ins.get("appcast_mirror_repo")
    check("input 'appcast_mirror_repo' exists", spec is not None, sorted(ins))
    if spec is not None:
        check("appcast_mirror_repo is type string", spec.get("type") == "string", spec)
        # The compatibility contract: five callers pass nothing, and must keep publishing to
        # exactly one place. A default naming any repo would start mirroring for all of them.
        check("appcast_mirror_repo defaults to '' so an unset caller mirrors nowhere",
              spec.get("default") == "", spec)

    publishers = [s for s in steps if "generate_appcast" in (s.get("run") or "")]
    check("some step generates the appcast", len(publishers) == 1, len(publishers))
    if not publishers:
        return
    step = publishers[0]
    body = step.get("run") or ""
    env = step.get("env") or {}

    check("the appcast step gets APPCAST_MIRROR_REPO via env",
          "APPCAST_MIRROR_REPO" in env, sorted(env))
    check("the appcast step reads APPCAST_MIRROR_REPO", "APPCAST_MIRROR_REPO" in body, None)

    # Publishing is factored into one function so the primary and the mirror cannot drift apart —
    # two hand-written clone/commit/push blocks is how one of them loses a fix.
    calls = re.findall(r"^\s*publish_appcast_to\s+(\S+)", body, re.M)
    check("the appcast is published through one reusable function, called twice",
          len(calls) == 2, calls)
    check("one call publishes to APPCAST_REPO",
          any("APPCAST_REPO" in c and "MIRROR" not in c for c in calls), calls)
    check("the other publishes to APPCAST_MIRROR_REPO",
          any("APPCAST_MIRROR_REPO" in c for c in calls), calls)

    # A mirror that names the primary would push the feed to itself and read, in the log, as
    # migration coverage that does not exist.
    check("naming the same repo twice is rejected",
          re.search(r'APPCAST_MIRROR_REPO"?\s*=\s*"?\$\{?APPCAST_REPO', body) is not None
          and "::error::appcast_mirror_repo equals appcast_repo" in body, None)

    # The whole step is already guarded, but the mirror is the destination installed copies read,
    # so a failure there must not be swallowed the way the site changelog nudge deliberately is.
    check("the mirror publish is not made non-fatal",
          "publish_appcast_to \"$APPCAST_MIRROR_REPO\"" in body
          and "publish_appcast_to \"$APPCAST_MIRROR_REPO\" \"migration mirror\" || true" not in body,
          None)
    check("the appcast step is still guarded by verify_only",
          GUARD_RE.search(str(step.get("if") or "")) is not None, step.get("if"))


def check_whats_new_export_wiring(text, steps, gate_idx):
    """The Release body comes from the app's What's New pane, and cannot fall back to GitHub's.

    `--generate-notes` summarised the PR titles since the previous tag, so every published body
    described the commit log rather than the notes the app shows its users. The fix is only worth
    anything if it cannot silently revert: a `|| true`, a verify-only guard on the export, or one
    reinstated `--generate-notes` would restore the old body on the next release with a green run.

    Deny-by-default, like every check here. Each assertion names a specific way this could be
    present in the YAML and still not work.
    """
    exporters = [(i, s) for i, s in enumerate(steps)
                 if "whats-new-export.py" in (s.get("run") or "")]
    check("exactly one step runs the What's New exporter", len(exporters) == 1,
          [step_label(i, s) for i, s in exporters])
    if len(exporters) != 1:
        return
    idx, step = exporters[0]
    body = step.get("run") or ""
    env = step.get("env") or {}

    check("the exporter is the checked-out script, not an inline copy",
          ".release-ci/scripts/whats-new-export.py" in body, body[:200])
    # `gh release upload` names an asset from the file's BASENAME, and the marketing site's reader
    # looks for exactly `whats-new.json`. Renaming the temp file would leave a green release whose
    # asset the site never finds, and nothing else in this pipeline would notice.
    check("the exported JSON is written as exactly whats-new.json",
          '"$RUNNER_TEMP/whats-new.json"' in body, body[:400])
    for var in ("APP_SLUG", "WHATS_NEW_PATH"):
        check(f"the export step is passed {var}", var in env, sorted(env))
    # VERSION/TAG/PREVIOUS_TAG are exported into $GITHUB_ENV by the gate, so they must be read as
    # plain shell variables — and the version must come from there rather than from a second
    # reader of Info.plist, which is how two versions of "the version" drift apart.
    for var in ("VERSION", "TAG", "PREVIOUS_TAG"):
        check(f"the export step consumes the gate's {var}", f"${{{var}:-}}" in body, body[:400])

    if gate_idx is not None:
        check("the gate precedes the export", idx > gate_idx, f"gate {gate_idx}, export {idx}")
    # The whole point of exporting here is that a rejection costs nothing: at this position no
    # certificate has been imported, nothing is built, signed, notarized or uploaded.
    effects = [i for i, s in enumerate(steps)
               if any(p.search(s.get("run") or "") for p in SIDE_EFFECTS.values())]
    check("the export precedes every side-effecting step",
          bool(effects) and idx < min(effects), f"export {idx}, first side effect {effects[:1]}")

    # A check, not a side effect: it must run on a verification run too, which is the cheapest
    # place to find a missing translation.
    check("the export is not skipped on a verification-only run",
          not GUARD_RE.search(str(step.get("if") or "")), f"if: {step.get('if')!r}")
    check("the export is not made non-fatal",
          "|| true" not in body and step.get("continue-on-error") is None,
          f"continue-on-error={step.get('continue-on-error')!r}")

    # No fallback, anywhere: one reinstated --generate-notes is the original bug back, on a green
    # run. Scanned over the steps' shell bodies with comment lines dropped — like the
    # job_workflow_sha check above, the comments that RECORD the mistake must stay free to name it.
    generated = []
    for i, s in enumerate(steps):
        for line in (s.get("run") or "").splitlines():
            if not line.strip().startswith("#") and "--generate-notes" in line:
                generated.append(f"{step_label(i, s)}: {line.strip()}")
    check("no step runs --generate-notes", not generated, "\n".join(generated))

    creators = [s for s in steps if "gh release create" in (s.get("run") or "")]
    check("some step creates the GitHub Release", len(creators) == 1, len(creators))
    if creators:
        create_body = creators[0].get("run") or ""
        check("the Release body is rendered from the exported notes",
              "--notes-file" in create_body and "RELEASE_NOTES_FILE" in create_body,
              create_body[:300])

    uploaders = [s for s in steps if "gh release upload" in (s.get("run") or "")]
    check("some step uploads Release assets", bool(uploaders), len(uploaders))
    check("whats-new.json is uploaded as a Release asset",
          any("WHATS_NEW_JSON" in (s.get("run") or "") for s in uploaders),
          "no `gh release upload` mentions $WHATS_NEW_JSON")


def check_changelog_notes_wiring(steps):
    """The Release body is the version's CHANGELOG.md entry, rendered after the What's New export.

    It runs after the exporter because it takes the exporter's body as its fallback and its compare
    link, and before every side effect because a missing entry must fail while failing is free.
    """
    hits = [(i, s) for i, s in enumerate(steps)
            if "changelog-notes.py" in (s.get("run") or "")]
    check("exactly one step renders the Release notes from CHANGELOG.md", len(hits) == 1,
          [step_label(i, s) for i, s in hits])
    if len(hits) != 1:
        return
    idx, step = hits[0]
    body = step.get("run") or ""
    check("the changelog renderer is the checked-out script, not an inline copy",
          ".release-ci/scripts/changelog-notes.py" in body, body[:200])
    check("it reads the app checkout's CHANGELOG.md",
          '"$GITHUB_WORKSPACE/CHANGELOG.md"' in body, body[:400])
    check("it consumes the gate's VERSION", "${VERSION:-}" in body, body[:400])
    check("it starts from the exporter's body",
          '--whats-new-body "$RELEASE_NOTES_FILE"' in body, body[:400])
    check("it hands its body to the upload as RELEASE_NOTES_FILE",
          re.search(r'echo "RELEASE_NOTES_FILE=\$\w+" >> "\$GITHUB_ENV"', body) is not None,
          body)

    exporters = [i for i, s in enumerate(steps) if "whats-new-export.py" in (s.get("run") or "")]
    check("the What's New export precedes it", bool(exporters) and exporters[0] < idx,
          f"export {exporters}, changelog notes {idx}")
    effects = [i for i, s in enumerate(steps)
               if any(p.search(s.get("run") or "") for p in SIDE_EFFECTS.values())]
    check("it precedes every side-effecting step",
          bool(effects) and idx < min(effects), f"notes {idx}, first side effect {effects[:1]}")
    check("it is not skipped on a verification-only run",
          not GUARD_RE.search(str(step.get("if") or "")), f"if: {step.get('if')!r}")
    check("it is not made non-fatal",
          "|| true" not in body and step.get("continue-on-error") is None,
          f"continue-on-error={step.get('continue-on-error')!r}")


def check_site_dispatch_fails_loudly(steps):
    """A failed marketing-site dispatch turns the run red, and can only do so after publishing.

    It was a `::warning::` on a green step, and Spectacle 2 v2.7.0 and v2.8.0 both got HTTP 403
    there unnoticed. Failing is only safe while it is the last side effect: a red step earlier
    would stop a release halfway.
    """
    hits = [(i, s) for i, s in enumerate(steps)
            if SIDE_EFFECTS["site_dispatch"].search(s.get("run") or "")]
    if len(hits) != 1:
        return  # check_cask_gates_the_site_dispatch reports the count
    idx, step = hits[0]
    body = step.get("run") or ""
    check("the site dispatch runs the checked-out script, which fails on a dead dispatch",
          ".release-ci/scripts/site-dispatch.sh" in body, body[:300])
    check("the site dispatch is not made non-fatal",
          "|| true" not in body and step.get("continue-on-error") is None,
          f"continue-on-error={step.get('continue-on-error')!r}")
    others = [(i, s) for i, s in enumerate(steps) if i != idx
              and any(p.search(s.get("run") or "") for p in SIDE_EFFECTS.values())]
    check("the site dispatch is the last side-effecting step",
          bool(others) and max(i for i, _ in others) < idx,
          [step_label(i, s) for i, s in others if i > idx])


def check_cask_gates_the_site_dispatch(steps):
    """The site changelog refresh must not fire for a release Homebrew never got.

    Every other check here is a property of ONE step. This one is a relationship between two,
    because that is what the failure is. The cask step has three green give-up paths — no token,
    the Release asset not live yet, the tap not clonable — each a `::warning::` and an `exit 0`.
    The site dispatch then ran regardless, so www.dragonapp.com would advertise a version
    `brew upgrade` could not install. The site's refresh PR now waits for a person to merge it
    (www.dragonapp.com#119), but nothing makes that person check Homebrew first, so the
    condition stays the first line of defence.

    Deny-by-default like the rest of the file, and fail-CLOSED specifically. The comparison is
    pinned to equality against a success value the step can actually emit, not to `!= 'gave-up'`:
    an unset output — a fourth give-up path that forgets to record one, a step that dies before
    it does, a renamed id — reads as the empty string, which PASSES `!= 'gave-up'` and fails
    `== 'published'`. Only one of those two spellings fails safe, so which one is used is itself
    part of the contract.

    Both steps are located by their shell bodies, via the same SIDE_EFFECTS patterns used above,
    so renaming either step cannot quietly retire this check.
    """
    cask_hits = [(i, s) for i, s in enumerate(steps)
                 if SIDE_EFFECTS["homebrew"].search(s.get("run") or "")]
    disp_hits = [(i, s) for i, s in enumerate(steps)
                 if SIDE_EFFECTS["site_dispatch"].search(s.get("run") or "")]
    check("exactly one step writes the Homebrew cask", len(cask_hits) == 1,
          [step_label(i, s) for i, s in cask_hits])
    check("exactly one step dispatches to the marketing site", len(disp_hits) == 1,
          [step_label(i, s) for i, s in disp_hits])
    if len(cask_hits) != 1 or len(disp_hits) != 1:
        return
    (cask_idx, cask), (disp_idx, disp) = cask_hits[0], disp_hits[0]
    body = cask.get("run") or ""

    check("the cask step runs before the site dispatch", cask_idx < disp_idx,
          f"cask at {cask_idx}, dispatch at {disp_idx}")

    step_id = cask.get("id")
    check("the cask step carries an id: for its outcome to be referenced through",
          bool(step_id), f"id={step_id!r} — without one no `if:` can read its outputs")

    # Read out of the shell rather than assumed, so the condition below is checked against the
    # values this workflow can really emit. A typo'd `outcome=publsihed` fails here, not in prod.
    emitted = set(re.findall(r'outcome=([A-Za-z0-9_-]+)"?\s*>>\s*"?\$\{?GITHUB_OUTPUT', body))
    check("the cask step records its outcome on $GITHUB_OUTPUT", bool(emitted),
          "no `outcome=... >> $GITHUB_OUTPUT` in the cask step's run:")
    check("it records at least two outcomes, so the gate cannot be a constant",
          len(emitted) >= 2, sorted(emitted))

    # One exit per give-up, factored like publish_appcast_to above: three hand-written
    # `::warning::` + `exit 0` blocks is how the fourth one forgets to record the outcome, and an
    # unrecorded give-up is exactly the half-shipped release this check exists to stop.
    calls = re.findall(r"^\s*give_up\s+[\"']", body, re.M)
    check("give-ups leave through one shared helper, called more than once", len(calls) >= 2,
          f"{len(calls)} call(s) to give_up")
    # Comment lines dropped, like the job_workflow_sha and --generate-notes checks above: the
    # comments that RECORD this mistake have to stay free to name it. `echo` lines are NOT
    # dropped — `echo "::warning::…"; exit 0` on one line is the exact shape being outlawed.
    outside = [line.strip() for line
               in re.sub(r"^give_up\(\)\s*\{.*?^\}$", "", body, flags=re.S | re.M).splitlines()
               if re.search(r"\bexit 0\b", line) and not line.lstrip().startswith("#")]
    check("no path in the cask step exits 0 outside that helper", not outside,
          "\n".join(outside) or None)

    if not step_id or not emitted:
        return
    ref = rf"steps\.{re.escape(step_id)}\.outputs\.outcome"
    cond = str(disp.get("if") or "")
    check("the site dispatch is still guarded by verify_only",
          GUARD_RE.search(cond) is not None, f"if: {cond!r}")
    check("the site dispatch's if: reads the cask step's outcome",
          re.search(ref, cond) is not None,
          f"if: {cond!r} — nothing stops a dispatch for a cask that gave up")
    matched = sorted(v for v in emitted if re.search(rf"{ref}\s*==\s*'{re.escape(v)}'", cond))
    check("...compared by equality against an outcome the step emits (so it fails closed)",
          len(matched) == 1, f"if: {cond!r} vs emitted {sorted(emitted)}")
    check("...and not by `!=`, which an unset or misspelt outcome would pass",
          re.search(rf"{ref}\s*!=", cond) is None, f"if: {cond!r}")

    # The second layer check_credential_starvation applies to verify_only, for the same reason:
    # if someone deletes the `if:`, the token still renders empty and the step's own "not set"
    # branch fires, so a gave-up cask cannot dispatch even with the guard gone.
    tokens = [str(v) for v in (disp.get("env") or {}).values()
              if "secrets." in str(v) or "github.token" in str(v)]
    check("the dispatch's own token is withheld unless the cask published, too",
          bool(tokens) and all(re.search(ref, v) for v in tokens),
          "\n".join(tokens) or "the dispatch step passes no secret to withhold")


def check_cask_bump_cannot_silently_no_op(steps):
    """The cask step must prove the recipe carries this version before reporting success.

    check_cask_gates_the_site_dispatch above stops the dispatch when the cask step SAYS it gave up.
    This one stops it saying it published when it did not. The bump is a `sed -i` whose patterns are
    anchored to exactly two leading spaces, and sed exits 0 when it matches nothing: reformat the
    tap's cask — `brew style --fix`, a re-indent, `sha256 arm:`/`intel:` in place of one string —
    and the rewrite becomes a no-op, `git diff --cached --quiet` finds nothing staged, the step
    takes its "cask already at" branch and records outcome=published over a cask still naming the
    PREVIOUS version. The gate then opens for a release Homebrew never got, which is the failure it
    exists to prevent reached by a different route. So the file is read back afterwards.

    Deny-by-default, and fail-CLOSED: every assertion below names a way the read-back could be
    present in the YAML and still not stop a bad release. `-F` is part of the contract, not a
    stylistic detail — the version's dots are regex metacharacters, so a basic-regex grep for
    `2.1.0` is satisfied by a cask reading `2X1Y0`. So is the hard exit: a give_up() here would
    record the very outcome that lets the dispatch through.

    The step is located by its shell body via SIDE_EFFECTS["homebrew"], as the check above does, so
    renaming it cannot quietly retire this. Comment lines are dropped before scanning for shell
    constructs — like the job_workflow_sha, --generate-notes and `exit 0` checks, the comments that
    RECORD this mistake must stay free to name it, `::error::` and `-F` included.
    """
    hits = [(i, s) for i, s in enumerate(steps)
            if SIDE_EFFECTS["homebrew"].search(s.get("run") or "")]
    check("exactly one step writes the Homebrew cask (read-back check)", len(hits) == 1,
          [step_label(i, s) for i, s in hits])
    if len(hits) != 1:
        return
    lines = [l for l in (hits[0][1].get("run") or "").splitlines()
             if not l.lstrip().startswith("#")]
    code = "\n".join(lines)

    def line_of(pattern):
        return next((n for n, l in enumerate(lines) if re.search(pattern, l)), None)

    # The premise. If the rewrite is no longer a sed, the anchoring this check guards against is
    # gone too, and the assertions below would be pinning a hazard that no longer exists.
    sed = line_of(r"sed -i")
    check("the cask bump still rewrites the recipe with sed", sed is not None,
          "no `sed -i` in the cask step — has the bump been rewritten? revisit this check")

    # The read-back itself: a FIXED-STRING, quiet grep of the recipe. Dropping -F, or grepping
    # something other than "$CASK", fails here.
    verify = line_of(r'grep\s+-(?:[A-Za-z]*F[A-Za-z]*q|[A-Za-z]*q[A-Za-z]*F)[A-Za-z]*\s.*"\$CASK"')
    check("the cask is read back with a fixed-string (-F) grep after the rewrite",
          verify is not None,
          "no `grep -Fq ... \"$CASK\"` in the cask step: a sed that matched nothing exits 0, so "
          "without this the step reports published over an unchanged cask")

    # Asserted through one helper, factored like give_up() and publish_appcast_to for the same
    # reason: two hand-written grep/error blocks is how one of them loses the exit.
    needles = re.findall(r'^\s*require_cask_line\s+"(.*)"\s*$', code, re.M)
    check("the read-back goes through one shared helper, called for each field",
          len(needles) == 2, needles)
    check("...one call requires the version being released", any("${VERSION}" in n for n in needles),
          needles)
    # Not redundant with the version call: a reformat that hides only the sha256 pattern still
    # STAGES the version bump, so the PR opens and auto-merges, and `brew upgrade` then dies on a
    # checksum mismatch against the previous build's sha. The version check cannot see that.
    check("...the other requires the sha256 just computed for this zip",
          any("${SHA}" in n for n in needles), needles)

    helper = re.search(r"^require_cask_line\(\)\s*\{(.*?)^\}$", code, re.S | re.M)
    check("the helper is defined in the cask step's own shell", helper is not None,
          "no `require_cask_line() { ... }` block")
    if helper is not None:
        hb = helper.group(1)
        # A reformatted tap is a bug someone must fix, so this fails the run. Softened to a
        # warning, or routed through give_up(), it would report an outcome and carry on: give_up
        # records gave-up, which is honest but wrong here, and a bare warning + exit 0 would fall
        # through to outcome=published, which is the lie this whole check exists to catch.
        check("a failed read-back is an ::error::, not a warning", "::error::" in hb, hb.strip())
        check("...and is not softened to a ::warning::", "::warning::" not in hb, hb.strip())
        check("...and exits nonzero rather than continuing to outcome=published",
              re.search(r"\bexit\s+[1-9][0-9]*\b", hb) is not None
              and re.search(r"\bexit\s+0\b", hb) is None, hb.strip())
        check("...and does not route through give_up(), which would record an outcome and pass",
              "give_up" not in hb, hb.strip())

    # Position: after the rewrite it verifies, and before anything is staged, committed or
    # reported. Verifying after the commit would still publish; verifying before the sed would
    # check the state the sed was meant to change.
    calls = [n for n, l in enumerate(lines) if re.search(r"^\s*require_cask_line\s+\"", l)]
    staged = line_of(r"\bgit add\b")
    published = line_of(r"outcome=published")
    check("the tap staging and the published outcome are both still recognised",
          staged is not None and published is not None, f"git add {staged}, published {published}")
    if calls and sed is not None and staged is not None and published is not None:
        check("the read-back runs after the sed it verifies", min(calls) > sed,
              f"sed at {sed}, first read-back at {min(calls)}")
        check("...and before the bump is staged or reported published",
              max(calls) < staged and max(calls) < published,
              f"last read-back at {max(calls)}, git add at {staged}, published at {published}")


def check_tap_token_preflight(steps, gate_idx):
    """A dead PUBLIC_RELEASE_TOKEN must stop the run before anything is published.

    ClipMenu v2.22.0 published its Release and appcast, then failed at the cask bump on a dead
    token. The pre-flight only prevents that while it sits after the gate and ahead of every side
    effect, and only while a failure is fatal.
    """
    hits = [(i, s) for i, s in enumerate(steps)
            if ".release-ci/scripts/tap-token-preflight.sh" in (s.get("run") or "")]
    check("exactly one step runs the tap token pre-flight", len(hits) == 1,
          [step_label(i, s) for i, s in hits])
    if len(hits) != 1:
        return
    idx, step = hits[0]
    if gate_idx is not None:
        check("the gate precedes the tap token pre-flight", idx > gate_idx,
              f"gate {gate_idx}, pre-flight {idx}")
    effects = [i for i, s in enumerate(steps)
               if any(p.search(s.get("run") or "") for p in SIDE_EFFECTS.values())]
    check("the tap token pre-flight precedes every side-effecting step",
          bool(effects) and idx < min(effects), f"pre-flight {idx}, first side effect {effects[:1]}")
    check("the tap token pre-flight is passed PUBLIC_RELEASE_TOKEN",
          "secrets.PUBLIC_RELEASE_TOKEN" in str((step.get("env") or {}).get("PUBLIC_RELEASE_TOKEN")),
          step.get("env"))
    check("the tap token pre-flight is skipped on a verification-only run",
          bool(GUARD_RE.search(str(step.get("if") or ""))), f"if: {step.get('if')!r}")
    check("the tap token pre-flight is not made non-fatal",
          "|| true" not in (step.get("run") or "") and step.get("continue-on-error") is None,
          f"continue-on-error={step.get('continue-on-error')!r}")


# The four Yahoo! KeyKey 2 input modes, as the staged Install.txt names them.
KEYKEY_MODES = ("倉頡 (Cangjie)", "速成 (Simplex)", "注音 (Zhuyin)", "拼音 (Pinyin)")

# Install.txt as the workflow stages it, pinned whole so a change to any other line shows up too.
KEYKEY_INSTALL_TXT = """\
Yahoo! KeyKey 2 — Install

Install from this zip by copying the app into your Input Methods folder:

1. Copy "YahooKeyKey2.app" into your Input Methods folder:
       ~/Library/Input Methods/
   (Create the folder if it does not exist. No admin password needed.)

2. Log out and log back in. macOS only scans input methods at login.

3. Open System Settings > Keyboard > Input Sources > "+",
   choose Traditional Chinese, and add any of the Yahoo! KeyKey 2 modes:
       倉頡 (Cangjie)   速成 (Simplex)   注音 (Zhuyin)   拼音 (Pinyin)

4. Switch input source with Ctrl-Space and start typing.
"""


def check_keykey_install_txt(steps):
    """Render the Install.txt the zip step stages for KeyKey and check what it says.

    The text is written by printf lines inside the `Zip notarized app` step, so the check renders
    those lines rather than searching the YAML for a phrase. Issue #39: the mode line named
    three of KeyKey's four input modes and left out 注音 (Zhuyin).
    """
    zips = [s for s in steps if s.get("name") == "Zip notarized app"]
    check("exactly one 'Zip notarized app' step", len(zips) == 1, [s.get("name") for s in steps])
    if len(zips) != 1:
        return
    run = zips[0].get("run") or ""
    block = re.search(r'^( *)\{\n.*?^\1\} > "\$STAGE/Install\.txt"$', run, re.MULTILINE | re.DOTALL)
    check("the zip step writes Install.txt from one { ... } block", block is not None)
    if block is None:
        return
    env = (zips[0].get("env") or {}).get("STAGE_INSTALL_TXT")
    check("the zip step reads STAGE_INSTALL_TXT from inputs.stage_install_txt",
          env == "${{ inputs.stage_install_txt }}", env)
    # The `if` must open directly above the block, so the block cannot sit in some other branch.
    before = run[:block.start()].rstrip().splitlines()
    check("Install.txt is staged only when stage_install_txt is true",
          bool(before) and before[-1].strip() == 'if [ "$STAGE_INSTALL_TXT" = "true" ]; then',
          before[-1:] if before else before)
    # Render it the way bash would: `printf '%s\n' ARG...` prints each argument on its own line,
    # and with no argument at all it still prints one empty line.
    # Any other command inside the block fails the check rather than being skipped.
    body = block.group(0).splitlines()[1:-1]
    rendered, unknown = "", []
    for line in body:
        words = shlex.split(line)
        if words[:2] != ["printf", "%s\\n"]:
            unknown.append(line.strip())
            continue
        rendered += "".join(w + "\n" for w in (words[2:] or [""]))
    check("the Install.txt block is only printf '%s\\n' lines", not unknown, unknown)
    for mode in KEYKEY_MODES:
        check(f"the rendered Install.txt lists {mode}", mode in rendered)
    check("the rendered Install.txt matches the pinned text", rendered == KEYKEY_INSTALL_TXT, rendered)


if __name__ == "__main__":
    sys.exit(main())
