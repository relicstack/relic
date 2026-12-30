// relic C/C++ extractor: walks the Clang AST and emits relational facts as
// tab-separated `.facts` files (one per relation), ready for Souffle.
//
// Run (once built):
//   relic-cpp-extractor <file.c> -- <clang flags...>
//   relic-cpp-extractor -p <dir-with-compile_commands.json> <file.c>

#include "fact_visitor.h"
#include "pp_tracer.h"
#include "precompiled_headers.h"

#include "clang/AST/ASTConsumer.h"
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
#include <set>
#include <tuple>
#include <unistd.h>
#include <vector>

using namespace clang;
using namespace clang::tooling;

static llvm::cl::OptionCategory RelicCategory("relic-cpp-extractor options");

// Only declarations under this directory are extracted. Declared extern in
// util.h so FactVisitor::in_project can read it; defined here (non-static,
// so it has external linkage) since the CLI lives with the driver.
llvm::cl::opt<std::string> ProjectRoot("project-root", llvm::cl::desc("only extract declarations under this directory"),
                                       llvm::cl::value_desc("dir"), llvm::cl::cat(RelicCategory));

static llvm::cl::opt<bool> AllowPartial("allow-partial", llvm::cl::desc("keep facts from failed compilations"),
                                        llvm::cl::cat(RelicCategory));

// Tell the CLI that all commands ran and the database can be read even
// though some commands failed. Other errors abort database creation.
static constexpr int CompilationErrors = 3;

// A wall clock adjustment during a build must not change its duration.
// Sample both clocks at phase boundaries so no interval is counted twice.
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
    // The AST can use a macro whose callback was delayed inside an argument.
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

// A command can fail before the frontend starts. Listen to the driver
// too. The text printer still reports each diagnostic to stderr and
// counts errors for ClangTool.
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
    // Resolve the path now. The command can change directory and its
    // SourceManager is gone by the time we commit or discard its facts.
    if (info.hasSourceManager() && info.getLocation().isValid()) {
      auto &sm = info.getSourceManager();
      // For ID(missing), Clang points to the argument "missing".
      // Going straight to the expansion would point to "ID".
      auto loc = sm.getFileLoc(info.getLocation());
      auto pos = sm.getPresumedLoc(loc);
      // For example, two -D options can produce a warning and a note
      // in <command line>. Neither message has a file on disk.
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

// Custom factory so each per-file action gets the shared writer injected.
class FactActionFactory : public FrontendActionFactory {
public:
  explicit FactActionFactory(FactWriter &writer) : writer(writer) {}
  std::unique_ptr<FrontendAction> create() override { return std::make_unique<FactAction>(writer); }

  // The driver can report an unsupported option and still run the
  // frontend. Clang checks the frontend printer's error count to decide
  // whether extraction succeeded. Keep the two counts separate.
  bool runInvocation(std::shared_ptr<CompilerInvocation> invocation, FileManager *files,
                     std::shared_ptr<PCHContainerOperations> pch, DiagnosticConsumer *) override {
    // A header input can build a PCH by default. A source input can
    // request one explicitly with -Xclang -emit-pch.
    const auto &opts = invocation->getFrontendOpts();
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

private:
  FactWriter &writer;
};

// Give ClangTool one complete command at a time. This keeps diagnostics,
// preprocessor callbacks and AST traversal under the same compilation ID,
// including commands that fail before Clang creates a frontend action.
class SingleCommand : public CompilationDatabase {
public:
  explicit SingleCommand(const CompileCommand &command) : command(command) {}
  std::vector<CompileCommand> getCompileCommands(StringRef) const override { return {command}; }

private:
  const CompileCommand &command;
};

int main(int argc, const char **argv) {
  // The tooling database expands @files before returning a command.
  // Read the same JSON without the expansion wrapper to keep the argv
  // written by the build. Stop at -- so a compiler flag cannot select a DB.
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
    // FixedCompilationDatabase drops @files as positional inputs.
    // Expand only the compiler flags, before it filters those inputs.
    expanded.append(argv + separator + 1, argv + argc);
    llvm::cl::ExpansionContext rsp(storage, llvm::cl::TokenizeGNUCommandLine);
    // The Rust driver writes facts in the output directory, but a user
    // supplies --clang @flags.rsp relative to the invocation directory.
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
    // Match the tooling search from -p or the first source directory.
    // A caller can name a directory below the one containing the database.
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

  // Resolve the root before Clang changes to a command's directory.
  // The visitor and the folder facts must use the same path.
  if (!ProjectRoot.empty())
    ProjectRoot = std::filesystem::absolute(ProjectRoot.getValue()).lexically_normal().string();

  // Absolute so facts land next to our startup dir even though ClangTool
  // chdir's into each compile entry's own directory while extracting.
  FactWriter writer(std::filesystem::absolute("facts").string(), ProjectRoot.getValue());
  // Two builds can write the same schema. Identify the executable
  // itself, even in a source archive without Git metadata.
  std::string digest;
  auto path = llvm::sys::fs::getMainExecutable(argv[0], &RelicCategory);
  if (auto binary = llvm::MemoryBuffer::getFile(path, false, false)) {
    llvm::SHA256 hash;
    hash.update((*binary)->getBuffer());
    digest = llvm::toHex(hash.final(), true);
  }
  writer.row(Rel::extractor_builds, "relic-cpp-extractor", digest, getClangFullVersion());

  auto pch = std::make_shared<PCHContainerOperations>();
  // -gmodules stores the serialized header inside an object file.
  pch->registerReader(std::make_unique<ObjectFilePCHContainerReader>());
  // A cold module cache also needs the writer for implicit imports.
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
      writer.begin_compilation(path, directory.string(), command.CommandLine, written);
      // ClangTool aborts the process if it cannot enter the build directory.
      // Check the original path, including any symlinks, before invoking it.
      bool success = false;
      std::error_code error;
      if (!std::filesystem::is_directory(command.Directory, error) || ::access(command.Directory.c_str(), X_OK) != 0) {
        writer.diagnostic("error", "cannot enter working directory");
        llvm::errs() << "relic: cannot enter working directory '" << command.Directory << "' for " << path << "\n";
      } else {
        auto replay = command;
        bool creates_pch = prepare_replay(replay);
        auto syntax = replay;
        // /Yc plans two frontend jobs for one source. Parse its includes
        // normally, then inspect the original PCH job for the build row.
        if (creates_pch)
          syntax.CommandLine.insert(syntax.CommandLine.begin() + 1, "/Y-");
        SingleCommand db(syntax);
        std::vector<const char *> argv;
        for (const auto &arg : command.CommandLine)
          argv.push_back(arg.c_str());
        auto options = CreateAndPopulateDiagOpts(argv);
        CompilationDiagnostics diagnostics(writer, *options);
        ClangTool tool(db, {path}, pch);
        tool.setDiagnosticConsumer(&diagnostics);
        FactActionFactory factory(writer);
        success = tool.run(&factory) == 0;
        // An inferred command can give any .h file the c-header language.
        // Only a recorded build command can identify an output artifact.
        if (success && (creates_pch || factory.may_build_header) && original && command.Heuristic.empty())
          record_header_output(replay, path, pch, writer);
      }
      CommandClock parsed;
      writer.end_compilation(success, AllowPartial);
      CommandClock end;

      // The AST walk runs inside ClangTool. Subtract it so the three
      // phases add up to the whole command, including a failed one.
      auto record = [&](const char *phase, CommandClock::Micros cpu, CommandClock::Micros elapsed) {
        // A sum of integer microseconds overflows 32-bit Souffle after
        // about 36 minutes. Keep subsecond measurements as seconds.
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
