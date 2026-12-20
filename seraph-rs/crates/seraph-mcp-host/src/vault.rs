//! Vault secret lookup with POSIX `0600` safety enforcement for file-backed secrets.

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;

use serde_json::Value;
use thiserror::Error;

#[derive(Debug, Error)]
pub enum VaultError {
    #[error("vault file permissions too permissive for {0} (expected 0600)")]
    UnsafePermissions(PathBuf),
    #[error("failed reading vault store {0}: {1}")]
    Io(PathBuf, std::io::Error),
    #[error("invalid vault json in {0}: {1}")]
    Json(PathBuf, serde_json::Error),
}

pub trait VaultResolver: Send + Sync {
    fn snapshot(&self) -> Result<BTreeMap<String, String>, VaultError>;
}

#[derive(Debug, Default)]
pub struct FileAndEnvVaultResolver {
    vault_file: Option<PathBuf>,
}

impl FileAndEnvVaultResolver {
    pub fn new(vault_file: Option<PathBuf>) -> Self {
        Self { vault_file }
    }
}

impl VaultResolver for FileAndEnvVaultResolver {
    fn snapshot(&self) -> Result<BTreeMap<String, String>, VaultError> {
        let mut secrets = BTreeMap::new();
        let Some(path) = &self.vault_file else {
            return Ok(secrets);
        };
        if !path.exists() {
            return Ok(secrets);
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let meta = std::fs::metadata(path).map_err(|e| VaultError::Io(path.clone(), e))?;
            let mode = meta.permissions().mode() & 0o777;
            if mode & 0o077 != 0 {
                return Err(VaultError::UnsafePermissions(path.clone()));
            }
        }
        let raw = std::fs::read_to_string(path).map_err(|e| VaultError::Io(path.clone(), e))?;
        let parsed: BTreeMap<String, Value> =
            serde_json::from_str(&raw).map_err(|e| VaultError::Json(path.clone(), e))?;
        for (k, v) in parsed {
            if let Some(s) = v.as_str() {
                secrets.insert(k, s.to_string());
            }
        }
        Ok(secrets)
    }
}

#[derive(Debug, Default, Clone)]
pub struct InMemoryVaultResolver {
    pub secrets: Arc<BTreeMap<String, String>>,
}

impl InMemoryVaultResolver {
    pub fn from_pairs(pairs: impl IntoIterator<Item = (String, String)>) -> Self {
        Self {
            secrets: Arc::new(pairs.into_iter().collect()),
        }
    }
}

impl VaultResolver for InMemoryVaultResolver {
    fn snapshot(&self) -> Result<BTreeMap<String, String>, VaultError> {
        Ok((*self.secrets).clone())
    }
}
