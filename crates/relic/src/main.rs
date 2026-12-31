// The relic CLI runs the C++ extractor and Souffle.
// It does not parse C++ code.
//
//   relic create-db <sources...> -o mydb/ --lang cpp --project-root .
//   relic query <query.dl> --db mydb/ --input target_name=run

use clap::{Parser, Subcommand, ValueEnum};
use std::path::PathBuf;

#[derive(Parser)]
#[command(version)]
struct Cli {
    #[command(subcommand)]
    cmd: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Extract facts from source files and write them to a database directory.
    CreateDb {
        /// Give source files to extract directly. Omit them with --compile-commands or --build.
        sources: Vec<PathBuf>,
        /// Write the database to this directory, for example, mydb/.
        #[arg(short, long)]
        out: PathBuf,
        /// Select a configured language. The default configuration includes cpp.
        #[arg(long)]
        lang: String,
        /// Send one Clang flag when you extract source files directly. Repeat for more flags.
        #[arg(long = "clang", allow_hyphen_values = true)]
        clang_args: Vec<String>,
        /// Use a compile_commands.json file or its directory. Do not use with --build.
        #[arg(long)]
        compile_commands: Option<PathBuf>,
        /// Use Bear to record this build command. Run every build through Relic.
        /// Do not use with `--compile-commands`.
        #[arg(long)]
        build: Option<String>,
        /// Extract declarations only from this directory. You must give this option.
        #[arg(long)]
        project_root: PathBuf,
        /// Keep partial source facts from failed compilations. Relic always keeps commands and diagnostics.
        #[arg(long)]
        allow_partial: bool,
        /// Extract all commands again. With `--build`, clean the build first.
        /// Only commands from the new build supply facts.
        #[arg(long)]
        rebuild: bool,
    },
    /// Run a query on a database.
    Query {
        /// Read the query from this .dl file.
        query: PathBuf,
        /// Read facts from this database directory.
        #[arg(long)]
        db: PathBuf,
        /// Supply a key=value input, for example, --input target_name=run. Repeat for more inputs.
        #[arg(long = "input", value_parser = parse_kv)]
        inputs: Vec<(String, String)>,
        /// Read one row per line from a file. Repeat to combine files.
        #[arg(long = "input-file", value_name = "RELATION=PATH", value_parser = parse_kv)]
        input_files: Vec<(String, String)>,
        /// Select the output format.
        #[arg(long, value_enum, default_value_t = Format::Table)]
        format: Format,
    },
    /// Serve JSON-RPC 2.0 queries through a Unix socket or TCP connection.
    /// Send one request on each line. The server can run queries in parallel.
    QueryServer {
        /// Read facts from this database directory.
        #[arg(long)]
        db: PathBuf,
        /// Listen on a Unix socket. Use the default path if you omit a path.
        /// The server uses this socket if you do not select a listener.
        #[arg(long, num_args = 0..=1, default_missing_value = DEFAULT_UDS)]
        uds: Option<PathBuf>,
        /// Listen on TCP. Use 127.0.0.1:7010 if you omit an address.
        /// Give host:port to use a different address, for example, 0.0.0.0:9000.
        #[arg(long, num_args = 0..=1, default_missing_value = "127.0.0.1:7010")]
        tcp: Option<String>,
        /// Set the maximum number of parallel queries. The default uses available CPUs.
        #[arg(long)]
        concurrency: Option<usize>,
    },
}

// Use this Unix socket path when the user does not give a path or listener.
const DEFAULT_UDS: &str = "/tmp/relic-query-server.sock";

#[derive(Clone, ValueEnum)]
enum Format {
    Table,
    Json,
}

// Split `--input` and `--input-file` at the first `=` to keep any `=` in the value or path.
fn parse_kv(s: &str) -> Result<(String, String), String> {
    s.split_once('=')
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .ok_or_else(|| format!("expected key=value, got `{s}`"))
}

fn main() -> anyhow::Result<()> {
    let cfg = relic_core::Config::load()?;
    match Cli::parse().cmd {
        Command::CreateDb {
            sources,
            out,
            lang,
            clang_args,
            compile_commands,
            build,
            project_root,
            allow_partial,
            rebuild,
        } => relic_core::create_db(
            &cfg,
            &relic_core::CreateDbOpts {
                lang: &lang,
                out: &out,
                sources: &sources,
                clang_args: &clang_args,
                compile_commands: compile_commands.as_deref(),
                build: build.as_deref(),
                project_root: Some(&project_root),
                allow_partial,
                rebuild,
            },
        )?,
        Command::Query {
            query,
            db,
            inputs,
            input_files,
            format,
        } => {
            let output =
                relic_core::run_query_with_files(&cfg, &query, &db, &inputs, &input_files)?;
            let rendered = match format {
                Format::Table => relic_core::render_table(&output),
                Format::Json => relic_core::render_json(&output),
            };
            println!("{rendered}");
        }
        Command::QueryServer {
            db,
            uds,
            tcp,
            concurrency,
        } => {
            // Use a Unix socket if the user does not select a listener.
            let uds = uds.or_else(|| tcp.is_none().then(|| PathBuf::from(DEFAULT_UDS)));
            relic_core::run_query_server(
                &cfg,
                &db,
                &relic_core::ServeOpts {
                    uds,
                    tcp,
                    concurrency,
                },
            )?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rebuild_requests_fresh_extraction() {
        let cli = Cli::try_parse_from([
            "relic",
            "create-db",
            "--rebuild",
            "--project-root",
            ".",
            "--lang",
            "cpp",
            "--build",
            "make -B",
            "-o",
            "db",
        ])
        .unwrap();
        assert!(matches!(cli.cmd, Command::CreateDb { rebuild: true, .. }));
    }

    #[test]
    fn query_keeps_literal_values_separate_from_input_files() {
        let cli = Cli::try_parse_from([
            "relic",
            "query",
            "query.dl",
            "--db",
            "db",
            "--input-file",
            "names=first list.txt",
            "--input",
            "names=first list.txt",
            "--input-file=names=second=list.txt",
        ])
        .unwrap();
        let Command::Query {
            inputs,
            input_files,
            ..
        } = cli.cmd
        else {
            panic!("expected the query command");
        };
        assert_eq!(inputs, [("names".into(), "first list.txt".into())]);
        assert_eq!(
            input_files,
            [
                ("names".into(), "first list.txt".into()),
                ("names".into(), "second=list.txt".into()),
            ]
        );
    }
}
