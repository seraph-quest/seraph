//! SSRF and allowlist/blocklist URL guard mirroring backend/src/security/site_policy.py.

use std::net::IpAddr;

use serde::{Deserialize, Serialize};
use url::Url;

use crate::plugins::SitePolicyConfig;

const BLOCKED_HOSTS: &[&str] = &["localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]"];

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SiteAccessDecision {
    pub allowed: bool,
    pub hostname: String,
    pub reason: Option<String>,
    pub matched_rule: Option<String>,
    #[serde(skip)]
    pub resolved_addrs: Vec<std::net::SocketAddr>,
}

impl SiteAccessDecision {
    fn deny(hostname: &str, reason: impl Into<String>, matched_rule: Option<String>) -> Self {
        Self {
            allowed: false,
            hostname: hostname.to_string(),
            reason: Some(reason.into()),
            matched_rule,
            resolved_addrs: Vec::new(),
        }
    }

    fn allow(
        hostname: &str,
        matched_rule: Option<String>,
        resolved_addrs: Vec<std::net::SocketAddr>,
    ) -> Self {
        Self {
            allowed: true,
            hostname: hostname.to_string(),
            reason: None,
            matched_rule,
            resolved_addrs,
        }
    }
}

pub fn normalize_rule(raw_rule: &str) -> String {
    let mut rule = raw_rule.trim().to_ascii_lowercase();
    if rule.is_empty() {
        return String::new();
    }
    if rule.contains("://") {
        if let Ok(parsed) = Url::parse(&rule) {
            rule = parsed
                .host_str()
                .unwrap_or("")
                .trim_matches(['[', ']'])
                .trim_end_matches('.')
                .to_ascii_lowercase();
        }
    }
    if let Some(stripped) = rule.strip_prefix("*.") {
        rule = stripped.to_string();
    }
    rule.trim_matches('.').to_string()
}

pub fn hostname_matches_rule(hostname: &str, rule: &str) -> bool {
    let clean_host = hostname.trim_end_matches('.');
    !rule.is_empty() && (clean_host == rule || clean_host.ends_with(&format!(".{rule}")))
}

pub fn is_internal_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            let oct = v4.octets();
            v4.is_private()
                || v4.is_loopback()
                || v4.is_link_local()
                || v4.is_unspecified()
                || v4.is_broadcast()
                || v4.is_multicast()
                || oct[0] == 0
                || (oct[0] == 100 && (64..=127).contains(&oct[1]))
                || (oct[0] == 192 && oct[1] == 0 && (oct[2] == 0 || oct[2] == 2))
                || (oct[0] == 192 && oct[1] == 88 && oct[2] == 99)
                || (oct[0] == 198 && (oct[1] == 18 || oct[1] == 19))
                || (oct[0] == 198 && oct[1] == 51 && oct[2] == 100)
                || (oct[0] == 203 && oct[1] == 0 && oct[2] == 113)
                || oct[0] >= 240
        }
        IpAddr::V6(v6) => {
            if let Some(mapped) = v6.to_ipv4_mapped() {
                return is_internal_ip(IpAddr::V4(mapped));
            }
            #[allow(deprecated)]
            if let Some(compat) = v6.to_ipv4() {
                return is_internal_ip(IpAddr::V4(compat));
            }
            let segs = v6.segments();
            // NAT64 (64:ff9b::/96 & 64:ff9b:1::/48), IPv4-translated (::ffff:0:0:0/96),
            // Teredo (2001::/32), 6to4 (2002::/16), Documentation (2001:db8::/32).
            let is_nat64_well_known =
                segs[0] == 0x0064 && segs[1] == 0xff9b && segs[2] == 0 && segs[3] == 0 && segs[4] == 0 && segs[5] == 0;
            let is_nat64_local = segs[0] == 0x0064 && segs[1] == 0xff9b && segs[2] == 0x0001;
            let is_ipv4_translated =
                segs[0] == 0 && segs[1] == 0 && segs[2] == 0 && segs[3] == 0 && segs[4] == 0xffff && segs[5] == 0;
            let is_teredo = segs[0] == 0x2001 && segs[1] == 0x0000;
            let is_6to4 = segs[0] == 0x2002;
            let is_doc_v6 = segs[0] == 0x2001 && segs[1] == 0x0db8;
            v6.is_loopback()
                || v6.is_unspecified()
                || v6.is_multicast()
                || v6.is_unique_local()
                || v6.is_unicast_link_local()
                || is_nat64_well_known
                || is_nat64_local
                || is_ipv4_translated
                || is_teredo
                || is_6to4
                || is_doc_v6
        }
    }
}

fn is_loopback_host(hostname: &str) -> bool {
    if matches!(hostname, "localhost" | "127.0.0.1" | "::1" | "[::1]") {
        return true;
    }
    hostname
        .parse::<IpAddr>()
        .map(|ip| ip.is_loopback())
        .unwrap_or(false)
}

fn check_static_internal_hostname(hostname: &str, allow_loopback: bool) -> Option<&'static str> {
    if allow_loopback && is_loopback_host(hostname) {
        return None;
    }
    if BLOCKED_HOSTS.contains(&hostname) {
        return Some("internal_host_blocked");
    }
    if let Ok(ip) = hostname.parse::<IpAddr>() {
        if is_internal_ip(ip) {
            return Some("internal_ip_blocked");
        }
    }
    if hostname.ends_with(".local")
        || hostname.ends_with(".internal")
        || hostname.ends_with(".localhost")
    {
        return Some("internal_domain_blocked");
    }
    None
}

/// Evaluate URL access with async DNS resolution to block DNS rebinding / internal IPs.
pub async fn evaluate_site_access(
    raw_url: &str,
    policy: &SitePolicyConfig,
    server_allow_loopback: bool,
) -> SiteAccessDecision {
    let parsed = match Url::parse(raw_url.trim()) {
        Ok(u) => u,
        Err(_) => return SiteAccessDecision::deny("", "invalid_url", None),
    };
    if !matches!(parsed.scheme(), "http" | "https") {
        return SiteAccessDecision::deny("", "unsupported_scheme", None);
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return SiteAccessDecision::deny(
            parsed.host_str().unwrap_or(""),
            "url_credentials_forbidden",
            None,
        );
    }
    let Some(host) = parsed.host_str() else {
        return SiteAccessDecision::deny("", "invalid_hostname", None);
    };
    let hostname = host
        .trim_matches(['[', ']'])
        .trim_end_matches('.')
        .to_ascii_lowercase();
    let allow_loopback = policy.allow_loopback_edge || server_allow_loopback;

    let mut resolved_addrs = Vec::new();
    let mut resolved_ips = Vec::new();
    if hostname.parse::<IpAddr>().is_err() && !(allow_loopback && is_loopback_host(&hostname)) {
        if let Some(reason) = check_static_internal_hostname(&hostname, allow_loopback) {
            return SiteAccessDecision::deny(&hostname, reason, None);
        }
        let port = parsed.port_or_known_default().unwrap_or(443);
        match tokio::net::lookup_host((hostname.as_str(), port)).await {
            Ok(addrs) => {
                for addr in addrs {
                    resolved_ips.push(addr.ip());
                    resolved_addrs.push(addr);
                }
            }
            Err(_) => {
                return SiteAccessDecision::deny(&hostname, "dns_resolution_failed", None);
            }
        }
        if resolved_addrs.is_empty() {
            return SiteAccessDecision::deny(&hostname, "dns_resolution_failed", None);
        }
    }

    evaluate_with_resolved(
        raw_url,
        policy,
        server_allow_loopback,
        &resolved_ips,
        resolved_addrs,
    )
}

fn evaluate_with_resolved(
    raw_url: &str,
    policy: &SitePolicyConfig,
    server_allow_loopback: bool,
    resolved_ips: &[IpAddr],
    resolved_addrs: Vec<std::net::SocketAddr>,
) -> SiteAccessDecision {
    let parsed = match Url::parse(raw_url.trim()) {
        Ok(u) => u,
        Err(_) => return SiteAccessDecision::deny("", "invalid_url", None),
    };
    if !matches!(parsed.scheme(), "http" | "https") {
        return SiteAccessDecision::deny("", "unsupported_scheme", None);
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return SiteAccessDecision::deny(
            parsed.host_str().unwrap_or(""),
            "url_credentials_forbidden",
            None,
        );
    }
    let Some(host) = parsed.host_str() else {
        return SiteAccessDecision::deny("", "invalid_hostname", None);
    };
    let hostname = host
        .trim_matches(['[', ']'])
        .trim_end_matches('.')
        .to_ascii_lowercase();
    let allow_loopback = policy.allow_loopback_edge || server_allow_loopback;

    if let Some(reason) = check_static_internal_hostname(&hostname, allow_loopback) {
        return SiteAccessDecision::deny(&hostname, reason, None);
    }
    if !(allow_loopback && is_loopback_host(&hostname))
        && resolved_ips.iter().copied().any(is_internal_ip)
    {
        return SiteAccessDecision::deny(&hostname, "dns_resolved_internal_ip_blocked", None);
    }

    for raw_rule in &policy.blocklist {
        let rule = normalize_rule(raw_rule);
        if hostname_matches_rule(&hostname, &rule) {
            return SiteAccessDecision::deny(&hostname, "blocklist_match", Some(rule));
        }
    }

    let allowlist: Vec<String> = policy
        .allowlist
        .iter()
        .map(|r| normalize_rule(r))
        .filter(|r| !r.is_empty())
        .collect();
    if !allowlist.is_empty() {
        if let Some(matched) = allowlist
            .into_iter()
            .find(|rule| hostname_matches_rule(&hostname, rule))
        {
            return SiteAccessDecision::allow(&hostname, Some(matched), resolved_addrs);
        }
        return SiteAccessDecision::deny(&hostname, "not_in_allowlist", None);
    }

    SiteAccessDecision::allow(&hostname, None, resolved_addrs)
}

/// Evaluate URL access synchronously (for tests or pre-checks without DNS).
pub fn evaluate_site_access_static(
    raw_url: &str,
    policy: &SitePolicyConfig,
    server_allow_loopback: bool,
) -> SiteAccessDecision {
    evaluate_with_resolved(raw_url, policy, server_allow_loopback, &[], Vec::new())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn blocks_loopback_private_and_metadata_ips() {
        let policy = SitePolicyConfig::default();
        assert!(!evaluate_site_access_static("http://127.0.0.1:8000/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://localhost:7222/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://169.254.169.254/latest", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://192.168.1.26:8080/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://100.64.0.10:7223/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://[::ffff:127.0.0.1]/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://host.internal/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://localhost./mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://host.internal./mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://0.1.2.3:8004/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://198.18.0.1/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://[::127.0.0.1]/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://[64:ff9b::127.0.0.1]/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://[2001::1]/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("http://[2002:7f00:1::]/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("https://user:pass@api.github.com/mcp", &policy, false).allowed);
    }

    #[test]
    fn blocks_dns_rebound_internal_ips() {
        let policy = SitePolicyConfig::default();
        let ip: IpAddr = "10.0.0.5".parse().unwrap();
        let decision = evaluate_with_resolved("https://example.com/mcp", &policy, false, &[ip], Vec::new());
        assert!(!decision.allowed);
        assert_eq!(
            decision.reason.as_deref(),
            Some("dns_resolved_internal_ip_blocked")
        );
    }

    #[test]
    fn blocks_trailing_dot_fqdn_against_rules() {
        let policy = SitePolicyConfig {
            allowlist: vec!["github.com".to_string()],
            blocklist: vec!["gist.github.com".to_string()],
            allow_loopback_edge: false,
        };
        assert!(!evaluate_site_access_static("https://gist.github.com./mcp", &policy, false).allowed);
        assert!(evaluate_site_access_static("https://api.github.com./mcp", &policy, false).allowed);
    }

    #[test]
    fn allows_public_https_and_explicit_loopback_edge() {
        let policy = SitePolicyConfig::default();
        assert!(
            evaluate_site_access_static("https://api.githubcopilot.com/mcp/", &policy, false)
                .allowed
        );
        assert!(evaluate_site_access_static("http://127.0.0.1:7223/mcp", &policy, true).allowed);
        assert!(!evaluate_site_access_static("http://0.0.0.0:7223/mcp", &policy, true).allowed);
        // Server flag still does not unlock arbitrary private LAN IPs.
        assert!(!evaluate_site_access_static("http://192.168.1.26:7223/mcp", &policy, true).allowed);
    }

    #[test]
    fn enforces_blocklist_over_allowlist() {
        let policy = SitePolicyConfig {
            allowlist: vec!["github.com".to_string()],
            blocklist: vec!["gist.github.com".to_string()],
            allow_loopback_edge: false,
        };
        assert!(evaluate_site_access_static("https://api.github.com/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("https://gist.github.com/mcp", &policy, false).allowed);
        assert!(!evaluate_site_access_static("https://evil.com/mcp", &policy, false).allowed);
    }
}
