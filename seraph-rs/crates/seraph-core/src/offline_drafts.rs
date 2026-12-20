//! Bounded, AES-256-GCM encrypted-at-rest offline voice-draft queue (#1638).
//!
//! Offline drafts are NEVER auto-replayed on reconnect; the operator explicitly
//! taps to send each draft with its original `client_msg_id`.

use std::path::PathBuf;

use base64::Engine;
use base64::engine::general_purpose::STANDARD as BASE64;
use ring::aead::{AES_256_GCM, Aad, LessSafeKey, NONCE_LEN, Nonce, UnboundKey};
use ring::rand::{SecureRandom, SystemRandom};
use serde::{Deserialize, Serialize};

use crate::config::write_atomic_private;

pub const MAX_OFFLINE_DRAFTS: usize = 20;
pub const MAX_OFFLINE_DRAFT_CHARS: usize = 4000;
pub const OFFLINE_DRAFT_TTL_SECS: i64 = 24 * 3600;
const DRAFTS_AAD: &[u8] = b"seraph-offline-drafts-v1";

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct OfflineVoiceDraft {
    pub client_msg_id: String,
    #[serde(default)]
    pub session_id: Option<String>,
    pub text: String,
    pub created_at_epoch: i64,
}

#[derive(Debug, Serialize, Deserialize)]
struct EncryptedDraftEnvelope {
    v: u8,
    nonce_b64: String,
    ciphertext_b64: String,
}

pub fn generate_draft_key() -> Result<[u8; 32], String> {
    let mut key = [0u8; 32];
    SystemRandom::new()
        .fill(&mut key)
        .map_err(|_| "offline_drafts_rng_failed".to_string())?;
    Ok(key)
}

#[derive(Debug, Clone)]
pub struct OfflineDraftStore {
    path: PathBuf,
    key: [u8; 32],
}

impl OfflineDraftStore {
    pub fn new(path: PathBuf, key: [u8; 32]) -> Self {
        Self { path, key }
    }

    fn cipher_key(&self) -> Result<LessSafeKey, String> {
        let unbound = UnboundKey::new(&AES_256_GCM, &self.key)
            .map_err(|_| "offline_drafts_key_invalid".to_string())?;
        Ok(LessSafeKey::new(unbound))
    }

    fn load_raw_or_empty(&self) -> Result<Vec<OfflineVoiceDraft>, String> {
        if !self.path.is_file() {
            return Ok(Vec::new());
        }
        let raw = std::fs::read_to_string(&self.path)
            .map_err(|_| "offline_drafts_read_failed".to_string())?;
        let env: EncryptedDraftEnvelope = serde_json::from_str(&raw)
            .map_err(|_| "offline_drafts_decrypt_failed".to_string())?;
        if env.v != 1 {
            return Err("offline_drafts_decrypt_failed".to_string());
        }
        let nonce_bytes = BASE64
            .decode(env.nonce_b64.as_bytes())
            .map_err(|_| "offline_drafts_decrypt_failed".to_string())?;
        let nonce_arr: [u8; NONCE_LEN] = nonce_bytes
            .try_into()
            .map_err(|_| "offline_drafts_decrypt_failed".to_string())?;
        let mut buf = BASE64
            .decode(env.ciphertext_b64.as_bytes())
            .map_err(|_| "offline_drafts_decrypt_failed".to_string())?;
        let key = self.cipher_key()?;
        let plaintext = key
            .open_in_place(Nonce::assume_unique_for_key(nonce_arr), Aad::from(DRAFTS_AAD), &mut buf)
            .map_err(|_| "offline_drafts_decrypt_failed".to_string())?;
        serde_json::from_slice::<Vec<OfflineVoiceDraft>>(plaintext)
            .map_err(|_| "offline_drafts_decrypt_failed".to_string())
    }

    fn save_all(&self, drafts: &[OfflineVoiceDraft]) -> Result<(), String> {
        let mut buf = serde_json::to_vec(drafts)
            .map_err(|_| "offline_drafts_encode_failed".to_string())?;
        let mut nonce_bytes = [0u8; NONCE_LEN];
        SystemRandom::new()
            .fill(&mut nonce_bytes)
            .map_err(|_| "offline_drafts_rng_failed".to_string())?;
        let key = self.cipher_key()?;
        key.seal_in_place_append_tag(
            Nonce::assume_unique_for_key(nonce_bytes),
            Aad::from(DRAFTS_AAD),
            &mut buf,
        )
        .map_err(|_| "offline_drafts_encrypt_failed".to_string())?;
        let env = EncryptedDraftEnvelope {
            v: 1,
            nonce_b64: BASE64.encode(nonce_bytes),
            ciphertext_b64: BASE64.encode(buf),
        };
        let encoded = serde_json::to_vec(&env)
            .map_err(|_| "offline_drafts_encode_failed".to_string())?;
        write_atomic_private(&self.path, &encoded)
            .map_err(|_| "offline_drafts_write_failed".to_string())
    }

    fn prune_expired(drafts: &mut Vec<OfflineVoiceDraft>, now_epoch: i64) -> bool {
        let before = drafts.len();
        drafts.retain(|d| now_epoch.saturating_sub(d.created_at_epoch) <= OFFLINE_DRAFT_TTL_SECS);
        drafts.len() != before
    }

    pub fn enqueue(&self, mut draft: OfflineVoiceDraft, now_epoch: i64) -> Result<bool, String> {
        let id = draft.client_msg_id.trim();
        if id.is_empty() || id.len() > 128 {
            return Err("invalid_client_msg_id".to_string());
        }
        let trimmed_text = draft.text.trim();
        if trimmed_text.is_empty() {
            return Err("draft_text_empty".to_string());
        }
        draft.client_msg_id = id.to_string();
        draft.text = trimmed_text.chars().take(MAX_OFFLINE_DRAFT_CHARS).collect();
        draft.created_at_epoch = now_epoch;

        let mut drafts = self.load_raw_or_empty()?;
        Self::prune_expired(&mut drafts, now_epoch);
        if drafts.iter().any(|d| d.client_msg_id == draft.client_msg_id) {
            return Ok(false);
        }
        drafts.push(draft);
        if drafts.len() > MAX_OFFLINE_DRAFTS {
            let overflow = drafts.len() - MAX_OFFLINE_DRAFTS;
            drafts.drain(0..overflow);
        }
        self.save_all(&drafts)?;
        Ok(true)
    }

    pub fn list(&self, now_epoch: i64) -> Result<Vec<OfflineVoiceDraft>, String> {
        let mut drafts = self.load_raw_or_empty()?;
        if Self::prune_expired(&mut drafts, now_epoch) {
            self.save_all(&drafts)?;
        }
        Ok(drafts)
    }

    pub fn remove(
        &self,
        client_msg_id: &str,
        now_epoch: i64,
    ) -> Result<Option<OfflineVoiceDraft>, String> {
        let mut drafts = self.load_raw_or_empty()?;
        let pruned = Self::prune_expired(&mut drafts, now_epoch);
        let idx = drafts.iter().position(|d| d.client_msg_id == client_msg_id);
        let removed = idx.map(|i| drafts.remove(i));
        if removed.is_some() || pruned {
            self.save_all(&drafts)?;
        }
        Ok(removed)
    }

    pub fn clear(&self) -> Result<(), String> {
        if self.path.is_file() {
            std::fs::remove_file(&self.path)
                .map_err(|_| "offline_drafts_clear_failed".to_string())?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encrypts_at_rest_and_rejects_tampering_or_wrong_key() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("drafts.enc.json");
        let key = generate_draft_key().unwrap();
        let store = OfflineDraftStore::new(path.clone(), key);

        let inserted = store
            .enqueue(
                OfflineVoiceDraft {
                    client_msg_id: "cid-secret-1".to_string(),
                    session_id: Some("sess-1".to_string()),
                    text: "Super secret offline voice memo".to_string(),
                    created_at_epoch: 0,
                },
                1000,
            )
            .unwrap();
        assert!(inserted);

        let on_disk = std::fs::read_to_string(&path).unwrap();
        assert!(!on_disk.contains("Super secret offline voice memo"));
        assert!(!on_disk.contains("cid-secret-1"));

        let listed = store.list(1000).unwrap();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].text, "Super secret offline voice memo");

        // Wrong key fails closed.
        let wrong_store = OfflineDraftStore::new(path.clone(), generate_draft_key().unwrap());
        assert_eq!(wrong_store.list(1000).unwrap_err(), "offline_drafts_decrypt_failed");

        // Tampered ciphertext fails closed.
        let mut val: serde_json::Value = serde_json::from_str(&on_disk).unwrap();
        val["ciphertext_b64"] = serde_json::json!(BASE64.encode(b"tampered-ciphertext-bytes"));
        std::fs::write(&path, serde_json::to_vec(&val).unwrap()).unwrap();
        assert_eq!(store.list(1000).unwrap_err(), "offline_drafts_decrypt_failed");
    }

    #[test]
    fn enforces_cap_ttl_idempotency_and_validation() {
        let dir = tempfile::tempdir().unwrap();
        let store = OfflineDraftStore::new(dir.path().join("drafts.enc.json"), generate_draft_key().unwrap());

        assert!(store
            .enqueue(
                OfflineVoiceDraft {
                    client_msg_id: "".to_string(),
                    session_id: None,
                    text: "hi".to_string(),
                    created_at_epoch: 0,
                },
                100,
            )
            .is_err());
        assert!(store
            .enqueue(
                OfflineVoiceDraft {
                    client_msg_id: "x".repeat(129),
                    session_id: None,
                    text: "hi".to_string(),
                    created_at_epoch: 0,
                },
                100,
            )
            .is_err());

        for i in 0..25 {
            assert!(store
                .enqueue(
                    OfflineVoiceDraft {
                        client_msg_id: format!("cid-{i}"),
                        session_id: None,
                        text: format!("draft {i}"),
                        created_at_epoch: 0,
                    },
                    1000 + i as i64,
                )
                .unwrap());
        }
        // Duplicate id is idempotent (false).
        assert!(!store
            .enqueue(
                OfflineVoiceDraft {
                    client_msg_id: "cid-24".to_string(),
                    session_id: None,
                    text: "duplicate".to_string(),
                    created_at_epoch: 0,
                },
                2000,
            )
            .unwrap());

        let capped = store.list(2000).unwrap();
        assert_eq!(capped.len(), MAX_OFFLINE_DRAFTS);
        assert_eq!(capped.first().unwrap().client_msg_id, "cid-5");
        assert_eq!(capped.last().unwrap().client_msg_id, "cid-24");

        // Remove returns matching draft.
        let removed = store.remove("cid-24", 2000).unwrap().unwrap();
        assert_eq!(removed.text, "draft 24");
        assert_eq!(store.list(2000).unwrap().len(), MAX_OFFLINE_DRAFTS - 1);

        // TTL expires entries past 24h.
        let expired = store.list(2000 + OFFLINE_DRAFT_TTL_SECS + 10).unwrap();
        assert!(expired.is_empty());
    }
}
