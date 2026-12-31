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
//
// Both commands write to `facts/` under the directory where the extractor
// started. A change to the compiler's working directory does not move the files.

#include "fact_cache.h"
#include "fact_visitor.h"
#include "incremental_inputs.h"
#include "pp_tracer.h"
#include "precompiled_headers.h"

#include "clang/AST/ASTConsumer.h"
#include "clang/Basic/LangStandard.h"
#include "clang/Basic/Version.h"
#include "clang/Driver/Action.h"
#include "clang/Driver/Phases.h"
#include "clang/Driver/Types.h"
#include "clang/Frontend/CompilerInstance.h"
#include "clang/Frontend/CompilerInvocation.h"
#include "clang/Frontend/FrontendAction.h"
#include "clang/Frontend/TextDiagnosticPrinter.h"
#include "clang/Lex/Preprocessor.h"
#include "clang/Options/OptionUtils.h"
#include "clang/Tooling/CommonOptionsParser.h"
#include "clang/Tooling/JSONCompilationDatabase.h"
#include "clang/Tooling/Tooling.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/Support/CommandLine.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/HashBuilder.h"
#include "llvm/Support/JSON.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/Path.h"
#include "llvm/Support/SHA256.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/TargetParser/Host.h"
#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <filesystem>
#include <map>
#include <memory>
#include <optional>
#include <set>
#include <tuple>
#include <unistd.h>
#include <unordered_map>
#include <vector>

using namespace clang;
using namespace clang::tooling;

static llvm::cl::OptionCategory RelicCategory("relic-cpp-extractor options");

// `ProjectRoot` limits which declarations and preprocessor events Relic records.
// The Rust CLI requires `--project-root`. If a caller runs the extractor
// directly with an empty `ProjectRoot`, `in_project` accepts all paths.
// Define `ProjectRoot` with the other command-line options. Keep external
// linkage because `in_project` in `util.h` reads `ProjectRoot` through an
// `extern` declaration.
llvm::cl::opt<std::string> ProjectRoot("project-root", llvm::cl::desc("only extract declarations under this directory"),
                                       llvm::cl::value_desc("dir"), llvm::cl::cat(RelicCategory));

static llvm::cl::opt<bool> AllowPartial("allow-partial", llvm::cl::desc("keep facts from failed compilations"),
                                        llvm::cl::cat(RelicCategory));

// The Rust driver gives the extractor a new directory for the facts and
// cache. Keep the working directory stable for direct compiler commands.
static llvm::cl::opt<std::string> FactsDir("facts-dir", llvm::cl::init("facts"), llvm::cl::Hidden,
                                           llvm::cl::cat(RelicCategory));
static llvm::cl::opt<std::string> ReadCache("read-cache", llvm::cl::Hidden, llvm::cl::cat(RelicCategory));
static llvm::cl::opt<std::string> WriteCache("write-cache", llvm::cl::Hidden, llvm::cl::cat(RelicCategory));

// Return `CompilationErrors` after processing all sources if a command
// fails or a source has no command. A source without a command has no
// compilation record. The Rust CLI still saves the database. For any
// other error code, the CLI stops without saving the database.
// By default, a failed command loses its AST and preprocessor events.
// With `--allow-partial`, the extractor keeps those rows too. In either
// case, Relic keeps the command, diagnostics, recorded directives,
// timings and precompiled header records. If Clang selected a language,
// the command also retains its `compilation_languages` row.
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
  FactAction(FactWriter &writer, IncrementalInputs *inputs) : writer(writer), inputs(inputs) {}
  void ExecuteAction() override {
    record_header_loads(getCompilerInstance(), writer);
    ASTFrontendAction::ExecuteAction();
  }

  std::unique_ptr<ASTConsumer> CreateASTConsumer(CompilerInstance &ci, StringRef file) override {
    if (inputs)
      inputs->observe(ci);
    auto tracer = std::make_unique<PPTracer>(writer, ci.getSourceManager(), ci.getLangOpts(), ci.getPreprocessor());
    auto consumer = std::make_unique<FactConsumer>(ci.getASTContext(), writer, *tracer);
    ci.getPreprocessor().addPPCallbacks(std::move(tracer));
    return consumer;
  }

private:
  FactWriter &writer;
  IncrementalInputs *inputs;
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
      // example, with `#define ID(x) x`, an error in `ID(missing)` concerns
      // `missing`. `getFileLoc` points to `missing`. `getExpansionLoc` would point
      // to `ID`. For a token from the macro body, `getFileLoc` points to the
      // invocation.
      auto loc = sm.getFileLoc(info.getLocation());
      auto pos = sm.getPresumedLoc(loc);
      // Some diagnostics have no file on disk. For example, `-DX=1 -DX=2`
      // can produce a warning and a note at `<command line>`. Keep both
      // messages without creating a file for `<command line>`. Use `0`
      // for the file ID, line and column in `diagnostics`.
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
  FactActionFactory(FactWriter &writer, IncrementalInputs *inputs) : writer(writer), inputs(inputs) {}
  std::unique_ptr<FrontendAction> create() override { return std::make_unique<FactAction>(writer, inputs); }

  // Give the frontend a separate error count. The Clang driver can
  // report an unsupported option and still start the frontend. A shared
  // count could make the frontend action fail because of a driver error.
  // Use the result of `ClangTool::run` for `succeeded` in `compilations`.
  // A diagnostic alone does not determine the command result.
  bool runInvocation(std::shared_ptr<CompilerInvocation> invocation, FileManager *files,
                     std::shared_ptr<PCHContainerOperations> pch, DiagnosticConsumer *) override {
    const auto &opts = invocation->getFrontendOpts();
    // The driver can override the file extension. For example, `-x c++`
    // selects C++ for `unit.c`. Read the input after the driver has
    // selected the language and before parsing can fail.
    if (opts.Inputs.size() == 1)
      language = opts.Inputs.front().getKind().getLanguage();

    // Identify a precompiled header (PCH) build before the syntax check
    // replaces the output action. Clang can build a PCH by default for a
    // header. A source command can request one with `-Xclang -emit-pch`.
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
  IncrementalInputs *inputs;
};

// Give `ClangTool` one command per run so each diagnostic refers to
// the correct compilation. Relic assigns the compilation ID before Clang
// starts, even if the driver fails. Preprocessor events and AST nodes
// have their own IDs. The compilation ID links them to the command.
class SingleCommand : public CompilationDatabase {
public:
  explicit SingleCommand(const CompileCommand &command) : command(command) {}
  std::vector<CompileCommand> getCompileCommands(StringRef) const override { return {command}; }

private:
  const CompileCommand &command;
};

// Check for a parent directory before simplifying an output path.
// In `link/../a.o`, the target of `link` determines where to find `a.o`.
static bool has_parent_component(const std::filesystem::path &path) {
  return std::find(path.begin(), path.end(), "..") != path.end();
}

// Check whether the command can leave the previous output in place.
// For example, with `-M -MF deps.d -o unit.o`, Clang writes only
// `deps.d` and GCC can truncate `unit.o`. Neither result identifies a
// new object. With `-MD` or `-MMD`, the compiler can still write it.
static bool unreliable_output(const llvm::opt::InputArgList &parsed, StringRef mode) {
  if (parsed.hasArg(options::OPT_M, options::OPT_MM) && parsed.hasArg(options::OPT_MF))
    return true;
  // A syntax check leaves the previous file in place. Clang also accepts
  // the frontend option in `-Xclang=-fsyntax-only` and `-Xclang -fsyntax-only`.
  if (llvm::any_of(parsed.filtered(options::OPT_Xclang, options::OPT__SLASH_clang),
                   [](const auto *arg) { return StringRef(arg->getValue()) == "-fsyntax-only"; }))
    return true;
  // The driver can select preprocessing from `clang-cpp` or
  // `--driver-mode=cpp` before it parses the action options.
  if (mode == "cpp" || !parsed.hasArg(options::OPT_fsyntax_only))
    return false;

  // Ask the driver which phase runs last. For example, `-E`, `-M`
  // and `-MM` stop at preprocessing, so `-E -fsyntax-only -o unit.i`
  // still writes `unit.i`. Inspect the options without running a job.
  llvm::opt::DerivedArgList options(parsed);
  for (auto *arg : parsed)
    options.append(arg);
  DiagnosticOptions diagnostics;
  auto engine =
      CompilerInstance::createDiagnostics(*llvm::vfs::getRealFileSystem(), diagnostics, new IgnoringDiagConsumer);
  driver::Driver compiler("clang", llvm::sys::getDefaultTargetTriple(), *engine);
  return compiler.getFinalPhase(options) == driver::phases::Compile;
}

// Find the output operand without treating inputs or include paths
// such as `-I ../include` as part of the output name.
static const llvm::opt::Arg *output_option(const llvm::opt::ArgList &parsed) {
  return parsed.getLastArg(options::OPT_o, options::OPT__SLASH_Fo, options::OPT__SLASH_Fe, options::OPT__SLASH_o);
}

// A compilation database can use `env` to select a header directory.
// For example, `env CPATH=debug clang -c unit.c` tells Clang to search
// `debug` for headers. Pass the compiler arguments to Clang without
// running the wrapper. Apply each setting to one command only.
class CommandEnvironment {
public:
  explicit CommandEnvironment(const CompileCommand &command)
      : directory(command.Directory), source((directory / command.Filename).lexically_normal()) {}

  // Read the header paths and the time for predefined macros. The caller
  // checks the expanded arguments and the original arguments separately.
  // For unsupported settings, omit the value from both lists and do
  // not apply the assignment to Clang. For example, `env EXTRA=x clang`
  // records `EXTRA=<omitted>`. A result of `false` tells the caller to
  // reject the command. For a new Bear trace, also identify the
  // output from the same driver options.
  bool read(CommandLineArguments &args, std::string *output = nullptr) {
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
          break;
        ++prefix;
      } else {
        if (args[prefix].empty() || (prefix && args[prefix].front() == '-'))
          return false;
        break;
      }
    }
    std::vector<const char *> flags;
    for (size_t i = prefix + 1; i < args.size(); ++i)
      flags.push_back(args[i].c_str());
    auto mode = driver::getDriverMode(args[prefix], flags);
    bool cl = driver::IsClangCL(mode);
    auto visibility = llvm::opt::Visibility(cl ? options::CLOption : options::ClangOption);
    unsigned index, missing;
    auto parsed = getDriverOptTable().ParseArgs(flags, index, missing, visibility);
    if (nested_command(parsed))
      return false;
    if (output) {
      if (unreliable_output(parsed, mode)) {
        output->clear();
        return true;
      }
      // Bear can remove `..` after a symbolic link. Recover the original
      // path from `-o` even for GCC options that Clang rejects.
      // `trace_output` checks both possible names against Bear's output.
      // Ask Clang to expand a directory option such as `/Foobjs/`.
      auto *out = output_option(parsed);
      if (!output->empty() && out && has_parent_component(directory / out->getValue())) {
        if (out->getOption().matches(options::OPT_o))
          *output = out->getValue();
        else
          output->clear();
      }
      if (output->empty() && !missing && llvm::none_of(args, [](StringRef arg) { return arg.starts_with("@"); }))
        *output = build_output(args, parsed, cl);
    }
    return true;
  }

private:
  // Check for a variable assignment before reading a program name.
  // For example, `DIR=/bin/env` sets `DIR`. The word does not start
  // `env`. A slash before `=` identifies a path. Without `env`, `read`
  // rejects a leading assignment such as `CPATH=debug clang -c unit.c`.
  static bool assignment(StringRef word) {
    auto [name, value] = word.split('=');
    return name.size() < word.size() && !name.contains('/');
  }

  // Distinguish a path that contains `=` from an environment setting.
  // For example, accept `mode=debug.o` if the object file exists in
  // the build directory. Otherwise, `nested_command` flags the ambiguous
  // input unless the word names the source file. An ordinary file such
  // as `other.o` fails this check unless it names the source file.
  // The caller also checks separately for a nested `env`.
  bool input_file(StringRef word) const {
    auto input = directory / word.str();
    if (input.lexically_normal() == source)
      return true;
    std::error_code error;
    return assignment(word) && std::filesystem::is_regular_file(input, error);
  }

  // Detect a launcher that leaves environment settings in the compiler
  // inputs. In `icecc env X=value clang -c unit.c`, a diagnostic could
  // expose the value of `X`. Return `true` so `read` rejects the command
  // before Relic writes its arguments.
  // Use the driver options to distinguish inputs from option values.
  // In `clang -I env -D X=value -c unit.c`, both values are valid.
  bool nested_command(const llvm::opt::ArgList &parsed) const {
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

  // Read one group of settings for `env`. Apply the groups in command
  // order. In `env CPATH=a env CPATH=b clang -c unit.c`, the second `env`
  // sets `CPATH` to `b`. Return `false` for an unsupported option or a
  // missing program name so the caller can reject the command.
  // The option `env -i` clears only the variables listed in `settings`.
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

  // Ask Clang to plan an omitted or ambiguous output. For example,
  // `clang -c -emit-ast a.c` writes `a.ast`, and `clang-cl /c a.c /Foobjs/`
  // writes `objs/a.obj`. A directory or an assumed `a.o` could make the
  // driver replace the wrong command in the saved build.
  std::string build_output(const CommandLineArguments &args, const llvm::opt::ArgList &parsed, bool cl) const {
    // Check parsed options because `-I -o` names a directory called `-o`.
    // Some Objective-C options, such as `-objc-isystem`, belong to the
    // frontend. The driver can read them as joined `-o` values.
    auto *out = parsed.getLastArg(options::OPT_o);
    if (out && StringRef(parsed.getArgString(out->getIndex())).starts_with("-objc"))
      return {};

    llvm::IntrusiveRefCntPtr<llvm::vfs::FileSystem> fs(llvm::vfs::createPhysicalFileSystem());
    if (fs->setCurrentWorkingDirectory(directory.string()))
      return {};
    CommandLineArguments command(args.begin() + prefix + 1, args.end());
    // GCC can accept options such as `-fconserve-stack` that prevent
    // Clang from planning `-S -o -`. For an explicit `-` or a path such
    // as `./-`, omit unknown options from the plan only. The final job
    // must still identify the source and output. For example, a syntax
    // check has no output even with `-o -`.
    if (!cl && out && std::filesystem::path(out->getValue()).filename() == "-")
      for (const auto *arg : parsed.filtered_reverse(options::OPT_UNKNOWN))
        command.erase(command.begin() + arg->getIndex());
    // Even in a dry run, Clang deletes the old `-MJ` fragment before
    // planning any jobs. Remove explicit requests. Override a request
    // from a configuration file with an empty file name.
    strip_fragments(command, cl);
    command.insert(command.begin(), args[prefix]);
    addTargetAndModeForProgramName(command, args[prefix]);
    std::vector<const char *> flags{command.front().c_str(), "-###", cl ? "/clang:-MJ" : "-MJ", cl ? "/clang:" : ""};
    for (size_t i = 1; i < command.size(); ++i)
      flags.push_back(command[i].c_str());
    DiagnosticOptions options;
    auto diagnostics = CompilerInstance::createDiagnostics(*fs, options, new IgnoringDiagConsumer);
    driver::Driver driver(flags.front(), llvm::sys::getDefaultTargetTriple(), *diagnostics, "clang", fs);
    driver.setCheckInputsExist(false);
    std::unique_ptr<driver::Compilation> plan(driver.BuildCompilation(flags));
    if (!plan || plan->containsError() || diagnostics->hasErrorOccurred() || plan->getActions().size() != 1)
      return {};
    // Match the final action. With `-save-temps`, earlier jobs also
    // write files. GCC and Clang use different default names for a
    // precompiled header, so require a specified output in that case.
    auto *action = plan->getActions().front();
    if (llvm::isa<driver::PrecompileJobAction>(action) && !parsed.hasArg(options::OPT_o))
      return {};
    for (const auto &job : plan->getJobs()) {
      if (&job.getSource() != action || job.getInputInfos().size() != 1 || job.getOutputFilenames().size() != 1)
        continue;
      auto *input = job.getInputInfos().front().getBaseInput();
      if (!input || (directory / input).lexically_normal() != source)
        continue;
      std::string output = job.getOutputFilenames().front();
      if (output != "-")
        return output;
      // The linker writes a file named `-` for `cc -o - a.c`. Bear
      // can record the same command as `cc -c -o - a.c`. An assembler
      // can write an object to standard output with those arguments.
      // If the file exists, neither destination is certain. An explicit
      // `-S -o -` still sends assembly text to standard output.
      if (llvm::isa<driver::LinkJobAction>(action))
        return "./-";
      if (llvm::isa<driver::AssembleJobAction>(action)) {
        std::error_code error;
        if (std::filesystem::symlink_status(directory / "-", error).type() != std::filesystem::file_type::not_found)
          return {};
      }
      return output;
    }
    return {};
  }

public:
  // Remove the wrapper and apply the header paths and time from
  // `settings` before the driver reads the command. Run one command at
  // a time because each setting changes the process environment.
  bool prepare(CommandLineArguments &args) {
    if (!prefix)
      return true;
    args.erase(args.begin(), args.begin() + prefix);
    auto compiler = args.front();
    // The original program name could be `env`. Read the target and
    // driver mode again from the compiler name, such as `aarch64-linux-gnu-clang`.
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

  // Restore the inherited settings even after a failure so the next
  // command uses its own search paths.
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
    // Preserve the difference between an empty and an absent setting.
    // For example, restore `CPATH=` with `setenv` and remove `CPATH` with
    // `unsetenv` if the variable was absent before the command.
    bool apply(const std::optional<std::string> &setting) const {
      return (setting ? ::setenv(name, setting->c_str(), 1) : ::unsetenv(name)) == 0;
    }
  };
  // `SOURCE_DATE_EPOCH` fixes the time for `__DATE__` and `__TIME__`.
  // For example, `SOURCE_DATE_EPOCH=0` gives `"Jan  1 1970"` for `__DATE__`.
  // The SDK and Visual C++ installation paths help the driver find
  // system headers. Exclude `PATH` to keep a command from changing how
  // Relic finds programs.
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
  // this list tells the caller to omit the value from the facts and
  // leave the current process setting unchanged.
  bool assign(StringRef name, std::optional<std::string> value) {
    for (auto &setting : settings)
      if (name == setting.name) {
        setting.set(std::move(value));
        return true;
      }
    return false;
  }
};

// Use the same directory for duplicate checks and `compilations`.
// For example, `/build/.` and `/build` must identify the same command.
static std::filesystem::path command_directory(const CompileCommand &command) {
  if (command.Directory.empty())
    return {};
  auto directory = std::filesystem::absolute(command.Directory).lexically_normal();
  if (directory.filename().empty() && directory.has_relative_path())
    directory = directory.parent_path();
  return directory;
}

// Match the original arguments against `compilation_original_args`
// without printing them. The Rust driver uses the same eight-byte
// length before each argument to preserve spaces and empty arguments.
static std::string arguments_sha256(const CommandLineArguments &written) {
  llvm::HashBuilder<llvm::SHA256, llvm::endianness::little> hash;
  for (const auto &arg : written) {
    hash.add(static_cast<uint64_t>(arg.size()));
    hash.update(arg);
  }
  return llvm::toHex(hash.final(), true);
}

// Resolve the output directory so two paths can identify the same
// file even if the build has already moved it.
static std::filesystem::path physical_output(const std::filesystem::path &file) {
  std::error_code error;
  if (has_parent_component(file)) {
    // The build can remove `tmp` after writing `../tmp/a.o`. Require
    // the path through the last `..` to exist. For `missing/../a.o`,
    // the removed `missing` could have been a symbolic link.
    auto prefix = file.parent_path();
    while (prefix.has_relative_path() && prefix.filename() != "..")
      prefix = prefix.parent_path();
    if (!std::filesystem::is_directory(prefix, error))
      return {};
  }
  auto parent = std::filesystem::weakly_canonical(file.parent_path(), error);
  if (error)
    return {};
  return parent / file.filename();
}

// Check Bear's output even when Relic rejects the wrapper before
// reaching the compiler. Use the expanded arguments to distinguish
// input paths from output options.
// For example, `../a.c` can still produce `debug.o`. But a response file
// can contain `-olink/../a.o` and Bear's `a.o` can name a different file.
// Never report a path from the rejected arguments.
static std::string rejected_output(const CompileCommand &command) {
  if (command.CommandLine.empty() || command.Output.empty() || std::filesystem::path(command.Output).filename() == "-")
    return {};
  std::vector<const char *> expanded;
  for (size_t i = 1; i < command.CommandLine.size(); ++i)
    expanded.push_back(command.CommandLine[i].c_str());
  llvm::ArrayRef<const char *> flags(expanded);
  while (!flags.empty()) {
    unsigned index, missing;
    // A wrapper can leave `clang-cl` among the inputs. Check the driver
    // mode before accepting options such as `/Zs`. With the ordinary
    // driver, `/opt/unit.c` is an input path and cannot select `/o`.
    auto parsed = getDriverOptTable().ParseArgs(flags, index, missing, llvm::opt::Visibility(options::ClangOption));
    auto mode = driver::getDriverMode(command.CommandLine.front(), flags);
    if (mode.empty()) {
      for (const auto *arg : parsed.filtered(options::OPT_INPUT)) {
        StringRef name(arg->getValue());
        // Clang can read the suffix of `unit.cpp` as the program
        // name `cpp`. Skip compiler inputs with known extensions.
        StringRef ext = llvm::sys::path::extension(name);
        if (name.contains('=') ||
            (!ext.empty() && driver::types::lookupTypeForExtension(ext.drop_front()) != driver::types::TY_INVALID))
          continue;
        mode = driver::getDriverMode(name, {});
        if (!mode.empty())
          break;
      }
    }
    if (driver::IsClangCL(mode))
      parsed = getDriverOptTable().ParseArgs(flags, index, missing, llvm::opt::Visibility(options::CLOption));
    if (missing || unreliable_output(parsed, mode))
      return {};
    if (auto *out = output_option(parsed)) {
      auto directory = std::filesystem::path(command.Directory);
      auto file = physical_output(directory / out->getValue());
      if (file.empty() || file != physical_output(directory / command.Output))
        return {};
    }

    // In `env -- clang -fsyntax-only unit.c`, `--` ends the wrapper
    // options. Check the remaining words for compiler options. With
    // `clang -c -o debug.o -- unit.c`, only the source remains and
    // `debug.o` still identifies the output.
    auto *end = parsed.getLastArg(options::OPT__DASH_DASH);
    if (!end)
      break;
    flags = flags.drop_front(end->getIndex() + 1);
    if (flags.size() == 1 && flags.front() == command.Filename)
      break;
  }
  return command.Output;
}

// Identify the output that the next build can replace. For example,
// if `link` points to `other/nested`, Bear can record `link/../a.o` as
// `a.o`. Resolve the parent directory first to keep `other/a.o` distinct
// from `a.o`, even if the build already moved the output file.
static std::string trace_output(const CompileCommand &command, const std::string &planned) {
  if (planned.empty() || planned == "-")
    return planned;
  auto directory = std::filesystem::path(command.Directory);
  auto file = directory / planned;
  auto recorded = directory / command.Output;
  if (command.Output == "-" && file.filename() != "-")
    return {};
  if (has_parent_component(file) || has_parent_component(recorded)) {
    auto resolved = physical_output(file);
    if (command.Output.empty() || command.Output == "-" || recorded.lexically_normal() == file.lexically_normal() ||
        recorded.lexically_normal() == resolved)
      return resolved.string();
    return {};
  }
  if (command.Output.empty() || command.Output == "-")
    return planned;
  if (recorded.lexically_normal() != file.lexically_normal())
    return {};
  return command.Output;
}

// Keep Bear's row order, including repeated sources. The Rust driver
// uses each output to match one new command to a saved object. For
// `--build-outputs`, return only the output name or `null`. For
// `--build-commands`, also identify the arguments and duplicate rows.
// Neither reply includes argument text because it can contain private values.
static int build_commands(StringRef path, bool details) {
  // The driver can print the target, paths or arguments directly, even
  // with an ignored diagnostic. Reserve the original output stream for
  // the JSON reply. This process exits as soon as the reply is complete.
  int fd = dup(STDOUT_FILENO);
  if (fd < 0)
    return 1;
  llvm::raw_fd_ostream reply(fd, true);
  if (!std::freopen("/dev/null", "w", stdout) || !std::freopen("/dev/null", "w", stderr))
    return 1;
  llvm::InitializeAllTargetInfos();
  // Reject malformed JSON before Clang's YAML reader can print a
  // diagnostic with the original command and its environment.
  auto file = llvm::MemoryBuffer::getFile(path);
  if (!file)
    return 1;
  auto data = (*file)->getBuffer();
  if (auto parsed = llvm::json::parse(data); !parsed) {
    llvm::consumeError(parsed.takeError());
    return 1;
  }
  std::string error;
  auto trace = JSONCompilationDatabase::loadFromBuffer(data, error, JSONCommandLineSyntax::AutoDetect);
  if (!trace)
    return 1;
  auto originals = trace->getAllCompileCommands();
  auto expanded = expandResponseFiles(std::move(trace), llvm::vfs::getRealFileSystem());
  auto commands = expanded->getAllCompileCommands();
  if (commands.size() != originals.size())
    return 1;
  using Key = std::tuple<std::filesystem::path, std::filesystem::path, CommandLineArguments, CommandLineArguments>;
  std::map<Key, size_t> seen;
  llvm::json::Array rows;
  for (size_t i = 0; i < commands.size(); ++i) {
    auto &command = commands[i];
    auto &original = originals[i];
    if (original.Directory != command.Directory || original.Filename != command.Filename ||
        original.Output != command.Output)
      return 1;
    auto &written = original.CommandLine;
    std::optional<size_t> duplicate;
    if (details) {
      // Check duplicates before `read` hides private settings. For example,
      // `env EXTRA=a cc` and `env EXTRA=b cc` both record `EXTRA=<omitted>`.
      // Only a repeat of the same command can use the first row's index.
      auto file = std::filesystem::path(command.Directory) / command.Filename;
      auto source = std::filesystem::path(getAbsolutePath(file.string())).lexically_normal();
      auto [first, added] = seen.emplace(Key{source, command_directory(command), command.CommandLine, written}, i);
      if (!added)
        duplicate = first->second;
    }

    // Bear can record `-o -` as `/build/-`. Check the final job because
    // `-o ./-` writes to a real file with the same absolute name.
    // Without a matching output, keep the destination unknown. An
    // unrelated file named `-` could belong to a different source.
    std::string planned = std::filesystem::path(command.Output).filename() == "-" ? "" : command.Output;
    bool valid =
        CommandEnvironment(command).read(written) && CommandEnvironment(command).read(command.CommandLine, &planned);
    auto output = valid ? trace_output(command, planned) : rejected_output(command);
    llvm::json::Value name = nullptr;
    if (!output.empty() && llvm::json::isUTF8(output))
      name = std::move(output);
    if (!details) {
      rows.emplace_back(std::move(name));
      continue;
    }
    // A rejected wrapper has no `compilation_original_args` rows.
    // Keep its known output so a later build can replace that command.
    std::optional<std::string> digest;
    if (valid)
      digest = arguments_sha256(written);
    rows.emplace_back(
        llvm::json::Object{{"output", std::move(name)}, {"arguments_sha256", digest}, {"duplicate_of", duplicate}});
  }
  reply << llvm::json::Value(std::move(rows)) << "\n";
  return 0;
}

int main(int argc, const char **argv) {
  if (argc == 2) {
    StringRef arg(argv[1]);
    if (arg.consume_front("--build-outputs="))
      return build_commands(arg, false);
    if (arg.consume_front("--build-commands="))
      return build_commands(arg, true);
  }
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
  // An empty compilation database can remove the last source. A direct
  // extraction still needs at least one source argument.
  auto occurrences = build_dir.empty() ? llvm::cl::OneOrMore : llvm::cl::ZeroOrMore;
  auto parser = CommonOptionsParser::create(argc, argv, RelicCategory, occurrences);
  if (!parser) {
    llvm::errs() << parser.takeError();
    return 1;
  }

  if (expanded.empty()) {
    // Find `compile_commands.json` in the same order as Clang. Start at
    // `-p` or the directory of the first source file. Search the parent
    // directories too. A build can keep the database above the source.
    // Stop at `compile_flags.txt` as well. That file supplies flags but
    // has no original JSON arguments.
    if (build_dir.empty())
      build_dir = std::filesystem::path(parser->getSourcePathList().front()).parent_path();
    if (build_dir.empty())
      build_dir = ".";
    build_dir = std::filesystem::absolute(build_dir);
    for (;;) {
      std::string error;
      original = JSONCompilationDatabase::loadFromFile((build_dir / "compile_commands.json").string(), error,
                                                       JSONCommandLineSyntax::AutoDetect);
      // The driver supplied an explicit database. If Clang rejects it,
      // do not replace the current facts with an inferred build.
      if (!original && !WriteCache.empty()) {
        llvm::errs() << "relic: cannot read " << (build_dir / "compile_commands.json").string() << ": " << error
                     << "\n";
        return 1;
      }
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

  // Identify the extractor executable by its contents. The hash can
  // distinguish builds that use the same schema, even without Git metadata.
  // An unreadable executable gives an empty hash.
  std::string digest;
  auto path = llvm::sys::fs::getMainExecutable(argv[0], &RelicCategory);
  if (auto binary = llvm::MemoryBuffer::getFile(path, false, false)) {
    llvm::SHA256 hash;
    hash.update((*binary)->getBuffer());
    digest = llvm::toHex(hash.final(), true);
  }
  // The format and all options that apply to every command must agree
  // before a saved ID can enter the new database.
  incremental::Buffer version;
  if (!WriteCache.empty()) {
    auto clang_id = incremental::FactCache::library_build(reinterpret_cast<const void *>(&getClangFullVersion));
    auto llvm_id =
        incremental::FactCache::library_build(reinterpret_cast<const void *>(&llvm::sys::getDefaultTargetTriple));
    if (digest.empty() || clang_id.empty() || llvm_id.empty()) {
      llvm::errs() << "relic: cannot identify the extractor or compiler libraries. Reuse is disabled.\n";
    } else {
      version.put("relic-cpp-cache-1");
      version.put(digest);
      // Clang finds built-in headers relative to the extractor. Two
      // installations of the same binary can supply different headers.
      // Checking the files under the old path cannot detect that change.
      version.put(path);
      version.put(GetResourcesPath(path));
      version.put(getClangFullVersion());
      version.put(clang_id);
      version.put(llvm_id);
      // A default configuration file can select `-march=native` even
      // when the command does not. Check the host for every command.
      version.put(llvm::sys::getProcessTriple());
      version.put(llvm::sys::getHostCPUName());
      std::vector<std::string> features;
      for (const auto &feature : llvm::sys::getHostCPUFeatures())
        features.push_back((feature.getValue() ? "+" : "-") + feature.getKey().str());
      std::sort(features.begin(), features.end());
      version.put(features.size());
      for (const auto &feature : features)
        version.put(feature);
      version.put(ProjectRoot.getValue());
      version.put(AllowPartial.getValue());
      version.put(original != nullptr);
    }
  }
  incremental::FactCache cache(ReadCache.getValue(), WriteCache.getValue(), std::move(version.bytes));
  IncrementalInputs inputs;
  struct Unit {
    std::string path;
    std::filesystem::path directory;
    CompileCommand command;
    CommandLineArguments written;
    std::string key;
    bool reuse;
  };
  std::vector<Unit> units;
  std::vector<std::string> keys;

  int rc = 0;
  auto selected = parser->getSourcePathList();
  std::unique_ptr<CompilationDatabase> database;
  if (selected.empty() && original && !WriteCache.empty()) {
    // A large project can exceed the operating system limit on command
    // arguments. The driver passes only `-p`. Visit the paths in the same
    // order as `build::sources` in the driver, before normalizing `.` and `..`.
    // Load the database through Clang to expand response files and infer
    // the driver mode even when the parser received no source arguments.
    std::string error;
    database = CompilationDatabase::loadFromDirectory(build_dir.string(), error);
    if (!database) {
      llvm::errs() << "relic: cannot load compiler commands: " << error << "\n";
      return 1;
    }
    for (const auto &entry : original->getAllCompileCommands())
      selected.push_back((std::filesystem::path(entry.Directory) / entry.Filename).string());
    std::sort(selected.begin(), selected.end());
  }
  std::set<std::string> sources;
  for (const auto &source : selected) {
    std::string path = std::filesystem::path(getAbsolutePath(source)).lexically_normal().string();
    if (!sources.insert(path).second)
      continue;
    auto &compilations = database ? *database : parser->getCompilations();
    auto commands = compilations.getCompileCommands(path);
    if (commands.empty()) {
      llvm::errs() << "relic: no compile command for " << path << "\n";
      rc = CompilationErrors;
      continue;
    }
    std::vector<CompileCommand> entries;
    if (original)
      entries = original->getCompileCommands(path);
    std::set<std::tuple<std::string, CommandLineArguments, CommandLineArguments>> seen;
    std::unordered_map<std::string, size_t> occurrences;
    for (size_t i = 0; i < commands.size(); ++i) {
      const auto &command = commands[i];
      CommandLineArguments written;
      // Match each command to the original arguments before response
      // file expansion. Require matching counts, directories and filenames.
      // An inferred command still runs but supplies no original arguments.
      // For repeated commands on one file, both lists must keep the same
      // order. Without a match, only a direct invocation can supply
      // `written`. The options in `direct` still contain response file
      // names such as `@flags.rsp`.
      if (entries.size() == commands.size() && entries[i].Directory == command.Directory &&
          entries[i].Filename == command.Filename && command.Heuristic.empty())
        written = entries[i].CommandLine;
      else if (!expanded.empty() && !command.CommandLine.empty()) {
        written.push_back(command.CommandLine.front());
        written.insert(written.end(), direct.begin(), direct.end());
        written.push_back(path);
      }
      auto directory = command_directory(command);
      if (!seen.emplace(directory.string(), command.CommandLine, written).second)
        continue;

      // Check the effective environment before comparing commands. Restore
      // inherited settings at the end of each iteration. A changed response
      // file can change the expanded flags without changing `written`.
      std::string key;
      std::error_code error;
      if (cache.enabled() && std::filesystem::is_directory(command.Directory, error) &&
          ::access(command.Directory.c_str(), X_OK) == 0) {
        auto sanitized = command;
        auto raw = written;
        CommandEnvironment env(command);
        if (env.read(sanitized.CommandLine) && CommandEnvironment(command).read(raw)) {
          // Keep the wrapper in both argument lists but omit private
          // values before hashing them. Apply the settings to a copy
          // because `prepare` removes the wrapper.
          auto args = sanitized.CommandLine;
          if (env.prepare(args))
            key = inputs.command(path, sanitized, raw);
          // For example, `env EXTRA=a clang` and `env EXTRA=b clang` both
          // record `EXTRA=<omitted>`. Keep a separate compilation ID for
          // each command that survived the duplicate check in `seen`.
          if (!key.empty()) {
            size_t occurrence = occurrences[key]++;
            key += ":" + std::to_string(occurrence);
          }
        }
      }
      bool reuse = cache.valid(key, inputs);
      keys.push_back(reuse ? key : "");
      units.push_back({path, directory, std::move(commands[i]), std::move(written), std::move(key), reuse});
    }
  }

  auto report = [&](size_t reused) {
    if (!WriteCache.empty())
      llvm::errs() << "relic: reused " << reused << (reused == 1 ? " command" : " commands") << ", extracted "
                   << units.size() - reused << "\n";
  };
  // Use an absolute path because `ClangTool` can change directories for
  // each command. On a complete match, leave the current facts in place.
  auto facts = std::filesystem::absolute(FactsDir.getValue());
  if (!rc && cache.unchanged(keys)) {
    if (!cache.mark_unchanged(facts))
      return 1;
    report(units.size());
    return 0;
  }
  if (!cache.start())
    return 1;
  FactWriter writer(facts.string(), ProjectRoot.getValue(), cache.ids);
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

  for (auto &[path, directory, command, written, key, reuse] : units) {
    if (reuse && cache.replay(key, writer))
      continue;
    incremental::UnitFacts unit;
    auto *tracked = key.empty() ? nullptr : &inputs;
    if (tracked)
      writer.capture(&unit);
    std::string dependencies;
    CommandClock start;
    auto replay = command;
    CommandEnvironment env(command);
    bool valid = env.read(replay.CommandLine) && CommandEnvironment(command).read(written);
    if (!valid) {
      // Relic cannot separate the wrapper from the compiler arguments.
      // For example, a wrapper option can change the meaning of the
      // remaining words. Clear both lists to keep possible environment
      // settings out of the database.
      replay.CommandLine.clear();
      written.clear();
    }
    writer.begin_compilation(path, directory.string(), replay.CommandLine, written);
    // `ClangTool` stops the process if the build directory is inaccessible.
    // Check `command.Directory` first. Normalizing the path in `directory`
    // can change the meaning of `..` after a symbolic link.
    bool success = false;
    FactActionFactory factory(writer, tracked);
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
      ClangTool tool(db, {path}, pch, tracked ? tracked->track() : llvm::vfs::getRealFileSystem());
      tool.setDiagnosticConsumer(&diagnostics);
      success = tool.run(&factory) == 0;
      if (success && tracked && !creates_pch && !factory.may_build_header)
        dependencies = tracked->finish();
      // Clang can infer the `c-header` language for any `.h` file. Use only a
      // recorded build command to associate a PCH output with a source file.
      // A direct command after `--` adds no `"build"` row to `precompiled_headers`.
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

    // `ClangTool` runs the AST visitor during the frontend phase.
    // Subtract the visitor time so the three durations add up to the
    // interval from `start` to `end` before rounding, even after a failure.
    // The timing rows and file close follow this interval.
    auto record = [&](const char *phase, CommandClock::Micros cpu, CommandClock::Micros elapsed) {
      // Store fractional seconds. A sum of microseconds exceeds the
      // 32-bit signed integer limit in Soufflé after about 36 minutes.
      writer.row(Rel::compilation_timings, writer.compilation_id(), phase, cpu.count() / 1e6, elapsed.count() / 1e6);
    };
    record("frontend", parsed.cpu - start.cpu - writer.ast_cpu, parsed.elapsed - start.elapsed - writer.ast_elapsed);
    record("ast", writer.ast_cpu, writer.ast_elapsed);
    record("finish", end.cpu - parsed.cpu, end.elapsed - parsed.elapsed);
    writer.capture(nullptr);
    if (!success)
      rc = CompilationErrors;
    else if (tracked && !cache.store(key, std::move(dependencies), writer.compilation_id(), unit))
      return 1;
  }
  if (!writer.finish() || !cache.finish(facts, !rc, units.size()))
    return 1;
  report(cache.reused);
  return rc;
}
