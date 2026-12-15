// Keel uses local notifications only. A free Apple ID (SideStore) can't sign an
// app that carries the push entitlement, so make sure `aps-environment` never
// ends up in the iOS entitlements, whatever another plugin added.
const { withEntitlementsPlist } = require("expo/config-plugins");

module.exports = function withoutPushEntitlement(config) {
  return withEntitlementsPlist(config, (cfg) => {
    delete cfg.modResults["aps-environment"];
    return cfg;
  });
};
