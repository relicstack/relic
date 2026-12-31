//! Publish facts, metadata and the extraction cache together. A Docker
//! mount can prevent a rename of the database directory itself. Keep each
//! generation inside that directory and switch one relative link instead.

use super::{read_meta, DbMeta, DB_META_FILE, DB_META_VERSION, SCHEMA_VERSION};
use anyhow::{bail, Context, Result};
use std::collections::BTreeSet;
use std::ffi::OsString;
use std::fs::{self, File};
use std::io::ErrorKind;
use std::os::unix::fs::symlink;
use std::path::{Path, PathBuf};
use tempfile::TempDir;

const CURRENT: &str = ".relic-current";
const WRITER: &str = ".relic-writer";
const PENDING: &str = ".relic-build-pending";
const PREFIX: &str = ".relic-generation-";
const MARKER: &str = ".relic-snapshot";

#[derive(serde::Serialize, serde::Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub(super) struct PendingTrace {
    pub relic_build_outputs: BTreeSet<PathBuf>,
}

pub(super) struct Update {
    directory: PathBuf,
    previous: Option<PathBuf>,
    stage: TempDir,
    _lock: File,
    trace_complete: bool,
}

impl Update {
    // Serialize writers without delaying queries during extraction.
    // The operating system releases the lock even after a crash.
    pub fn start(directory: &Path) -> Result<Self> {
        let path = directory.join(WRITER);
        let lock = match File::create_new(&path) {
            Ok(file) => file,
            Err(e) if e.kind() == ErrorKind::AlreadyExists => {
                if !path.symlink_metadata()?.is_file() {
                    bail!("invalid database lock {}", path.display());
                }
                File::options().write(true).open(path)?
            }
            Err(e) => return Err(e.into()),
        };
        lock.lock().context("locking database for extraction")?;
        let previous = current(directory)?;
        let stage = generation(directory)?;
        Ok(Self {
            directory: directory.to_owned(),
            previous,
            stage,
            _lock: lock,
            trace_complete: false,
        })
    }

    pub fn stage(&self) -> &Path {
        self.stage.path()
    }

    // A flat database from an older release can have facts but no
    // saved commands. Require a full trace before replacing those facts.
    pub fn has_database(&self) -> Result<bool> {
        if self.previous.is_some() {
            return Ok(true);
        }
        for name in [CURRENT, DB_META_FILE, "compilations.facts"] {
            match self.directory.join(name).symlink_metadata() {
                Ok(_) => return Ok(true),
                Err(e) if e.kind() == ErrorKind::NotFound => {}
                Err(e) => return Err(e.into()),
            }
        }
        Ok(false)
    }

    // Mark the trace before Bear can create an object. If a build stops
    // after compiling `new.o`, the next build can skip `new.o`. The old
    // database then lacks the command for that file.
    pub fn begin_trace(&self, rebuild: bool) -> Result<Option<PendingTrace>> {
        let path = self.directory.join(PENDING);
        match File::create_new(&path) {
            Ok(file) => {
                file.sync_all()?;
                File::open(&self.directory)?.sync_all()?;
                Ok(None)
            }
            Err(e) if e.kind() == ErrorKind::AlreadyExists => {
                let info = path.symlink_metadata()?;
                if !info.is_file() {
                    bail!("invalid build marker {}", path.display());
                }
                if !rebuild {
                    bail!("previous build did not finish. Clean the build and run it again with --rebuild");
                }
                // The marker is empty until Bear records an output.
                let pending = if info.len() == 0 {
                    PendingTrace::default()
                } else {
                    serde_json::from_slice(&fs::read(path)?).context("invalid build marker")?
                };
                Ok(Some(pending))
            }
            Err(e) => Err(e.into()),
        }
    }

    // Save the output paths before extraction. A failed build can add
    // `new.o` even though the previous database has no command for it.
    // Replace the marker in one step so an interruption cannot truncate it.
    pub fn save_trace_outputs(&self, pending: &PendingTrace) -> Result<()> {
        let temporary = self.stage().join(PENDING);
        let mut file = File::create_new(&temporary)?;
        serde_json::to_writer(&mut file, pending)?;
        file.sync_all()?;
        fs::rename(temporary, self.directory.join(PENDING))?;
        File::open(&self.directory)?.sync_all()?;
        Ok(())
    }

    // Undo a new marker only when the operating system could not start
    // Bear. An older marker still protects an earlier incomplete build.
    pub fn cancel_trace(&self) -> Result<()> {
        fs::remove_file(self.directory.join(PENDING))?;
        File::open(&self.directory)?.sync_all()?;
        Ok(())
    }

    // Clear the marker only after the new database or an unchanged
    // result is ready. A failure during extraction must keep the marker.
    pub fn trace_succeeded(&mut self) {
        self.trace_complete = true;
    }

    // Only the extractor can check the command keys, dependencies and fact
    // contents. Give it a cache only when the public files still point to
    // the same generation and the metadata describes a compatible database.
    pub fn reusable(&self, lang: &str, partial: bool, root: &Path) -> Option<(PathBuf, DbMeta)> {
        let old = self.previous.as_ref()?;
        let meta = read_meta(old).ok()?;
        if meta.version != DB_META_VERSION
            || meta.schema_version != Some(SCHEMA_VERSION)
            || meta.languages != [lang]
            || meta.allow_partial != partial
            || meta.project_root.as_deref() != Some(root)
            || meta.next_id != next_id(old).ok()?
            || !old.join("cache").symlink_metadata().ok()?.is_dir()
        {
            return None;
        }
        for name in public_files(old).ok()? {
            if fs::read_link(self.directory.join(&name)).ok()? != Path::new(CURRENT).join(name) {
                return None;
            }
        }
        Some((old.clone(), meta))
    }

    // Keep an old Bear inventory available after a schema upgrade. The
    // caller checks the original project, build command and checksum.
    pub fn previous(&self) -> Option<&Path> {
        self.previous.as_deref()
    }

    // A previous update can stop after publication but before cleanup.
    // Recover that space even if the current request needs no new facts.
    pub fn unchanged(self) -> Result<()> {
        self.stage.close()?;
        let _publication = lock_readers(&self.directory)?;
        finish(
            &self.directory,
            self.previous
                .as_deref()
                .context("missing previous database")?,
            self.trace_complete,
        )
    }

    // Prepare the final links before publishing. During conversion from
    // a flat database, each link must still read the old file. A failure
    // between any two renames then leaves all old rows available.
    pub fn publish(self) -> Result<()> {
        let files = public_files(self.stage())?;
        let mut legacy = None;
        for name in &files {
            let path = self.directory.join(name);
            match path.symlink_metadata() {
                Ok(info) if info.is_file() && self.previous.is_none() => {
                    let old = match &legacy {
                        Some(old) => old,
                        None => legacy.insert(generation(&self.directory)?),
                    };
                    fs::hard_link(&path, old.path().join(name))?;
                }
                Ok(info) if !info.is_symlink() && !info.is_file() => {
                    bail!("cannot replace database file {}", path.display())
                }
                Err(e) if e.kind() != ErrorKind::NotFound => return Err(e.into()),
                _ => {}
            }
        }
        sync_files(self.stage())?;
        let publication = lock_readers(&self.directory)?;
        if self
            .directory
            .join(CURRENT)
            .symlink_metadata()
            .is_ok_and(|info| info.is_dir())
        {
            preserve_copy(&self.directory)?;
        }
        if let Some(old) = legacy {
            sync_files(old.path())?;
            activate(&self.directory, old)?;
            publication.sync_all()?;
        }
        for name in &files {
            let path = self.directory.join(name);
            let target = Path::new(CURRENT).join(name);
            if fs::read_link(&path).as_ref().ok() != Some(&target) {
                replace_link(self.stage(), &target, &path)?;
            }
        }
        // Save the public links before redirecting them to the new files.
        publication.sync_all()?;
        let active = activate(&self.directory, self.stage)?;
        finish(&self.directory, &active, self.trace_complete)
    }
}

// Wait for queries that still use the old files. New queries can start
// after the current link and all public file names agree.
fn lock_readers(directory: &Path) -> Result<File> {
    let lock = File::open(directory)?;
    lock.lock().context("locking database for publication")?;
    Ok(lock)
}

fn generation(directory: &Path) -> Result<TempDir> {
    let dir = tempfile::Builder::new()
        .prefix(PREFIX)
        .tempdir_in(directory)?;
    fs::write(
        dir.path().join(MARKER),
        dir.path().file_name().unwrap().as_encoded_bytes(),
    )?;
    Ok(dir)
}

// Check the link before using its target. A broken link can point to
// a missing generation. A copy made with `cp -L` can contain a directory
// in place of the link. Treat that copy as a flat database.
fn current(directory: &Path) -> Result<Option<PathBuf>> {
    let link = directory.join(CURRENT);
    match fs::read_link(&link) {
        Ok(name) if name.file_name() == Some(name.as_os_str()) => {
            let path = directory.join(name);
            Ok(managed(&path).then_some(path))
        }
        Ok(_) => Ok(None),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
        Err(e) if e.kind() == ErrorKind::InvalidInput && link.is_dir() => Ok(None),
        Err(e) => Err(e).with_context(|| format!("reading {}", link.display())),
    }
}

// A copy that followed links has two sets of regular files. Retain the
// copy of `.relic-current` under a separate name. Never move an unknown
// directory or one whose public files still depend on the directory.
fn preserve_copy(directory: &Path) -> Result<()> {
    let path = directory.join(CURRENT);
    let marker = path.join(MARKER);
    let invalid = || {
        format!("{} must be a symbolic link. Copy the original database with cp -a or choose another output directory", path.display())
    };
    if !marker.symlink_metadata().is_ok_and(|info| info.is_file()) {
        bail!("{}", invalid());
    }
    let name = PathBuf::from(fs::read_to_string(marker).with_context(invalid)?);
    if name.file_name() != Some(name.as_os_str()) || !managed(&directory.join(name)) {
        bail!("{}", invalid());
    }
    for file in public_files(&path).with_context(invalid)? {
        if !directory
            .join(file)
            .symlink_metadata()
            .is_ok_and(|info| info.is_file())
        {
            bail!("{}", invalid());
        }
    }
    let backup = tempfile::Builder::new()
        .prefix(".relic-copy-")
        .tempdir_in(directory)?
        .keep();
    fs::rename(&path, &backup)?;
    eprintln!(
        "relic: retained the copy of {} in {}",
        path.display(),
        backup.display()
    );
    Ok(())
}

fn managed(path: &Path) -> bool {
    path.file_name()
        .and_then(|s| s.to_str())
        .is_some_and(|s| s.starts_with(PREFIX))
        && path.symlink_metadata().is_ok_and(|info| info.is_dir())
        && path
            .join(MARKER)
            .symlink_metadata()
            .is_ok_and(|info| info.is_file())
        && fs::read(path.join(MARKER))
            .is_ok_and(|text| text == path.file_name().unwrap().as_encoded_bytes())
}

// Check that the extractor finished writing the ID counter before the
// metadata can refer to this generation.
pub(super) fn next_id(path: &Path) -> Result<u32> {
    #[derive(serde::Deserialize)]
    struct IdState {
        next_id: u32,
    }
    let bytes = fs::read(path.join("id_state.json")).context("reading extractor ID state")?;
    let state: IdState = serde_json::from_slice(&bytes)?;
    if state.next_id == 0 {
        bail!("invalid next ID from extractor");
    }
    Ok(state.next_id)
}

fn public_files(dir: &Path) -> Result<Vec<OsString>> {
    let mut names = Vec::new();
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        if entry.path().extension().is_some_and(|ext| ext == "facts") {
            if !entry.file_type()?.is_file() {
                bail!("invalid fact file {}", entry.path().display());
            }
            names.push(entry.file_name());
        }
    }
    if names.is_empty() || !dir.join(DB_META_FILE).symlink_metadata()?.is_file() {
        bail!("incomplete database in {}", dir.display());
    }
    names.push(DB_META_FILE.into());
    Ok(names)
}

fn replace_link(stage: &Path, target: &Path, path: &Path) -> Result<()> {
    let link = stage.join(".next");
    symlink(target, &link)?;
    fs::rename(link, path)?;
    Ok(())
}

fn activate(directory: &Path, generation: TempDir) -> Result<PathBuf> {
    let path = generation.path();
    replace_link(
        path,
        Path::new(path.file_name().unwrap()),
        &directory.join(CURRENT),
    )?;
    Ok(generation.keep())
}

// Flush each regular file and its directory before publishing a new
// generation. A directory flush alone cannot save pending file data.
fn sync_files(directory: &Path) -> Result<()> {
    for entry in fs::read_dir(directory)? {
        let entry = entry?;
        let kind = entry.file_type()?;
        if kind.is_dir() {
            sync_files(&entry.path())?;
        } else if kind.is_file() {
            File::open(entry.path())?.sync_all()?;
        } else {
            bail!("unexpected database entry {}", entry.path().display());
        }
    }
    File::open(directory)?.sync_all()?;
    Ok(())
}

// Save the new generation link before clearing the pending marker or
// deleting the previous files. Keep the writer lock through cleanup.
fn finish(directory: &Path, active: &Path, trace_complete: bool) -> Result<()> {
    let parent = File::open(directory)?;
    parent.sync_all()?;
    if trace_complete {
        fs::remove_file(directory.join(PENDING))?;
        parent.sync_all()?;
    }
    // A crash can leave an unused generation. Remove only directories
    // that Relic marked as its own. Never follow a directory link.
    // Retry cleanup on the next update after a temporary failure.
    if let Err(e) = remove_old_files(directory, active) {
        eprintln!("relic: cannot remove old database files: {e}");
    }
    Ok(())
}

fn remove_old_files(directory: &Path, active: &Path) -> Result<()> {
    for entry in fs::read_dir(directory)? {
        let path = entry?.path();
        if path != active && managed(&path) {
            fs::remove_dir_all(path)?;
        } else if obsolete_link(&path) {
            fs::remove_file(path)?;
        }
    }
    Ok(())
}

// An interrupted first publication or a schema change can leave a
// public link without a matching fact file. Ignore it during a query
// and remove it after the next successful publication.
pub(super) fn obsolete_link(path: &Path) -> bool {
    path.extension().is_some_and(|ext| ext == "facts")
        && matches!(path.try_exists(), Ok(false))
        && fs::read_link(path)
            .is_ok_and(|target| target == Path::new(CURRENT).join(path.file_name().unwrap()))
}

// A metadata change can leave all facts unchanged. Link the immutable
// files into the new generation before removing the old generation.
pub(super) fn copy_facts(old: &Path, stage: &Path) -> Result<()> {
    for entry in fs::read_dir(old)? {
        let entry = entry?;
        let name = entry.file_name();
        if name == DB_META_FILE || name == MARKER || name == "build.json" {
            continue;
        }
        let target = stage.join(name);
        if entry.file_type()?.is_dir() {
            fs::create_dir(&target)?;
            copy_facts(&entry.path(), &target)?;
        } else {
            fs::hard_link(entry.path(), target)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::TryLockError;

    fn stage(db: &Path, name: &str) -> Update {
        let update = Update::start(db).unwrap();
        let dir = update.stage();
        fs::create_dir(dir.join("cache")).unwrap();
        fs::write(dir.join("sample.facts"), name).unwrap();
        fs::write(dir.join("id_state.json"), r#"{"next_id":9}"#).unwrap();
        let meta = serde_json::json!({
            "version": DB_META_VERSION, "schema_version": SCHEMA_VERSION,
            "languages": ["cpp"], "sources": [name], "clang_args": [],
            "created_unix": 42, "next_id": 9, "project_root": db,
        });
        fs::write(dir.join(DB_META_FILE), meta.to_string()).unwrap();
        update
    }

    fn assert_current(db: &Path, name: &str) {
        assert_eq!(fs::read_to_string(db.join("sample.facts")).unwrap(), name);
        assert_eq!(read_meta(db).unwrap().sources, [name]);
    }

    #[test]
    fn legacy_conversion_keeps_unrelated_files_and_relative_links() {
        let root = tempfile::tempdir().unwrap();
        let db = root.path().join("db");
        fs::create_dir(&db).unwrap();
        fs::write(db.join(DB_META_FILE), "legacy").unwrap();
        fs::write(db.join("sample.facts"), "old").unwrap();
        fs::write(db.join("custom.facts"), "policy").unwrap();
        let update = stage(&db, "new");
        assert!(update.reusable("cpp", false, &db).is_none());
        assert_eq!(fs::read_to_string(db.join("sample.facts")).unwrap(), "old");
        update.publish().unwrap();
        let renamed = root.path().join("moved");
        fs::rename(db, &renamed).unwrap();
        assert_current(&renamed, "new");
        assert_eq!(
            fs::read_to_string(renamed.join("custom.facts")).unwrap(),
            "policy"
        );
    }

    #[test]
    fn reject_damaged_metadata_and_repair_a_replaced_fact_link() {
        let root = tempfile::tempdir().unwrap();
        let db = root.path();
        stage(db, "old").publish().unwrap();
        let update = stage(db, "new");
        assert!(update.reusable("cpp", false, db).is_some());
        assert!(update.reusable("cpp", true, db).is_none());
        assert!(update.reusable("other", false, db).is_none());
        let counter = db.join(CURRENT).join("id_state.json");
        fs::write(&counter, r#"{"next_id":7}"#).unwrap();
        assert!(update.reusable("cpp", false, db).is_none());
        fs::write(counter, r#"{"next_id":9}"#).unwrap();
        let external = root.path().join("unrelated");
        fs::write(&external, "preserve").unwrap();
        let public = db.join("sample.facts");
        fs::remove_file(&public).unwrap();
        symlink(&external, public).unwrap();
        assert!(update.reusable("cpp", false, db).is_none());
        update.publish().unwrap();
        assert_current(db, "new");
        assert_eq!(fs::read_to_string(external).unwrap(), "preserve");
    }

    #[test]
    fn interrupted_update_keeps_old_generation_and_cleanup_skips_unowned_paths() {
        let root = tempfile::tempdir().unwrap();
        let db = root.path();
        stage(db, "old").publish().unwrap();
        let original = current(db).unwrap().unwrap();
        let orphan = generation(db).unwrap().keep();
        fs::write(orphan.join("sample.facts"), "partial").unwrap();
        let user = db.join(format!("{PREFIX}other"));
        fs::create_dir(&user).unwrap();
        fs::write(user.join("keep"), "user").unwrap();
        let alias = db.join(format!("{PREFIX}alias"));
        symlink(&user, &alias).unwrap();
        let dangling = db.join("pending.facts");
        symlink(Path::new(CURRENT).join("pending.facts"), &dangling).unwrap();
        assert!(obsolete_link(&dangling));
        let update = Update::start(db).unwrap();
        assert!(update.reusable("cpp", false, db).is_some());
        update.unchanged().unwrap();
        assert_eq!(current(db).unwrap().unwrap(), original);
        assert_current(db, "old");
        assert!(!orphan.exists());
        assert!(!dangling.is_symlink());
        assert!(alias.is_symlink());
        assert_eq!(fs::read_to_string(user.join("keep")).unwrap(), "user");
    }

    #[test]
    fn failed_publication_keeps_the_previous_facts_and_metadata() {
        let root = tempfile::tempdir().unwrap();
        let db = root.path();
        stage(db, "old").publish().unwrap();
        let update = stage(db, "new");
        fs::write(update.stage().join("another.facts"), "new").unwrap();
        fs::create_dir(db.join("another.facts")).unwrap();
        assert!(update.publish().is_err());
        assert_current(db, "old");
    }

    #[test]
    fn refuse_to_move_an_unrelated_directory_at_the_generation_link() {
        let root = tempfile::tempdir().unwrap();
        let db = root.path();
        fs::create_dir(db.join(CURRENT)).unwrap();
        let unrelated = db.join(CURRENT).join("user");
        fs::write(&unrelated, "preserve").unwrap();
        let failure = stage(db, "new").publish().unwrap_err();
        assert!(failure.to_string().contains("cp -a"));
        assert_eq!(fs::read_to_string(unrelated).unwrap(), "preserve");
        assert!(!db.join(DB_META_FILE).is_symlink());
    }

    #[test]
    fn only_a_completed_trace_can_remove_the_build_marker() {
        let temp = tempfile::tempdir().unwrap();
        let db = temp.path();
        let update = stage(db, "partial");
        update.begin_trace(false).unwrap();
        update.publish().unwrap();
        assert!(db.join(PENDING).is_file());
        let mut retry = stage(db, "complete");
        assert!(retry.begin_trace(false).is_err());
        retry.begin_trace(true).unwrap();
        retry.trace_succeeded();
        retry.publish().unwrap();
        assert!(!db.join(PENDING).exists());
        let mut repeat = Update::start(db).unwrap();
        repeat.begin_trace(false).unwrap();
        repeat.trace_succeeded();
        repeat.unchanged().unwrap();
        assert!(!db.join(PENDING).exists());
        assert_current(db, "complete");
    }

    #[test]
    fn extraction_allows_queries_but_excludes_other_writers() {
        let root = tempfile::tempdir().unwrap();
        let db = root.path();
        stage(db, "old").publish().unwrap();
        let update = stage(db, "new");
        let reader = File::open(db).unwrap();
        reader.try_lock_shared().unwrap();
        assert_current(db, "old");
        let writer = File::open(db.join(WRITER)).unwrap();
        assert!(matches!(writer.try_lock(), Err(TryLockError::WouldBlock)));
        let publication = File::open(db).unwrap();
        assert!(matches!(
            publication.try_lock(),
            Err(TryLockError::WouldBlock)
        ));
        drop(reader);
        update.publish().unwrap();
        writer.try_lock().unwrap();
        assert_current(db, "new");
    }
}
