//! An incremental build can compile only one object or no objects at all.
//! Complete Bear's trace with the other commands from the same build.

use crate::{read_meta, snapshot::Update, DB_META_FILE, DB_META_VERSION};
use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::path::{Component, Path, PathBuf};
use std::process::Command;

const INVENTORY: &str = "build.json";

#[derive(Deserialize, Serialize)]
struct Entry {
    directory: PathBuf,
    file: PathBuf,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    arguments: Vec<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    command: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    output: Option<PathBuf>,
    #[serde(skip)]
    trace: Option<TraceCommand>,
}

// Clang parses both `command` and `arguments`. Only the new Bear trace
// needs this information. A saved command already has the arguments
// that Clang wrote to `compilation_original_args`.
#[derive(Deserialize)]
struct TraceCommand {
    output: Option<PathBuf>,
    arguments_sha256: Option<String>,
    duplicate_of: Option<usize>,
}

// Match variants without a unique object. Keep the path spellings
// because a symbolic link can change the meaning of `..`.
#[derive(Eq, PartialEq, Ord, PartialOrd)]
struct CommandKey<'a> {
    directory: &'a Path,
    file: &'a Path,
    output: Option<&'a Path>,
    arguments_sha256: String,
}

// Identify the original arguments after Clang removes private settings.
// Match the byte lengths in `--build-commands` so that, for example,
// `-I "two words"` and `-I two words` have different digests.
fn arguments_sha256(arguments: &[String]) -> Option<String> {
    if arguments.is_empty() {
        return None;
    }
    let mut digest = Sha256::new();
    for argument in arguments {
        digest.update((argument.len() as u64).to_le_bytes());
        digest.update(argument.as_bytes());
    }
    Some(format!("{:x}", digest.finalize()))
}

// Keep shared output paths independently of their sources. A build can
// delete every source that used `tmp.o` and use the same path again
// several builds later. Only a full trace with `--rebuild` starts over.
#[derive(Deserialize, Serialize)]
struct Inventory {
    commands: Vec<Saved>,
    shared_outputs: BTreeSet<PathBuf>,
}

impl Inventory {
    // Count distinct sources within one build. A switch from `a.c` to
    // `b.c` for `impl.o` across two builds does not establish sharing.
    fn remember_shared_outputs(&mut self) {
        let mut sources = BTreeMap::new();
        for saved in &self.commands {
            let Some(path) = saved.object() else {
                continue;
            };
            if self.shared_outputs.contains(&path) {
                continue;
            }
            let source = normalized(&saved.entry.source());
            if let Some(first) = sources.get(&path) {
                if *first != source {
                    self.shared_outputs.insert(path);
                }
            } else {
                sources.insert(path, source);
            }
        }
    }
}

// Keep the evidence for an object in the private inventory. Clang
// accepts only compilation database fields in `compile_commands.json`.
#[derive(Deserialize, Serialize)]
struct Saved {
    #[serde(flatten)]
    entry: Entry,
    object_state: Option<ObjectState>,
}

#[derive(Deserialize, Serialize, PartialEq)]
struct ObjectState {
    path: PathBuf,
    size: u64,
    modified: (i64, i64),
    sha256: String,
}

impl Saved {
    fn record(entry: Entry) -> Result<Self> {
        let object_state = entry.object_state()?;
        Ok(Self {
            entry,
            object_state,
        })
    }

    fn verify(&self) -> Result<()> {
        if self.object_state != self.entry.object_state()? {
            bail!(
                "the saved object for {} changed. Clean the build and run it again with --rebuild",
                self.entry.source().display()
            );
        }
        Ok(())
    }

    // A directory can contain several objects. Only a file or a known
    // stream identifies where the compiler sent its output.
    fn unknown_output(&self) -> bool {
        self.object().is_none() && self.entry.stream().is_none()
    }

    // Keep the original target of a symbolic link. If the link changes,
    // a command for the new target cannot replace the old target by name.
    fn object(&self) -> Option<PathBuf> {
        self.object_state
            .as_ref()
            .map(|state| state.path.clone())
            .or_else(|| self.entry.object())
    }
}

// Match the lexical paths used by the extractor. For example, a command
// in `/p/build` can name `../src/a.c` while `files` records `/p/src/a.c`.
// Keep the original path in the saved command. A symbolic link can change
// how the compiler interprets a parent directory.
fn normalized(path: &Path) -> PathBuf {
    let mut result = PathBuf::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir if result.file_name().is_some() => {
                result.pop();
            }
            Component::ParentDir if result.has_root() => {}
            _ => result.push(component),
        }
    }
    result
}

impl Entry {
    fn source(&self) -> PathBuf {
        self.directory.join(&self.file)
    }

    // Clang's `getAbsolutePath` treats a backslash as a separator
    // during command lookup, even on Linux. For `a\b.c`, the file
    // ID in `compilations` refers to `a/b.c`. A row in `locations`
    // can refer to the literal `a\b.c`. Use the first spelling to
    // match the command. Keep the original name to reopen the file.
    fn compilation_paths(&self) -> (PathBuf, PathBuf) {
        let source = self.source().to_string_lossy().replace('\\', "/");
        (normalized(Path::new(&source)), normalized(&self.directory))
    }

    fn duplicate_of(&self) -> Option<usize> {
        self.trace.as_ref()?.duplicate_of
    }

    // Keep the output for the correct variant even when an argument
    // contains an omitted setting. A rejected wrapper has no digest.
    fn arguments_sha256(&self) -> Option<String> {
        match &self.trace {
            Some(command) => command.arguments_sha256.clone(),
            None => arguments_sha256(&self.arguments),
        }
    }

    fn key(&self) -> Option<CommandKey<'_>> {
        Some(CommandKey {
            directory: &self.directory,
            file: &self.file,
            output: self.output.as_deref(),
            arguments_sha256: self.arguments_sha256()?,
        })
    }

    // Resolve the output from the original build directory. Never read a
    // response file again to identify an old output. For example, the
    // same `@options` can now select `release.o` instead of `debug.o`.
    fn object(&self) -> Option<PathBuf> {
        let output = self.output.as_deref()?;
        if output == Path::new("-") || output.as_os_str().is_empty() {
            return None;
        }
        let path = self.directory.join(output);
        // Never treat a device or a pipe as a regular object file.
        match fs::metadata(&path) {
            Ok(info) if info.is_file() => fs::canonicalize(path).ok(),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Some(normalized(&path)),
            _ => None,
        }
    }

    // Many unrelated commands can write to `/dev/null` or standard
    // output. Include the source in the key so a command for `a.c`
    // cannot replace a command for `b.c` that uses the same stream.
    fn stream(&self) -> Option<(PathBuf, PathBuf)> {
        let output = self.output.as_deref()?;
        let destination = if output == Path::new("-") {
            output.to_owned()
        } else {
            let path = self.directory.join(output);
            if !path.metadata().ok()?.file_type().is_char_device() {
                return None;
            }
            fs::canonicalize(path).ok()?
        };
        Some((normalized(&self.source()), destination))
    }

    // Check the bytes because a build can restore the old modification
    // time. Check that time too because different flags can produce the
    // same bytes. Ignore `ctime` changes from `chmod` or a new hard link.
    fn object_state(&self) -> Result<Option<ObjectState>> {
        let Some(path) = self.object() else {
            return Ok(None);
        };
        let info = match fs::metadata(&path) {
            Ok(info) if info.is_file() => info,
            Ok(_) => return Ok(None),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(e) => return Err(e.into()),
        };
        let mut digest = Sha256::new();
        std::io::copy(&mut fs::File::open(&path)?, &mut digest)?;
        Ok(Some(ObjectState {
            path,
            size: info.len(),
            modified: (info.mtime(), info.mtime_nsec()),
            sha256: format!("{:x}", digest.finalize()),
        }))
    }
}

// List each source path once in `relic-db.json`. The extractor looks up
// all commands for each path and records them in `compilations`. Reject a
// missing command before Clang can silently extract with default flags.
pub(super) fn sources(path: &Path) -> Result<Vec<String>> {
    let entries: Vec<Entry> = serde_json::from_slice(&fs::read(path)?)?;
    let mut files = Vec::with_capacity(entries.len());
    for entry in entries {
        if entry.arguments.first().is_none_or(String::is_empty)
            && entry
                .command
                .as_ref()
                .is_none_or(|cmd| cmd.trim().is_empty())
        {
            bail!("missing compiler command for {}", entry.file.display());
        }
        files.push(entry.source().display().to_string());
    }
    files.sort();
    files.dedup();
    Ok(files)
}

#[derive(Default)]
struct OutputGroup {
    previous: Vec<usize>,
    current: Vec<usize>,
}

fn ambiguous(source: &Path) -> anyhow::Error {
    anyhow::anyhow!(
        "ambiguous outputs for {}. Clean the build and run it again with --rebuild",
        source.display()
    )
}

// Match the sources of one output before interpreting a change of source.
// For example, `cc b.c a.c -o prog` adds `b.c` to a program that used
// only `a.c`. Reserve the old position of `a.c` even if Bear lists it last.
fn match_output(
    group: OutputGroup,
    shared: bool,
    old: &[Saved],
    new: &[Saved],
    owners: &mut [Option<usize>],
) -> Result<()> {
    let mut previous = BTreeMap::new();
    for index in group.previous {
        let source = normalized(&old[index].entry.source());
        if previous.insert(source.clone(), index).is_some() {
            return Err(ambiguous(&source));
        }
    }

    let mut seen = BTreeSet::new();
    let mut added = Vec::new();
    for index in group.current {
        let source = normalized(&new[index].entry.source());
        if !seen.insert(source.clone()) {
            return Err(ambiguous(&source));
        }
        if let Some(owner) = previous.remove(&source) {
            owners[index] = Some(owner);
        } else {
            added.push(index);
        }
    }

    // If the trace includes all earlier sources, the rest are additions.
    // A build can also compile `a.c` and `b.c` to `tmp.o` and move each
    // result. Rebuilding only `a.c` must keep the command for `b.c`.
    if previous.is_empty() || added.is_empty() {
        return Ok(());
    }

    // A change from `impl_a.c` to `impl_b.c` for `impl.o` needs one
    // source in each trace and a permanent output in both. Even a
    // permanent file can be shared. For example, a build that copies
    // `tmp.o` to `a.o` and `b.o` leaves `tmp.o` in place. A command
    // for a new source cannot identify which old command to replace.
    let index = added[0];
    let owner = *previous.values().next().unwrap();
    if shared
        || previous.len() != 1
        || added.len() != 1
        || old[owner].object_state.is_none()
        || new[index].object_state.is_none()
    {
        return Err(ambiguous(&new[index].entry.source()));
    }
    owners[index] = Some(owner);
    Ok(())
}

// Update the flags for one command that writes to a stream. If the
// source has several commands for the same stream, only an exact match
// identifies a variant. Require a full trace for ambiguous changes.
fn match_stream(
    group: OutputGroup,
    old: &[Saved],
    new: &[Saved],
    owners: &mut [Option<usize>],
) -> Result<()> {
    if let ([previous], [current]) = (group.previous.as_slice(), group.current.as_slice()) {
        owners[*current] = Some(*previous);
        return Ok(());
    }
    // A rejected wrapper has no arguments to compare. Count it as
    // unmatched when a new command could replace more than one variant.
    let count = group.previous.len();
    let mut previous: BTreeMap<_, _> = group
        .previous
        .into_iter()
        .filter_map(|index| Some((old[index].entry.key()?, index)))
        .collect();
    let unidentified = previous.len() != count;
    let mut unmatched = None;
    for index in group.current {
        owners[index] = new[index].entry.key().and_then(|key| previous.remove(&key));
        if owners[index].is_none() {
            unmatched = Some(index);
        }
    }
    if let Some(index) = unmatched {
        if !previous.is_empty() || unidentified {
            return Err(ambiguous(&new[index].entry.source()));
        }
    }
    Ok(())
}

// Keep each replacement at its old position. The first command to
// include a declaration can supply the nodes for all other commands.
fn merge(mut inventory: Inventory, new: Vec<Saved>) -> Result<Inventory> {
    // A build can split `a.c` into `b.c` and `c.c`, or combine both
    // files into one. Deleted sources no longer compete for the output.
    // Remember sharing before removing the commands, even when none
    // of the old sources survive.
    inventory.remember_shared_outputs();
    let mut old = inventory.commands;
    old.retain(|saved| saved.entry.source().is_file());
    let mut groups = BTreeMap::<_, OutputGroup>::new();
    let mut streams = BTreeMap::<_, OutputGroup>::new();
    let mut opaque = BTreeMap::new();
    for (index, saved) in old.iter().enumerate() {
        if let Some(path) = saved.object() {
            groups.entry(path).or_default().previous.push(index);
        } else if let Some(key) = saved.entry.stream() {
            streams.entry(key).or_default().previous.push(index);
        } else if let Some(key) = saved.entry.key() {
            opaque.insert(key, index);
        }
    }

    let mut owners = vec![None; new.len()];
    for (index, command) in new.iter().enumerate() {
        if let Some(path) = command.object() {
            if let Some(group) = groups.get_mut(&path) {
                group.current.push(index);
            }
        } else if let Some(key) = command.entry.stream() {
            if let Some(group) = streams.get_mut(&key) {
                group.current.push(index);
            }
        } else if let Some(key) = command.entry.key() {
            // The same source can have several variants. Without an
            // output, only an unchanged command identifies its variant.
            owners[index] = opaque.remove(&key);
        }
    }
    for (output, group) in groups {
        if !group.current.is_empty() {
            let shared = inventory.shared_outputs.contains(&output);
            match_output(group, shared, &old, &new, &mut owners)?;
        }
    }
    for group in streams
        .into_values()
        .filter(|group| !group.current.is_empty())
    {
        match_stream(group, &old, &new, &mut owners)?;
    }

    let mut replacements = BTreeMap::new();
    let mut added = Vec::new();
    for (command, owner) in new.into_iter().zip(owners) {
        if let Some(owner) = owner {
            replacements.insert(owner, command);
        } else {
            added.push(command);
        }
    }

    let mut result = Vec::new();
    let unknown = added.iter().any(Saved::unknown_output);
    for (index, saved) in old.into_iter().enumerate() {
        if let Some(replacement) = replacements.remove(&index) {
            result.push(replacement);
        } else {
            // An unknown output can hide a change of source. Require a
            // complete trace if two commands could name the same object.
            if !added.is_empty() && (unknown || saved.unknown_output()) {
                return Err(ambiguous(&saved.entry.source()));
            }
            // Only retained commands need to match their previous object.
            // A command in the new trace can legitimately change its object.
            saved.verify()?;
            result.push(saved);
        }
    }
    result.extend(added);
    inventory.commands = result;
    Ok(inventory)
}

// A partial trace is useful only when the old commands belong to the
// same build. Check before starting Bear. Even an unsuccessful build
// can leave new object files that the next build will skip.
fn prior(
    update: &Update,
    lang: &str,
    build: &str,
    root: &Path,
    rebuild: bool,
) -> Result<Option<Inventory>> {
    if !update.has_database()? {
        return Ok(None);
    }
    let load = || -> Result<Inventory> {
        let old = update.previous().context("missing build inventory")?;
        let meta = read_meta(old).with_context(|| format!("cannot read {DB_META_FILE}"))?;
        if meta.version != DB_META_VERSION
            || meta.languages != [lang]
            || meta.project_root.as_deref() != Some(root)
            || meta.build_directory != Some(std::env::current_dir()?)
            || (!rebuild && meta.build.as_deref() != Some(build))
        {
            bail!("the saved commands belong to a different build");
        }
        let path = old.join(INVENTORY);
        if !path.symlink_metadata().is_ok_and(|info| info.is_file()) {
            bail!("missing saved build commands");
        }
        let bytes = fs::read(path)?;
        if meta.build_sha256 != Some(format!("{:x}", Sha256::digest(&bytes))) {
            bail!("invalid saved build commands");
        }
        serde_json::from_slice(&bytes).context("invalid saved commands")
    };
    // A rebuild can repair a damaged inventory. Use an intact inventory
    // only to detect objects that a partial recovery build skipped.
    match load() {
        Ok(saved) => Ok(Some(saved)),
        Err(_) if rebuild => Ok(None),
        Err(e) => bail!("{e}. Clean the build and run it again with --rebuild"),
    }
}

// Keep the commands and object checksums from the end of the build.
// Only the commands belong in the temporary compilation database.
pub(super) struct Trace {
    pub directory: tempfile::TempDir,
    inventory: Inventory,
}

// Ask Clang to identify each command and any output that Bear omitted.
// For example, `-oimpl.o` can occur in a response file. The default output
// of `cc -c ../a.c` is `a.o` in the working directory. Commands in
// `debug` and `release` can therefore produce distinct objects for `a.c`.
// Parse only the new trace, before matching it to the saved commands.
fn resolve_commands(extractor: &Path, path: &Path, entries: &mut [Entry]) -> Result<()> {
    if entries.is_empty() {
        return Ok(());
    }
    // Omit extra fields from Bear, such as a recorded environment.
    // Clang accepts only fields from the compilation database format.
    fs::write(path, serde_json::to_vec(entries)?)?;
    let output = Command::new(extractor)
        .arg(format!("--build-commands={}", path.display()))
        .output()
        .with_context(|| format!("reading build commands with {}", extractor.display()))?;
    if !output.status.success() {
        bail!("cannot read build commands. Clean the build and run it again with --rebuild");
    }
    let commands: Vec<TraceCommand> = serde_json::from_slice(&output.stdout)
        .map_err(|_| anyhow::anyhow!("invalid list of build commands from the extractor"))?;
    if commands.len() != entries.len() {
        bail!("the extractor returned the wrong number of build commands");
    }
    for (entry, mut command) in entries.iter_mut().zip(commands) {
        entry.output = command.output.take();
        entry.trace = Some(command);
    }
    Ok(())
}

// Use Bear to write `compile_commands.json` in a temporary directory.
// Run `cmd` through `sh -c` so it can contain a shell command or script.
// A failed build can leave an incomplete trace. Keep the current database
// if available. On a first extraction, keep the commands Bear did record.
pub(super) fn trace(
    update: &mut Update,
    bear: &Path,
    extractor: &Path,
    cmd: &str,
    lang: &str,
    root: &Path,
    rebuild: bool,
) -> Result<Trace> {
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("compile_commands.json");
    let previous = prior(update, lang, &format!("build: {cmd}"), root, rebuild)?;
    let pending = update.begin_trace(rebuild)?;
    let child = Command::new(bear)
        .arg("--output")
        .arg(&path)
        .arg("--")
        .arg("sh")
        .arg("-c")
        .arg(cmd)
        .spawn();
    if child.is_err() && pending.is_none() {
        update.cancel_trace()?;
    }
    let status = child
        .with_context(|| {
            format!(
                "cannot run {}. See docs/build.md for the supported Bear packages",
                bear.display()
            )
        })?
        .wait()?;
    // Bear can omit the file if the build did not invoke the compiler.
    let mut commands: Vec<Entry> = if path.is_file() {
        // A JSON type error can quote a private environment setting.
        serde_json::from_slice(&fs::read(&path)?).map_err(|error| {
            anyhow::anyhow!(
                "invalid Bear trace at line {}, column {}",
                error.line(),
                error.column()
            )
        })?
    } else {
        Vec::new()
    };
    resolve_commands(extractor, &path, &mut commands)?;

    // Save even the outputs of a failed trace. A later `make` can skip
    // `new.o` although the old database never recorded its source.
    let mut pending = pending.unwrap_or_default();
    let outputs: BTreeSet<_> = commands.iter().filter_map(Entry::object).collect();
    pending
        .relic_build_outputs
        .extend(outputs.iter().filter(|p| p.is_file()).cloned());
    if !pending.relic_build_outputs.is_empty() {
        update.save_trace_outputs(&pending)?;
    }
    if !status.success() {
        if update.has_database()? || commands.is_empty() {
            bail!("build failed with {status}. Relic did not replace the database. Clean the build and run it again with --rebuild");
        }
        eprintln!("relic: build failed with {status}. Extracting the commands Bear recorded. Clean the build and run it again with --rebuild");
    } else {
        update.trace_succeeded();
    }
    if rebuild {
        // `--rebuild` cannot force the build tool to compile a current
        // object. An old target can disappear after a clean build removes
        // its object. A remaining object still needs a recorded command.
        for saved in previous.iter().flat_map(|inventory| &inventory.commands) {
            if let Some(output) = saved.object() {
                pending.relic_build_outputs.insert(output);
            }
        }
        if let Some(skipped) = pending
            .relic_build_outputs
            .difference(&outputs)
            .find(|p| p.is_file())
        {
            bail!("incomplete trace. The build skipped {}. Clean the build and run it again with --rebuild", skipped.display());
        }
    }
    let inventory = complete(commands, previous.filter(|_| !rebuild))?;
    let entries: Vec<_> = inventory
        .commands
        .iter()
        .map(|command| &command.entry)
        .collect();
    fs::write(path, serde_json::to_vec(&entries)?)?;
    Ok(Trace {
        directory: dir,
        inventory,
    })
}

// Require a new command for any wrapper whose arguments could not be
// saved safely. A partial build must never silently omit that source.
fn complete(entries: Vec<Entry>, previous: Option<Inventory>) -> Result<Inventory> {
    // Clang records one compilation for identical commands. Check each
    // repeat against the first command before merging either trace.
    // Distinct reported outputs would make the next update ambiguous.
    for (index, entry) in entries.iter().enumerate() {
        let Some(first) = entry.duplicate_of() else {
            continue;
        };
        let original = entries[..index]
            .get(first)
            .context("invalid duplicate command index from the extractor")?;
        if original.duplicate_of().is_some()
            || original.compilation_paths() != entry.compilation_paths()
            || original.arguments_sha256() != entry.arguments_sha256()
            || (original.output != entry.output
                && (original.object().is_none() || original.object() != entry.object()))
        {
            return Err(ambiguous(&entry.source()));
        }
    }
    let commands: Vec<_> = entries
        .into_iter()
        .filter(|entry| entry.duplicate_of().is_none())
        .map(Saved::record)
        .collect::<Result<_>>()?;
    let mut inventory = if let Some(old) = previous {
        let merged = merge(old, commands)?;
        if let Some(missing) = merged
            .commands
            .iter()
            .find(|c| c.entry.arguments.is_empty() && c.entry.command.is_none())
        {
            bail!("missing compiler arguments for {}. Clean the build and run it again with --rebuild", missing.entry.source().display());
        }
        merged
    } else {
        if commands.is_empty() {
            bail!("Bear recorded no commands. Clean the build and run it again with --rebuild");
        }
        Inventory {
            commands,
            shared_outputs: BTreeSet::new(),
        }
    };
    inventory.remember_shared_outputs();
    Ok(inventory)
}

// Decode the escapes from `FactWriter::fact_text` to preserve a literal
// backslash or tab in a compiler argument when the build skips that file.
fn decode(text: &str) -> Result<String> {
    let mut chars = text.chars();
    let mut value = String::new();
    while let Some(c) = chars.next() {
        value.push(if c == '\\' {
            match chars.next() {
                Some('t') => '\t',
                Some('n') => '\n',
                Some('r') => '\r',
                Some('\\') => '\\',
                _ => bail!("invalid escape in compiler arguments"),
            }
        } else {
            c
        });
    }
    Ok(value)
}

// Save only the original arguments that the extractor could record
// after it removed private environment values. Bear can also record
// settings outside the argument list. Never save the raw Bear trace.
pub(super) fn inventory(trace: Trace, facts: &Path) -> Result<Option<Vec<u8>>> {
    let unidentified = |file: &Path| {
        eprintln!("relic: cannot identify the original command for {}. Use --rebuild with the next full build", file.display());
        Ok(None)
    };
    let mut candidates = BTreeMap::<_, BTreeMap<_, _>>::new();
    // A second build can replace an object while Clang extracts the
    // facts. Never save that object as the result of the first build.
    for saved in &trace.inventory.commands {
        saved.verify()?;
    }
    for saved in trace.inventory.commands {
        let paths = saved.entry.compilation_paths();
        let digest = saved.entry.arguments_sha256();
        let variants = candidates.entry(paths.clone()).or_default();
        // Distinct commands can have the same redacted arguments.
        // Using the wrong output would replace the wrong variant on
        // the next run.
        if variants.insert(digest, saved).is_some() {
            return unidentified(&paths.0);
        }
    }
    let file_rows = fs::read_to_string(facts.join("files.facts"))?;
    let files: BTreeMap<_, _> = file_rows
        .lines()
        .filter_map(|line| line.split_once('\t'))
        .collect();
    let written = fs::read_to_string(facts.join("compilation_original_args.facts"))?;
    let mut args = BTreeMap::<_, BTreeMap<usize, _>>::new();
    for row in written.lines() {
        let mut cols = row.split('\t');
        let unit = cols.next().context("missing compilation ID")?;
        let index = cols.next().context("missing argument index")?.parse()?;
        args.entry(unit)
            .or_default()
            .insert(index, decode(cols.next().context("missing argument")?)?);
    }
    let mut commands = BTreeMap::new();
    let mut rejected = Vec::new();
    let compilations = fs::read_to_string(facts.join("compilations.facts"))?;
    for (index, row) in compilations.lines().enumerate() {
        let mut cols = row.split('\t');
        let unit = cols.next().context("missing compilation ID")?;
        let file = PathBuf::from(
            files
                .get(cols.next().context("missing file ID")?)
                .context("unknown source file")?,
        );
        let directory = PathBuf::from(decode(cols.next().context("missing working directory")?)?);
        let arguments: Vec<_> = args
            .remove(unit)
            .unwrap_or_default()
            .into_values()
            .collect();
        let paths = (file, directory);
        // A rejected wrapper has no `compilation_original_args` rows.
        // Match the valid variants first, even if a rejected command
        // comes first. Keep each command in its original position.
        if arguments.is_empty() {
            rejected.push((index, paths));
            continue;
        }
        let Some(mut original) = candidates
            .get_mut(&paths)
            .and_then(|variants| variants.remove(&arguments_sha256(&arguments)))
        else {
            return unidentified(&paths.0);
        };
        original.entry.arguments = arguments;
        original.entry.command = None;
        commands.insert(index, original);
    }
    // A saved command can fail a later check. For example, when a file
    // named `mode=debug.o` disappears, Relic can no longer identify the
    // argument as a file. Keep only the source and output of the one
    // remaining variant so a new command can replace it.
    for (index, paths) in rejected {
        let Some(mut original) = candidates
            .remove(&paths)
            .filter(|variants| variants.len() == 1)
            .and_then(|variants| variants.into_values().next())
        else {
            return unidentified(&paths.0);
        };
        eprintln!(
            "relic: no saved arguments for {}. Compile this file again on the next build",
            original.entry.file.display()
        );
        original.entry.arguments.clear();
        original.entry.command = None;
        commands.insert(index, original);
    }
    // A source without a matching Clang command has no compilation row.
    // Never use an incomplete list as the input for a partial build.
    if let Some(((file, _), _)) = candidates.iter().find(|(_, variants)| !variants.is_empty()) {
        eprintln!(
            "relic: missing compilation for {}. Use --rebuild with the next full build",
            file.display()
        );
        return Ok(None);
    }
    Ok(Some(serde_json::to_vec(&Inventory {
        commands: commands.into_values().collect(),
        shared_outputs: trace.inventory.shared_outputs,
    })?))
}

pub(super) fn save(stage: &Path, bytes: &[u8]) -> Result<String> {
    fs::write(stage.join(INVENTORY), bytes)?;
    Ok(format!("{:x}", Sha256::digest(bytes)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::SCHEMA_VERSION;

    fn entry(directory: &Path, file: &str, object: &str, flag: &str) -> Entry {
        Entry {
            directory: directory.to_owned(),
            file: file.into(),
            output: Some(object.into()),
            arguments: vec!["cc".into(), flag.into(), "-c".into(), file.into()],
            command: None,
            trace: None,
        }
    }

    fn recorded(entries: Vec<Entry>) -> Inventory {
        complete(entries, None).unwrap()
    }

    #[test]
    fn merge_replaces_one_variant_in_order_and_removes_deleted_sources() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.c"), "").unwrap();
        fs::write(dir.join("b.c"), "").unwrap();
        let old = recorded(vec![
            entry(dir, "a.c", "release.o", "-O2"),
            entry(dir, "a.c", "debug.o", "-O0"),
            entry(dir, "b.c", "b.o", "-O1"),
            entry(dir, "deleted.c", "deleted.o", "-Os"),
        ]);
        let combined = complete(vec![entry(dir, "a.c", "debug.o", "-Og")], Some(old)).unwrap();
        let flags: Vec<_> = combined
            .commands
            .iter()
            .map(|e| &e.entry.arguments[1])
            .collect();
        assert_eq!(flags, ["-O2", "-Og", "-O1"]);
        let mut unknown = entry(dir, "a.c", "", "-O3");
        unknown.output = None;
        unknown.arguments.push("@options".into());
        assert!(complete(vec![unknown], Some(combined)).is_err());
    }

    #[test]
    fn only_a_regular_object_can_replace_a_different_source() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.c"), "").unwrap();
        fs::write(dir.join("b.c"), "").unwrap();
        fs::write(dir.join("impl.o"), "compiled").unwrap();
        let old = recorded(vec![entry(dir, "a.c", "impl.o", "-O1")]);
        let swapped = complete(vec![entry(dir, "b.c", "impl.o", "-O2")], Some(old)).unwrap();
        assert_eq!(swapped.commands.len(), 1);
        assert_eq!(swapped.commands[0].entry.file, Path::new("b.c"));
        assert!(swapped.shared_outputs.is_empty());
        let old = recorded(vec![entry(dir, "a.c", "/dev/null", "-O1")]);
        let checks = complete(vec![entry(dir, "b.c", "/dev/null", "-O2")], Some(old)).unwrap();
        assert_eq!(checks.commands.len(), 2);
    }

    #[test]
    fn a_stream_identifies_one_command_per_source_or_an_exact_variant() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.c"), "").unwrap();
        fs::write(dir.join("b.c"), "").unwrap();
        for output in ["/dev/null", "-"] {
            let unit = |file, flag| entry(dir, file, output, flag);
            let old = recorded(vec![unit("a.c", "-O0"), unit("b.c", "-O1")]);
            let changed = complete(vec![unit("./a.c", "-O2")], Some(old)).unwrap();
            assert_eq!(changed.commands.len(), 2);
            assert_eq!(changed.commands[0].entry.arguments[1], "-O2");
            assert_eq!(changed.commands[1].entry.arguments[1], "-O1");
            let variants = recorded(vec![unit("a.c", "-O0"), unit("a.c", "-O1")]);
            let exact = complete(vec![unit("a.c", "-O1")], Some(variants)).unwrap();
            assert_eq!(exact.commands.len(), 2);
            assert!(complete(vec![unit("a.c", "-O2")], Some(exact)).is_err());
        }
    }

    #[test]
    fn a_program_can_gain_sources_in_any_order() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        for file in ["a.c", "b.c", "c.c", "prog"] {
            fs::write(dir.join(file), "").unwrap();
        }
        let unit = |file, flag| entry(dir, file, "prog", flag);
        let one = recorded(vec![unit("b.c", "-O0")]);
        let two = complete(vec![unit("a.c", "-O1"), unit("b.c", "-O2")], Some(one)).unwrap();
        assert!(two.shared_outputs.contains(&dir.join("prog")));
        assert_eq!(two.commands[0].entry.file, Path::new("b.c"));
        assert_eq!(two.commands[0].entry.arguments[1], "-O2");
        assert_eq!(two.commands[1].entry.file, Path::new("a.c"));
        let three = complete(
            vec![unit("c.c", "-O3"), unit("a.c", "-O1"), unit("b.c", "-O2")],
            Some(two),
        )
        .unwrap();
        let files: Vec<_> = three
            .commands
            .iter()
            .map(|saved| saved.entry.file.as_path())
            .collect();
        assert_eq!(
            files,
            [Path::new("b.c"), Path::new("a.c"), Path::new("c.c")]
        );
        assert_eq!(merge(three, vec![]).unwrap().commands.len(), 3);
    }

    #[test]
    fn a_shared_output_cannot_identify_an_unmatched_source() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        for file in ["a.c", "b.c", "c.c", "d.c", "prog"] {
            fs::write(dir.join(file), "").unwrap();
        }
        let unit = |file| entry(dir, file, "prog", "-O1");
        for (first, second) in [("a.c", "b.c"), ("b.c", "a.c")] {
            let old = || recorded(vec![unit(first), unit(second)]);
            assert!(complete(vec![unit("c.c"), unit("a.c")], Some(old())).is_err());
            assert!(complete(vec![unit("c.c"), unit("d.c")], Some(old())).is_err());
        }
    }

    #[test]
    fn a_shared_output_does_not_affect_another_build_directory() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        for folder in ["debug", "release"] {
            fs::create_dir(dir.join(folder)).unwrap();
            fs::write(dir.join(folder).join("tmp.o"), "compiled").unwrap();
        }
        for file in ["a.c", "b.c"] {
            fs::write(dir.join(file), "").unwrap();
        }
        let unit = |folder: &str, file| entry(&dir.join(folder), file, "tmp.o", "-O1");
        let mut inventory = recorded(vec![
            unit("debug", "../a.c"),
            unit("debug", "../b.c"),
            unit("release", "../a.c"),
        ]);
        for source in ["../b.c", "../a.c"] {
            inventory = complete(vec![unit("release", source)], Some(inventory)).unwrap();
            assert_eq!(inventory.commands.len(), 3);
            assert_eq!(inventory.commands[2].entry.file, Path::new(source));
            assert_eq!(
                inventory.shared_outputs,
                BTreeSet::from([dir.join("debug/tmp.o")])
            );
        }
    }

    #[test]
    fn a_shared_temporary_output_requires_one_matching_source() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.c"), "").unwrap();
        fs::write(dir.join("b.c"), "").unwrap();
        let shared = |file, flag| entry(dir, file, "tmp.o", flag);
        let old = recorded(vec![shared("a.c", "-O1"), shared("b.c", "-O2")]);
        let updated = complete(vec![shared("b.c", "-O3")], Some(old)).unwrap();
        assert_eq!(updated.commands.len(), 2);
        assert_eq!(updated.commands[0].entry.arguments[1], "-O1");
        assert_eq!(updated.commands[1].entry.arguments[1], "-O3");
        assert!(complete(vec![shared("c.c", "-O2")], Some(updated)).is_err());
        let variants = recorded(vec![shared("a.c", "-O1"), shared("a.c", "-O2")]);
        assert!(complete(vec![shared("a.c", "-O3")], Some(variants)).is_err());
    }

    #[test]
    fn resolve_relative_outputs_in_the_original_command_directory() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("unit.c"), "").unwrap();
        fs::create_dir(dir.join("debug")).unwrap();
        fs::create_dir(dir.join("release")).unwrap();
        let variant = |folder: &str, flag| entry(&dir.join(folder), "../unit.c", "unit.o", flag);
        let old = recorded(vec![variant("debug", "-O0"), variant("release", "-O2")]);
        let combined = complete(vec![variant("debug", "-Og")], Some(old)).unwrap();
        assert_eq!(
            combined.commands[0].object(),
            Some(dir.join("debug/unit.o"))
        );
        assert_eq!(
            combined.commands[1].object(),
            Some(dir.join("release/unit.o"))
        );
        assert_eq!(combined.commands[0].entry.arguments[1], "-Og");
        assert_eq!(combined.commands[1].entry.arguments[1], "-O2");
    }

    #[test]
    fn a_saved_output_does_not_depend_on_the_current_response_file() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        let missing_extractor = dir.join("missing");
        let path = dir.join("compile_commands.json");
        fs::write(dir.join("a.c"), "").unwrap();
        let saved = recorded(vec![entry(dir, "a.c", "debug.o", "@options")]);
        fs::write(dir.join("options"), "-orelease.o").unwrap();
        resolve_commands(&missing_extractor, &path, &mut []).unwrap();
        let unchanged = complete(vec![], Some(saved)).unwrap();
        assert_eq!(unchanged.commands[0].object(), Some(dir.join("debug.o")));
        assert!(!path.exists());
    }

    #[test]
    fn an_unknown_output_cannot_replace_a_different_source() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.c"), "").unwrap();
        let old = recorded(vec![entry(dir, "a.c", "impl.o", "-O1")]);
        let mut unknown = entry(dir, "b.c", "", "@missing");
        unknown.output = None;
        assert!(complete(vec![unknown], Some(old)).is_err());
    }

    #[test]
    fn only_an_unchanged_command_matches_an_unknown_output() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.c"), "").unwrap();
        fs::write(dir.join("a.o"), "compiled").unwrap();
        fs::create_dir(dir.join("objects")).unwrap();
        for output in [None, Some("objects/")] {
            let other = |flag| {
                let mut command = entry(dir, "a.c", "", flag);
                command.output = output.map(PathBuf::from);
                command
            };
            let known = || entry(dir, "a.c", "a.o", "-O1");
            let old = recorded(vec![known()]);
            assert!(complete(vec![other("-O2")], Some(old)).is_err());
            let old = recorded(vec![other("-O2")]);
            assert!(complete(vec![known()], Some(old)).is_err());
            let old = recorded(vec![other("-O2"), known()]);
            let same = complete(vec![other("-O2")], Some(old)).unwrap();
            assert_eq!(same.commands.len(), 2);
            assert!(complete(vec![other("-O3")], Some(same)).is_err());
        }
    }

    #[test]
    fn an_object_change_needs_a_recorded_command() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.c"), "").unwrap();
        fs::write(dir.join("a.o"), "old").unwrap();
        let original = || entry(dir, "a.c", "a.o", "-O1");
        let retained = recorded(vec![original()]);
        let replaced = recorded(vec![original()]);
        fs::write(dir.join("a.o"), "changed").unwrap();
        assert!(merge(retained, vec![]).is_err());
        let updated = complete(vec![original()], Some(replaced)).unwrap();
        assert_eq!(merge(updated, vec![]).unwrap().commands.len(), 1);
    }

    #[test]
    fn object_checks_distinguish_a_new_link_from_a_change_with_the_same_time() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        let object = dir.join("a.o");
        fs::write(&object, "old").unwrap();
        let modified = object.metadata().unwrap().modified().unwrap();
        let saved = Saved::record(entry(dir, "a.c", "a.o", "-O1")).unwrap();
        fs::hard_link(&object, dir.join("link.o")).unwrap();
        saved.verify().unwrap();
        fs::write(&object, "new").unwrap();
        fs::File::open(&object)
            .unwrap()
            .set_modified(modified)
            .unwrap();
        assert!(saved.verify().is_err());
    }

    #[test]
    fn never_save_an_object_that_changed_during_extraction() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("a.o"), "traced").unwrap();
        let trace = Trace {
            directory: tempfile::tempdir().unwrap(),
            inventory: recorded(vec![entry(dir, "a.c", "a.o", "-O1")]),
        };
        fs::write(dir.join("a.o"), "external").unwrap();
        assert!(inventory(trace, dir)
            .unwrap_err()
            .to_string()
            .contains("--rebuild"));
    }

    #[test]
    fn inventory_keeps_redacted_arguments_in_the_original_order() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        let source = dir.join("a.c");
        let trace = serde_json::json!([{
            "directory": dir, "file": "a.c", "output": "a.o",
            "arguments": ["env", "EXTRA=private", "cc", "-c", "a.c"],
            "environment": {"OTHER": "private"}
        }, {
            "directory": dir, "file": "a.c", "output": "second.o",
            "arguments": ["cc", "-DSECOND", "-c", "a.c"]
        }]);
        let mut entries: Vec<Entry> = serde_json::from_value(trace).unwrap();
        let mut redacted = entries[0].arguments.clone();
        redacted[1] = "EXTRA=<omitted>".into();
        entries[0].trace = Some(TraceCommand {
            arguments_sha256: arguments_sha256(&redacted),
            output: None,
            duplicate_of: None,
        });
        let trace = Trace {
            directory: tempfile::tempdir().unwrap(),
            inventory: recorded(entries),
        };
        fs::write(
            dir.join("files.facts"),
            format!("3\t{}\n", source.display()),
        )
        .unwrap();
        fs::write(
            dir.join("compilations.facts"),
            format!("1\t3\t{0}\t1\n2\t3\t{0}\t1\n", dir.display()),
        )
        .unwrap();
        fs::write(
            dir.join("compilation_original_args.facts"),
            "1\t0\tenv\n1\t2\tcc\n1\t1\tEXTRA=<omitted>\n1\t3\t-c\n1\t4\ta.c\n\
             2\t0\tcc\n2\t1\t-DSECOND\n2\t2\t-c\n2\t3\ta.c\n",
        )
        .unwrap();
        let saved = inventory(trace, dir).unwrap().unwrap();
        assert!(!String::from_utf8_lossy(&saved).contains("private"));
        let inventory: Inventory = serde_json::from_slice(&saved).unwrap();
        assert_eq!(
            inventory.commands[0].entry.arguments,
            ["env", "EXTRA=<omitted>", "cc", "-c", "a.c"]
        );
        assert_eq!(inventory.commands[0].object(), Some(dir.join("a.o")));
        assert_eq!(decode(r"a\\t\t\n\r").unwrap(), "a\\t\t\n\r");
    }

    #[test]
    fn empty_build_reuses_only_an_intact_inventory_for_the_same_project() {
        let temp = tempfile::tempdir().unwrap();
        let db = temp.path();
        let update = Update::start(db).unwrap();
        let stage = update.stage();
        let file = db.join("a.c");
        fs::write(&file, "").unwrap();
        let entries = recorded(vec![entry(db, "a.c", "a.o", "-O1")]);
        let digest = save(stage, &serde_json::to_vec(&entries).unwrap()).unwrap();
        let meta = serde_json::json!({
            "version": DB_META_VERSION, "schema_version": SCHEMA_VERSION,
            "languages": ["cpp"], "sources": [file], "clang_args": [],
            "created_unix": 42, "next_id": 9, "project_root": db,
            "build": "build: make", "build_directory": std::env::current_dir().unwrap(),
            "build_sha256": digest
        });
        fs::write(stage.join(DB_META_FILE), meta.to_string()).unwrap();
        fs::write(stage.join("sample.facts"), "old").unwrap();
        update.publish().unwrap();
        let update = Update::start(db).unwrap();
        let empty = |build, root, rebuild| {
            complete(
                vec![],
                prior(&update, "cpp", build, root, rebuild)?.filter(|_| !rebuild),
            )
        };
        let unchanged = empty("build: make", db, false).unwrap();
        assert_eq!(unchanged.commands[0].entry.source(), file);
        assert!(empty("build: make other", db, false).is_err());
        assert!(empty("build: make", Path::new("/"), false).is_err());
        assert!(empty("build: make", db, true).is_err());
        fs::write(update.previous().unwrap().join(INVENTORY), "[]").unwrap();
        assert!(empty("build: make", db, false)
            .err()
            .unwrap()
            .to_string()
            .contains("--rebuild"));
    }

    #[test]
    fn compilation_database_distinguishes_empty_and_malformed_commands() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("compile_commands.json");
        fs::write(&path, "[]").unwrap();
        assert!(sources(&path).unwrap().is_empty());
        fs::write(&path, r#"[{"file":"unit.c","directory":"/src"}]"#).unwrap();
        assert!(sources(&path).is_err());
        fs::write(
            &path,
            r#"[{"file":"unit.c","directory":"/src","command":"cc -c unit.c"}]"#,
        )
        .unwrap();
        assert_eq!(sources(&path).unwrap(), ["/src/unit.c"]);
    }
}
