// Relic reads the Clang abstract syntax tree (AST) for each source file.
// The extractor writes one `.facts` file per relation for Soufflé.
// Most files contain rows of tab-separated values. `const_values` uses JSON.
//
// To supply compiler options directly, put the options after `--`.
//   `relic-cpp-extractor <file.c> -- <clang flags...>`
//
// To use the build options for the source file, specify the directory
// that contains `compile_commands.json`.
//   `relic-cpp-extractor -p <dir-with-compile_commands.json> <file.c>`

#include "fact_visitor.h"
#include "pp_tracer.h"
#include "precompiled_headers.h"

#include "clang/AST/ASTConsumer.h"
#include "clang/Basic/LangStandard.h"
#include "clang/Basic/Version.h"
#include "clang/Frontend/CompilerInstance.h"
#include "clang/Frontend/CompilerInvocation.h"
#include "clang/Frontend/FrontendAction.h"
#include "clang/Frontend/TextDiagnosticPrinter.h"
#include "clang/Lex/Preprocessor.h"
#include "clang/Tooling/CommonOptionsParser.h"
#include "clang/Tooling/JSONCompilationDatabase.h"
#include "clang/Tooling/Tooling.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/Support/CommandLine.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/SHA256.h"
#include <chrono>
#include <cstdlib>
#include <ctime>
#include <filesystem>
#include <memory>
#include <optional>
#include <set>
#include <tuple>
#include <unistd.h>
#include <vector>

using namespace clang;
using namespace clang::tooling;

static llvm::cl::OptionCategory RelicCategory("relic-cpp-extractor options");

// `ProjectRoot` limits the declaration search to the project directory.
// The Rust CLI requires `--project-root`. If a caller runs the extractor
// directly with an empty `ProjectRoot`, `in_project` accepts all paths.
// Define `ProjectRoot` with the other command-line options. Keep external
// linkage because `in_project` in `util.h` reads `ProjectRoot` through an
// `extern` declaration.
llvm::cl::opt<std::string> ProjectRoot("project-root", llvm::cl::desc("only extract declarations under this directory"),
                                       llvm::cl::value_desc("dir"), llvm::cl::cat(RelicCategory));

static llvm::cl::opt<bool> AllowPartial("allow-partial", llvm::cl::desc("keep facts from failed compilations"),
                                        llvm::cl::cat(RelicCategory));

// After all commands finish, return `CompilationErrors` if any compilation
// failed. The Rust CLI still saves the database. By default, the extractor
// discards source facts from failed commands. With `--allow-partial`, the
// extractor keeps those facts. The CLI stops without saving the database
// if the extractor returns any other error code.
static constexpr int CompilationErrors = 3;

// Measure elapsed time and CPU time at each change of phase. Use a steady
// clock for elapsed time so a change to the system clock cannot affect
// the duration. Adjacent phases share a boundary to avoid counting time twice.
struct CommandClock {
  using Micros = std::chrono::microseconds;
  static Micros process_time() {
    timespec t{};
    clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &t);
    return std::chrono::duration_cast<Micros>(std::chrono::seconds(t.tv_sec) + std::chrono::nanoseconds(t.tv_nsec));
  }
  Micros cpu = process_time();
  Micros elapsed = std::chrono::duration_cast<Micros>(std::chrono::steady_clock::now().time_since_epoch());
};

class FactConsumer : public ASTConsumer {
public:
  FactConsumer(ASTContext &ctx, FactWriter &writer, PPTracer &tracer)
      : visitor(ctx, writer, tracer), tracer(tracer), writer(writer) {}
  void HandleTranslationUnit(ASTContext &ctx) override {
    CommandClock start;
    // Clang can delay a callback for a macro inside an argument.
    // Finish all macro expansions before the visitor looks up their tokens.
    tracer.finish_expansions();
    tracer.index_macro_tokens();
    visitor.extract(ctx.getTranslationUnitDecl());
    CommandClock end;
    writer.ast_cpu += end.cpu - start.cpu;
    writer.ast_elapsed += end.elapsed - start.elapsed;
  }

private:
  FactVisitor visitor;
  PPTracer &tracer;
  FactWriter &writer;
};

class FactAction : public ASTFrontendAction {
public:
  explicit FactAction(FactWriter &writer) : writer(writer) {}
  void ExecuteAction() override {
    record_header_loads(getCompilerInstance(), writer);
    ASTFrontendAction::ExecuteAction();
  }

  std::unique_ptr<ASTConsumer> CreateASTConsumer(CompilerInstance &ci, StringRef file) override {
    auto tracer = std::make_unique<PPTracer>(writer, ci.getSourceManager(), ci.getLangOpts(), ci.getPreprocessor());
    auto consumer = std::make_unique<FactConsumer>(ci.getASTContext(), writer, *tracer);
    ci.getPreprocessor().addPPCallbacks(std::move(tracer));
    return consumer;
  }

private:
  FactWriter &writer;
};

// Record diagnostics from the Clang driver and the compiler frontend.
// A command can fail in the driver before the frontend starts.
// `TextDiagnosticPrinter` also writes each diagnostic to `stderr` and
// counts the errors for `ClangTool`.
class CompilationDiagnostics : public TextDiagnosticPrinter {
  FactWriter &writer;

public:
  CompilationDiagnostics(FactWriter &writer, DiagnosticOptions &options)
      : TextDiagnosticPrinter(llvm::errs(), options), writer(writer) {}

  void HandleDiagnostic(DiagnosticsEngine::Level level, const Diagnostic &info) override {
    TextDiagnosticPrinter::HandleDiagnostic(level, info);
    const char *severity;
    switch (level) {
    case DiagnosticsEngine::Ignored:
      return;
    case DiagnosticsEngine::Note:
      severity = "note";
      break;
    case DiagnosticsEngine::Remark:
      severity = "remark";
      break;
    case DiagnosticsEngine::Warning:
      severity = "warning";
      break;
    case DiagnosticsEngine::Error:
      severity = "error";
      break;
    case DiagnosticsEngine::Fatal:
      severity = "fatal";
      break;
    }

    llvm::SmallString<256> message;
    info.FormatDiagnostic(message);
    // Save the absolute path while Clang still has a `SourceManager`.
    // The working directory can change before Relic decides which facts
    // to keep. By then, Clang has destroyed the `SourceManager`.
    if (info.hasSourceManager() && info.getLocation().isValid()) {
      auto &sm = info.getSourceManager();
      // Keep the location of the token that caused the diagnostic. For
      // example, if `ID(x)` expands to `x`, an error in `ID(missing)` concerns
      // `missing`. `getFileLoc` points to `missing`. `getExpansionLoc` would point
      // to `ID`. For a token from the macro body, `getFileLoc` points to the
      // invocation.
      auto loc = sm.getFileLoc(info.getLocation());
      auto pos = sm.getPresumedLoc(loc);
      // Some diagnostics have no file on disk. For example, `-DX=1 -DX=2`
      // can produce a warning and a note at `<command line>`. Keep both
      // messages without creating a file for `<command line>`.
      if (pos.isValid() && !sm.isInPredefinedFile(loc) && StringRef(pos.getFilename()) != "<scratch space>" &&
          *pos.getFilename()) {
        llvm::SmallString<256> path(pos.getFilename());
        sm.getFileManager().makeAbsolutePath(path);
        writer.diagnostic(severity, flatten_ws(message), std::filesystem::path(std::string(path)).lexically_normal(),
                          pos.getLine(), pos.getColumn());
        return;
      }
    }
    writer.diagnostic(severity, flatten_ws(message));
  }
};

// Create a `FactAction` for each source file. All actions use the same
// `FactWriter` so that a shared declaration can keep the same ID.
class FactActionFactory : public FrontendActionFactory {
public:
  explicit FactActionFactory(FactWriter &writer) : writer(writer) {}
  std::unique_ptr<FrontendAction> create() override { return std::make_unique<FactAction>(writer); }

  // Give the frontend a separate error count. The Clang driver can
  // report an unsupported option and still start the frontend. Clang
  // uses the frontend error count to determine whether the action failed.
  bool runInvocation(std::shared_ptr<CompilerInvocation> invocation, FileManager *files,
                     std::shared_ptr<PCHContainerOperations> pch, DiagnosticConsumer *) override {
    const auto &opts = invocation->getFrontendOpts();
    // The driver can override the file extension. For example, `-x c++`
    // selects C++ for `unit.c`. Read the input after the driver has
    // selected the language and before parsing can fail.
    if (opts.Inputs.size() == 1)
      language = opts.Inputs.front().getKind().getLanguage();

    // Check both ways to request a precompiled header (PCH). Clang can
    // build a PCH by default for a header. For a source file, the command
    // can request a PCH with `-Xclang -emit-pch`.
    may_build_header =
        opts.ProgramAction == frontend::GeneratePCH || (opts.Inputs.size() == 1 && opts.Inputs[0].isHeader());
    if (!pch->getReaderOrNull(invocation->getHeaderSearchOpts().ModuleFormat)) {
      writer.diagnostic("error", "unsupported module format: " + invocation->getHeaderSearchOpts().ModuleFormat);
      return false;
    }
    clear_replay_outputs(*invocation);
    CompilationDiagnostics diagnostics(writer, invocation->getDiagnosticOpts());
    return FrontendActionFactory::runInvocation(invocation, files, std::move(pch), &diagnostics);
  }

  bool may_build_header = false;
  Language language = Language::Unknown;

private:
  FactWriter &writer;
};

// Give `ClangTool` one command per run. Relic assigns the compilation ID
// before Clang starts. Diagnostics, preprocessor events and AST nodes
// then share the same ID. A failure before the frontend starts still
// has a compilation ID.
class SingleCommand : public CompilationDatabase {
public:
  explicit SingleCommand(const CompileCommand &command) : command(command) {}
  std::vector<CompileCommand> getCompileCommands(StringRef) const override { return {command}; }

private:
  const CompileCommand &command;
};

// A compilation database can use `env` to select a header directory.
// For example, `env CPATH=debug clang -c unit.c` tells Clang to search
// `debug` for headers. Pass the compiler arguments to Clang without
// running the wrapper. Apply each setting to one command only.
class CommandEnvironment {
public:
  explicit CommandEnvironment(const CompileCommand &command)
      : directory(command.Directory), source((directory / command.Filename).lexically_normal()) {}

  // Read header paths and the time for predefined macros. Ignore
  // other settings and omit their values from both argument lists.
  bool read(CommandLineArguments &args) {
    if (args.empty())
      return true;
    while (prefix < args.size()) {
      if (assignment(args[prefix]))
        return false;
      auto name = std::filesystem::path(args[prefix]).filename();
      if (name == "env") {
        if (!read_settings(args))
          return false;
      } else if (name == "ccache" || name == "sccache" || name == "distcc") {
        // A wrapper can act as the driver. In `distcc -c unit.c`, keep
        // `distcc` so that Clang receives a program name. In
        // `env CPATH=debug ccache clang -c unit.c`, skip `ccache`
        // because the next word names the compiler.
        if (prefix + 1 == args.size())
          return false;
        StringRef next(args[prefix + 1]);
        if (next.starts_with("-") || next.starts_with("@") || input_file(next))
          return !nested_command(args);
        ++prefix;
      } else {
        return !args[prefix].empty() && (!prefix || args[prefix].front() != '-') && !nested_command(args);
      }
    }
    return false;
  }

private:
  // Check for a variable assignment before reading a program name.
  // For example, `DIR=/bin/env` sets `DIR`. It does not start `env`.
  static bool assignment(StringRef word) {
    auto [name, value] = word.split('=');
    return name.size() < word.size() && !name.contains('/');
  }

  // An input path can contain `=`. For example, `mode=debug.o`
  // can be an object file beside the source. Check the path in the
  // build directory. Always check for a nested `env` separately.
  bool input_file(StringRef word) const {
    auto input = directory / word.str();
    if (input.lexically_normal() == source)
      return true;
    std::error_code error;
    return assignment(word) && std::filesystem::is_regular_file(input, error);
  }

  // Reject a launcher that leaves environment settings in the compiler
  // inputs. For example, with `icecc env X=value clang -c unit.c`, Clang
  // can print `X=value` in a diagnostic. Check before writing any facts.
  // Use the driver options to distinguish inputs from option values.
  // In `clang -I env -D X=value -c unit.c`, both values are valid.
  bool nested_command(const CommandLineArguments &args) const {
    std::vector<const char *> flags;
    for (size_t i = prefix + 1; i < args.size(); ++i)
      flags.push_back(args[i].c_str());
    bool cl = driver::IsClangCL(driver::getDriverMode(args[prefix], flags));
    auto visibility = llvm::opt::Visibility(cl ? options::CLOption : options::ClangOption);
    unsigned index, count;
    auto parsed = getDriverOptTable().ParseArgs(flags, index, count, visibility);
    for (const auto *arg : parsed) {
      if (!arg->getOption().matches(options::OPT_INPUT) && !arg->getOption().matches(options::OPT__DASH_DASH))
        continue;
      for (StringRef word : arg->getValues()) {
        // The original command can contain `@mode=debug.rsp`. Clang
        // expands that file in the other argument list. Check the
        // expanded arguments separately from the response file name.
        if (word.starts_with("@") || input_file(word))
          continue;
        if (assignment(word) || std::filesystem::path(word.str()).filename() == "env")
          return true;
      }
    }
    return false;
  }

  // Read one group of settings. A second `env` can replace a setting
  // from the first group. Apply the groups in command order.
  bool read_settings(CommandLineArguments &args) {
    size_t i = prefix + 1;
    for (; i < args.size(); ++i) {
      StringRef arg(args[i]);
      if (arg == "--") {
        ++i;
        break;
      }
      if (arg == "-i" || arg == "--ignore-environment" || arg == "-") {
        for (auto &setting : settings)
          setting.set(std::nullopt);
      } else if (arg == "-u" || arg == "--unset") {
        if (++i == args.size() || args[i].empty() || StringRef(args[i]).contains('='))
          return false;
        assign(args[i], std::nullopt);
      } else if (arg.consume_front("--unset=") || arg.consume_front("-u")) {
        if (arg.empty() || arg.contains('='))
          return false;
        assign(arg, std::nullopt);
      } else if (arg.starts_with("-")) {
        return false;
      } else {
        break;
      }
    }
    for (; i < args.size(); ++i) {
      StringRef arg(args[i]);
      if (!arg.contains('='))
        break;
      auto [name, value] = arg.split('=');
      if (!assign(name, value.str()))
        args[i] = name.str() + "=<omitted>";
    }
    prefix = i;
    return i < args.size() && !args[i].empty();
  }

public:
  // The driver reads these variables when it prepares a command.
  // Run one command at a time. Restore inherited settings after a
  // failed command too, so the next file uses its own search path.
  bool prepare(CommandLineArguments &args) {
    if (!prefix)
      return true;
    args.erase(args.begin(), args.begin() + prefix);
    auto compiler = args.front();
    addTargetAndModeForProgramName(args, compiler);
    for (auto &setting : settings) {
      if (!setting.changed)
        continue;
      if (auto *old = std::getenv(setting.name))
        setting.saved = old;
      if (!setting.apply(setting.value))
        return false;
      setting.restore = true;
    }
    return true;
  }

  ~CommandEnvironment() {
    for (auto &setting : settings)
      if (setting.restore && !setting.apply(setting.saved))
        llvm::report_fatal_error("cannot restore compiler environment");
  }

private:
  struct Setting {
    const char *name;
    bool changed = false;
    bool restore = false;
    std::optional<std::string> value, saved;

    void set(std::optional<std::string> setting) {
      changed = true;
      value = std::move(setting);
    }
    // An empty value and an absent variable have different meanings
    // for the compiler. Preserve that distinction during restoration.
    bool apply(const std::optional<std::string> &setting) const {
      return (setting ? ::setenv(name, setting->c_str(), 1) : ::unsetenv(name)) == 0;
    }
  };
  // `SOURCE_DATE_EPOCH` fixes the time for `__DATE__` and `__TIME__`.
  // For example, `SOURCE_DATE_EPOCH=0` gives `"Jan  1 1970"`.
  // Never let a command change how Relic finds programs.
  Setting settings[11] = {{"CPATH"},
                          {"C_INCLUDE_PATH"},
                          {"CPLUS_INCLUDE_PATH"},
                          {"OBJC_INCLUDE_PATH"},
                          {"OBJCPLUS_INCLUDE_PATH"},
                          {"INCLUDE"},
                          {"EXTERNAL_INCLUDE"},
                          {"SDKROOT"},
                          {"VCToolsInstallDir"},
                          {"VCINSTALLDIR"},
                          {"SOURCE_DATE_EPOCH"}};
  std::filesystem::path directory, source;
  size_t prefix = 0;

  // Keep the last value for each supported variable. A name outside
  // this list tells the caller to omit the value from the facts.
  bool assign(StringRef name, std::optional<std::string> value) {
    for (auto &setting : settings)
      if (name == setting.name) {
        setting.set(std::move(value));
        return true;
      }
    return false;
  }
};

int main(int argc, const char **argv) {
  // Keep the arguments that the build recorded in `compile_commands.json`.
  // Clang expands response files such as `@flags.rsp`. Read the original
  // JSON to preserve the file name as well as the expanded options.
  // Stop at `--` because the compiler options can also include `-p`.
  std::filesystem::path build_dir;
  int separator = argc;
  for (int i = 1; i < argc; ++i) {
    StringRef arg(argv[i]);
    if (arg == "--") {
      separator = i;
      break;
    }
    if ((arg == "-p" || arg == "--p") && i + 1 < argc)
      build_dir = argv[++i];
    else if (arg.consume_front("-p=") || arg.consume_front("--p="))
      build_dir = arg.str();
  }
  std::unique_ptr<JSONCompilationDatabase> original;
  CommandLineArguments direct;
  llvm::BumpPtrAllocator storage;
  llvm::SmallVector<const char *, 32> expanded;
  if (separator < argc) {
    direct.assign(argv + separator + 1, argv + argc);
    // Expand response files in the compiler options after `--`.
    // Otherwise, `FixedCompilationDatabase` removes `@flags.rsp` because
    // the file name looks like a source input.
    expanded.append(argv + separator + 1, argv + argc);
    llvm::cl::ExpansionContext rsp(storage, llvm::cl::TokenizeGNUCommandLine);
    // The Rust CLI runs the extractor in the output directory.
    // Resolve `--clang @flags.rsp` relative to the directory where the
    // user started Relic. `RELIC_RESPONSE_DIR` supplies that directory.
    auto cwd = std::getenv("RELIC_RESPONSE_DIR");
    if (cwd)
      rsp.setCurrentDir(cwd);
    if (auto error = rsp.expandResponseFiles(expanded)) {
      llvm::errs() << error;
      return 1;
    }
    for (StringRef arg : expanded) {
      if (arg.starts_with("@")) {
        llvm::errs() << "relic: cannot read response file " << arg.drop_front() << "\n";
        return 1;
      }
    }
    expanded.insert(expanded.begin(), argv, argv + separator + 1);
    argc = expanded.size();
    expanded.push_back(nullptr);
    argv = expanded.data();
  }
  auto parser = CommonOptionsParser::create(argc, argv, RelicCategory);
  if (!parser) {
    llvm::errs() << parser.takeError();
    return 1;
  }

  if (expanded.empty()) {
    // Find `compile_commands.json` in the same order as Clang. Start at
    // `-p` or the directory of the first source file. Search the parent
    // directories too. A build can keep the database above the source.
    if (build_dir.empty())
      build_dir = std::filesystem::path(parser->getSourcePathList().front()).parent_path();
    if (build_dir.empty())
      build_dir = ".";
    build_dir = std::filesystem::absolute(build_dir);
    for (;;) {
      std::string error;
      original = JSONCompilationDatabase::loadFromFile((build_dir / "compile_commands.json").string(), error,
                                                       JSONCommandLineSyntax::AutoDetect);
      std::error_code ec;
      if (original || std::filesystem::is_regular_file(build_dir / "compile_flags.txt", ec) ||
          build_dir == build_dir.parent_path())
        break;
      build_dir = build_dir.parent_path();
    }
  }

  // Make `ProjectRoot` absolute before Clang enters the build directory.
  // The visitor and the folder records must use the same project path.
  if (!ProjectRoot.empty())
    ProjectRoot = std::filesystem::absolute(ProjectRoot.getValue()).lexically_normal().string();

  // Write facts in the directory where the extractor started. Use an
  // absolute path because `ClangTool` can change directories for each command.
  FactWriter writer(std::filesystem::absolute("facts").string(), ProjectRoot.getValue());
  // Identify the extractor executable by its contents. Two builds can
  // use the same schema. The file hash also works without Git metadata.
  std::string digest;
  auto path = llvm::sys::fs::getMainExecutable(argv[0], &RelicCategory);
  if (auto binary = llvm::MemoryBuffer::getFile(path, false, false)) {
    llvm::SHA256 hash;
    hash.update((*binary)->getBuffer());
    digest = llvm::toHex(hash.final(), true);
  }
  writer.row(Rel::extractor_builds, "relic-cpp-extractor", digest, getClangFullVersion());

  auto pch = std::make_shared<PCHContainerOperations>();
  // With `-gmodules`, Clang stores the precompiled header in an object
  // file. Register the reader for the object file format.
  pch->registerReader(std::make_unique<ObjectFilePCHContainerReader>());
  // Clang can build an imported module when the module cache is empty.
  // Register the writer and its target support before the first import.
  llvm::InitializeAllTargetInfos();
  llvm::InitializeAllTargets();
  llvm::InitializeAllTargetMCs();
  llvm::InitializeAllAsmPrinters();
  pch->registerWriter(std::make_unique<ObjectFilePCHContainerWriter>());

  int rc = 0;
  std::set<std::string> sources;
  for (const auto &source : parser->getSourcePathList()) {
    std::string path = std::filesystem::path(getAbsolutePath(source)).lexically_normal().string();
    if (!sources.insert(path).second)
      continue;
    auto commands = parser->getCompilations().getCompileCommands(path);
    if (commands.empty()) {
      llvm::errs() << "relic: no compile command for " << path << "\n";
      rc = CompilationErrors;
      continue;
    }
    std::vector<CompileCommand> entries;
    if (original)
      entries = original->getCompileCommands(path);
    std::set<std::tuple<std::string, CommandLineArguments, CommandLineArguments>> seen;
    for (size_t i = 0; i < commands.size(); ++i) {
      const auto &command = commands[i];
      CommandLineArguments written;
      if (entries.size() == commands.size() && entries[i].Directory == command.Directory &&
          entries[i].Filename == command.Filename && command.Heuristic.empty())
        written = entries[i].CommandLine;
      else if (!expanded.empty() && !command.CommandLine.empty()) {
        written.push_back(command.CommandLine.front());
        written.insert(written.end(), direct.begin(), direct.end());
        written.push_back(path);
      }
      auto directory = command.Directory.empty() ? std::filesystem::path{}
                                                 : std::filesystem::absolute(command.Directory).lexically_normal();
      if (directory.filename().empty() && directory.has_relative_path())
        directory = directory.parent_path();
      if (!seen.emplace(directory.string(), command.CommandLine, written).second)
        continue;
      CommandClock start;
      auto replay = command;
      CommandEnvironment env(command);
      bool valid = env.read(replay.CommandLine) && CommandEnvironment(command).read(written);
      if (!valid) {
        // An unsupported wrapper option can change the meaning of the
        // remaining words. Do not copy possible settings into the database.
        replay.CommandLine.clear();
        written.clear();
      }
      writer.begin_compilation(path, directory.string(), replay.CommandLine, written);
      // `ClangTool` stops the process if the build directory is inaccessible.
      // Check the original path first. A symbolic link can change the
      // meaning of a parent directory in the path.
      bool success = false;
      FactActionFactory factory(writer);
      std::error_code error;
      if (!std::filesystem::is_directory(command.Directory, error) || ::access(command.Directory.c_str(), X_OK) != 0) {
        writer.diagnostic("error", "cannot enter working directory");
        llvm::errs() << "relic: cannot enter working directory '" << command.Directory << "' for " << path << "\n";
      } else if (!valid || !env.prepare(replay.CommandLine)) {
        writer.diagnostic("error", "cannot replay the compiler environment");
        llvm::errs() << "relic: cannot replay the compiler environment for " << path << "\n";
      } else {
        bool creates_pch = prepare_replay(replay);
        auto syntax = replay;
        // With `/Yc`, Clang plans two frontend jobs for one source file.
        // Use `/Y-` for the syntax check so Clang reads the included files.
        // Use the original job to identify the PCH output.
        if (creates_pch)
          syntax.CommandLine.insert(syntax.CommandLine.begin() + 1, "/Y-");
        SingleCommand db(syntax);
        std::vector<const char *> argv;
        for (const auto &arg : replay.CommandLine)
          argv.push_back(arg.c_str());
        auto options = CreateAndPopulateDiagOpts(argv);
        CompilationDiagnostics diagnostics(writer, *options);
        ClangTool tool(db, {path}, pch);
        tool.setDiagnosticConsumer(&diagnostics);
        success = tool.run(&factory) == 0;
        // Clang can infer the `c-header` language for any `.h` file. Use only a
        // recorded build command to associate a PCH output with a source file.
        if (success && (creates_pch || factory.may_build_header) && original && command.Heuristic.empty())
          record_header_output(replay, path, pch, writer);
      }
      CommandClock parsed;
      writer.end_compilation(success, AllowPartial);
      // Keep the language with the command even when Relic discards
      // the AST. A driver error can prevent language selection.
      if (factory.language != Language::Unknown)
        writer.row(Rel::compilation_languages, writer.compilation_id(), languageToString(factory.language).str());
      CommandClock end;

      // `ClangTool` runs the AST visitor during the frontend phase. Subtract
      // the visitor time from the frontend measurement. The three durations
      // must add up to the command duration, even if the command fails.
      auto record = [&](const char *phase, CommandClock::Micros cpu, CommandClock::Micros elapsed) {
        // Store fractional seconds. A sum of microseconds exceeds the
        // 32-bit signed integer limit in Soufflé after about 36 minutes.
        writer.row(Rel::compilation_timings, writer.compilation_id(), phase, cpu.count() / 1e6, elapsed.count() / 1e6);
      };
      record("frontend", parsed.cpu - start.cpu - writer.ast_cpu, parsed.elapsed - start.elapsed - writer.ast_elapsed);
      record("ast", writer.ast_cpu, writer.ast_elapsed);
      record("finish", end.cpu - parsed.cpu, end.elapsed - parsed.elapsed);
      if (!success)
        rc = CompilationErrors;
    }
  }
  if (!writer.finish())
    return 1;
  return rc;
}
