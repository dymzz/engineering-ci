"""Trusted policy publication, first receipt, rollback guards and per-asset decisions."""

import copy
import datetime as dt
import hashlib
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from test_release_manifest import HEAD, REPOSITORY, TAG, make_manifest
from test_release_verification import API

from engineering_ci import security_policy as policy
from engineering_ci.github_cli import ApiError
from engineering_ci.release import manifest as evidence

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "config/security-policy.example.json"
NOW = dt.datetime(2026, 10, 24, 12, 0, tzinfo=dt.UTC)


def published_manifest():
    value = make_manifest()
    value["release"]["release_url"] = (
        f"https://api.github.com/repos/{REPOSITORY}/releases/10"
    )
    evidence.validate(value, REPOSITORY, TAG, HEAD, published=True)
    return value


class PolicyAPI(API):
    """Controlled GitHub responses, using the real Release verifier."""

    def __init__(self, raw, envelope, manifest):
        super().__init__()
        self.tag = HEAD
        self.saved = copy.deepcopy(manifest)
        self.published = {
            "id": 10,
            "tag_name": TAG,
            "draft": False,
            "prerelease": False,
            "url": f"https://api.github.com/repos/{REPOSITORY}/releases/10",
            "html_url": f"https://github.com/{REPOSITORY}/releases/tag/{TAG}",
        }
        self.policy_assets = {
            21: ("security-policy.json", raw),
            22: (
                "security-policy.publication.json",
                policy.encode(envelope).encode("utf-8"),
            ),
        }

    def __call__(self, path, method="GET", data=None):
        result = super().__call__(path, method, data)
        if path.startswith("releases/10/assets?"):
            return result + [
                {
                    "id": identifier,
                    "name": name,
                    "size": len(raw),
                    "state": "uploaded",
                    "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
                }
                for identifier, (name, raw) in self.policy_assets.items()
            ]
        return result

    def download_bytes(self, asset_id):
        self.calls.append((f"releases/assets/{asset_id}", "GET", None))
        return self.policy_assets[asset_id][1]


def anchor(**overrides):
    value = {
        "schema_version": 1,
        "kind": policy.ANCHOR_KIND,
        "repository": REPOSITORY,
        "release_workflow": ".github/workflows/release.yml",
        "minimum_policy_revision": 1,
    }
    value.update(overrides)
    return value


def policy_document(revision=7, **overrides):
    value = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    value["revision"] = revision
    value["minimum_revision"] = min(overrides.pop("minimum_revision", 1), revision)
    value["publisher"] = {
        "repository": REPOSITORY,
        "workflow": ".github/workflows/release.yml",
    }
    value.update(overrides)
    return value


def policy_bytes(document=None):
    return policy.encode(document or policy_document()).encode("utf-8")


def receive(
    document=None,
    *,
    state,
    manifest=None,
    trust=None,
    bootstrap=True,
    now=NOW,
    publication=None,
):
    raw = policy_bytes(document)
    manifest = manifest or published_manifest()
    envelope = publication or policy.publish(raw, manifest, now=now)
    return policy.receive(
        raw,
        envelope,
        manifest,
        trust or anchor(),
        state,
        now=now,
        bootstrap=bootstrap,
        api=PolicyAPI(raw, envelope, manifest),
    )


class TestPolicyDocument:
    def test_example_policy_is_a_valid_publish_input(self):
        value = policy.load_policy(EXAMPLE.read_bytes())
        assert value["revision"] == 7
        assert value["minimum_revision"] == 1
        assert value["publisher"]["repository"] == "dymzz/engineering-ci"
        assert {rule["effect"] for rule in value["rules"]} == {"allow", "deny"}
        assert policy.digest(EXAMPLE.read_bytes()) == policy.digest(
            policy.encode(value).encode("utf-8")
        )

    def test_policy_rejects_unknown_fields_and_unsupported_schema(self):
        value = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        value["unexpected"] = True
        with pytest.raises(policy.PolicyError) as raised:
            policy.load_policy(json.dumps(value).encode("utf-8"))
        assert raised.value.code == "policy_document_invalid"

        value = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        value["schema_version"] = 2
        with pytest.raises(policy.PolicyError) as raised:
            policy.load_policy(json.dumps(value).encode("utf-8"))
        assert raised.value.code == "policy_schema_unsupported"

    def test_policy_rejects_invalid_effect_and_window(self):
        value = policy_document()
        value["rules"][0]["effect"] = "maybe"
        with pytest.raises(policy.PolicyError) as raised:
            policy.load_policy(json.dumps(value).encode("utf-8"))
        assert raised.value.code == "policy_document_invalid"

        value = policy_document(expires_at="2026-01-01T00:00:00Z")
        with pytest.raises(policy.PolicyError) as raised:
            policy.load_policy(json.dumps(value).encode("utf-8"))
        assert raised.value.code == "policy_window_invalid"


class TestPublication:
    def test_publication_binds_policy_bytes_to_a_published_release(self):
        manifest = published_manifest()
        raw = policy_bytes()
        envelope = policy.publish(raw, manifest, now=NOW)
        assert envelope["policy"]["sha256"] == policy.digest(raw)
        assert envelope["policy"]["size"] == len(raw)
        assert envelope["release"] == {
            "repository": manifest["repository"],
            "tag": manifest["release"]["tag"],
            "commit_sha": manifest["release"]["commit_sha"],
            "release_url": manifest["release"]["release_url"],
            "run_id": manifest["workflow"]["run_id"],
            "run_attempt": manifest["workflow"]["run_attempt"],
        }
        assert envelope["release_manifest_sha256"] == policy.digest(
            evidence.encode(manifest).encode("utf-8")
        )

    def test_publication_rejects_failed_or_unpublished_evidence(self):
        failed = published_manifest()
        failed["result"] = "failed"
        with pytest.raises(policy.PolicyError) as raised:
            policy.publish(policy_bytes(), failed, now=NOW)
        assert raised.value.code == "release_manifest_invalid"

        validation = make_manifest(mode="validation")
        validation["release"]["release_url"] = (
            f"https://api.github.com/repos/{REPOSITORY}/releases/9"
        )
        with pytest.raises(policy.PolicyError) as raised:
            policy.publish(policy_bytes(), validation, now=NOW)
        assert raised.value.code == "release_manifest_invalid"

    def test_publication_rejects_a_policy_claiming_another_publisher(self):
        value = policy_document()
        value["publisher"]["workflow"] = ".github/workflows/other.yml"
        with pytest.raises(policy.PolicyError) as raised:
            policy.publish(policy_bytes(value), published_manifest(), now=NOW)
        assert raised.value.code == "policy_publisher_mismatch"


class TestReceive:
    def test_bootstrap_writes_state_and_returns_a_snapshot(self, tmp_path):
        state = tmp_path / "state.json"
        snapshot = receive(state=state)
        assert snapshot["kind"] == policy.SNAPSHOT_KIND
        assert snapshot["policy"]["revision"] == 7
        assert snapshot["policy"]["sha256"] == policy.digest(policy_bytes())
        assert snapshot["release"]["repository"] == REPOSITORY
        assert snapshot["state"] == {"initialized": True, "previous_revision": None}
        saved = json.loads(state.read_text(encoding="utf-8"))
        assert saved["kind"] == policy.STATE_KIND
        assert saved["revision"] == 7
        assert saved["policy_sha256"] == snapshot["policy"]["sha256"]

    def test_receive_without_a_trusted_baseline_is_refused(self, tmp_path):
        with pytest.raises(policy.PolicyError) as raised:
            receive(state=tmp_path / "state.json", bootstrap=False)
        assert raised.value.code == "policy_state_missing"
        assert not (tmp_path / "state.json").exists()

    def test_untrusted_publisher_anchor_is_refused(self, tmp_path):
        with pytest.raises(policy.PolicyError) as raised:
            receive(state=tmp_path / "state.json", trust=anchor(repository="evil/fork"))
        assert raised.value.code == "publication_publisher_untrusted"

    def test_bootstrap_below_the_anchor_minimum_is_refused(self, tmp_path):
        with pytest.raises(policy.PolicyError) as raised:
            receive(
                state=tmp_path / "state.json",
                trust=anchor(minimum_policy_revision=8),
            )
        assert raised.value.code == "policy_below_minimum"
        assert not (tmp_path / "state.json").exists()

    def test_expired_and_not_yet_valid_policies_are_refused(self, tmp_path):
        expired = dt.datetime(2027, 12, 1, tzinfo=dt.UTC)
        with pytest.raises(policy.PolicyError) as raised:
            receive(state=tmp_path / "state.json", now=expired)
        assert raised.value.code == "policy_expired"

        future = dt.datetime(2020, 1, 1, tzinfo=dt.UTC)
        with pytest.raises(policy.PolicyError) as raised:
            receive(state=tmp_path / "state.json", now=future)
        assert raised.value.code == "policy_not_yet_valid"

    def test_same_revision_is_idempotent(self, tmp_path):
        state = tmp_path / "state.json"
        receive(state=state)
        saved = state.read_bytes()
        snapshot = receive(state=state)
        assert snapshot["state"] == {"initialized": False, "previous_revision": 7}
        assert state.read_bytes() == saved

    def test_rollback_and_same_revision_conflict_are_refused(self, tmp_path):
        state = tmp_path / "state.json"
        receive(state=state)
        with pytest.raises(policy.PolicyError) as raised:
            receive(policy_document(6), state=state)
        assert raised.value.code == "policy_rollback"

        changed = policy_document()
        changed["rules"].append(
            {
                "rule_id": "extra",
                "effect": "deny",
                "reason": "changed content",
                "asset": {"tool_id": "trivy"},
            }
        )
        with pytest.raises(policy.PolicyError) as raised:
            receive(changed, state=state)
        assert raised.value.code == "policy_digest_conflict"

    def test_revision_order_is_numeric_not_lexicographic(self, tmp_path):
        state = tmp_path / "state.json"
        receive(policy_document(9), state=state)
        snapshot = receive(policy_document(10), state=state)
        assert snapshot["state"]["previous_revision"] == 9
        with pytest.raises(policy.PolicyError) as raised:
            receive(policy_document(9), state=state)
        assert raised.value.code == "policy_rollback"

    def test_corrupt_state_is_not_silently_replaced(self, tmp_path):
        state = tmp_path / "state.json"
        state.write_text('{"schema_version": 1, "kind": "wrong"}', encoding="utf-8")
        with pytest.raises(policy.PolicyError) as raised:
            receive(state=state)
        assert raised.value.code == "policy_state_corrupt"
        assert json.loads(state.read_text(encoding="utf-8"))["kind"] == "wrong"

    def test_failed_receive_keeps_the_previous_state(self, tmp_path):
        state = tmp_path / "state.json"
        receive(state=state)
        before = state.read_bytes()
        expired = dt.datetime(2027, 12, 1, tzinfo=dt.UTC)
        with pytest.raises(policy.PolicyError):
            receive(policy_document(8), state=state, now=expired)
        assert state.read_bytes() == before
        assert not list(tmp_path.glob("*.tmp"))


class TestDecision:
    def snapshot(self, tmp_path, document=None):
        return receive(document, state=tmp_path / "state.json")

    def asset(self, **overrides):
        value = {
            "tool_id": "osv-scanner",
            "access_id": "dependency-security",
            "version": "2.6.0",
            "platform": {"os": "linux", "arch": "x86_64"},
            "source": "https://github.com/google/osv-scanner/releases/download/v2.6.0/osv-scanner_linux_amd64",
            "digest": "ca69b3d3cd08f889a49dc0a383122f71cc528b83803671df5fd874d97485b108",
        }
        value.update(overrides)
        return value

    def test_deny_overrides_allow_even_for_a_complete_asset(self, tmp_path):
        snapshot = self.snapshot(tmp_path)
        decision = policy.decide(
            snapshot,
            self.asset(version="3.0.0"),
            state_path=tmp_path / "state.json",
            selection_id="selection-1",
            selection_policy_revision="caller-policy-1",
            protected_profile="ci-security",
            now=NOW,
        )
        assert decision["decision"] == "deny"
        assert decision["allowed"] is False
        assert decision["rule_id"] == "deny-osv-3"

    def test_allowed_asset_carries_policy_and_selection_identities(self, tmp_path):
        snapshot = self.snapshot(tmp_path)
        decision = policy.decide(
            snapshot,
            self.asset(),
            state_path=tmp_path / "state.json",
            selection_id="selection-1",
            selection_policy_revision="caller-policy-1",
            protected_profile="ci-security",
            now=NOW,
        )
        assert decision["decision"] == "allow"
        assert decision["allowed"] is True
        assert decision["rule_id"] == "allow-osv-2.6.0"
        assert decision["policy"]["revision"] == 7
        assert decision["policy"]["sha256"] == snapshot["policy"]["sha256"]
        assert decision["selection"] == {
            "selection_id": "selection-1",
            "policy_revision": "caller-policy-1",
        }

    def test_unmatched_protected_asset_is_unknown_not_allowed(self, tmp_path):
        snapshot = self.snapshot(tmp_path)
        decision = policy.decide(
            snapshot,
            self.asset(tool_id="unknown-tool"),
            state_path=tmp_path / "state.json",
            selection_id="selection-1",
            protected_profile="ci-security",
            now=NOW,
        )
        assert decision["decision"] == "unknown"
        assert decision["allowed"] is False
        assert decision["reason"] == "no_matching_rule"

    def test_protected_profile_must_be_covered_by_the_snapshot(self, tmp_path):
        snapshot = self.snapshot(tmp_path)
        decision = policy.decide(
            snapshot,
            self.asset(),
            state_path=tmp_path / "state.json",
            selection_id="selection-1",
            protected_profile="ci-release",
            now=NOW,
        )
        assert decision["decision"] == "unknown"
        assert decision["reason"] == "protected_profile_not_covered"
        assert decision["allowed"] is False

    def test_new_policy_can_authorize_an_older_tool_version(self, tmp_path):
        state = tmp_path / "state.json"
        receive(policy_document(7), state=state)
        document = policy_document(8)
        document["rules"] = [
            {
                "rule_id": "allow-older-osv",
                "effect": "allow",
                "reason": "approved rollback of the scanner",
                "asset": {
                    "tool_id": "osv-scanner",
                    "version": "2.5.0",
                    "platform": {"os": "linux", "arch": "x86_64"},
                },
            }
        ]
        snapshot = receive(document, state=state)
        decision = policy.decide(
            snapshot,
            self.asset(version="2.5.0"),
            state_path=tmp_path / "state.json",
            selection_id="selection-2",
            protected_profile="ci-security",
            now=NOW,
        )
        assert decision["decision"] == "allow"
        assert decision["policy"]["revision"] == 8

    def test_expired_snapshot_is_not_usable_at_decision_time(self, tmp_path):
        snapshot = self.snapshot(tmp_path)
        decision = policy.decide(
            snapshot,
            self.asset(),
            state_path=tmp_path / "state.json",
            selection_id="selection-1",
            protected_profile="ci-security",
            now=dt.datetime(2027, 12, 1, tzinfo=dt.UTC),
        )
        assert decision["decision"] == "unknown"
        assert decision["reason"] == "policy_expired"
        assert decision["allowed"] is False


class TestCommandLine:
    def test_digest_command_prints_the_example_digest(self, capsys):
        assert policy.main(["digest", "--policy", str(EXAMPLE)]) == 0
        assert capsys.readouterr().out.strip() == policy.digest(EXAMPLE.read_bytes())


def test_unpublished_manifest_does_not_establish_publisher_trust(tmp_path):
    raw = policy_bytes()
    manifest = published_manifest()
    envelope = policy.publish(raw, manifest, now=NOW)
    with pytest.raises(policy.PolicyError, match="publication_untrusted"):
        policy.receive(
            raw,
            envelope,
            manifest,
            anchor(),
            tmp_path / "state.json",
            now=NOW,
            bootstrap=True,
            api=API(),
        )


def test_old_snapshot_cannot_override_an_accepted_revocation(tmp_path):
    state = tmp_path / "state.json"
    old = receive(state=state)
    revoked = policy_document(8)
    revoked["rules"][0]["effect"] = "deny"
    receive(revoked, state=state)
    decision = policy.decide(
        old,
        TestDecision().asset(),
        state_path=state,
        selection_id="revoked-selection",
        protected_profile="ci-security",
        now=NOW,
    )
    assert decision["allowed"] is False


def test_concurrent_receive_cannot_lower_the_accepted_revision(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    receive(state=state)
    higher_waiting, release_higher = threading.Event(), threading.Event()
    original = policy._write_state
    failures = []

    def controlled_write(path, value):
        if value["revision"] == 9:
            higher_waiting.set()
            assert release_higher.wait(5)
        original(path, value)

    def higher():
        try:
            receive(policy_document(9), state=state)
        except policy.PolicyError as error:
            failures.append(error.code)

    monkeypatch.setattr(policy, "_write_state", controlled_write)
    thread = threading.Thread(target=higher)
    thread.start()
    assert higher_waiting.wait(5)
    try:
        with pytest.raises(policy.PolicyError, match="policy_state_busy"):
            receive(policy_document(8), state=state)
    finally:
        release_higher.set()
        thread.join(3)
    assert not thread.is_alive()
    assert json.loads(state.read_text(encoding="utf-8"))["revision"] == 9
    assert not failures
    with pytest.raises(policy.PolicyError, match="policy_rollback"):
        receive(policy_document(8), state=state)


def test_modified_snapshot_cannot_reuse_a_saved_policy_digest(tmp_path):
    state = tmp_path / "state.json"
    snapshot = receive(state=state)
    snapshot["policy"]["rules"][1]["effect"] = "allow"
    with pytest.raises(policy.PolicyError, match="policy_snapshot_invalid"):
        policy.decide(
            snapshot,
            TestDecision().asset(version="3.0.0"),
            state_path=state,
            selection_id="modified",
            now=NOW,
        )


def test_missing_state_cannot_authorize_an_old_snapshot(tmp_path):
    state = tmp_path / "state.json"
    snapshot = receive(state=state)
    state.unlink()
    with pytest.raises(policy.PolicyError, match="policy_state_missing"):
        policy.decide(
            snapshot,
            TestDecision().asset(),
            state_path=state,
            selection_id="lost-state",
            now=NOW,
        )


@pytest.mark.parametrize(
    "failure", ["missing", "changed_bytes", "draft", "wrong_digest", "partial"]
)
def test_receive_requires_exact_assets_on_the_verified_release(
    tmp_path, failure, monkeypatch
):
    raw, manifest = policy_bytes(), published_manifest()
    envelope = policy.publish(raw, manifest, now=NOW)
    api = PolicyAPI(raw, envelope, manifest)
    if failure == "missing":
        del api.policy_assets[21]
    elif failure == "changed_bytes":
        monkeypatch.setattr(
            api,
            "download_bytes",
            lambda asset_id: b"x" + api.policy_assets[asset_id][1][1:],
        )
    elif failure == "draft":
        api.published["draft"] = True
    else:
        original = api.__class__.__call__

        def changed(self, path, method="GET", data=None):
            result = original(self, path, method, data)
            if path.startswith("releases/10/assets?"):
                result[-1]["digest" if failure == "wrong_digest" else "state"] = (
                    "sha256:" + "0" * 64 if failure == "wrong_digest" else "starter"
                )
            return result

        monkeypatch.setattr(PolicyAPI, "__call__", changed)
    state = tmp_path / "state.json"
    with pytest.raises(policy.PolicyError, match="publication_untrusted"):
        policy.receive(
            raw, envelope, manifest, anchor(), state, now=NOW, bootstrap=True, api=api
        )
    assert not state.exists()
    assert not api.writes


def test_network_unavailable_preserves_the_accepted_state(tmp_path):
    state = tmp_path / "state.json"
    receive(state=state)
    before = state.read_bytes()
    raw, manifest = policy_bytes(policy_document(8)), published_manifest()
    envelope = policy.publish(raw, manifest, now=NOW)

    def unavailable(*args, **kwargs):
        raise ApiError(503)

    with pytest.raises(policy.PolicyError, match="publication_unavailable"):
        policy.receive(
            raw, envelope, manifest, anchor(), state, now=NOW, api=unavailable
        )
    assert state.read_bytes() == before


def test_raw_policy_whitespace_keeps_authenticated_snapshot_identity(tmp_path):
    raw = json.dumps(policy_document(), separators=(",", ":")).encode()
    manifest = published_manifest()
    envelope = policy.publish(raw, manifest, now=NOW)
    api = PolicyAPI(raw, envelope, manifest)
    state = tmp_path / "state.json"
    snapshot = policy.receive(
        raw, envelope, manifest, anchor(), state, now=NOW, bootstrap=True, api=api
    )
    assert snapshot["policy"]["sha256"] == policy.digest(raw)
    assert policy.decide(
        snapshot,
        TestDecision().asset(),
        state_path=state,
        selection_id="raw-bytes",
        now=NOW,
    )["allowed"]
    assert api.writes == []
    assert any(path == "actions/runs/123/attempts/1" for path, _, _ in api.calls)
    assert any(path == "releases/assets/21" for path, _, _ in api.calls)


def test_replace_failure_does_not_modify_the_previous_state(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    receive(state=state)
    before = state.read_bytes()

    def failed_replace(*args):
        raise OSError("injected replace failure")

    monkeypatch.setattr(policy.os, "replace", failed_replace)
    with pytest.raises(OSError, match="injected"):
        receive(policy_document(8), state=state)
    assert state.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))


def test_clearable_tool_cache_is_not_the_rollback_baseline(tmp_path):
    state = tmp_path / "protected-policy" / "state.json"
    receive(policy_document(8), state=state)
    cached = tmp_path / ".cache" / "tools" / "payload"
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"cached tool")
    cached.unlink()
    with pytest.raises(policy.PolicyError, match="policy_rollback"):
        receive(policy_document(7), state=state)
    assert policy.load_state(state.read_bytes())["revision"] == 8


def test_receiver_lock_is_enforced_between_processes(tmp_path):
    state = tmp_path / "state.json"
    script = """import sys
sys.path.insert(0, sys.argv[1])
from engineering_ci import security_policy as p
try:
    with p._state_lock(sys.argv[2]):
        raise SystemExit('unexpected lock acquisition')
except p.PolicyError as error:
    assert error.code == 'policy_state_busy'
    print(error.code)
"""
    with policy._state_lock(state):
        result = subprocess.run(
            [sys.executable, "-c", script, str(ROOT / "src"), str(state)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "policy_state_busy"


def test_cli_receive_and_decide_use_the_same_protected_state(
    tmp_path, monkeypatch, capsys
):
    raw, manifest = policy_bytes(), published_manifest()
    envelope = policy.publish(raw, manifest, now=NOW)
    api = PolicyAPI(raw, envelope, manifest)
    monkeypatch.setattr(policy, "GitHub", lambda repository: api)
    monkeypatch.setattr(policy, "_now", lambda value=None: NOW)
    inputs = {
        "policy": json.loads(raw),
        "publication": envelope,
        "release-manifest": manifest,
        "anchor": anchor(),
        "asset": TestDecision().asset(),
    }
    paths = {}
    for name, value in inputs.items():
        paths[name] = tmp_path / (name + ".json")
        paths[name].write_bytes(policy.encode(value).encode("utf-8"))
    state = tmp_path / "protected-policy" / "state.json"
    args = ["receive", "--state", str(state), "--bootstrap"]
    for name in ("policy", "publication", "release-manifest", "anchor"):
        args.extend(["--" + name, str(paths[name])])
    assert policy.main(args) == 0
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(capsys.readouterr().out, encoding="utf-8")
    assert (
        policy.main(
            [
                "decide",
                "--snapshot",
                str(snapshot),
                "--asset",
                str(paths["asset"]),
                "--state",
                str(state),
                "--selection-id",
                "cli-selection",
                "--protected-profile",
                "ci-security",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["allowed"] is True


class TestStage04S1WireAcceptanceAndToolAdmission:
    def test_parse_policy_wire_preserves_distinct_digests_and_subsecond_utc_precision(
        self, tmp_path
    ):
        doc = policy_document(
            issued_at="2026-10-24T12:00:00.125Z",
            not_before="2026-10-24T12:00:00.250Z",
            expires_at="2026-10-24T12:00:00.750Z",
        )
        compact_raw = json.dumps(doc, separators=(",", ":")).encode("utf-8")
        parsed = policy.parse_policy_wire(compact_raw, expected_kind="policy")
        assert parsed.kind == policy.POLICY_KIND
        assert parsed.raw_sha256 == policy.digest(compact_raw)
        assert parsed.canonical_sha256 == policy.digest(policy.encode(parsed.document))
        assert parsed.raw_sha256 != parsed.canonical_sha256
        assert parsed.document["issued_at"] == "2026-10-24T12:00:00.125Z"
        assert parsed.document["not_before"] == "2026-10-24T12:00:00.25Z"
        assert parsed.document["expires_at"] == "2026-10-24T12:00:00.75Z"

        # Strict wire rejects duplicate keys and non-finite numbers.
        with pytest.raises(policy.PolicyError, match="policy_document_invalid"):
            policy.parse_policy_wire(
                b'{"revision": 1, "revision": 2}', expected_kind="policy"
            )
        with pytest.raises(policy.PolicyError, match="policy_document_invalid"):
            policy.parse_policy_wire(b'{"revision": NaN}', expected_kind="policy")

        # Same-second sub-second boundaries are honored accurately during receive and admission.
        state = tmp_path / "state.json"
        before = dt.datetime(2026, 10, 24, 12, 0, 0, 100_000, tzinfo=dt.UTC)
        within = dt.datetime(2026, 10, 24, 12, 0, 0, 500_000, tzinfo=dt.UTC)
        exact_end = dt.datetime(2026, 10, 24, 12, 0, 0, 750_000, tzinfo=dt.UTC)
        after = dt.datetime(2026, 10, 24, 12, 0, 0, 750_001, tzinfo=dt.UTC)

        with pytest.raises(policy.PolicyError, match="policy_not_yet_valid"):
            receive(doc, state=state, now=before)
        snapshot = receive(doc, state=state, now=within)
        assert snapshot["verified_at"] == "2026-10-24T12:00:00.5Z"
        assert json.loads(state.read_text(encoding="utf-8"))["accepted_at"] == (
            "2026-10-24T12:00:00.5Z"
        )

        asset = TestDecision().asset()
        assert (
            policy.evaluate_tool_admission(
                snapshot,
                asset,
                state_path=state,
                selection_id="subsec",
                protected_profile="ci-security",
                now=before,
            ).reason
            == "policy_not_yet_valid"
        )
        admitted = policy.evaluate_tool_admission(
            snapshot,
            asset,
            state_path=state,
            selection_id="subsec",
            protected_profile="ci-security",
            now=exact_end,
        )
        assert admitted.allowed is True
        assert admitted.evaluated_at == "2026-10-24T12:00:00.75Z"
        expired = policy.evaluate_tool_admission(
            snapshot,
            asset,
            state_path=state,
            selection_id="subsec",
            protected_profile="ci-security",
            now=after,
        )
        assert expired.allowed is False
        assert expired.reason == "policy_expired"

    def test_evaluate_acceptance_enforces_complete_stored_identity_and_preserves_accepted_at(
        self, tmp_path
    ):
        state_path = tmp_path / "state.json"
        first_now = dt.datetime(2026, 10, 24, 12, 0, 0, tzinfo=dt.UTC)
        later_now = dt.datetime(2026, 10, 24, 13, 0, 0, tzinfo=dt.UTC)
        raw = policy_bytes()
        doc = policy.load_policy(raw)
        manifest = published_manifest()
        envelope = policy.publish(raw, manifest, now=first_now)
        pub_bytes = policy.encode(envelope).encode("utf-8")
        pub_sha = policy.digest(pub_bytes)

        boot = policy.evaluate_acceptance(
            doc, envelope, pub_sha, None, now=first_now, bootstrap=True
        )
        assert boot.action == "bootstrap"
        assert boot.next_state is not None
        assert boot.next_state["accepted_at"] == "2026-10-24T12:00:00Z"

        # Valid same-revision re-receipt is idempotent and must not rewrite accepted_at.
        idem = policy.evaluate_acceptance(
            doc, envelope, pub_sha, boot.next_state, now=later_now, bootstrap=False
        )
        assert idem.action == "idempotent"
        assert idem.next_state is None

        # Same revision + same policy_sha256 + same publication_sha256 but mismatched
        # stored release identity or snapshot digest must be rejected as conflict.
        release_conflict_state = copy.deepcopy(boot.next_state)
        release_conflict_state["release"]["run_id"] = 999
        with pytest.raises(policy.PolicyError, match="policy_release_conflict"):
            policy.evaluate_acceptance(
                doc,
                envelope,
                pub_sha,
                release_conflict_state,
                now=later_now,
            )

        snapshot_conflict_state = copy.deepcopy(boot.next_state)
        snapshot_conflict_state["snapshot_sha256"] = "0" * 64
        with pytest.raises(policy.PolicyError, match="policy_snapshot_conflict"):
            policy.evaluate_acceptance(
                doc,
                envelope,
                pub_sha,
                snapshot_conflict_state,
                now=later_now,
            )

        # Admission uses the same complete stored identity predicate.
        snapshot = receive(state=state_path, now=first_now)
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        saved_state["release"]["run_id"] = 999
        state_path.write_text(policy.encode(saved_state), encoding="utf-8")
        with pytest.raises(policy.PolicyError, match="policy_snapshot_invalid"):
            policy.evaluate_tool_admission(
                snapshot,
                TestDecision().asset(),
                state_path=state_path,
                selection_id="release-conflict",
                now=later_now,
            )

    def test_receive_verified_policy_rejects_raw_dict_and_self_authorization(
        self, tmp_path
    ):
        from engineering_ci.release import evidence as release_evidence

        raw = policy_bytes()
        manifest = published_manifest()
        # Historical v1 manifest legally omitting an artifact digest stays readable.
        manifest["artifacts"][0]["digest"] = None
        envelope = policy.publish(raw, manifest, now=NOW)
        api = PolicyAPI(raw, envelope, manifest)
        proof = release_evidence.read_published_release(
            api,
            REPOSITORY,
            TAG,
            head=HEAD,
            required_assets=(
                "security-policy.json",
                "security-policy.publication.json",
            ),
            allow_draft=False,
        )
        assert proof is not None
        assert proof.original_evidence is not None
        assert proof.original_evidence.artifact_digests_complete is False

        # Raw caller dict is never accepted as publication authority.
        with pytest.raises(policy.PolicyError, match="publication_untrusted"):
            policy.receive_verified_policy(
                raw,
                envelope,
                {"status": "published", "manifest": manifest},  # type: ignore[arg-type]
                anchor(),
                tmp_path / "dict-state.json",
                now=NOW,
                bootstrap=True,
            )

        # Current candidate SHA cannot self-authorize from its own policy release.
        with pytest.raises(
            policy.PolicyError, match="policy_self_authorization_forbidden"
        ):
            policy.receive_verified_policy(
                raw,
                envelope,
                proof,
                anchor(),
                tmp_path / "self-auth-state.json",
                now=NOW,
                bootstrap=True,
                current_candidate_sha=HEAD,
            )

        # Independent historical release proof is accepted for another candidate SHA.
        state = tmp_path / "ok-state.json"
        snapshot = policy.receive_verified_policy(
            raw,
            envelope,
            proof,
            anchor(),
            state,
            now=NOW,
            bootstrap=True,
            current_candidate_sha="b" * 40,
        )
        assert snapshot["policy"]["revision"] == 7

    def test_evaluate_tool_admission_binds_prepared_asset_binary_and_platform(
        self, tmp_path
    ):
        from engineering_ci import tool_assets

        state = tmp_path / "state.json"
        binary = tmp_path / "osv-scanner"
        binary.write_bytes(b"real-osv-scanner-binary")
        binary_sha = hashlib.sha256(binary.read_bytes()).hexdigest()
        artifact_sha = (
            "ca69b3d3cd08f889a49dc0a383122f71cc528b83803671df5fd874d97485b108"
        )
        snapshot = receive(state=state, now=NOW)

        prepared = tool_assets.bind_prepared_asset(
            tool_assets.ToolAssetRef(
                tool_id="osv-scanner",
                tool_id_source="eci_pinned_asset",
                version="2.6.0",
                platform="linux/amd64",
                source="https://github.com/google/osv-scanner/releases/download/v2.6.0/osv-scanner_linux_amd64",
                artifact_sha256=artifact_sha,
            ),
            tool_assets.ToolAccessRef(
                access_id="osv-scanner/scan",
                authority="eci_local_entry",
                tool_id="osv-scanner",
            ),
            executable_path=str(binary),
            executable_sha256=binary_sha,
        )

        # Valid PreparedToolAsset + intact on-disk binary + matching platform -> allow.
        allowed = policy.evaluate_tool_admission(
            snapshot,
            prepared,
            state_path=state,
            selection_id="sel-1",
            protected_profile="ci-security",
            now=NOW,
            observed_platform="linux/x86_64",
            verify_executable=True,
            current_candidate_sha="b" * 40,
        )
        assert allowed.allowed is True
        assert allowed.decision == "allow"
        assert allowed.rule_id == "allow-osv-2.6.0"
        assert allowed.executable_sha256 == binary_sha
        assert allowed.tool_id_source == "eci_pinned_asset"

        # PreparedToolAsset alone (even if caller forges admission_verified=True) never grants allow.
        unmatched = tool_assets.PreparedToolAsset(
            asset=tool_assets.ToolAssetRef(
                tool_id="other-tool",
                tool_id_source="eci_pinned_asset",
                version="1.0.0",
                platform="linux/amd64",
                source="https://example.invalid/other",
                artifact_sha256=artifact_sha,
            ),
            access=tool_assets.ToolAccessRef(
                access_id="other/check",
                authority="eci_local_entry",
                tool_id="other-tool",
            ),
            tool_identity=prepared.tool_identity,
            cache_scope="tool_install_cache",
            executable_path=str(binary),
            executable_sha256=binary_sha,
            admission_ref="forged:allow",
            admission_verified=True,
        )
        forged_result = policy.evaluate_tool_admission(
            snapshot,
            unmatched,
            state_path=state,
            selection_id="sel-forged",
            protected_profile="ci-security",
            now=NOW,
        )
        assert forged_result.allowed is False
        assert forged_result.decision == "unknown"
        assert forged_result.reason == "no_matching_rule"

        # Runtime platform swap fails closed as deny.
        swapped_platform = policy.evaluate_tool_admission(
            snapshot,
            prepared,
            state_path=state,
            selection_id="sel-platform",
            protected_profile="ci-security",
            now=NOW,
            observed_platform="darwin/arm64",
        )
        assert swapped_platform.allowed is False
        assert swapped_platform.decision == "deny"
        assert swapped_platform.reason == "asset_platform_mismatch"

        # Substituting binary bytes on disk fails closed as deny.
        binary.write_bytes(b"tampered-binary-bytes")
        swapped_binary = policy.evaluate_tool_admission(
            snapshot,
            prepared,
            state_path=state,
            selection_id="sel-binary",
            protected_profile="ci-security",
            now=NOW,
            verify_executable=True,
        )
        assert swapped_binary.allowed is False
        assert swapped_binary.decision == "deny"
        assert swapped_binary.reason == "executable_digest_mismatch"

        # Missing binary fails closed as unknown.
        binary.unlink()
        missing_binary = policy.evaluate_tool_admission(
            snapshot,
            prepared,
            state_path=state,
            selection_id="sel-missing",
            protected_profile="ci-security",
            now=NOW,
            verify_executable=True,
        )
        assert missing_binary.allowed is False
        assert missing_binary.decision == "unknown"
        assert missing_binary.reason == "executable_unreadable"

        # Self-authorization against the policy's own release commit SHA is refused.
        self_auth = policy.evaluate_tool_admission(
            snapshot,
            prepared,
            state_path=state,
            selection_id="sel-self",
            protected_profile="ci-security",
            now=NOW,
            current_candidate_sha=HEAD,
        )
        assert self_auth.allowed is False
        assert self_auth.decision == "unknown"
        assert self_auth.reason == "policy_self_authorization_forbidden"

    def test_single_pass_reducer_preserves_deny_precedence_and_first_allow_order(
        self, tmp_path
    ):
        state = tmp_path / "state.json"
        doc = policy_document(
            rules=[
                {
                    "rule_id": "allow-first",
                    "effect": "allow",
                    "reason": "first allow",
                    "asset": {"tool_id": "osv-scanner", "version": "2.6.0"},
                },
                {
                    "rule_id": "allow-second",
                    "effect": "allow",
                    "reason": "second allow",
                    "asset": {"tool_id": "osv-scanner"},
                },
                {
                    "rule_id": "deny-later",
                    "effect": "deny",
                    "reason": "later deny wins",
                    "asset": {"tool_id": "osv-scanner", "version": "3.0.0"},
                },
            ]
        )
        snapshot = receive(doc, state=state, now=NOW)
        # Matches allow-first and allow-second -> picks allow-first.
        allow_res = policy.evaluate_tool_admission(
            snapshot,
            TestDecision().asset(version="2.6.0"),
            state_path=state,
            selection_id="order-1",
            protected_profile="ci-security",
            now=NOW,
        )
        assert allow_res.allowed is True
        assert allow_res.rule_id == "allow-first"

        # Matches allow-second before deny-later -> deny-later still wins.
        deny_res = policy.evaluate_tool_admission(
            snapshot,
            TestDecision().asset(version="3.0.0"),
            state_path=state,
            selection_id="order-2",
            protected_profile="ci-security",
            now=NOW,
        )
        assert deny_res.allowed is False
        assert deny_res.decision == "deny"
        assert deny_res.rule_id == "deny-later"

    def test_platform_alias_normalization_consistent_across_rules_and_assets(
        self, tmp_path
    ):
        from engineering_ci import tool_assets

        state = tmp_path / "state.json"
        doc = policy_document(
            rules=[
                {
                    "rule_id": "allow-osv-any",
                    "effect": "allow",
                    "reason": "broad allow",
                    "asset": {"tool_id": "osv-scanner", "version": "2.6.0"},
                },
                {
                    "rule_id": "deny-linux-amd64",
                    "effect": "deny",
                    "reason": "deny linux amd64 alias",
                    "asset": {
                        "tool_id": "osv-scanner",
                        "version": "2.6.0",
                        "platform": {"os": "linux", "arch": "amd64"},
                    },
                },
            ]
        )
        raw = policy_bytes(doc)
        assert b'"amd64"' in raw
        snapshot = receive(doc, state=state, now=NOW)
        # Raw stored rule representation stays untouched (no silent policy mutation).
        assert snapshot["policy"]["rules"][1]["asset"]["platform"] == {
            "os": "linux",
            "arch": "amd64",
        }

        prepared_amd64 = tool_assets.bind_prepared_asset(
            tool_assets.ToolAssetRef(
                tool_id="osv-scanner",
                tool_id_source="eci_pinned_asset",
                version="2.6.0",
                platform="linux/amd64",
                source="https://example.invalid/osv",
                artifact_sha256="a" * 64,
            ),
            tool_assets.ToolAccessRef(
                access_id="osv-scanner/scan",
                authority="eci_local_entry",
                tool_id="osv-scanner",
            ),
        )
        for label, asset in (
            (
                "dict-amd64",
                TestDecision().asset(platform={"os": "linux", "arch": "amd64"}),
            ),
            (
                "dict-x86_64",
                TestDecision().asset(platform={"os": "linux", "arch": "x86_64"}),
            ),
            ("str-amd64", TestDecision().asset(platform="linux/amd64")),
            ("prepared-amd64", prepared_amd64),
        ):
            verdict = policy.evaluate_tool_admission(
                snapshot,
                asset,
                state_path=state,
                selection_id=f"alias-{label}",
                protected_profile="ci-security",
                now=NOW,
            )
            assert verdict.allowed is False, label
            assert verdict.decision == "deny", label
            assert verdict.rule_id == "deny-linux-amd64", label

        # Allow rule with x86_64 matches dict amd64, string linux/amd64 and observed linux/amd64.
        allow_state = tmp_path / "allow-state.json"
        allow_doc = policy_document(
            rules=[
                {
                    "rule_id": "allow-x86_64",
                    "effect": "allow",
                    "reason": "allow x86_64",
                    "asset": {
                        "tool_id": "osv-scanner",
                        "version": "2.6.0",
                        "platform": {"os": "linux", "arch": "x86_64"},
                    },
                }
            ]
        )
        allow_snapshot = receive(allow_doc, state=allow_state, now=NOW)
        for asset in (
            TestDecision().asset(platform={"os": "linux", "arch": "amd64"}),
            TestDecision().asset(platform="linux/amd64"),
            prepared_amd64,
        ):
            ok = policy.evaluate_tool_admission(
                allow_snapshot,
                asset,
                state_path=allow_state,
                selection_id="alias-allow",
                protected_profile="ci-security",
                now=NOW,
                observed_platform="linux/amd64",
            )
            assert ok.allowed is True
            assert ok.rule_id == "allow-x86_64"

    def test_receive_verified_policy_rejects_proof_metadata_and_nested_evidence_contradictions(
        self, tmp_path
    ):
        import dataclasses

        from engineering_ci.release import evidence as release_evidence

        raw = policy_bytes()
        manifest = published_manifest()
        envelope = policy.publish(raw, manifest, now=NOW)
        api = PolicyAPI(raw, envelope, manifest)
        proof = release_evidence.read_published_release(
            api,
            REPOSITORY,
            TAG,
            head=HEAD,
            required_assets=(
                "security-policy.json",
                "security-policy.publication.json",
            ),
            allow_draft=False,
        )
        assert proof is not None and proof.original_evidence is not None

        contradictions = [
            dataclasses.replace(
                proof,
                original_evidence=dataclasses.replace(
                    proof.original_evidence, run_attempt=2
                ),
            ),
            dataclasses.replace(
                proof,
                original_evidence=dataclasses.replace(
                    proof.original_evidence, verification_mode="historical_attempt"
                ),
            ),
            dataclasses.replace(
                proof,
                original_evidence=dataclasses.replace(
                    proof.original_evidence, raw_sha256="f" * 64
                ),
            ),
            dataclasses.replace(
                proof,
                assets={
                    **proof.assets,
                    "security-policy.json": dataclasses.replace(
                        proof.assets["security-policy.json"], name="other-policy.json"
                    ),
                },
            ),
            dataclasses.replace(
                proof,
                assets={
                    **proof.assets,
                    "security-policy.publication.json": dataclasses.replace(
                        proof.assets["security-policy.publication.json"],
                        asset_id=proof.assets["security-policy.json"].asset_id,
                    ),
                },
            ),
            dataclasses.replace(
                proof,
                original_evidence=dataclasses.replace(
                    proof.original_evidence,
                    jobs=(
                        {**proof.original_evidence.jobs[0], "run_attempt": 2},
                        *proof.original_evidence.jobs[1:],
                    ),
                ),
            ),
            dataclasses.replace(proof, repository="other/repo"),
            dataclasses.replace(proof, release_id=999),
            dataclasses.replace(
                proof,
                release_url=f"https://api.github.com/repos/{REPOSITORY}/releases/999",
            ),
            dataclasses.replace(proof, manifest_canonical_sha256="0" * 64),
            dataclasses.replace(
                proof,
                version_metadata=dataclasses.replace(
                    proof.version_metadata, consistent=False
                ),
            ),
        ]
        state = tmp_path / "unchanged-state.json"
        for mutated in contradictions:
            with pytest.raises(policy.PolicyError, match="publication_untrusted"):
                policy.receive_verified_policy(
                    raw,
                    envelope,
                    mutated,
                    anchor(),
                    state,
                    now=NOW,
                    bootstrap=True,
                )
            assert not state.exists()

        # Existing accepted state bytes must remain unchanged when a contradictory proof is rejected.
        existing_state = tmp_path / "existing-state.json"
        prior_doc = policy_document(revision=6)
        prior_raw = policy_bytes(prior_doc)
        prior_pub = policy.publish(prior_raw, manifest, now=NOW)
        policy.receive(
            prior_raw,
            prior_pub,
            manifest,
            anchor(),
            existing_state,
            now=NOW,
            bootstrap=True,
            api=PolicyAPI(prior_raw, prior_pub, manifest),
        )
        prior_bytes = existing_state.read_bytes()
        for mutated in contradictions[:6]:
            with pytest.raises(policy.PolicyError, match="publication_untrusted"):
                policy.receive_verified_policy(
                    raw,
                    envelope,
                    mutated,
                    anchor(),
                    existing_state,
                    now=NOW,
                )
            assert existing_state.read_bytes() == prior_bytes

        # Contradictory proof returned by a custom published_reader is also refused via receive().
        with pytest.raises(policy.PolicyError, match="publication_untrusted"):
            policy.receive(
                raw,
                envelope,
                manifest,
                anchor(),
                existing_state,
                now=NOW,
                api=api,
                published_reader=lambda *a, **kw: contradictions[0],
            )
        assert existing_state.read_bytes() == prior_bytes

    def test_receive_verified_policy_rejects_manifest_digest_completeness_schema_and_version_contradictions(
        self, tmp_path
    ):
        import dataclasses

        from engineering_ci.release import evidence as release_evidence

        def _seed_rev6(state_file: Path, manifest_doc: dict) -> bytes:
            prior_doc = policy_document(revision=6)
            prior_raw = policy_bytes(prior_doc)
            prior_pub = policy.publish(prior_raw, manifest_doc, now=NOW)
            policy.receive(
                prior_raw,
                prior_pub,
                manifest_doc,
                anchor(),
                state_file,
                now=NOW,
                bootstrap=True,
                api=PolicyAPI(prior_raw, prior_pub, manifest_doc),
            )
            return state_file.read_bytes()

        # Part 1: historical v1 Manifest legally missing `core-tests` artifact digest.
        raw = policy_bytes()
        missing_manifest = published_manifest()
        for item in missing_manifest["artifacts"]:
            if item["name"] == "core-tests":
                item["digest"] = None
        missing_env = policy.publish(raw, missing_manifest, now=NOW)
        missing_api = PolicyAPI(raw, missing_env, missing_manifest)
        proof_missing = release_evidence.read_published_release(
            missing_api,
            REPOSITORY,
            TAG,
            head=HEAD,
            required_assets=(
                "security-policy.json",
                "security-policy.publication.json",
            ),
            allow_draft=False,
        )
        assert proof_missing is not None and proof_missing.original_evidence is not None
        assert proof_missing.original_evidence.artifact_digests_complete is False
        assert proof_missing.original_evidence.missing_artifact_digests == (
            "core-tests",
        )

        # Contradictory missing-digest claims must fail closed without mutating rev 6 state.
        state_missing = tmp_path / "state-missing.json"
        prior_missing_bytes = _seed_rev6(state_missing, missing_manifest)
        missing_contradictions = [
            dataclasses.replace(
                proof_missing,
                original_evidence=dataclasses.replace(
                    proof_missing.original_evidence,
                    artifact_digests_complete=True,
                    missing_artifact_digests=(),
                ),
            ),
            dataclasses.replace(
                proof_missing,
                original_evidence=dataclasses.replace(
                    proof_missing.original_evidence,
                    artifact_digests_complete=False,
                    missing_artifact_digests=("dependency-security",),
                ),
            ),
            dataclasses.replace(
                proof_missing,
                original_evidence=dataclasses.replace(
                    proof_missing.original_evidence,
                    artifact_digests_complete=True,
                    missing_artifact_digests=("core-tests",),
                ),
            ),
            dataclasses.replace(
                proof_missing,
                original_evidence=dataclasses.replace(
                    proof_missing.original_evidence,
                    artifact_digests_complete=0,  # type: ignore[arg-type]
                ),
            ),
        ]
        for mutated in missing_contradictions:
            with pytest.raises(policy.PolicyError, match="publication_untrusted"):
                policy.receive_verified_policy(
                    raw,
                    missing_env,
                    mutated,
                    anchor(),
                    state_missing,
                    now=NOW,
                )
            assert state_missing.read_bytes() == prior_missing_bytes

        # Accurate historical proof naming `core-tests` advances 6 -> 7 cleanly.
        accepted_missing = policy.receive_verified_policy(
            raw,
            missing_env,
            proof_missing,
            anchor(),
            state_missing,
            now=NOW,
        )
        assert accepted_missing["policy"]["revision"] == 7

        # Part 2: complete v1 Manifest rejects nested schema_version and version_metadata contradictions.
        full_manifest = published_manifest()
        full_env = policy.publish(raw, full_manifest, now=NOW)
        full_api = PolicyAPI(raw, full_env, full_manifest)
        proof_full = release_evidence.read_published_release(
            full_api,
            REPOSITORY,
            TAG,
            head=HEAD,
            required_assets=(
                "security-policy.json",
                "security-policy.publication.json",
            ),
            allow_draft=False,
        )
        assert proof_full is not None and proof_full.original_evidence is not None
        state_full = tmp_path / "state-full.json"
        prior_full_bytes = _seed_rev6(state_full, full_manifest)

        bad_lock_entries = dict(proof_full.version_metadata.entries)
        bad_lock_entries["./uv.lock"] = "9.9.9"
        bad_dagger_entries = dict(proof_full.version_metadata.entries)
        bad_dagger_entries[".dagger/uv.lock:engineering-ci"] = "9.9.9"
        incomplete_entries = dict(proof_full.version_metadata.entries)
        incomplete_entries.pop("./uv.lock")

        full_contradictions = [
            dataclasses.replace(
                proof_full,
                original_evidence=dataclasses.replace(
                    proof_full.original_evidence, schema_version=2
                ),
            ),
            dataclasses.replace(
                proof_full,
                original_evidence=dataclasses.replace(
                    proof_full.original_evidence,
                    schema_version=True,  # type: ignore[arg-type]
                ),
            ),
            dataclasses.replace(
                proof_full,
                version_metadata=dataclasses.replace(
                    proof_full.version_metadata, entries=bad_lock_entries
                ),
            ),
            dataclasses.replace(
                proof_full,
                version_metadata=dataclasses.replace(
                    proof_full.version_metadata, entries=bad_dagger_entries
                ),
            ),
            dataclasses.replace(
                proof_full,
                version_metadata=dataclasses.replace(
                    proof_full.version_metadata, entries=incomplete_entries
                ),
            ),
            dataclasses.replace(
                proof_full,
                version_metadata=dataclasses.replace(
                    proof_full.version_metadata,
                    consistent=1,  # type: ignore[arg-type]
                ),
            ),
        ]
        for mutated in full_contradictions:
            with pytest.raises(policy.PolicyError, match="publication_untrusted"):
                policy.receive_verified_policy(
                    raw,
                    full_env,
                    mutated,
                    anchor(),
                    state_full,
                    now=NOW,
                )
            assert state_full.read_bytes() == prior_full_bytes
