"""#1309 slice 1: the ``seraph.connectors.v1`` domain row and the composition checks for connector manifests.

* ``composition.validate_profile`` refuses a composed connector whose manifest
  is missing (``connector_manifest_missing``), invalid (``connector_manifest_invalid``)
  or changed (``connector_manifest_changed``), and an unreviewed provider;
* ``profiles.compose_profile`` refuses a ``seraph.connectors.v1#provider_<id>``
  patch row naming a connector with no reviewed manifest, with its row id;
* the composition dump gains a secret-free ``connectors`` block.

#1553 M1 reviews the four migrated connectors (Gmail, Calendar, GitHub,
Forgejo); the manifest-schema tests still compose the one test-only manifest by
replacing the reviewed registry for the test. No database, clock or network.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from types import MappingProxyType

import pytest

from src.connectors.manifest import CONNECTOR_PROVIDERS, ConnectorProviderEntry, manifest_digest
from src.runtime_plugins import inventory
from src.runtime_plugins.capability_seams import seam
from src.runtime_plugins.composition import (CONNECTORS_PLUGIN, EXTRA_PLUGIN_FILES, KNOWN_PLUGINS, PACKAGE_ROOT,
                                             PLUGIN_CONFIG_FIELDS, CompositionBlocked, plugin_files,
                                             validate_profile)
from src.runtime_plugins.composition_dump import build_composition_dump, connector_facts, offline_composition_dump
from src.runtime_plugins.connectors_seam import DOMAIN, available, connectors_seam
from src.runtime_plugins.cutover import PROOF_GATED_DOMAINS, cutover_manifest
from src.runtime_plugins.ownership import (CAPABILITY_SEAM_DOMAINS, CONNECTORS_DOMAIN, DOMAIN_PROVIDERS,
                                           OPTIONAL_DOMAIN_INTRODUCTIONS, OPTIONAL_DOMAINS)
from src.runtime_plugins.profiles import (PROFILES, REVIEWED_PROFILE_PATH, CompositionProfileInvalid, Profile,
                                          compose_profile, composed_connectors, connector_row_id, recovery_text,
                                          reviewed_connector_pins)
from src.runtime_plugins.protocol import ProtocolError, decode_json
from src.runtime_plugins.trust import COACH_DOMAIN, DOMAIN_BUNDLES, is_pinned_domain
from tests.support.network import deny_sockets  # noqa: F401 - fixture

FIXTURE = Path(__file__).parent / "fixtures" / "connectors" / "test_connector.json"
MANIFEST_PATH = "connectors/test_connector.json"

pytestmark = pytest.mark.usefixtures("deny_sockets")


def _reviewed_profile() -> dict:
    return decode_json(REVIEWED_PROFILE_PATH.read_bytes())


def _with_providers(providers) -> dict:
    profile = _reviewed_profile()
    next(item for item in profile["plugins"] if item["id"] == CONNECTORS_PLUGIN)["config"]["providers"] = providers
    return profile


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A package root holding the test manifest, with the test connector reviewed for this test only."""
    root = tmp_path.resolve() / "package"
    (root / "connectors").mkdir(parents=True)
    shutil.copyfile(FIXTURE, root / MANIFEST_PATH)
    monkeypatch.setattr("src.connectors.manifest.CONNECTOR_PROVIDERS",
                        MappingProxyType({"test_connector": ConnectorProviderEntry(MANIFEST_PATH, False)}))
    monkeypatch.setitem(EXTRA_PLUGIN_FILES, CONNECTORS_PLUGIN, (MANIFEST_PATH,))
    return root


def _digest(root: Path) -> str:
    return manifest_digest((root / MANIFEST_PATH).read_bytes())


# ------------------------------------------------------------------ the domain row and seam

def test_the_row_is_an_optional_capability_seam_last_in_the_capabilities_bundle():
    assert DOMAIN == CONNECTORS_DOMAIN == "seraph.connectors.v1" == CONNECTORS_PLUGIN
    assert OPTIONAL_DOMAIN_INTRODUCTIONS[DOMAIN] == "1309"
    assert OPTIONAL_DOMAINS[-2:] == (DOMAIN, COACH_DOMAIN)
    assert DOMAIN in CAPABILITY_SEAM_DOMAINS and DOMAIN_BUNDLES[DOMAIN] == "seraph-capabilities"
    assert not is_pinned_domain(DOMAIN) and DOMAIN_PROVIDERS[DOMAIN] == "python"
    assert KNOWN_PLUGINS[-2:] == (DOMAIN, COACH_DOMAIN)
    assert PLUGIN_CONFIG_FIELDS[DOMAIN] == frozenset({"providers"})
    # Decided through this module's own seam object; it gates no route.
    assert seam(DOMAIN) is connectors_seam and connectors_seam.route_prefixes == ()
    assert available() is (connectors_seam.evaluate() is None)
    spec = next(item for item in _reviewed_profile()["plugins"] if item["id"] == DOMAIN)
    assert spec["id"] == DOMAIN and spec["required"] is False and spec["dependencies"] == []
    # #1553 M1: the reviewed profile pins a manifest digest for every reviewed connector.
    assert set(spec["config"]["providers"]) == set(CONNECTOR_PROVIDERS)
    assert all(len(value) == 64 and all(char in "0123456789abcdef" for char in value)
               for value in spec["config"]["providers"].values())


def test_boot_cuts_the_seam_over_only_on_its_proof_and_its_inventory_rows_are_its_lifespan_steps():
    entry = next(item for item in cutover_manifest() if item.domain == DOMAIN)
    assert entry.prerequisites == () and DOMAIN in PROOF_GATED_DOMAINS  # #1211: boot cuts it over on its own proof
    owned = {row.key for row in inventory.OWNERS if row.domain == DOMAIN}
    assert owned == {f"src.runtime_plugins.application:_full_services[step=connectors_seam.{step}]" for step in ("begin", "attach", "detach")}
    assert not any(row.target == DOMAIN for row in inventory.GAPS)


def test_the_reviewed_profile_composes_the_four_migrated_connectors_and_validates():
    profile = _reviewed_profile()
    assert validate_profile(profile) is profile
    # #1553 M1: the four manifest files are reviewed build files, hashed as they are (JSON has no twin).
    assert EXTRA_PLUGIN_FILES[CONNECTORS_PLUGIN] == ("connectors/gmail.json", "connectors/google_calendar.json",
                                                    "connectors/github.json", "connectors/forgejo.json")
    assert plugin_files(CONNECTORS_PLUGIN)[:4] == (
        "src/plugins/connectors/index.ts", "dist/src/plugins/connectors/index.js",
        "src/contracts/connectors.ts", "dist/src/contracts/connectors.js")
    assert {"connectors/gmail.json", "connectors/google_calendar.json", "connectors/github.json",
            "connectors/forgejo.json"} <= set(plugin_files(CONNECTORS_PLUGIN))


def test_a_manifest_file_is_hashed_without_a_dist_twin(package):
    files = plugin_files(CONNECTORS_PLUGIN)
    assert files[-1] == MANIFEST_PATH and not any(path.startswith("dist/connectors") for path in files)


# ------------------------------------------------------------------ validate_profile

def test_a_reviewed_connector_with_its_pinned_manifest_composes(package):
    profile = _with_providers({"test_connector": _digest(package)})
    assert validate_profile(profile, root=package) is profile


@pytest.mark.parametrize("providers", [
    {"slack": "a" * 64},  # not in the reviewed registry
    {"test_connector": "not-a-digest"},
    {"test_connector": "A" * 64},
    [],
])
def test_an_unknown_provider_or_malformed_map_is_refused(package, providers):
    with pytest.raises(ProtocolError, match="unknown connector provider"):
        validate_profile(_with_providers(providers), root=package)


def test_an_unreviewed_connector_is_still_refused_as_unknown():
    # #1553 M1 reviews four connectors; anything else is still not a reviewed provider.
    with pytest.raises(ProtocolError, match="unknown connector provider"):
        validate_profile(_with_providers({"slack": "a" * 64}))


def test_a_profile_naming_a_provider_with_no_manifest_is_refused(package):
    digest = _digest(package)
    (package / MANIFEST_PATH).unlink()
    with pytest.raises(CompositionBlocked) as caught:
        validate_profile(_with_providers({"test_connector": digest}), root=package)
    assert caught.value.reason == "connector_manifest_missing"


def test_a_manifest_outside_the_reviewed_build_files_is_missing(package, monkeypatch):
    # Present on disk, but not covered by the build receipt and the plugin digest.
    monkeypatch.setitem(EXTRA_PLUGIN_FILES, CONNECTORS_PLUGIN, ())
    with pytest.raises(CompositionBlocked) as caught:
        validate_profile(_with_providers({"test_connector": _digest(package)}), root=package)
    assert caught.value.reason == "connector_manifest_missing"


def test_a_symlinked_manifest_is_missing(package, tmp_path):
    outside = tmp_path / "elsewhere.json"
    shutil.copyfile(FIXTURE, outside)
    (package / MANIFEST_PATH).unlink()
    (package / MANIFEST_PATH).symlink_to(outside)
    with pytest.raises(CompositionBlocked) as caught:
        validate_profile(_with_providers({"test_connector": manifest_digest(outside.read_bytes())}), root=package)
    assert caught.value.reason == "connector_manifest_missing"


def test_a_manifest_that_breaks_the_schema_is_invalid_even_when_its_digest_matches(package):
    manifest = json.loads(FIXTURE.read_text())
    next(item for item in manifest["capabilities"] if item["kind"] == "send").pop("approval")
    data = json.dumps(manifest).encode()
    (package / MANIFEST_PATH).write_bytes(data)
    with pytest.raises(CompositionBlocked) as caught:
        validate_profile(_with_providers({"test_connector": manifest_digest(data)}), root=package)
    assert caught.value.reason == "connector_manifest_invalid"


def test_an_mcp_manifest_is_never_a_reviewed_provider_even_when_valid_and_pinned(package):
    """#1309 S6: a ``provider_kind: mcp`` manifest is a generated view of an installed server only."""
    from src.connectors.manifest import validate_manifest
    from src.connectors.mcp_cards import generate_manifest
    manifest = generate_manifest("test_connector", {}, ["search"])
    manifest["connector_id"] = "test_connector"
    manifest["capabilities"][0]["id"] = "test_connector.search"
    assert validate_manifest(manifest).provider_kind == "mcp"
    data = json.dumps(manifest).encode()
    (package / MANIFEST_PATH).write_bytes(data)
    with pytest.raises(CompositionBlocked) as caught:
        validate_profile(_with_providers({"test_connector": manifest_digest(data)}), root=package)
    assert caught.value.reason == "connector_manifest_invalid"


def test_a_tampered_manifest_is_changed(package):
    digest = _digest(package)
    manifest = json.loads(FIXTURE.read_text())
    manifest["display_name"] = "Test Connector (edited)"  # still valid, but not what was reviewed
    (package / MANIFEST_PATH).write_bytes(json.dumps(manifest).encode())
    with pytest.raises(CompositionBlocked) as caught:
        validate_profile(_with_providers({"test_connector": digest}), root=package)
    assert caught.value.reason == "connector_manifest_changed"


# ------------------------------------------------------------------ compose_profile patch rows

def _operator(rows):
    return compose_profile("local", deployment_environment="development", local_no_login=False, operator_patch=rows)


def test_a_patch_row_naming_a_connector_with_no_reviewed_manifest_is_refused_with_its_row_id():
    row_id = connector_row_id("discord")
    assert row_id == "seraph.connectors.v1#provider_discord"
    with pytest.raises(CompositionProfileInvalid) as caught:
        _operator([{"id": row_id, "value": True}])
    assert (caught.value.reason, caught.value.row_id) == ("connector_manifest_missing", row_id)
    # The operator's row text is never echoed in the recovery line.
    text = recovery_text(caught.value)
    assert "connector_manifest_missing" in text and "discord" not in text and "provider_gmail" in text


def test_a_profile_patch_row_is_refused_by_the_same_rule():
    profiles = {"local": Profile("local", PROFILES["local"].bundles, "non_production", ".env.dev",
                                 patch=({"id": connector_row_id("discord"), "value": False},))}
    with pytest.raises(CompositionProfileInvalid) as caught:
        compose_profile("local", deployment_environment="development", local_no_login=False, operator_patch=None,
                        profiles=profiles)
    assert (caught.value.reason, caught.value.row_id) == ("connector_manifest_missing", connector_row_id("discord"))


def test_a_row_for_a_reviewed_native_connector_requires_a_pinned_digest():
    row_id = connector_row_id("slack")
    # Reviewed native connector is allowed when pinned in the composed profile.
    composed = _operator([{"id": row_id, "value": True}])
    assert "slack" in composed.connectors and "m365" in composed.connectors
    assert composed.value(row_id) == (True, True)
    # Without a pin in connector_pins, even a reviewed native connector is refused fail-closed.
    with pytest.raises(CompositionProfileInvalid) as caught:
        compose_profile("local", deployment_environment="development", local_no_login=False,
                        operator_patch=[{"id": row_id, "value": True}], connector_pins={})
    assert (caught.value.reason, caught.value.row_id) == ("connector_provider_not_composed", row_id)


def test_a_row_for_a_reviewed_connector_the_profile_composes_turns_it_on_or_off(package, monkeypatch):
    # The reviewed profile composes the connector with its pinned digest first.
    profile = _with_providers({"test_connector": _digest(package)})
    assert validate_profile(profile, root=package)
    (package / "profile.json").write_text(json.dumps(profile))
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_PROFILE_PATH", package / "profile.json")
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_CONNECTOR_ROOT", package)
    assert reviewed_connector_pins() == {"test_connector": _digest(package)}
    row_id = connector_row_id("test_connector")
    composed = _operator([{"id": row_id, "value": True}])
    assert composed.connectors["test_connector"] == _digest(package)
    assert {"slack", "m365"} <= set(composed.connectors)
    assert composed.value(row_id) == (True, True)
    assert composed.effective_patch == [{"id": row_id, "value": True, "layer": "operator"}]
    with pytest.raises(CompositionProfileInvalid) as caught:
        _operator([{"id": row_id, "value": "yes"}])
    assert (caught.value.reason, caught.value.row_id) == ("patch_value_invalid", row_id)
    with pytest.raises(CompositionProfileInvalid) as caught:
        _operator([{"id": row_id, "value": True}, {"id": row_id, "value": False}])
    assert caught.value.reason == "patch_row_duplicate"


def test_composed_connectors_reads_the_booted_composition_not_the_file_again(package, monkeypatch):
    # S1 review note: rows are judged against the booted, validated profile.
    profile = _with_providers({"test_connector": _digest(package)})
    (package / "profile.json").write_text(json.dumps(profile))
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_PROFILE_PATH", package / "profile.json")
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_CONNECTOR_ROOT", package)
    assert composed_connectors() == frozenset()  # nothing booted yet: none (fail closed)
    composed = _operator([])
    monkeypatch.setattr("src.runtime_plugins.profiles._booted", composed)
    assert composed_connectors() == frozenset({"test_connector", "slack", "m365"})
    # Changing or removing the file after boot changes nothing the process booted with.
    (package / "profile.json").unlink()
    assert composed_connectors() == frozenset({"test_connector", "slack", "m365"})
    assert reviewed_connector_pins() == {}


def test_a_profile_whose_pinned_manifest_changed_pins_no_connector(package, monkeypatch):
    # The pins come from a validated profile: a changed manifest pins nothing, so its row is refused.
    profile = _with_providers({"test_connector": "0" * 64})
    (package / "profile.json").write_text(json.dumps(profile))
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_PROFILE_PATH", package / "profile.json")
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_CONNECTOR_ROOT", package)
    assert reviewed_connector_pins() == {}
    row_id = connector_row_id("test_connector")
    with pytest.raises(CompositionProfileInvalid) as caught:
        _operator([{"id": row_id, "value": True}])
    assert (caught.value.reason, caught.value.row_id) == ("connector_provider_not_composed", row_id)


def test_a_row_for_a_reviewed_connector_the_profile_does_not_compose_is_refused(package):
    # The reviewed connector has a manifest, but profile.json pins no digest for it,
    # so a patch row cannot add it (and the dump would never show it).
    assert "test_connector" not in reviewed_connector_pins()
    row_id = connector_row_id("test_connector")
    for value in (True, False):
        with pytest.raises(CompositionProfileInvalid) as caught:
            _operator([{"id": row_id, "value": value}])
        assert (caught.value.reason, caught.value.row_id) == ("connector_provider_not_composed", row_id)
    text = recovery_text(caught.value)
    assert "connector_provider_not_composed" in text and "test_connector" not in text


def test_an_unreadable_profile_composes_no_connector(tmp_path, monkeypatch):
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_PROFILE_PATH", tmp_path / "profile.json")
    monkeypatch.setattr("src.runtime_plugins.profiles.REVIEWED_CONNECTOR_ROOT", tmp_path)
    assert reviewed_connector_pins() == {}
    (tmp_path / "profile.json").write_text("{not json")
    assert reviewed_connector_pins() == {}
    assert composed_connectors() == frozenset()


def test_other_connectors_rows_stay_unknown():
    with pytest.raises(CompositionProfileInvalid) as caught:
        _operator([{"id": "seraph.connectors.v1#enabled", "value": True}])
    assert caught.value.reason == "patch_row_unknown"


# ------------------------------------------------------------------ the dump

_SECRET_SHAPED = ("vault", "token", "secret", "password", "refresh", "bearer", "connection_id", "account")


def _dump(profile, composed=None, *, root):
    return build_composition_dump(None, inventory_state="unavailable", inventory_reason=None,
                                  cordis={"connectors": connector_facts(profile, root)}, plugins=None,
                                  source="offline", profile=composed)


def test_the_dump_lists_composed_connectors_with_fixed_names_and_no_secret_shaped_values(package, monkeypatch):
    digest = _digest(package)
    profile = _with_providers({"test_connector": digest})
    dump = _dump(profile, root=package)
    assert dump["connectors"] == {"read": True, "providers": [{
        "connector_id": "test_connector", "manifest_digest": digest, "manifest_state": "valid",
        "enabled": False, "enabled_by": "default", "row_id": "seraph.connectors.v1#provider_test_connector",
        "capabilities": ["test.channels.list", "test.messages.read", "test.message.observe", "test.message.draft",
                         "test.message.post"],
        "scopes": ["channels:history", "channels:read", "chat:write"],
        "data_classes": ["channel_list", "channel_message"]}]}
    printed = json.dumps(dump["connectors"]).lower()
    assert not any(word in printed for word in _SECRET_SHAPED)
    # An operator row decides, and the dump names its layer (this profile composes the connector).
    monkeypatch.setattr("src.runtime_plugins.profiles.reviewed_connector_pins", lambda: {"test_connector": digest})
    composed = _operator([{"id": connector_row_id("test_connector"), "value": True}])
    entry = _dump(profile, composed, root=package)["connectors"]["providers"][0]
    assert (entry["enabled"], entry["enabled_by"]) == (True, "operator")


@pytest.mark.parametrize(("change", "state"), [
    ("edit", "changed"), ("delete", "missing"), ("break", "invalid")])
def test_the_dump_rechecks_the_pinned_digest_and_shows_no_names_for_a_bad_manifest(package, change, state):
    digest = _digest(package)
    profile = _with_providers({"test_connector": digest})
    path = package / MANIFEST_PATH
    manifest = json.loads(FIXTURE.read_text())
    if change == "edit":
        manifest["display_name"] = "Edited after boot"
        path.write_text(json.dumps(manifest))
    elif change == "delete":
        path.unlink()
    else:
        manifest["egress"].append("*.connector.test")
        path.write_text(json.dumps(manifest))
        profile = _with_providers({"test_connector": _digest(package)})
    entry = _dump(profile, root=package)["connectors"]["providers"][0]
    assert entry["manifest_state"] == state
    assert entry["capabilities"] == entry["scopes"] == entry["data_classes"] == []


def test_the_dump_of_the_reviewed_profile_lists_the_four_migrated_connectors():
    dump = _dump(_reviewed_profile(), root=PACKAGE_ROOT)["connectors"]
    assert dump["read"] is True
    # connector_facts sorts by connector id; each is valid, on by default, and names its capabilities.
    assert [item["connector_id"] for item in dump["providers"]] == ["forgejo", "github", "gmail", "google_calendar"]
    for item in dump["providers"]:
        assert item["manifest_state"] == "valid" and item["enabled"] is True and item["enabled_by"] == "default"
        assert item["capabilities"] and item["data_classes"]
    printed = json.dumps(dump).lower()
    assert not any(word in printed for word in _SECRET_SHAPED)


def test_the_offline_dump_without_a_reviewed_package_reads_no_connectors(tmp_path):
    dump = offline_composition_dump(tmp_path.resolve(), node_path=tmp_path / "absent-node")
    assert dump["kernel"]["state"] == "blocked" and dump["connectors"] == {"read": False, "providers": []}
