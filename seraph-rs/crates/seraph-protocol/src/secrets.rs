//! `${ENV}` and `${vault:key}` resolution, fail-closed inspection, and redaction.

use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

use regex::Regex;
use subtle::ConstantTimeEq;

static PLACEHOLDER_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\$\{(?:vault:([A-Za-z0-9_.:-]+)|(\w+))\}").expect("valid placeholder regex")
});

#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct MissingPlaceholders {
    pub missing_env_vars: Vec<String>,
    pub missing_vault_keys: Vec<String>,
}

impl MissingPlaceholders {
    pub fn is_empty(&self) -> bool {
        self.missing_env_vars.is_empty() && self.missing_vault_keys.is_empty()
    }
}

#[derive(Debug, Clone, Default)]
pub struct ResolvedMap {
    pub values: BTreeMap<String, String>,
    pub missing: MissingPlaceholders,
    pub secret_values: Vec<String>,
}

pub fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    a.len() == b.len() && bool::from(a.ct_eq(b))
}

pub fn resolve_string_map<F>(
    input: &BTreeMap<String, String>,
    env_lookup: &dyn Fn(&str) -> Option<String>,
    mut vault_lookup: F,
) -> ResolvedMap
where
    F: FnMut(&str) -> Option<String>,
{
    let mut missing_env = BTreeSet::new();
    let mut missing_vault = BTreeSet::new();
    let mut secrets = BTreeSet::new();
    let mut out = BTreeMap::new();

    for (key, raw_val) in input {
        let resolved_val = PLACEHOLDER_RE.replace_all(raw_val, |caps: &regex::Captures<'_>| {
            if let Some(vault_key) = caps.get(1) {
                let vk = vault_key.as_str();
                match vault_lookup(vk) {
                    Some(v) => {
                        if v.len() >= 4 {
                            secrets.insert(v.clone());
                        }
                        v
                    }
                    None => {
                        missing_vault.insert(vk.to_string());
                        caps[0].to_string()
                    }
                }
            } else if let Some(var_name) = caps.get(2) {
                let vn = var_name.as_str();
                match env_lookup(vn) {
                    Some(v) => {
                        if v.len() >= 4 {
                            secrets.insert(v.clone());
                        }
                        v
                    }
                    None => {
                        missing_env.insert(vn.to_string());
                        caps[0].to_string()
                    }
                }
            } else {
                caps[0].to_string()
            }
        });

        out.insert(key.clone(), resolved_val.into_owned());
    }

    ResolvedMap {
        values: out,
        missing: MissingPlaceholders {
            missing_env_vars: missing_env.into_iter().collect(),
            missing_vault_keys: missing_vault.into_iter().collect(),
        },
        secret_values: secrets.into_iter().collect(),
    }
}

/// Redact any known secret strings before logging or returning error strings.
pub fn redact_secrets(text: &str, secrets: &[String]) -> String {
    let mut redacted = text.to_string();
    let mut sorted = secrets.to_vec();
    sorted.sort_by_key(|s| std::cmp::Reverse(s.len()));
    for secret in sorted {
        if !secret.is_empty() && redacted.contains(&secret) {
            redacted = redacted.replace(&secret, "[REDACTED]");
        }
    }
    redacted
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_env_and_vault_and_redacts() {
        let mut input = BTreeMap::new();
        input.insert(
            "Authorization".to_string(),
            "Bearer ${vault:mcp.github.token}".to_string(),
        );
        input.insert("X-Team".to_string(), "${TEAM_ID}".to_string());

        let env_fn = |k: &str| -> Option<String> {
            (k == "TEAM_ID").then(|| "team-42".to_string())
        };
        let resolved = resolve_string_map(&input, &env_fn, |k| {
            (k == "mcp.github.token").then(|| "ghp_super_secret_token_999".to_string())
        });

        assert!(resolved.missing.is_empty());
        assert_eq!(
            resolved.values["Authorization"],
            "Bearer ghp_super_secret_token_999"
        );
        assert_eq!(resolved.values["X-Team"], "team-42");

        let msg = format!("upstream failed for {}", resolved.values["Authorization"]);
        let cleaned = redact_secrets(&msg, &resolved.secret_values);
        assert!(!cleaned.contains("ghp_super_secret_token_999"));
        assert!(cleaned.contains("[REDACTED]"));
    }

    #[test]
    fn reports_missing_placeholders_fail_closed() {
        let mut input = BTreeMap::new();
        input.insert(
            "Authorization".to_string(),
            "Bearer ${vault:missing.key}".to_string(),
        );
        input.insert("X-Env".to_string(), "${MISSING_VAR}".to_string());

        let resolved = resolve_string_map(&input, &|_| None, |_| None);
        assert_eq!(resolved.missing.missing_vault_keys, vec!["missing.key"]);
        assert_eq!(resolved.missing.missing_env_vars, vec!["MISSING_VAR"]);
    }

    #[test]
    fn env_value_containing_vault_syntax_is_not_re_expanded() {
        let mut input = BTreeMap::new();
        input.insert("X-Val".to_string(), "${UNTRUSTED_ENV}".to_string());

        let env_fn = |k: &str| -> Option<String> {
            (k == "UNTRUSTED_ENV").then(|| "${vault:secret.key}".to_string())
        };
        let resolved = resolve_string_map(&input, &env_fn, |_| Some("TOP_SECRET".to_string()));
        assert!(resolved.missing.is_empty());
        assert_eq!(resolved.values["X-Val"], "${vault:secret.key}");
    }

    #[test]
    fn constant_time_eq_checks_exact_bytes() {
        assert!(constant_time_eq(b"secret-123", b"secret-123"));
        assert!(!constant_time_eq(b"secret-123", b"secret-124"));
        assert!(!constant_time_eq(b"secret-123", b"secret-12"));
    }
}
