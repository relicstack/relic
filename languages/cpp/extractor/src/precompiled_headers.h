// Inspect precompiled headers without running the build's output jobs.
#pragma once

#include "fact_writer.h"

#include "clang/CodeGen/ObjectFilePCHContainerWriter.h"
#include "clang/Driver/Compilation.h"
#include "clang/Driver/Driver.h"
#include "clang/Frontend/CompilerInstance.h"
#include "clang/Options/Options.h"
#include "clang/Serialization/ASTReader.h"
#include "clang/Serialization/ObjectFilePCHContainerReader.h"
#include "clang/Tooling/CompilationDatabase.h"
#include "llvm/Option/ArgList.h"
#include "llvm/Support/CommandLine.h"
#include "llvm/Support/TargetSelect.h"
#include "llvm/TargetParser/Host.h"

// The driver writes compilation database fragments while planning a job.
// Remove output arguments before planning either the syntax check or the
// PCH build. A separate -MJ filename would otherwise become a second input.
static void strip_fragments(std::vector<std::string> &args, bool cl) {
  std::vector<const char *> flags;
  std::vector<size_t> positions;
  for (size_t i = 0; i < args.size(); ++i) {
    StringRef flag(args[i]);
    if (cl && !flag.consume_front("/clang:") && !flag.consume_front("-clang:"))
      continue;
    flags.push_back(flag.data());
    positions.push_back(i);
  }
  unsigned index, count;
  auto parsed = getDriverOptTable().ParseArgs(flags, index, count, llvm::opt::Visibility(options::ClangOption));
  for (auto *arg : parsed.filtered_reverse(options::OPT_MJ, options::OPT_gen_cdb_fragment_path)) {
    size_t i = arg->getIndex();
    StringRef flag(flags[i]);
    if ((flag == "-MJ" || flag == "-gen-cdb-fragment-path") && i + 1 < positions.size())
      args.erase(args.begin() + positions[i + 1]);
    args.erase(args.begin() + positions[i]);
  }
}

// Explicit config files can contain -MJ too. Use LLVM's config tokenizer
// so comments, @files and paths relative to the config keep their meaning.
static bool prepare_replay(tooling::CompileCommand &command) {
  auto &args = command.CommandLine;
  if (args.empty())
    return false;
  std::vector<const char *> flags;
  for (size_t i = 1; i < args.size(); ++i)
    flags.push_back(args[i].c_str());
  bool cl = driver::IsClangCL(driver::getDriverMode(args.front(), flags));
  if (!cl && llvm::none_of(args, [](StringRef arg) {
        return arg.starts_with("-MJ") || arg == "-gen-cdb-fragment-path" || arg.starts_with("--config");
      }))
    return false;
  unsigned index, count;
  auto visibility = llvm::opt::Visibility(cl ? options::CLOption : options::ClangOption);
  auto parsed = getDriverOptTable().ParseArgs(flags, index, count, visibility);
  bool create = cl && parsed.hasArg(options::OPT__SLASH_Yc) && !parsed.hasArg(options::OPT__SLASH_Y_);
  std::vector<std::string> config;
  for (auto *arg : parsed.filtered_reverse(options::OPT_config)) {
    auto file = std::filesystem::path(command.Directory) / arg->getValue();
    llvm::BumpPtrAllocator storage;
    llvm::cl::ExpansionContext expansion(storage, llvm::cl::tokenizeConfigFile);
    llvm::SmallVector<const char *, 16> values;
    if (auto error = expansion.readConfigFile(file.string(), values)) {
      llvm::consumeError(std::move(error));
      continue;
    }
    // Leave ordinary configs with the driver. It handles their search
    // order and any linker-only options, which the frontend never sees.
    std::vector<std::string> filtered(values.begin(), values.end());
    strip_fragments(filtered, cl);
    if (filtered.size() == values.size())
      continue;
    auto first = args.begin() + 1 + arg->getIndex();
    args.erase(first, first + (*first == "--config" ? 2 : 1));
    config.insert(config.begin(), filtered.begin(), filtered.end());
  }
  std::vector<std::string> replay(args.begin() + 1, args.end());
  replay.insert(replay.begin(), config.begin(), config.end());
  strip_fragments(replay, cl);
  args.resize(1);
  args.insert(args.end(), replay.begin(), replay.end());
  return create;
}

// Replaying a build must leave its diagnostic and dependency files intact.
static void clear_replay_outputs(CompilerInvocation &invocation) {
  invocation.getFrontendOpts().StatsFile.clear();
  invocation.getDiagnosticOpts().DiagnosticSerializationFile.clear();
  invocation.getDiagnosticOpts().DiagnosticLogFile.clear();
  invocation.getDependencyOutputOpts() = {};
}

static std::filesystem::path absolute_path(FileManager &files, StringRef name) {
  llvm::SmallString<256> path(name);
  files.makeAbsolutePath(path);
  // For link/../common.pch the parent belongs to the symlink target.
  // Resolve it before folding .. so the build and load share a file ID.
  llvm::SmallString<256> real;
  if (!files.getVirtualFileSystem().getRealPath(path, real))
    return std::string(real);
  return std::filesystem::path(std::string(path)).lexically_normal();
}

// ClangTool removes -o and adds -fsyntax-only. Inspect the original
// driver jobs to find the PCH output. With -save-temps, the driver
// preprocesses common.h first and the PCH records common.i as its input.
static void record_header_output(const tooling::CompileCommand &command, const std::string &path,
                                 std::shared_ptr<PCHContainerOperations> pch, FactWriter &writer) {
  llvm::IntrusiveRefCntPtr<llvm::vfs::FileSystem> fs(llvm::vfs::createPhysicalFileSystem());
  if (fs->setCurrentWorkingDirectory(command.Directory))
    return;
  DiagnosticOptions options;
  auto diagnostics = CompilerInstance::createDiagnostics(*fs, options, new IgnoringDiagConsumer);
  std::vector<const char *> args;
  for (const auto &arg : command.CommandLine)
    args.push_back(arg.c_str());
  driver::Driver driver(args.front(), llvm::sys::getDefaultTargetTriple(), *diagnostics, "clang", fs);
  std::unique_ptr<driver::Compilation> jobs(driver.BuildCompilation(args));
  if (!jobs || jobs->containsError())
    return;
  for (const auto &job : jobs->getJobs()) {
    auto flags = llvm::ArrayRef(job.getArguments());
    if (flags.empty() || StringRef(flags.front()) != "-cc1" || job.getInputInfos().size() != 1)
      continue;
    auto invocation = std::make_shared<CompilerInvocation>();
    if (!CompilerInvocation::CreateFromArgs(*invocation, flags.drop_front(), *diagnostics))
      continue;
    auto &opts = invocation->getFrontendOpts();
    if (opts.ProgramAction != frontend::GeneratePCH || opts.Inputs.size() != 1 || !opts.Inputs[0].isFile() ||
        opts.OutputFile.empty() || opts.OutputFile == "-" ||
        !pch->getReaderOrNull(invocation->getHeaderSearchOpts().ModuleFormat))
      continue;
    auto status = fs->status(opts.OutputFile);
    if (!status || !status->isRegularFile())
      continue;

    // A previous build can leave an unrelated or stale file at -o.
    // Validate it in a separate compiler so a rejected artifact cannot
    // change the diagnostics or status of the syntax check.
    clear_replay_outputs(*invocation);
    CompilerInstance check(invocation, pch);
    check.setVirtualFileSystem(fs);
    check.createDiagnostics(new IgnoringDiagConsumer);
    if (!check.createTarget())
      continue;
    check.createFileManager();
    check.createSourceManager();
    check.createPreprocessor(TU_Complete);
    check.createASTContext();
    // A consumer may opt out of validation. Always validate an output
    // before associating it with a command from the build database.
    check.createPCHExternalASTSource(opts.OutputFile, DisableValidationForModuleKind::None, false, nullptr, false);
    auto reader = check.getASTReader();
    if (!reader || check.getDiagnostics().hasErrorOccurred())
      continue;
    auto &files = check.getFileManager();
    auto input = files.getOptionalFileRef(opts.Inputs[0].getFile());
    auto base = job.getInputInfos().front().getBaseInput();
    auto main = files.getOptionalFileRef(path);
    if (base && main && main == files.getOptionalFileRef(base) && input &&
        input == files.getOptionalFileRef(reader->getOriginalSourceFile()))
      writer.precompiled_header(absolute_path(files, opts.OutputFile),
                                absolute_path(files, reader->getOriginalSourceFile()), true);
  }
}

static void record_header_loads(CompilerInstance &ci, FactWriter &writer) {
  // Clang has accepted the PCH by this point. A missing or incompatible
  // -include-pch fails during setup, before we parse the main file.
  if (auto reader = ci.getASTReader()) {
    auto &files = ci.getFileManager();
    for (const auto &module : reader->getModuleManager())
      if (module.Kind == serialization::MK_PCH)
        writer.precompiled_header(absolute_path(files, module.FileName),
                                  absolute_path(files, module.OriginalSourceFileName), false);
  }
}
