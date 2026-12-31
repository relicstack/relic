//! Find the tools that relic uses. Read `relic.toml` at startup.
//!
//! Use this search order:
//!   1. Use the file in $RELIC_CONFIG if this variable has a value.
//!   2. Else, search the current directory and its parent directories for `relic.toml`.
//!   3. If there is no file, use the default values.
//!
//! Resolve paths with directory components from the config file's directory.
//! Keep names with one component unchanged.
//! The operating system can use PATH lookup for program names.
//! Always resolve `model_dir` from the config file's directory.

use anyhow::{Context, Result};
use serde::Deserialize;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

#[derive(Debug, Clone)]
pub struct Config {
    /// Select the Souffle program or its wrapper script.
    pub souffle: PathBuf,
    /// Select the Bear program. Bear records build commands in a compilation database.
    pub bear: PathBuf,
    /// Map each registered language to its name, for example, "cpp".
    /// Each language has an extractor. Use `create-db --lang <name>` to select one.
    pub languages: BTreeMap<String, Language>,
    /// Give the optional directory that contains policy facts, such as source and sink lists.
    pub data_dir: Option<PathBuf>,
    /// Give the model directory. Souffle uses it to find schema include files.
    pub model_dir: PathBuf,
    /// Give the additional Souffle include directories. Souffle searches them after `model_dir`.
    pub include_dirs: Vec<PathBuf>,
}

#[derive(Debug, Clone)]
pub struct Language {
    pub extractor: PathBuf,
}

impl Config {
    pub fn load() -> Result<Self> {
        match find_config_file()? {
            Some(path) => Self::from_file(&path),
            None => Ok(Self::defaults()),
        }
    }

    fn defaults() -> Self {
        let mut languages = BTreeMap::new();
        languages.insert(
            "cpp".to_string(),
            Language {
                extractor: PathBuf::from(
                    "languages/cpp/extractors/clang/build/relic-cpp-extractor",
                ),
            },
        );
        Config {
            souffle: PathBuf::from("souffle"),
            bear: PathBuf::from("bear"),
            languages,
            data_dir: None,
            model_dir: PathBuf::from("model"),
            include_dirs: Vec::new(),
        }
    }

    fn from_file(path: &Path) -> Result<Self> {
        let text = std::fs::read_to_string(path)
            .with_context(|| format!("reading config {}", path.display()))?;
        let raw: RawConfig =
            toml::from_str(&text).with_context(|| format!("parsing config {}", path.display()))?;

        let base = path.parent().unwrap_or_else(|| Path::new("."));
        let d = Self::defaults();

        let languages = if raw.languages.is_empty() {
            d.languages
        } else {
            raw.languages
                .into_iter()
                .map(|(name, lang)| {
                    (
                        name,
                        Language {
                            extractor: resolve(base, lang.extractor),
                        },
                    )
                })
                .collect()
        };

        Ok(Config {
            souffle: raw.souffle.map(|p| resolve(base, p)).unwrap_or(d.souffle),
            bear: raw.bear.map(|p| resolve(base, p)).unwrap_or(d.bear),
            languages,
            data_dir: raw.data_dir.map(|p| resolve(base, p)),
            model_dir: raw
                .model_dir
                .map(|p| base.join(p))
                .unwrap_or_else(|| base.join(d.model_dir)),
            include_dirs: raw
                .include_dirs
                .unwrap_or_default()
                .into_iter()
                .map(|p| resolve(base, p))
                .collect(),
        })
    }
}

// Resolve a relative path from the config directory.
// Keep a command name such as "souffle" unchanged so PATH lookup works.
fn resolve(base: &Path, p: PathBuf) -> PathBuf {
    if p.is_absolute() || p.components().count() == 1 {
        p
    } else {
        base.join(p)
    }
}

// All top-level fields in the config file are optional.
// Use default values for fields that the file does not set.
#[derive(Deserialize, Default)]
struct RawConfig {
    souffle: Option<PathBuf>,
    bear: Option<PathBuf>,
    data_dir: Option<PathBuf>,
    model_dir: Option<PathBuf>,
    include_dirs: Option<Vec<PathBuf>>,
    #[serde(default)]
    languages: BTreeMap<String, RawLanguage>,
}

#[derive(Deserialize)]
struct RawLanguage {
    extractor: PathBuf,
}

fn find_config_file() -> Result<Option<PathBuf>> {
    if let Ok(p) = std::env::var("RELIC_CONFIG") {
        return Ok(Some(PathBuf::from(p)));
    }
    let mut dir = std::env::current_dir()?;
    loop {
        let candidate = dir.join("relic.toml");
        if candidate.is_file() {
            return Ok(Some(candidate));
        }
        if !dir.pop() {
            return Ok(None);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_relative_paths_and_keeps_bare_commands() {
        let dir = tempfile::tempdir().unwrap();
        let cfg_path = dir.path().join("relic.toml");
        std::fs::write(
            &cfg_path,
            "souffle = \"souffle\"\ndata_dir = \"queries/data/cpp\"\n\
             [languages.cpp]\nextractor = \"build/extractor\"\n",
        )
        .unwrap();

        let cfg = Config::from_file(&cfg_path).unwrap();
        assert_eq!(cfg.souffle, PathBuf::from("souffle")); // Keep the command name unchanged.
        assert_eq!(cfg.data_dir, Some(dir.path().join("queries/data/cpp")));
        assert_eq!(
            cfg.languages["cpp"].extractor,
            dir.path().join("build/extractor")
        );
    }

    #[test]
    fn missing_languages_fall_back_to_default_cpp() {
        let dir = tempfile::tempdir().unwrap();
        let cfg_path = dir.path().join("relic.toml");
        std::fs::write(&cfg_path, "souffle = \"souffle\"\n").unwrap();

        let cfg = Config::from_file(&cfg_path).unwrap();
        let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let shipped = Config::from_file(&root.join("relic.toml")).unwrap();
        assert_eq!(
            root.join(&cfg.languages["cpp"].extractor),
            shipped.languages["cpp"].extractor
        );
        assert_eq!(cfg.data_dir, None);
    }
}
