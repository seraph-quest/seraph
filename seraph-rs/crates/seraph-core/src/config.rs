//! Desktop configuration and `vocabulary.json` correction helpers.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use serde::{Deserialize, Serialize};
use seraph_protocol::edge::validate_backend_origin;
use thiserror::Error;

static TMP_WRITE_SEQ: AtomicU64 = AtomicU64::new(0);

/// Atomically write `bytes` to `path` via a sibling `0o600` temp file + fsync + rename.
pub fn write_atomic_private(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    std::fs::create_dir_all(parent)?;
    let seq = TMP_WRITE_SEQ.fetch_add(1, Ordering::Relaxed);
    let file_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("config");
    let tmp_path = parent.join(format!(".{file_name}.{}.{seq}.tmp", std::process::id()));

    let write_res = (|| -> std::io::Result<()> {
        use std::io::Write;
        #[cfg(unix)]
        let mut file = {
            use std::os::unix::fs::OpenOptionsExt;
            std::fs::OpenOptions::new()
                .create_new(true)
                .write(true)
                .mode(0o600)
                .open(&tmp_path)?
        };
        #[cfg(not(unix))]
        let mut file = std::fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&tmp_path)?;
        file.write_all(bytes)?;
        file.sync_all()?;
        drop(file);
        std::fs::rename(&tmp_path, path)?;
        Ok(())
    })();

    if write_res.is_err() {
        let _ = std::fs::remove_file(&tmp_path);
    }
    write_res
}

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

fn default_tts_voice() -> String {
    "af_heart".to_string()
}

fn default_tts_speed() -> f32 {
    1.0
}

fn default_voice_language() -> String {
    "auto".to_string()
}

fn sanitize_tts_voice(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty()
        || trimmed.len() > 40
        || !trimmed
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        return default_tts_voice();
    }
    trimmed.to_string()
}

fn sanitize_voice_language(raw: &str) -> String {
    let lower = raw.trim().to_ascii_lowercase();
    if lower.is_empty() || lower == "auto" {
        return default_voice_language();
    }
    let valid_chars = lower.bytes().all(|b| b.is_ascii_lowercase() || b == b'-');
    if (2..=8).contains(&lower.len())
        && valid_chars
        && !lower.starts_with('-')
        && !lower.ends_with('-')
    {
        lower
    } else {
        default_voice_language()
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(default)]
pub struct DesktopConfig {
    pub backend_origin: String,
    pub hotkey: String,
    pub stt_mode: SttMode,
    pub auto_speak: bool,
    #[serde(default = "default_tts_voice")]
    pub tts_voice: String,
    #[serde(default = "default_tts_speed")]
    pub tts_speed: f32,
    #[serde(default = "default_voice_language")]
    pub voice_language: String,
    pub hud_width: u32,
    pub hud_height: u32,
    pub edge_daemon_enabled: bool,
    pub edge_mcp_bridge_port: u16,
    pub vocabulary_path: Option<PathBuf>,
    #[serde(default)]
    pub setup_completed: bool,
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
            tts_voice: default_tts_voice(),
            tts_speed: default_tts_speed(),
            voice_language: default_voice_language(),
            hud_width: 580,
            hud_height: 220,
            edge_daemon_enabled: false,
            edge_mcp_bridge_port: 7224,
            vocabulary_path: None,
            setup_completed: false,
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
        self.tts_voice = sanitize_tts_voice(&self.tts_voice);
        self.tts_speed = if self.tts_speed.is_finite() {
            self.tts_speed.clamp(0.5, 2.0)
        } else {
            default_tts_speed()
        };
        self.voice_language = sanitize_voice_language(&self.voice_language);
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
        let validated = self.clone().validated()?;
        let json = serde_json::to_string_pretty(&validated)?;
        write_atomic_private(path, json.as_bytes())?;
        Ok(())
    }

    pub fn needs_first_run_setup(&self, has_auth_session: bool) -> bool {
        !self.setup_completed || !has_auth_session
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
        let terms = ["Seraph", "Tailscale"]
            .into_iter()
            .map(str::to_string)
            .collect();

        let mut replacements = BTreeMap::new();
        replacements.insert("sarah".to_string(), "Seraph".to_string());
        replacements.insert("saraf".to_string(), "Seraph".to_string());
        replacements.insert("seraf".to_string(), "Seraph".to_string());
        replacements.insert("tail scale".to_string(), "Tailscale".to_string());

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
        let json = serde_json::to_string_pretty(self)?;
        write_atomic_private(path, json.as_bytes())?;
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
    let needle_lower: Vec<char> = needle.chars().flat_map(char::to_lowercase).collect();
    if needle_lower.is_empty() {
        return haystack.to_string();
    }
    let hay_chars: Vec<(usize, char)> = haystack.char_indices().collect();
    let mut result = String::with_capacity(haystack.len());
    let mut i = 0;
    let mut last_byte = 0;

    while i < hay_chars.len() {
        let left_ok = i == 0 || !hay_chars[i - 1].1.is_alphanumeric();
        if left_ok {
            let mut h_idx = i;
            let mut n_idx = 0;
            let mut matched = true;
            while n_idx < needle_lower.len() {
                let Some(&(_, ch)) = hay_chars.get(h_idx) else {
                    matched = false;
                    break;
                };
                for lc in ch.to_lowercase() {
                    if needle_lower.get(n_idx) != Some(&lc) {
                        matched = false;
                        break;
                    }
                    n_idx += 1;
                }
                if !matched {
                    break;
                }
                h_idx += 1;
            }
            let right_ok =
                matched && (h_idx == hay_chars.len() || !hay_chars[h_idx].1.is_alphanumeric());
            if matched && n_idx == needle_lower.len() && right_ok {
                let start_byte = hay_chars[i].0;
                let end_byte = if h_idx < hay_chars.len() {
                    hay_chars[h_idx].0
                } else {
                    haystack.len()
                };
                result.push_str(&haystack[last_byte..start_byte]);
                result.push_str(replacement);
                last_byte = end_byte;
                i = h_idx;
                continue;
            }
        }
        i += 1;
    }
    result.push_str(&haystack[last_byte..]);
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
    fn default_vocabulary_is_neutral_and_preserves_existing_file() {
        let vocab = VocabularyConfig::default();
        assert_eq!(vocab.terms, vec!["Seraph", "Tailscale"]);
        for forbidden in [
            "Hangar",
            "Cordis",
            "NSPanel",
            "WhisperKit",
            "seraph-mcp-host",
            "qwen4-35b-a3b",
        ] {
            assert!(!vocab.terms.iter().any(|t| t == forbidden));
        }
        assert!(!vocab.replacements.contains_key("hanger"));
        assert!(!vocab.replacements.contains_key("cordes"));

        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("vocabulary.json");
        let custom_json = r#"{"terms":["MyProject","CustomTerm"],"replacements":{"my proj":"MyProject"}}"#;
        std::fs::write(&path, custom_json).expect("write existing vocab");
        let loaded = VocabularyConfig::load_or_default(&path).expect("load existing vocab");
        assert_eq!(loaded.terms, vec!["MyProject", "CustomTerm"]);
        assert_eq!(
            loaded.replacements.get("my proj").map(String::as_str),
            Some("MyProject")
        );
    }

    #[test]
    fn applies_vocabulary_replacements_on_word_boundaries() {
        let vocab = VocabularyConfig::default();
        let corrected = apply_vocabulary_corrections(
            "Hey saraf, check seraf status over tail scale",
            &vocab,
        );
        assert_eq!(corrected, "Hey Seraph, check Seraph status over Tailscale");
    }

    #[test]
    fn applies_vocabulary_replacements_on_unicode_word_boundaries() {
        let vocab = VocabularyConfig::default();
        assert_eq!(
            apply_vocabulary_corrections("Écoute sarah, ça marche très bien!", &vocab),
            "Écoute Seraph, ça marche très bien!"
        );
        assert_eq!(
            apply_vocabulary_corrections("Cześć saraf, żółć i tail scale.", &vocab),
            "Cześć Seraph, żółć i Tailscale."
        );
        // Should not match inside a word with Unicode neighbors.
        assert_eq!(
            apply_vocabulary_corrections("ésarafé stays untouched", &vocab),
            "ésarafé stays untouched"
        );
    }

    #[test]
    fn validates_voice_speed_and_language_settings() {
        let nan_cfg = DesktopConfig {
            tts_voice: "invalid voice!".to_string(),
            tts_speed: f32::NAN,
            voice_language: "bad_lang_123".to_string(),
            ..DesktopConfig::default()
        }
        .validated()
        .expect("defaults recover invalid voice settings");
        assert_eq!(nan_cfg.tts_voice, "af_heart");
        assert_eq!(nan_cfg.tts_speed, 1.0);
        assert_eq!(nan_cfg.voice_language, "auto");

        let clamped = DesktopConfig {
            tts_voice: "ff_siwis".to_string(),
            tts_speed: 9.5,
            voice_language: "FR".to_string(),
            ..DesktopConfig::default()
        }
        .validated()
        .expect("valid french voice");
        assert_eq!(clamped.tts_voice, "ff_siwis");
        assert_eq!(clamped.tts_speed, 2.0);
        assert_eq!(clamped.voice_language, "fr");
    }

    #[test]
    fn vocabulary_roundtrip_file() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("vocabulary.json");
        let vocab = VocabularyConfig::default();
        vocab.save_to_path(&path).expect("save");
        let loaded = VocabularyConfig::load_or_default(&path).expect("load");
        assert_eq!(loaded, vocab);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&path).expect("meta").permissions().mode() & 0o777;
            assert_eq!(mode, 0o600);
        }
    }

    #[test]
    fn needs_first_run_setup_checks_flag_and_session() {
        let mut cfg = DesktopConfig::default();
        assert!(!cfg.setup_completed);
        assert!(cfg.needs_first_run_setup(false));
        assert!(cfg.needs_first_run_setup(true));
        cfg.setup_completed = true;
        assert!(cfg.needs_first_run_setup(false));
        assert!(!cfg.needs_first_run_setup(true));
    }
}
