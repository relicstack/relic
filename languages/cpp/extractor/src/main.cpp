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

using namespace clang;
using namespace clang::tooling;

static llvm::cl::OptionCategory RelicCategory("relic-cpp-extractor options");

// Only declarations under this directory are extracted. Declared extern in
// util.h so FactVisitor::in_project can read it; defined here (non-static,
// so it has external linkage) since the CLI lives with the driver.
llvm::cl::opt<std::string> ProjectRoot("project-root", llvm::cl::desc("only extract declarations under this directory"),
                                       llvm::cl::value_desc("dir"), llvm::cl::cat(RelicCategory));

class FactConsumer : public ASTConsumer {
public:
  FactConsumer(ASTContext &ctx, FactWriter &writer) : writer(writer), visitor(ctx, writer) {}
  void HandleTranslationUnit(ASTContext &ctx) override {
    // Extract each source file at most once per run. If the same file is
    // compiled more than once (listed twice, or several compile-database
    // entries for it), a second pass would mint fresh node ids and duplicate
    // every node-keyed fact, since those ids no longer dedup across passes.
    SourceManager &sm = ctx.getSourceManager();
    PresumedLoc pl = sm.getPresumedLoc(sm.getLocForStartOfFile(sm.getMainFileID()));
    if (pl.isValid()) {
      llvm::SmallString<256> path(pl.getFilename());
      sm.getFileManager().makeAbsolutePath(path);
      std::string norm = std::filesystem::path(std::string(path)).lexically_normal().string();
      if (!writer.first_time_extracting(norm))
        return;
    }
    visitor.TraverseDecl(ctx.getTranslationUnitDecl());
  }

private:
  FactWriter &writer;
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

  ClangTool tool(parser->getCompilations(), parser->getSourcePathList());
  int rc = tool.run(&factory);
  writer.write_id_state();
  return rc;
}
