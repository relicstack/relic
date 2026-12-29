// relic C/C++ extractor: walks the Clang AST and emits relational facts as
// tab-separated `.facts` files (one per relation), ready for Souffle.
//
// Run (once built):
//   relic-cpp-extractor <file.c> -- <clang flags...>
//   relic-cpp-extractor -p <dir-with-compile_commands.json> <file.c>

#include "fact_visitor.h"
#include "pp_tracer.h"

#include "clang/AST/ASTConsumer.h"
#include "clang/Frontend/CompilerInstance.h"
#include "clang/Frontend/FrontendAction.h"
#include "clang/Lex/Preprocessor.h"
#include "clang/Tooling/CommonOptionsParser.h"
#include "clang/Tooling/Tooling.h"
#include "llvm/Support/CommandLine.h"
#include <filesystem>
#include <memory>
#include <set>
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

class FactConsumer : public ASTConsumer {
public:
  FactConsumer(ASTContext &ctx, FactWriter &writer) : visitor(ctx, writer) {}
  void HandleTranslationUnit(ASTContext &ctx) override { visitor.TraverseDecl(ctx.getTranslationUnitDecl()); }

private:
  FactVisitor visitor;
};

class FactAction : public ASTFrontendAction {
public:
  explicit FactAction(FactWriter &writer) : writer(writer) {}
  std::unique_ptr<ASTConsumer> CreateASTConsumer(CompilerInstance &ci, StringRef file) override {
    return std::make_unique<FactConsumer>(ci.getASTContext(), writer);
  }

  // Runs before parsing
  bool BeginSourceFileAction(CompilerInstance &ci) override {
    ci.getPreprocessor().addPPCallbacks(
        std::make_unique<PPTracer>(writer, ci.getSourceManager(), ci.getLangOpts(), ci.getPreprocessor()));
    // addCommentHandler is non-owning, so hold the tracer here. No SetCommentRetentionState:
    // that would turn comments into parser-visible tokens and break parsing; the handler fires
    // on its own.
    comment_tracer = std::make_unique<CommentTracer>(writer, ci.getSourceManager(), ci.getLangOpts());
    ci.getPreprocessor().addCommentHandler(comment_tracer.get());
    return true;
  }

private:
  FactWriter &writer;
  std::unique_ptr<CommentTracer> comment_tracer;
};

// Custom factory so each per-file action gets the shared writer injected.
class FactActionFactory : public FrontendActionFactory {
public:
  explicit FactActionFactory(FactWriter &writer) : writer(writer) {}
  std::unique_ptr<FrontendAction> create() override { return std::make_unique<FactAction>(writer); }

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
  auto parser = CommonOptionsParser::create(argc, argv, RelicCategory);
  if (!parser) {
    llvm::errs() << parser.takeError();
    return 1;
  }

  // Absolute so facts land next to our startup dir even though ClangTool
  // chdir's into each compile entry's own directory while extracting.
  FactWriter writer(std::filesystem::absolute("facts").string());
  FactActionFactory factory(writer);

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
    std::set<std::pair<std::string, CommandLineArguments>> seen;
    for (const auto &command : commands) {
      auto directory = command.Directory.empty() ? std::filesystem::path{}
                                                 : std::filesystem::absolute(command.Directory).lexically_normal();
      if (directory.filename().empty() && directory.has_relative_path())
        directory = directory.parent_path();
      if (!seen.emplace(directory.string(), command.CommandLine).second)
        continue;
      writer.begin_compilation(path, directory.string(), command.CommandLine);
      // ClangTool aborts the process if it cannot enter the build directory.
      // Check the original path, including any symlinks, before invoking it.
      bool success = false;
      std::error_code error;
      if (!std::filesystem::is_directory(command.Directory, error) || ::access(command.Directory.c_str(), X_OK) != 0) {
        llvm::errs() << "relic: cannot enter working directory '" << command.Directory << "' for " << path << "\n";
      } else {
        SingleCommand db(command);
        ClangTool tool(db, {path});
        success = tool.run(&factory) == 0;
      }
      writer.end_compilation(success, AllowPartial);
      if (!success)
        rc = CompilationErrors;
    }
  }
  writer.write_id_state();
  return rc;
}
