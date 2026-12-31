//! relic-core runs the C++ extractor and Souffle.
//! It does not parse C++ code or evaluate Datalog rules.

mod build;
mod config;
mod snapshot;
pub use config::{Config, Language};

use anyhow::{bail, Context, Result};
use std::collections::BTreeMap;
use std::io::{BufRead, BufReader, BufWriter, Read, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{mpsc, Arc, Mutex};

/// Store one result table for each `.output` relation in a query.
pub struct QueryOutput {
    pub relations: Vec<RelationTable>,
}

pub struct RelationTable {
    pub name: String,
    pub columns: Vec<Column>,
    pub rows: Vec<Vec<String>>,
}

pub struct Column {
    pub name: String,
    pub is_number: bool,
}

/// Record how Relic built a database in `<db>/relic-db.json`.
/// Include the requested source files, selected languages, and flags.
#[derive(serde::Serialize, serde::Deserialize, Debug, PartialEq)]
pub struct DbMeta {
    /// Record the metadata format version. Readers can use it to process old databases.
    pub version: u32,
    /// Identify the fact schema. Older databases have no schema version.
    #[serde(default)]
    pub schema_version: Option<u32>,
    /// Record the languages selected for extraction, for example, ["cpp"].
    pub languages: Vec<String>,
    /// Record the source files from the arguments or compilation database.
    pub sources: Vec<String>,
    pub clang_args: Vec<String>,
    /// Record the build command or compilation database path.
    /// Use None when Relic extracts source files directly.
    pub build: Option<String>,
    /// Identify the project whose declarations the extractor recorded.
    #[serde(default)]
    pub project_root: Option<PathBuf>,
    /// Keep a Bear trace only for builds that started in the same directory.
    #[serde(default)]
    pub build_directory: Option<PathBuf>,
    /// Check the saved commands before completing the next Bear trace.
    #[serde(default)]
    pub build_sha256: Option<String>,
    /// Record if the user requested facts from failed compilations.
    #[serde(default)]
    pub allow_partial: bool,
    /// Record the creation time in seconds since the Unix epoch.
    pub created_unix: u64,
    /// Record the first ID that the extractor did not use.
    /// Compare the ID counter with the saved generation before reuse.
    /// The value `0` means that this ID is not known.
    #[serde(default)]
    pub next_id: u32,
}

const DB_META_VERSION: u32 = 1;
/// The fact schema that this release writes.
pub const SCHEMA_VERSION: u32 = 30;
const DB_META_FILE: &str = "relic-db.json";

/// Select one source for the facts:
///   - source files with optional Clang flags;
///   - an existing `compile_commands.json` file; or
///   - a build command that Bear records in a compilation database.
pub struct CreateDbOpts<'a> {
    pub lang: &'a str,
    pub out: &'a Path,
    pub sources: &'a [PathBuf],
    pub clang_args: &'a [String],
    /// Give the path to `compile_commands.json` or its directory.
    pub compile_commands: Option<&'a Path>,
    /// Give a build command for Bear to record, for example, "make -j".
    pub build: Option<&'a str>,
    /// Extract declarations only from this directory.
    /// Without this directory, the database also contains declarations from system headers.
    pub project_root: Option<&'a Path>,
    /// Keep facts from failed compilations if true.
    pub allow_partial: bool,
    /// Extract facts only from the new commands. Check saved output
    /// paths to detect objects that a recovery build skipped.
    pub rebuild: bool,
}

/// Extract facts into `opts.out`. Then write `relic-db.json`.
pub fn create_db(cfg: &Config, opts: &CreateDbOpts) -> Result<()> {
    let root = opts
        .project_root
        .context("--project-root is required to limit extraction to project files")?;
    let root = std::fs::canonicalize(root)
        .with_context(|| format!("locating project root {}", root.display()))?;
    let language = cfg.languages.get(opts.lang).with_context(|| {
        format!(
            "unknown language `{}`; known: {}",
            opts.lang,
            cfg.languages.keys().cloned().collect::<Vec<_>>().join(", ")
        )
    })?;

    std::fs::create_dir_all(opts.out)
        .with_context(|| format!("creating db dir {}", opts.out.display()))?;
    let out_abs = std::fs::canonicalize(opts.out)?;
    let extractor = std::fs::canonicalize(&language.extractor)
        .with_context(|| format!("locating extractor {}", language.extractor.display()))?;
    if opts.compile_commands.is_some() && opts.build.is_some() {
        bail!("--compile-commands and --build are mutually exclusive");
    }

    let mut update = snapshot::Update::start(&out_abs)?;
    // Keep the temporary compilation database until the extractor completes.
    let traced = opts
        .build
        .map(|cmd| {
            build::trace(
                &mut update,
                &cfg.bear,
                &extractor,
                cmd,
                opts.lang,
                &root,
                opts.rebuild,
            )
        })
        .transpose()?;
    let previous = if opts.rebuild {
        None
    } else {
        update.reusable(opts.lang, opts.allow_partial, &root)
    };
    // Direct compiler options such as `-Iinclude` use the output directory
    // as the working directory. Write the new files to a separate generation
    // so a crash cannot truncate any files in the current database.
    let mut command = Command::new(&extractor);
    command
        .current_dir(&out_abs)
        .arg(format!("--project-root={}", root.display()))
        .arg(format!("--facts-dir={}", update.stage().display()))
        .arg(format!(
            "--write-cache={}",
            update.stage().join("cache").display()
        ));
    if let Some((old, _)) = &previous {
        command.arg(format!("--read-cache={}", old.join("cache").display()));
    }
    if opts.allow_partial {
        command.arg("--allow-partial");
    }

    let (sources, build_note) = if let Some(cc) = opts.compile_commands {
        let dir = compile_db_dir(cc)?;
        let files = add_compile_commands(&mut command, &dir)?;
        (files, Some(format!("compile-commands: {}", cc.display())))
    } else if let Some(trace) = &traced {
        let note = format!("build: {}", opts.build.unwrap());
        let files = add_compile_commands(&mut command, trace.directory.path())?;
        (files, Some(note))
    } else {
        if opts.sources.is_empty() {
            bail!("no sources; pass source files, --compile-commands, or --build");
        }
        let mut abs = Vec::with_capacity(opts.sources.len());
        for src in opts.sources {
            abs.push(
                std::fs::canonicalize(src)
                    .with_context(|| format!("locating source {}", src.display()))?,
            );
        }
        // Resolve `@file` arguments from the directory where the user ran Relic.
        command.env("RELIC_RESPONSE_DIR", std::env::current_dir()?);
        command.args(&abs).arg("--").args(opts.clang_args);
        (abs.iter().map(|p| p.display().to_string()).collect(), None)
    };

    // The extractor returns 3 after it records all compilation results.
    // Stop on other errors, such as an invalid extractor option or a crash.
    const COMPILATION_ERRORS: i32 = 3;
    let status = command
        .status()
        .with_context(|| format!("running extractor {}", extractor.display()))?;
    if !status.success() && status.code() != Some(COMPILATION_ERRORS) {
        bail!("extractor {} failed with {status}", extractor.display());
    }
    let unchanged = update.stage().join("unchanged").is_file();
    let facts = if unchanged {
        let (old, _) = previous
            .as_ref()
            .context("extractor reported reuse without a database")?;
        old.as_path()
    } else {
        update.stage()
    };
    let direct = build_note.is_none();
    // A build can replace an object without changing the compiler command.
    // Refresh its metadata even when the extractor reused all facts. The
    // next build can then verify the object if it skips that command.
    let inventory = traced
        .map(|trace| build::inventory(trace, facts))
        .transpose()?
        .flatten();
    let mut meta = DbMeta {
        version: DB_META_VERSION,
        schema_version: Some(SCHEMA_VERSION),
        languages: vec![opts.lang.to_string()],
        sources,
        clang_args: opts.clang_args.to_vec(),
        build: build_note,
        project_root: Some(root),
        build_directory: opts.build.map(|_| std::env::current_dir()).transpose()?,
        build_sha256: inventory
            .as_ref()
            .map(|bytes| build::save(update.stage(), bytes))
            .transpose()?,
        allow_partial: opts.allow_partial,
        created_unix: unix_now(),
        next_id: snapshot::next_id(facts)?,
    };
    if unchanged {
        // The user can name the same commands in a different way, such as
        // passing a directory instead of its `compile_commands.json` path.
        // Update the metadata in that case, even if all facts are reusable.
        let (old, previous_meta) = previous.as_ref().unwrap();
        meta.created_unix = previous_meta.created_unix;
        if meta == *previous_meta {
            return update.unchanged();
        }
        std::fs::remove_file(update.stage().join("unchanged"))?;
        snapshot::copy_facts(old, update.stage())?;
    }
    std::fs::write(
        update.stage().join(DB_META_FILE),
        serde_json::to_string_pretty(&meta)?,
    )?;
    update.publish()?;
    if !status.success() {
        if opts.allow_partial {
            eprintln!("relic: kept partial facts from failed compilations (--allow-partial)");
        } else {
            eprintln!("relic: discarded source facts from failed compilations (use --allow-partial to keep them)");
            // Preserve the error status for direct extraction after saving the database.
            if direct {
                bail!("one or more source files failed to compile");
            }
        }
    }
    Ok(())
}

// Let the extractor read the full list from `compile_commands.json`.
// Passing each path as an argument can exceed the operating system limit.
// An empty list removes the final source from a previous extraction.
fn add_compile_commands(command: &mut Command, db_dir: &Path) -> Result<Vec<String>> {
    command.arg("-p").arg(db_dir);
    build::sources(&db_dir.join("compile_commands.json"))
}

// Find the directory that contains the given `compile_commands.json` file.
// The extractor's `-p` option takes this directory.
fn compile_db_dir(path: &Path) -> Result<PathBuf> {
    let abs = std::fs::canonicalize(path)
        .with_context(|| format!("locating compile db {}", path.display()))?;
    if abs.is_dir() {
        if !abs.join("compile_commands.json").is_file() {
            bail!("{} has no compile_commands.json", abs.display());
        }
        Ok(abs)
    } else {
        Ok(abs.parent().unwrap_or(Path::new(".")).to_path_buf())
    }
}

/// Read `relic-db.json` from a database directory.
pub fn read_meta(db: &Path) -> Result<DbMeta> {
    let path = db.join(DB_META_FILE);
    let text = std::fs::read_to_string(&path)
        .with_context(|| format!("reading db metadata {}", path.display()))?;
    Ok(serde_json::from_str(&text)?)
}

fn unix_now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Run `query` with literal inputs so the query server treats each value as data.
pub fn run_query(
    cfg: &Config,
    query: &Path,
    db: &Path,
    inputs: &[(String, String)],
) -> Result<QueryOutput> {
    run_query_with_files(cfg, query, db, inputs, &[])
}

/// Prepare a temporary directory and run `query` with Souffle.
/// Return the query results from CSV or JSON files.
///
/// Keep the database unchanged. For each relation, use the first available source.
///   1. Combine the user's `--input` values and `--input-file` rows.
///   2. Link the extracted database facts for the remaining relations.
///   3. Link policy facts from `cfg.data_dir` for relations that still have no file.
///
/// Remove the temporary directory when this function returns.
pub fn run_query_with_files(
    cfg: &Config,
    query: &Path,
    db: &Path,
    inputs: &[(String, String)],
    input_files: &[(String, String)],
) -> Result<QueryOutput> {
    // A query resolves database links before Soufflé opens the files.
    // Keep that generation available until Soufflé has finished reading.
    let database =
        std::fs::File::open(db).with_context(|| format!("reading facts dir {}", db.display()))?;
    database
        .lock_shared()
        .context("locking database for a query")?;
    // Schema 8 stores constants as JSON. Older databases contain
    // tab-separated values and cannot recover the original line breaks.
    // Bare fact directories supplied directly to Souffle have no metadata.
    if db.join(DB_META_FILE).exists() && read_meta(db)?.schema_version != Some(SCHEMA_VERSION) {
        bail!(
            "incompatible database schema in {}. Rebuild the database with relic create-db (schema {SCHEMA_VERSION})",
            db.display()
        );
    }

    let run = tempfile::tempdir()?;
    let run_dir = run.path();

    write_inputs(inputs, input_files, run_dir)?;
    symlink_facts(db, run_dir)?;
    if let Some(data) = &cfg.data_dir {
        symlink_facts(data, run_dir)?;
    }

    let out = tempfile::tempdir()?;
    let mut cmd = Command::new(&cfg.souffle);
    cmd.arg("-F").arg(run_dir).arg("-D").arg(out.path());
    cmd.arg("-I").arg(&cfg.model_dir);
    for inc in &cfg.include_dirs {
        cmd.arg("-I").arg(inc);
    }
    let status = cmd
        .arg(query)
        .status()
        .with_context(|| format!("running souffle {}", cfg.souffle.display()))?;
    if !status.success() {
        bail!("souffle failed for query {}", query.display());
    }

    collect_outputs(out.path(), query)
    // Rust removes the `run` and `out` temporary directories here.
}

// Link each *.facts file from `src` into `dst`.
// Keep the existing file in `dst` when file names match.
fn symlink_facts(src: &Path, dst: &Path) -> Result<()> {
    for entry in
        std::fs::read_dir(src).with_context(|| format!("reading facts dir {}", src.display()))?
    {
        let path = entry?.path();
        if path.extension().and_then(|e| e.to_str()) != Some("facts")
            || snapshot::obsolete_link(&path)
        {
            continue;
        }
        let link = dst.join(path.file_name().unwrap());
        if link.exists() {
            continue;
        }
        let target = std::fs::canonicalize(&path)?;
        std::os::unix::fs::symlink(&target, &link)?;
    }
    Ok(())
}

// Keep each `<relation>.facts` file inside the temporary directory.
fn check_input_relation(relation: &str) -> Result<()> {
    if Path::new(relation).file_name() != Some(relation.as_ref()) {
        bail!("expected a nonempty relation name without a path, got `{relation}`");
    }
    Ok(())
}

// Combine repeated `--input` and `--input-file` arguments for the same relation
// in one temporary `<relation>.facts` file. Write one row for each value or input line.
fn write_inputs(
    inputs: &[(String, String)],
    input_files: &[(String, String)],
    dst: &Path,
) -> Result<()> {
    #[derive(Default)]
    struct Sources<'a> {
        values: Vec<&'a str>,
        paths: Vec<&'a str>,
    }

    let mut grouped: BTreeMap<&str, Sources> = BTreeMap::new();
    for (relation, value) in inputs {
        check_input_relation(relation).context("invalid --input relation")?;
        grouped.entry(relation).or_default().values.push(value);
    }
    for (relation, path) in input_files {
        check_input_relation(relation)
            .with_context(|| format!("invalid --input-file {relation}={path}"))?;
        grouped.entry(relation).or_default().paths.push(path);
    }
    for (relation, sources) in grouped {
        // Even an empty input file must replace the default facts for this run.
        let file = dst.join(format!("{relation}.facts"));
        let mut out = BufWriter::new(std::fs::File::create_new(file)?);
        for value in sources.values {
            writeln!(out, "{value}")?;
        }
        for path in sources.paths {
            let context = || format!("reading --input-file {relation}={path}");
            let input = std::fs::File::open(path).with_context(context)?;
            for line in BufReader::new(input).lines() {
                writeln!(out, "{}", line.with_context(context)?)?;
            }
        }
        out.flush()?;
    }
    Ok(())
}

// Read each result file from Souffle into a table.
// Souffle writes one file for each .output relation.
// Default output uses tabs and has no header. Use IO=jsonfile for
// symbols that contain tabs or line breaks.
// Read column names and types from the matching `.decl` in the query file.
fn collect_outputs(out: &Path, query: &Path) -> Result<QueryOutput> {
    let query_text = std::fs::read_to_string(query)
        .with_context(|| format!("reading query {}", query.display()))?;

    let mut files: Vec<PathBuf> = std::fs::read_dir(out)?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| matches!(p.extension().and_then(|e| e.to_str()), Some("csv" | "json")))
        .collect();
    files.sort();

    let mut relations = Vec::new();
    for file in &files {
        let name = file
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("?")
            .to_string();
        let text = std::fs::read_to_string(file)?;
        let rows: Vec<Vec<String>> = if file.extension().is_some_and(|ext| ext == "json") {
            // Souffle writes one array per tuple. Keep symbols verbatim,
            // including the empty string and a literal backslash.
            let tuples: Vec<Vec<serde_json::Value>> = serde_json::from_str(&text)
                .with_context(|| format!("reading Souffle JSON output {}", file.display()))?;
            tuples
                .into_iter()
                .map(|row| {
                    row.into_iter()
                        .map(|cell| match cell {
                            serde_json::Value::String(value) => value,
                            other => other.to_string(),
                        })
                        .collect()
                })
                .collect()
        } else {
            text.lines()
                .filter(|l| !l.is_empty())
                .map(|l| l.split('\t').map(str::to_string).collect())
                .collect()
        };
        let width = rows.iter().map(|r| r.len()).max().unwrap_or(0);
        let columns = parse_columns(&query_text, &name, width);
        if rows.iter().any(|row| row.len() != columns.len()) {
            bail!(
                "unexpected row width in {}. Use tab-separated columns or .output {name}(IO=jsonfile) for values with tabs or newlines",
                file.display()
            );
        }
        relations.push(RelationTable {
            name,
            columns,
            rows,
        });
    }
    Ok(QueryOutput { relations })
}

// Find `.decl <relation>(field:type, ...)` in the query file.
// Use names such as `col0` if the declaration is not in that file.
fn parse_columns(query_text: &str, relation: &str, width: usize) -> Vec<Column> {
    let mut lines = query_text.lines();
    while let Some(line) = lines.next() {
        let line = line.trim();
        let after = match line.strip_prefix(".decl") {
            Some(a) => a.trim_start(),
            None => continue,
        };
        let rest = match after.strip_prefix(relation) {
            Some(r) => r.trim_start(),
            None => continue,
        };
        let Some(first) = rest.strip_prefix('(') else {
            continue;
        };
        // A declaration can span several lines. Read all fields before
        // pairing column names with cells in the JSON output.
        let mut inside = String::new();
        for part in std::iter::once(first).chain(lines.by_ref()) {
            let code = part.split_once("//").map_or(part, |(code, _)| code);
            if let Some((end, _)) = code.split_once(')') {
                inside.push_str(end);
                break;
            }
            inside.push_str(code);
            inside.push(' ');
        }
        let columns: Vec<_> = inside
            .split(',')
            .filter_map(|field| {
                let (name, ty) = field.trim().split_once(':')?;
                Some(Column {
                    name: name.trim().to_string(),
                    is_number: matches!(ty.trim(), "number" | "unsigned" | "float"),
                })
            })
            .collect();
        if !columns.is_empty() {
            return columns;
        }
        break;
    }
    (0..width)
        .map(|i| Column {
            name: format!("col{i}"),
            is_number: false,
        })
        .collect()
}

/// Show results in aligned columns with a header row.
pub fn render_table(output: &QueryOutput) -> String {
    let mut blocks = Vec::new();
    let multi = output.relations.len() > 1;
    for rel in &output.relations {
        if rel.rows.is_empty() {
            continue;
        }
        let header: Vec<&str> = rel.columns.iter().map(|c| c.name.as_str()).collect();
        let cols = header
            .len()
            .max(rel.rows.iter().map(|r| r.len()).max().unwrap_or(0));

        // A terminal control character can change the layout of other rows.
        // Keep the original value for JSON and escape it only for display.
        let rows: Vec<Vec<std::borrow::Cow<'_, str>>> = rel
            .rows
            .iter()
            .map(|row| {
                row.iter()
                    .map(|cell| {
                        if !cell.contains(|ch: char| ch.is_control() || ch == '\\') {
                            return std::borrow::Cow::Borrowed(cell.as_str());
                        }
                        let mut shown = String::with_capacity(cell.len());
                        for ch in cell.chars() {
                            if ch.is_control() || ch == '\\' {
                                shown.extend(ch.escape_default());
                            } else {
                                shown.push(ch);
                            }
                        }
                        std::borrow::Cow::Owned(shown)
                    })
                    .collect()
            })
            .collect();
        let mut widths = vec![0usize; cols];
        for (i, h) in header.iter().enumerate() {
            widths[i] = h.chars().count();
        }
        for row in &rows {
            for (i, cell) in row.iter().enumerate() {
                widths[i] = widths[i].max(cell.chars().count());
            }
        }

        let fmt_row = |cells: &[&str]| -> String {
            cells
                .iter()
                .enumerate()
                .map(|(i, cell)| {
                    if i + 1 == cells.len() {
                        cell.to_string()
                    } else {
                        format!("{cell:<width$}", width = widths[i])
                    }
                })
                .collect::<Vec<_>>()
                .join("  ")
        };

        let mut table = String::new();
        table.push_str(&fmt_row(&header));
        table.push('\n');
        for row in &rows {
            let cells: Vec<&str> = row.iter().map(|cell| cell.as_ref()).collect();
            table.push_str(&fmt_row(&cells));
            table.push('\n');
        }
        blocks.push(if multi {
            format!("{}:\n{table}", rel.name)
        } else {
            table
        });
    }
    blocks.join("\n")
}

/// Convert results to JSON. Give each relation an array of row objects.
/// Use a JSON number when a numeric cell contains an integer.
/// Use this JSON structure: `{ "<relation>": [ {col: value, ...}, ... ] }`.
pub fn query_output_to_json(output: &QueryOutput) -> serde_json::Value {
    let mut root = serde_json::Map::new();
    for rel in &output.relations {
        let rows: Vec<serde_json::Value> = rel
            .rows
            .iter()
            .map(|row| {
                let obj: serde_json::Map<String, serde_json::Value> = rel
                    .columns
                    .iter()
                    .zip(row)
                    .map(|(col, cell)| (col.name.clone(), cell_value(col, cell)))
                    .collect();
                serde_json::Value::Object(obj)
            })
            .collect();
        root.insert(rel.name.clone(), serde_json::Value::Array(rows));
    }
    serde_json::Value::Object(root)
}

pub fn render_json(output: &QueryOutput) -> String {
    serde_json::to_string_pretty(&query_output_to_json(output)).unwrap_or_default()
}

fn cell_value(col: &Column, cell: &str) -> serde_json::Value {
    if col.is_number {
        if let Ok(n) = cell.parse::<i64>() {
            return serde_json::Value::from(n);
        }
    }
    serde_json::Value::from(cell)
}

/// Serve JSON-RPC 2.0 queries through a Unix socket, TCP connection, or both.
/// Read one JSON request from each line. Write one JSON response on each line.
/// Keep the database facts unchanged on disk.
/// Use a separate temporary directory for each query.
/// Run up to `concurrency` queries at the same time across all connections.
///
/// A client sends one request on each line:
///   {"jsonrpc":"2.0","id":1,"method":"query",
///    "params":{"query":"queries/queries/get_loops.dl","inputs":{"target_name":"main"}}}
///   {"jsonrpc":"2.0","id":2,"method":"shutdown"}
///
/// `params.inputs` maps a relation name to one value or a list of values.
/// Each value becomes one input row for that relation.
/// A response includes the request's `id`. Responses can arrive in a different order.
/// Use the `id` to match each response to its request:
///   {"jsonrpc":"2.0","id":1,"result":{"result":[{"func":"main",...}]}}
///   {"jsonrpc":"2.0","id":1,"error":{"code":-32000,"message":"..."}}
///
/// Run until a client sends `shutdown` or stops the process.
pub fn run_query_server(cfg: &Config, db: &Path, opts: &ServeOpts) -> Result<()> {
    if opts.uds.is_none() && opts.tcp.is_none() {
        bail!("no listener configured: enable a unix socket and/or a tcp address");
    }
    let workers = opts
        .concurrency
        .unwrap_or_else(|| {
            std::thread::available_parallelism()
                .map(|n| n.get())
                .unwrap_or(4)
        })
        .max(1);

    let cfg = Arc::new(cfg.clone());
    let db = Arc::new(db.to_path_buf());

    // Share one worker pool between all connections.
    // Each job identifies the connection that receives its response.
    // Run no more than `workers` queries at the same time.
    // The job queue has no size limit. Hold its lock only during recv().
    let (tx, rx) = mpsc::channel::<Job>();
    let rx = Arc::new(Mutex::new(rx));
    for _ in 0..workers {
        let rx = Arc::clone(&rx);
        let cfg = Arc::clone(&cfg);
        let db = Arc::clone(&db);
        std::thread::spawn(move || loop {
            let job = {
                let lock = rx.lock().unwrap();
                lock.recv()
            };
            let Job {
                id,
                query,
                inputs,
                writer,
            } = match job {
                Ok(j) => j,
                Err(_) => break,
            };
            let response = match run_query(&cfg, &query, &db, &inputs) {
                Ok(result) => rpc_success(id, query_output_to_json(&result)),
                Err(e) => rpc_error(id, -32000, &format!("{e:#}")),
            };
            write_response(&writer, &response);
        });
    }

    // A shutdown request from any connection sends a stop message.
    // Keep `stop_tx` and `tx` here until the main thread receives that message.
    let (stop_tx, stop_rx) = mpsc::channel::<()>();

    if let Some(path) = &opts.uds {
        let _ = std::fs::remove_file(path); // Remove a socket from an earlier run.
        let listener = std::os::unix::net::UnixListener::bind(path)
            .with_context(|| format!("binding unix socket {}", path.display()))?;
        eprintln!(
            "relic query-server: listening on unix:{} (workers={workers})",
            path.display()
        );
        let (tx, stop_tx) = (tx.clone(), stop_tx.clone());
        std::thread::spawn(move || accept_loop(listener.incoming(), tx, stop_tx));
    }
    if let Some(addr) = &opts.tcp {
        let listener =
            std::net::TcpListener::bind(addr).with_context(|| format!("binding tcp {addr}"))?;
        let bound = listener
            .local_addr()
            .map(|a| a.to_string())
            .unwrap_or_else(|_| addr.clone());
        eprintln!("relic query-server: listening on tcp://{bound} (workers={workers})");
        let (tx, stop_tx) = (tx.clone(), stop_tx.clone());
        std::thread::spawn(move || accept_loop(listener.incoming(), tx, stop_tx));
    }

    let _ = stop_rx.recv();
    if let Some(path) = &opts.uds {
        let _ = std::fs::remove_file(path);
    }
    Ok(())
}

/// Select a Unix socket, a TCP address, or both for the query server.
pub struct ServeOpts {
    /// Listen on this Unix socket path.
    pub uds: Option<PathBuf>,
    /// Listen on this TCP `host:port`, for example, "127.0.0.1:7010".
    pub tcp: Option<String>,
    /// Set the maximum number of parallel queries. The default uses available CPUs.
    pub concurrency: Option<usize>,
}

// Use this connection to write responses.
// The Mutex prevents two threads from writing parts of one line together.
// The Box lets Unix and TCP connections use the same code.
type Writer = Arc<Mutex<Box<dyn Write + Send>>>;

struct Job {
    id: serde_json::Value,
    query: PathBuf,
    inputs: Vec<(String, String)>,
    writer: Writer,
}

// Both socket types support Read, Write, and Send.
// Each type can give `accept_loop` a separate handle for writing.
trait CloneStream: Read + Write + Send + 'static {
    fn write_handle(&self) -> std::io::Result<Box<dyn Write + Send>>;
}
impl CloneStream for std::os::unix::net::UnixStream {
    fn write_handle(&self) -> std::io::Result<Box<dyn Write + Send>> {
        Ok(Box::new(self.try_clone()?))
    }
}
impl CloneStream for std::net::TcpStream {
    fn write_handle(&self) -> std::io::Result<Box<dyn Write + Send>> {
        Ok(Box::new(self.try_clone()?))
    }
}

// Accept each connection and start a thread to read its requests.
// Give query workers a shared handle to write responses.
fn accept_loop<S: CloneStream>(
    incoming: impl Iterator<Item = std::io::Result<S>>,
    tx: mpsc::Sender<Job>,
    stop_tx: mpsc::Sender<()>,
) {
    for stream in incoming {
        let Ok(stream) = stream else { break };
        let Ok(write_half) = stream.write_handle() else {
            continue;
        };
        let writer: Writer = Arc::new(Mutex::new(write_half));
        let read_half: Box<dyn Read + Send> = Box::new(stream);
        let tx = tx.clone();
        let stop_tx = stop_tx.clone();
        std::thread::spawn(move || serve_conn(read_half, writer, tx, stop_tx));
    }
}

// Read and process one line at a time from a connection.
// Send query requests to the shared worker pool.
// Write responses to other requests in this thread.
// Return when the client closes the connection.
fn serve_conn(
    read_half: Box<dyn Read + Send>,
    writer: Writer,
    tx: mpsc::Sender<Job>,
    stop_tx: mpsc::Sender<()>,
) {
    let mut reader = BufReader::new(read_half);
    let mut line = String::new();
    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break, // The client closed the connection, or a read failed.
            Ok(_) => {}
        }
        let text = line.trim();
        if text.is_empty() {
            continue;
        }
        let req: RpcRequest = match serde_json::from_str(text) {
            Ok(r) => r,
            Err(e) => {
                write_response(
                    &writer,
                    &rpc_error(
                        serde_json::Value::Null,
                        -32700,
                        &format!("parse error: {e}"),
                    ),
                );
                continue;
            }
        };
        match req.method.as_str() {
            "query" => match parse_query_params(req.params) {
                Ok((query, inputs)) => {
                    let _ = tx.send(Job {
                        id: req.id,
                        query,
                        inputs,
                        writer: Arc::clone(&writer),
                    });
                }
                Err(e) => write_response(&writer, &rpc_error(req.id, -32602, &e)),
            },
            "shutdown" | "exit" => {
                write_response(
                    &writer,
                    &rpc_success(req.id, serde_json::json!({"ok": true})),
                );
                let _ = stop_tx.send(());
                break;
            }
            other => write_response(
                &writer,
                &rpc_error(req.id, -32601, &format!("unknown method: {other}")),
            ),
        }
    }
}

#[derive(serde::Deserialize)]
struct RpcRequest {
    #[serde(default)]
    id: serde_json::Value,
    method: String,
    #[serde(default)]
    params: serde_json::Value,
}

// Read the .dl path from `params.query`.
// Read values from `params.inputs` and make one input row for each value.
fn parse_query_params(
    params: serde_json::Value,
) -> std::result::Result<(PathBuf, Vec<(String, String)>), String> {
    let obj = params.as_object().ok_or("params must be an object")?;
    let query = obj
        .get("query")
        .and_then(|v| v.as_str())
        .ok_or("params.query (a .dl path) is required")?;
    let mut inputs = Vec::new();
    if let Some(map) = obj.get("inputs") {
        let map = map.as_object().ok_or("params.inputs must be an object")?;
        for (relation, value) in map {
            flatten_input(value, &mut |v| inputs.push((relation.clone(), v)))
                .map_err(|e| format!("inputs.{relation}: {e}"))?;
        }
    }
    Ok((PathBuf::from(query), inputs))
}

// Accept a JSON string, number, or array of strings and numbers.
// Make one fact row for each string or number.
fn flatten_input(
    value: &serde_json::Value,
    push: &mut dyn FnMut(String),
) -> std::result::Result<(), String> {
    match value {
        serde_json::Value::String(s) => push(s.clone()),
        serde_json::Value::Number(n) => push(n.to_string()),
        serde_json::Value::Array(items) => {
            for item in items {
                match item {
                    serde_json::Value::String(s) => push(s.clone()),
                    serde_json::Value::Number(n) => push(n.to_string()),
                    _ => return Err("array items must be strings or numbers".into()),
                }
            }
        }
        _ => return Err("value must be a string, number, or array of them".into()),
    }
    Ok(())
}

fn rpc_success(id: serde_json::Value, result: serde_json::Value) -> serde_json::Value {
    serde_json::json!({"jsonrpc": "2.0", "id": id, "result": result})
}

fn rpc_error(id: serde_json::Value, code: i64, message: &str) -> serde_json::Value {
    serde_json::json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}})
}

// Write one JSON response on each line and flush it.
// Hold the connection lock to prevent mixed output from different threads.
// Ignore write errors when the client disconnects.
fn write_response(writer: &Writer, response: &serde_json::Value) {
    if let Ok(mut guard) = writer.lock() {
        let w: &mut dyn Write = &mut **guard;
        let _ = writeln!(w, "{response}");
        let _ = w.flush();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn create_db_requires_project_root_before_creating_output() {
        let dir = tempfile::tempdir().unwrap();
        let out = dir.path().join("db");
        let cfg = Config {
            souffle: PathBuf::from("souffle"),
            bear: PathBuf::from("bear"),
            languages: BTreeMap::new(),
            data_dir: None,
            model_dir: PathBuf::from("model"),
            include_dirs: Vec::new(),
        };
        let opts = CreateDbOpts {
            lang: "cpp",
            out: &out,
            sources: &[],
            clang_args: &[],
            compile_commands: None,
            build: None,
            project_root: None,
            allow_partial: false,
            rebuild: false,
        };

        let err = create_db(&cfg, &opts).unwrap_err();
        assert!(err.to_string().contains("--project-root is required"));
        assert!(!out.exists());
    }

    fn col(name: &str, is_number: bool) -> Column {
        Column {
            name: name.into(),
            is_number,
        }
    }

    #[test]
    fn parse_columns_reads_decl() {
        let q = ".output result\n.decl result(name:symbol, line:number)\nresult(n,l) :- x(n,l).";
        let cols = parse_columns(q, "result", 2);
        assert_eq!(cols.len(), 2);
        assert_eq!(cols[0].name, "name");
        assert!(!cols[0].is_number);
        assert_eq!(cols[1].name, "line");
        assert!(cols[1].is_number);
    }

    #[test]
    fn multiline_decl_preserves_json_columns() {
        let dir = tempfile::tempdir().unwrap();
        let query = dir.path().join("query.dl");
        std::fs::write(
            &query,
            ".decl result(name:symbol, // field name (as written)\n  offset:number,\n  file:symbol)\n.output result",
        )
        .unwrap();
        std::fs::write(dir.path().join("result.csv"), "flags\t4\theader.h\n").unwrap();
        let output = collect_outputs(dir.path(), &query).unwrap();
        assert_eq!(
            query_output_to_json(&output),
            serde_json::json!({"result": [{"name": "flags", "offset": 4, "file": "header.h"}]})
        );
    }

    #[test]
    fn report_split_cells_in_tab_separated_output() {
        let dir = tempfile::tempdir().unwrap();
        let query = dir.path().join("query.dl");
        std::fs::write(
            &query,
            ".decl result(text:symbol, line:number)\n.output result",
        )
        .unwrap();
        std::fs::write(dir.path().join("result.csv"), "a\tb\t1\n").unwrap();
        let error = collect_outputs(dir.path(), &query).err().unwrap();
        assert!(error.to_string().contains("IO=jsonfile"));
    }

    #[test]
    fn json_file_preserves_control_characters() {
        let dir = tempfile::tempdir().unwrap();
        let query = dir.path().join("query.dl");
        std::fs::write(
            &query,
            ".decl result(text:symbol, line:number)\n.output result(IO=jsonfile)",
        )
        .unwrap();
        std::fs::write(
            dir.path().join("result.json"),
            r#"[["a\tb\r\n",1],["a\\tb\\r\\n",2],["",3]]"#,
        )
        .unwrap();
        let output = collect_outputs(dir.path(), &query).unwrap();
        assert_eq!(
            query_output_to_json(&output),
            serde_json::json!({"result":[
                {"text":"a\tb\r\n","line":1},{"text":r"a\tb\r\n","line":2},{"text":"","line":3}
            ]})
        );
        let table = render_table(&output);
        assert_eq!(table.lines().count(), 4);
        assert!(table.contains(r"a\tb\r\n"));
        assert!(table.contains(r"a\\tb\\r\\n"));
    }

    #[test]
    fn parse_columns_falls_back_to_positional() {
        let cols = parse_columns("no decl here", "missing", 3);
        assert_eq!(cols.len(), 3);
        assert_eq!(cols[0].name, "col0");
        assert!(!cols[2].is_number);
    }

    #[test]
    fn parse_columns_does_not_match_name_prefix() {
        // Do not match `result2` when the query asks for `result`.
        let q = ".decl result2(a:number)";
        let cols = parse_columns(q, "result", 1);
        assert_eq!(cols[0].name, "col0"); // Use the default name. Do not match `result2`.
    }

    #[test]
    fn render_json_types_numbers() {
        let output = QueryOutput {
            relations: vec![RelationTable {
                name: "result".into(),
                columns: vec![col("name", false), col("line", true)],
                rows: vec![vec!["run".into(), "27".into()]],
            }],
        };
        let v: serde_json::Value = serde_json::from_str(&render_json(&output)).unwrap();
        assert_eq!(v["result"][0]["name"], serde_json::json!("run"));
        assert_eq!(v["result"][0]["line"], serde_json::json!(27)); // Use a JSON number.
    }

    #[test]
    fn render_table_has_header_and_row() {
        let output = QueryOutput {
            relations: vec![RelationTable {
                name: "result".into(),
                columns: vec![col("name", false), col("line", true)],
                rows: vec![vec!["run".into(), "27".into()]],
            }],
        };
        let table = render_table(&output);
        let mut lines = table.lines();
        assert_eq!(
            lines.next().unwrap().split_whitespace().next(),
            Some("name")
        );
        assert!(lines.next().unwrap().starts_with("run"));
    }

    #[test]
    fn write_inputs_groups_and_overrides() {
        let dir = tempfile::tempdir().unwrap();
        let db = tempfile::tempdir().unwrap();
        // The `--input` values must replace this default for one run.
        let default = db.path().join("target_name.facts");
        std::fs::write(&default, "stale\n").unwrap();

        let inputs = vec![
            ("target_name".to_string(), "run".to_string()),
            ("target_name".to_string(), "get_input".to_string()),
        ];
        write_inputs(&inputs, &[], dir.path()).unwrap();
        symlink_facts(db.path(), dir.path()).unwrap();

        let body = std::fs::read_to_string(dir.path().join("target_name.facts")).unwrap();
        assert_eq!(body, "run\nget_input\n");
        assert_eq!(std::fs::read_to_string(default).unwrap(), "stale\n");
    }

    #[test]
    fn write_inputs_combines_file_rows_and_literal_paths() {
        let dir = tempfile::tempdir().unwrap();
        let first = dir.path().join("first list.txt");
        let second = dir.path().join("second.txt");
        std::fs::write(&first, " one \t1\r\n\r\ntwo").unwrap();
        std::fs::write(&second, "three\n").unwrap();
        let path = first.to_str().unwrap();
        let inputs = [("names".into(), path.into())];
        let files = [
            ("names".into(), path.into()),
            ("names".into(), second.to_str().unwrap().into()),
        ];
        write_inputs(&inputs, &files, dir.path()).unwrap();

        let body = std::fs::read_to_string(dir.path().join("names.facts")).unwrap();
        assert_eq!(body, format!("{path}\n one \t1\n\ntwo\nthree\n"));
    }

    #[test]
    fn empty_input_file_overrides_defaults_for_one_run() {
        let dir = tempfile::tempdir().unwrap();
        let data = tempfile::tempdir().unwrap();
        let default = data.path().join("names.facts");
        std::fs::write(&default, "original\n").unwrap();
        let empty = dir.path().join("empty.txt");
        std::fs::write(&empty, "").unwrap();
        let files = [("names".into(), empty.to_str().unwrap().into())];
        write_inputs(&[], &files, dir.path()).unwrap();
        symlink_facts(data.path(), dir.path()).unwrap();

        assert_eq!(std::fs::read(dir.path().join("names.facts")).unwrap(), b"");
        assert_eq!(std::fs::read_to_string(default).unwrap(), "original\n");
    }

    #[test]
    fn write_inputs_reports_missing_and_invalid_files() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("names.txt");
        let files = [("names".into(), path.to_str().unwrap().into())];
        let check_error = || {
            let run = tempfile::tempdir().unwrap();
            let err = write_inputs(&[], &files, run.path()).unwrap_err();
            assert!(err
                .to_string()
                .contains(&format!("--input-file names={}", path.display())));
        };
        check_error();
        std::fs::write(&path, [0xff]).unwrap();
        check_error();
    }

    #[test]
    fn write_inputs_rejects_empty_names_and_paths() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("names.txt");
        std::fs::write(&path, "one\n").unwrap();
        for name in ["", ".", "..", "./names", "names/", "sub/names"] {
            let inputs = [(name.into(), path.to_str().unwrap().into())];
            let literal = write_inputs(&inputs, &[], dir.path()).unwrap_err();
            let file = write_inputs(&[], &inputs, dir.path()).unwrap_err();
            assert!(literal.to_string().contains("invalid --input relation"));
            assert!(file.to_string().contains("invalid --input-file"));
        }
    }

    #[test]
    fn read_meta_accepts_unversioned_schema() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(
            dir.path().join(DB_META_FILE),
            r#"{"version":1,"languages":["cpp"],"sources":[],"clang_args":[],"created_unix":42}"#,
        )
        .unwrap();
        assert_eq!(read_meta(dir.path()).unwrap().schema_version, None);
    }

    #[test]
    fn db_meta_roundtrips() {
        let dir = tempfile::tempdir().unwrap();
        let meta = DbMeta {
            version: DB_META_VERSION,
            schema_version: Some(SCHEMA_VERSION),
            languages: vec!["cpp".into()],
            sources: vec!["/abs/foo.c".into()],
            clang_args: vec!["-I".into(), "inc".into()],
            build: Some("make -j".into()),
            project_root: Some("/abs".into()),
            build_directory: Some("/abs".into()),
            build_sha256: None,
            allow_partial: true,
            created_unix: 42,
            next_id: 7,
        };
        std::fs::write(
            dir.path().join(DB_META_FILE),
            serde_json::to_string_pretty(&meta).unwrap(),
        )
        .unwrap();
        assert_eq!(read_meta(dir.path()).unwrap(), meta);
    }
}
