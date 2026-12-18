//! Desktop configuration and `vocabulary.json` correction helpers.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use seraph_protocol::edge::validate_backend_origin;
use thiserror::Error;

#[derive(Debug, Error)]
pub enum CoreConfigError {
    #[error("invalid backend origin: {0}")]
    InvalidOrigin(String),
    #[error("io error: {0}")]
    Io(#[from] std::io::Error),
    #[error("json error: {0}")]
    Json(#[from] serde_json::Error),
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum SttMode {
    WhisperkitAne,
    AppleSpeechOnDevice,
    JupyterRemoteWs,
}

// Platform-dependent default (`WhisperkitAne` on macOS, `JupyterRemoteWs` on Linux).
#[allow(clippy::derivable_impls)]
impl Default for SttMode {
    fn default() -> Self {
        #[cfg(target_os = "macos")]
        {
            Self::WhisperkitAne
        }
        #[cfg(not(target_os = "macos"))]
        {
            Self::JupyterRemoteWs
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct DesktopConfig {
    pub backend_origin: String,
    pub hotkey: String,
    pub stt_mode: SttMode,
    pub auto_speak: bool,
    pub hud_width: u32,
    pub hud_height: u32,
    pub edge_daemon_enabled: bool,
    pub edge_mcp_bridge_port: u16,
    pub vocabulary_path: Option<PathBuf>,
}

impl Default for DesktopConfig {
    fn default() -> Self {
        Self {
            backend_origin: "http://127.0.0.1:8004".to_string(),
            hotkey: if cfg!(target_os = "macos") {
                "Option+Space".to_string()
            } else {
                "Alt+Space".to_string()
            },
            stt_mode: SttMode::default(),
            auto_speak: true,
            hud_width: 580,
            hud_height: 220,
            edge_daemon_enabled: true,
            edge_mcp_bridge_port: 7224,
            vocabulary_path: None,
        }
    }
}

impl DesktopConfig {
    pub fn validated(mut self) -> Result<Self, CoreConfigError> {
        let (normalized, _) = validate_backend_origin(&self.backend_origin)
            .map_err(|e| CoreConfigError::InvalidOrigin(e.to_string()))?;
        self.backend_origin = normalized;
        if self.hotkey.trim().is_empty() {
            self.hotkey = DesktopConfig::default().hotkey;
        }
        self.hud_width = self.hud_width.clamp(420, 960);
        self.hud_height = self.hud_height.clamp(140, 640);
        Ok(self)
    }

    pub fn load_from_path(path: &Path) -> Result<Self, CoreConfigError> {
        if !path.is_file() {
            return Ok(Self::default());
        }
        let raw = std::fs::read_to_string(path)?;
        let parsed: Self = serde_json::from_str(&raw)?;
        parsed.validated()
    }

    pub fn save_to_path(&self, path: &Path) -> Result<(), CoreConfigError> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let validated = self.clone().validated()?;
        let json = serde_json::to_string_pretty(&validated)?;
        std::fs::write(path, json)?;
        Ok(())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(default)]
pub struct VocabularyConfig {
    pub terms: Vec<String>,
    pub replacements: BTreeMap<String, String>,
}

impl Default for VocabularyConfig {
    fn default() -> Self {
        let terms = [
            "Seraph",
            "Hangar",
            "Tailscale",
            "Cordis",
            "NSPanel",
            "WhisperKit",
            "Sanctum",
            "Quest Log",
            "Codex",
            "Armory",
            "seraph-mcp-host",
            "qwen4-35b-a3b",
        ]
        .into_iter()
        .map(str::to_string)
        .collect();

        let mut replacements = BTreeMap::new();
        replacements.insert("sarah".to_string(), "Seraph".to_string());
        replacements.insert("saraf".to_string(), "Seraph".to_string());
        replacements.insert("seraf".to_string(), "Seraph".to_string());
        replacements.insert("hanger".to_string(), "Hangar".to_string());
        replacements.insert("tail scale".to_string(), "Tailscale".to_string());
        replacements.insert("cordes".to_string(), "Cordis".to_string());

        Self {
            terms,
            replacements,
        }
    }
}

impl VocabularyConfig {
    pub fn load_or_default(path: &Path) -> Result<Self, CoreConfigError> {
        if !path.is_file() {
            return Ok(Self::default());
        }
        let raw = std::fs::read_to_string(path)?;
        let parsed: Self = serde_json::from_str(&raw)?;
        Ok(parsed)
    }

    pub fn save_to_path(&self, path: &Path) -> Result<(), CoreConfigError> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let json = serde_json::to_string_pretty(self)?;
        std::fs::write(path, json)?;
        Ok(())
    }
}

/// Apply case-insensitive whole-word/phrase replacements from `vocabulary.json`.
pub fn apply_vocabulary_corrections(transcript: &str, vocab: &VocabularyConfig) -> String {
    let mut output = transcript.to_string();
    for (needle, replacement) in &vocab.replacements {
        let needle_trimmed = needle.trim();
        if needle_trimmed.is_empty() {
            continue;
        }
        output = replace_case_insensitive_word(&output, needle_trimmed, replacement);
    }
    output
}

fn replace_case_insensitive_word(haystack: &str, needle: &str, replacement: &str) -> String {
    let lower_haystack = haystack.to_ascii_lowercase();
    let lower_needle = needle.to_ascii_lowercase();
    if lower_needle.is_empty() || !lower_haystack.is_ascii() || !lower_needle.is_ascii() {
        return haystack.to_string();
    }
    let bytes = haystack.as_bytes();
    let mut result = String::with_capacity(haystack.len());
    let mut cursor = 0;
    while let Some(pos) = lower_haystack[cursor..].find(&lower_needle) {
        let start = cursor + pos;
        let end = start + lower_needle.len();
        let left_ok = start == 0 || !bytes[start - 1].is_ascii_alphanumeric();
        let right_ok = end == bytes.len() || !bytes[end].is_ascii_alphanumeric();
        if left_ok && right_ok {
            result.push_str(&haystack[cursor..start]);
            result.push_str(replacement);
        } else {
            result.push_str(&haystack[cursor..end]);
        }
        cursor = end;
    }
    result.push_str(&haystack[cursor..]);
    result
}

pub fn default_config_dir() -> PathBuf {
    if let Ok(xdg) = std::env::var("XDG_CONFIG_HOME") {
        let trimmed = xdg.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join("seraph");
        }
    }
    if let Ok(home) = std::env::var("HOME") {
        let trimmed = home.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed).join(".config").join("seraph");
        }
    }
    PathBuf::from(".seraph")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_allowed_origins_and_rejects_public_http() {
        let ok = DesktopConfig {
            backend_origin: "https://jupyter.tailc2cf6a.ts.net/".to_string(),
            ..DesktopConfig::default()
        }
        .validated()
        .expect("tailscale https must validate");
        assert_eq!(ok.backend_origin, "https://jupyter.tailc2cf6a.ts.net");

        let bad = DesktopConfig {
            backend_origin: "https://example.com".to_string(),
            ..DesktopConfig::default()
        }
        .validated();
        assert!(bad.is_err());
    }

    #[test]
    fn applies_vocabulary_replacements_on_word_boundaries() {
        let vocab = VocabularyConfig::default();
        let corrected = apply_vocabulary_corrections(
            "Hey saraf, check hanger status over tail scale",
            &vocab,
        );
        assert_eq!(corrected, "Hey Seraph, check Hangar status over Tailscale");
    }

    #[test]
    fn vocabulary_roundtrip_file() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("vocabulary.json");
        let vocab = VocabularyConfig::default();
        vocab.save_to_path(&path).expect("save");
        let loaded = VocabularyConfig::load_or_default(&path).expect("load");
        assert_eq!(loaded, vocab);
    }
}
