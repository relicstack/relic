// Identify the precompiled headers (PCHs) that a build creates or loads.
// Relic inspects the build commands without running the output jobs.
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

// Remove options that write compilation database fragments. A fragment
// is one JSON entry for the database. The Clang driver can write entries
// while planning a syntax check or a precompiled header (PCH) build.
// Remove the file name as well as the option. For example, removing only
// `-MJ` from `-MJ entry.json` makes Clang read `entry.json` as another input.
// Remove the joined form `-MJentry.json` too. When `cl` selects
// `clang-cl`, check only the options passed through `/clang:` or `-clang:`.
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
  // Remove later options first so the earlier positions remain valid.
  for (auto *arg : parsed.filtered_reverse(options::OPT_MJ, options::OPT_gen_cdb_fragment_path)) {
    size_t i = arg->getIndex();
    StringRef flag(flags[i]);
    if ((flag == "-MJ" || flag == "-gen-cdb-fragment-path") && i + 1 < positions.size())
      args.erase(args.begin() + positions[i + 1]);
    args.erase(args.begin() + positions[i]);
  }
}

// Prepare `command` for extraction. The caller supplies a copy because
// this function changes the argument list. A configuration file can also
// contain `-MJ`. Use the LLVM configuration reader to keep the meaning of
// comments, response files and relative paths.
// The result tells the caller when to disable PCH creation for the
// syntax check. Return `true` if `clang-cl` requests a PCH with `/Yc`
// without `/Y-`. The options can change even when the result is `false`.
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
      // Leave the option in place. The driver can search other paths
      // and report a configuration error if it cannot load the file.
      llvm::consumeError(std::move(error));
      continue;
    }
    // Let the driver read configuration files that need no changes.
    // The driver determines the search order and processes options
    // that apply only to the linker.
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

// Disable statistics, diagnostics and dependency file output for the
// syntax check. Extraction must preserve those files from the build.
static void clear_replay_outputs(CompilerInvocation &invocation) {
  invocation.getFrontendOpts().StatsFile.clear();
  invocation.getDiagnosticOpts().DiagnosticSerializationFile.clear();
  invocation.getDiagnosticOpts().DiagnosticLogFile.clear();
  invocation.getDependencyOutputOpts() = {};
}

static std::filesystem::path absolute_path(FileManager &files, StringRef name) {
  llvm::SmallString<256> path(name);
  files.makeAbsolutePath(path);
  // Resolve symbolic links before removing `..` from a path. For example,
  // in `link/../common.pch`, `..` refers to the parent of the link target.
  // The build and the load must use the same file ID for `common.pch`.
  llvm::SmallString<256> real;
  if (!files.getVirtualFileSystem().getRealPath(path, real))
    return std::string(real);
  return std::filesystem::path(std::string(path)).lexically_normal();
}

// Find the PCH output in the original build command. `ClangTool` removes
// `-o` and adds `-fsyntax-only`, so the syntax check has no output path.
// Check the input of the PCH job too. With `-save-temps`, Clang first
// preprocesses `common.h`. The PCH then names `common.i` as the input.
// A match identifies a compatible file at the requested path. An earlier
// build could have created that file. A `"build"` row identifies a
// compatible command but cannot establish which command wrote the file.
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

    // An earlier build can leave an incompatible file at the path after
    // `-o`. Check the file in a separate compiler instance. A failed PCH
    // check must not change the diagnostics or result of the syntax check.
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
    // A command that loads a PCH can disable validation. Validate the
    // output here before linking the PCH to a recorded build command.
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

// Record each precompiled header that Clang loaded, including earlier
// headers in a chain. A missing or incompatible file after `-include-pch`
// can stop setup before Clang parses the main file. `FactAction` records
// loads before parsing so a later syntax error cannot hide a load.
// Pass `false` for a load. The value `true` identifies a header build.
// If setup fails before Clang loads the file, the file has no `"load"` row.
static void record_header_loads(CompilerInstance &ci, FactWriter &writer) {
  if (auto reader = ci.getASTReader()) {
    auto &files = ci.getFileManager();
    for (const auto &module : reader->getModuleManager())
      if (module.Kind == serialization::MK_PCH)
        writer.precompiled_header(absolute_path(files, module.FileName),
                                  absolute_path(files, module.OriginalSourceFileName), false);
  }
}
