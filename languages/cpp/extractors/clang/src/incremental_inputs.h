// Check the inputs to one Clang command before Relic reuses its facts.
// The project boundary limits the facts. Clang can still read a header
// outside the project or test a missing path with `__has_include`.
#pragma once

#include "clang/Frontend/CompilerInstance.h"
#include "clang/Lex/Preprocessor.h"
#include "clang/Lex/PreprocessorOptions.h"
#include "clang/Tooling/CompilationDatabase.h"
#include "llvm/ADT/StringExtras.h"
#include "llvm/Support/BLAKE3.h"
#include "llvm/Support/HashBuilder.h"
#include "llvm/Support/Path.h"
#include "llvm/Support/VirtualFileSystem.h"
#include <algorithm>
#include <cstdlib>
#include <filesystem>
#include <initializer_list>
#include <map>
#include <optional>
#include <unordered_map>

class IncrementalInputs {
  using Hash = llvm::HashBuilder<llvm::BLAKE3, llvm::endianness::little>;
  using Digest = llvm::BLAKE3Result<>;
  using File = llvm::vfs::File;
  using Status = llvm::vfs::Status;
  using FileSystem = llvm::vfs::FileSystem;
  using Path = const llvm::Twine &;
  using StringRef = llvm::StringRef;

public:
  // Identify the command after `CommandEnvironment::prepare` has applied
  // the compiler settings. `CommandEnvironment::read` has replaced private
  // values with `<omitted>` in both argument lists. Include both lists because
  // `@flags.rsp` can change its name or its contents. Keep only a digest
  // because the inherited environment can contain private values.
  static std::string command(StringRef path, const clang::tooling::CompileCommand &cmd,
                             const std::vector<std::string> &written) {
    std::error_code error;
    auto directory = std::filesystem::canonical(cmd.Directory, error);
    if (error)
      return {};
    Hash hash;
    hash.add(path, cmd.Directory, directory.string(), cmd.Filename, cmd.Heuristic);
    // `prepare_replay` can read configuration files outside the file
    // system passed to `ClangTool`. Run these commands again.
    for (StringRef arg : cmd.CommandLine)
      if (arg.starts_with("--config") || arg.starts_with("/clang:--config") || arg.starts_with("-clang:--config"))
        return {};
    hash.addRange(cmd.CommandLine.begin(), cmd.CommandLine.end());
    hash.addRange(written.begin(), written.end());
    // Include inherited compiler settings as well as settings from `env`.
    // An empty `CPATH` and an absent `CPATH` need separate keys.
    auto settings = [&](std::initializer_list<const char *> names) {
      for (auto *name : names) {
        auto *value = std::getenv(name);
        hash.add(value != nullptr, StringRef(value ? value : ""));
      }
    };
    settings({"CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH", "OBJCPLUS_INCLUDE_PATH"});
    settings({"INCLUDE", "EXTERNAL_INCLUDE", "SDKROOT", "VCToolsInstallDir", "VCINSTALLDIR", "SOURCE_DATE_EPOCH"});
    // The driver can change the set of files it reads. For example,
    // `CLANG_NO_DEFAULT_CONFIG=1` makes Clang ignore `clang.cfg` even
    // when the file and every argument are unchanged.
    settings({"CLANG_NO_DEFAULT_CONFIG", "CLANG_CONFIG_PATH", "CLANG_MODULE_CACHE_PATH"});
    settings({"PATH", "HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "GCC_EXEC_PREFIX", "COMPILER_PATH"});
    settings({"CCC_OVERRIDE_OPTIONS", "CL", "_CL_", "LANG", "LC_ALL", "LC_MESSAGES", "TZ"});
    // Check the target settings too. A cross-compiler can select SDK
    // headers and predefined macros for a different platform.
    settings({"CUDA_PATH", "ROCM_PATH", "HIP_PATH", "HIP_DEVICE_LIB_PATH"});
    settings({"NCC_C_INCLUDE_PATH", "NCC_CPLUS_INCLUDE_PATH", "XCC_C_INCLUDE_PATH", "XCC_CPLUS_INCLUDE_PATH"});
    settings({"OBJECT_MODE", "SCE_ORBIS_SDK_DIR", "SCE_PROSPERO_SDK_DIR", "RC_DEBUG_OPTIONS", "RC_DEBUG_PREFIX_MAP"});
    settings({"MACOSX_DEPLOYMENT_TARGET", "IPHONEOS_DEPLOYMENT_TARGET", "TVOS_DEPLOYMENT_TARGET"});
    settings({"WATCHOS_DEPLOYMENT_TARGET", "XROS_DEPLOYMENT_TARGET", "DRIVERKIT_DEPLOYMENT_TARGET"});
    return llvm::toHex(hash.final(), true);
  }

  // Give `ClangTool` a new file system for each command. A lookup can
  // affect the result even if the command never opens the file.
  llvm::IntrusiveRefCntPtr<FileSystem> track() {
    observations.clear();
    reusable = true;
    read_file = false;
    check_times = false;
    return llvm::makeIntrusiveRefCnt<Tracker>(*this);
  }

  // Check for inputs that a list of file reads cannot reproduce.
  // For example, Clang can validate a precompiled header by time or
  // load a module from a separate compiler instance.
  void observe(clang::CompilerInstance &ci) {
    const auto &pp = ci.getPreprocessorOpts();
    const auto &lang = ci.getLangOpts();
    const auto &search = ci.getHeaderSearchOpts();
    const auto &frontend = ci.getFrontendOpts();
    // C++20 enables module syntax even for an ordinary source file.
    // Check implicit module builds and module maps separately. With an
    // explicit map, Clang can load a cached module and check only the
    // modification time and size of a header that another header includes.
    if (lang.CompilingPCH || !pp.ImplicitPCHInclude.empty() || !pp.ChainedIncludes.empty() ||
        (lang.Modules && (!lang.CPlusPlusModules || lang.ImplicitModules)) || lang.isCompilingModule() ||
        search.ImplicitModuleMaps || !frontend.ModuleMapFiles.empty() || !search.PrebuiltModuleFiles.empty() ||
        !search.PrebuiltModulePaths.empty() || !frontend.ModuleFiles.empty() || !search.VFSOverlayFiles.empty() ||
        !frontend.Plugins.empty()) {
      reusable = false;
      return;
    }
    ci.getPreprocessor().addPPCallbacks(
        std::make_unique<TimeInputs>(*this, ci.getPreprocessor(), pp.SourceDateEpoch.has_value()));
  }

  // Store the operations and paths with one digest for the complete
  // list and its results. A path can contain tabs or newlines. Use a
  // zero byte to separate paths. An empty record prevents reuse.
  std::string finish() const {
    if (!reusable || !read_file)
      return {};
    Summary summary(check_times);
    std::string paths;
    for (const auto &[key, value] : observations) {
      summary.add(key, value);
      paths += key;
      paths += '\0';
    }
    return llvm::toHex(summary.hash.final(), true) + (check_times ? 't' : 'c') + paths;
  }

  // Repeat the saved lookups. Share the result of each lookup across
  // commands in this run. For example, check a common system header
  // once even when many source files include the header.
  bool valid(StringRef record) {
    constexpr size_t prefix = 2 * Digest{}.size();
    if (record.size() <= prefix || record.back() != '\0' || (record[prefix] != 't' && record[prefix] != 'c'))
      return false;
    auto digest = record.take_front(prefix);
    Summary summary(record[prefix] == 't');
    record = record.drop_front(prefix + 1);
    bool has_file = false;
    while (!record.empty()) {
      auto [key, rest] = record.split('\0');
      if (key.size() < 2 || !llvm::sys::path::is_absolute(key.drop_front()))
        return false;
      auto [it, fresh] = checked.try_emplace(key.str());
      if (fresh)
        it->second = lookup(key.front(), key.drop_front());
      if (!it->second)
        return false;
      has_file |= key.front() == 'b';
      summary.add(key, *it->second);
      record = rest;
    }
    return has_file && digest == llvm::toHex(summary.hash.final(), true);
  }

private:
  bool reusable = false;
  bool read_file = false;
  bool check_times = false;
  struct Result {
    Digest digest;
    llvm::sys::fs::UniqueID id;
    int64_t modified;
    Result(Digest digest, llvm::sys::fs::UniqueID id = {}, int64_t modified = 0)
        : digest(digest), id(id), modified(modified) {}
    bool operator!=(const Result &other) const {
      return digest != other.digest || id != other.id || modified != other.modified;
    }
  };

  // Clang uses file identity for `#pragma once`. For example, two
  // hard links to one header must give the same number. Assign the
  // numbers in saved path order. Device and inode numbers can change
  // across containers even when all paths still name the same files.
  struct Summary {
    Hash hash;
    std::map<llvm::sys::fs::UniqueID, size_t> files;
    bool check_times;

    explicit Summary(bool check_times) : check_times(check_times) {}

    void add(StringRef key, const Result &result) {
      hash.add(key, llvm::ArrayRef(result.digest));
      if (key.front() == 's') {
        hash.add(files.try_emplace(result.id, files.size()).first->second);
        if (check_times)
          hash.add(result.modified);
      }
    }
  };

  std::map<std::string, Result> observations;
  std::unordered_map<std::string, std::optional<Result>> checked;

  // Record the result that Clang received. If two calls disagree
  // during one compilation, the files changed during extraction.
  void save(char operation, const std::string &path, std::optional<Result> result) {
    if (!result || path.empty()) {
      reusable = false;
      return;
    }
    read_file |= operation == 'b';
    auto [it, fresh] = observations.try_emplace(operation + path, *result);
    if (!fresh && it->second != *result)
      reusable = false;
  }

  // A missing search directory can appear before the next extraction.
  // Keep failed lookups for absent paths. Retry the command after other
  // errors, such as a failure to read a directory.
  static std::optional<Result> missing(std::error_code error) {
    if (error == std::errc::no_such_file_or_directory || error == std::errc::not_a_directory)
      return Hash().add(error.value()).final();
    return std::nullopt;
  }

  // Record which names identify one file. A separate digest of the
  // bytes detects edits with the same size and modification time.
  static std::optional<Result> identity(const llvm::ErrorOr<Status> &status) {
    if (!status)
      return missing(status.getError());
    Hash hash;
    hash.add(status->getType(), status->getPermissions());
    // In C23, `__has_embed("data")` can distinguish an empty file
    // from a file with data without reading the file.
    if (!status->isRegularFile())
      return Result(hash.final(), status->getUniqueID());
    hash.add(status->getSize());
    return Result(hash.final(), status->getUniqueID(), status->getLastModificationTime().time_since_epoch().count());
  }

  // Check directory contents only when Clang lists the entries. For
  // example, the driver can search installed compiler versions. Sort
  // the names so a change in directory iteration order has no effect.
  static std::optional<Result> listing(FileSystem &fs, StringRef path) {
    std::error_code error;
    std::vector<std::pair<std::string, llvm::sys::fs::file_type>> entries;
    for (auto it = fs.dir_begin(path, error); !error && it != llvm::vfs::directory_iterator(); it.increment(error))
      entries.emplace_back(it->path().str(), it->type());
    if (error)
      return missing(error);
    std::sort(entries.begin(), entries.end());
    Hash hash;
    for (const auto &[name, type] : entries)
      hash.add(name, type);
    return hash.final();
  }

  static std::optional<Result> lookup(char operation, StringRef path) {
    auto fs = llvm::vfs::getRealFileSystem();
    switch (operation) {
    case 's':
      return identity(fs->status(path));
    case 'e':
      return Hash().add(fs->exists(path)).final();
    case 'r': {
      llvm::SmallString<256> result;
      if (auto error = fs->getRealPath(path, result))
        return missing(error);
      return Hash().add(StringRef(result.data(), result.size())).final();
    }
    case 'd':
      return listing(*fs, path);
    case 'b': {
      // Do not open a pipe or device that replaced a regular file.
      auto status = fs->status(path);
      if (status && status->isRegularFile())
        if (auto buffer = fs->getBufferForFile(path, -1, false))
          return Hash().add((*buffer)->getBuffer()).final();
      return std::nullopt;
    }
    default:
      return std::nullopt;
    }
  }

  // Hash the buffer that Clang parses. Reopening the file after the
  // visit could associate the facts with a later edit to the file.
  class InputFile : public File {
    IncrementalInputs &inputs;
    std::string path;
    std::unique_ptr<File> file;

  public:
    InputFile(IncrementalInputs &inputs, std::string path, std::unique_ptr<File> file)
        : inputs(inputs), path(std::move(path)), file(std::move(file)) {}
    llvm::ErrorOr<Status> status() override { return file->status(); }

    // Clang can get the physical path from the open file without
    // calling `getRealPath`. If a link changes from `first.h` to an
    // identical `second.h`, `usr_id` can assign a different ID to a
    // `static` function. Check the path before reusing its callers.
    llvm::ErrorOr<std::string> getName() override {
      auto name = file->getName();
      if (name)
        inputs.save('r', path, Hash().add(*name).final());
      else
        inputs.reusable = false;
      return name;
    }

    std::error_code close() override { return file->close(); }
    llvm::ErrorOr<std::unique_ptr<llvm::MemoryBuffer>> getBuffer(Path name, int64_t size, bool terminate,
                                                                 bool is_volatile) override {
      auto result = file->getBuffer(name, size, terminate, is_volatile);
      if (result)
        inputs.save('b', path, Hash().add((*result)->getBuffer()).final());
      else
        inputs.reusable = false;
      return result;
    }
  };

  class Tracker : public llvm::vfs::ProxyFileSystem {
    IncrementalInputs &inputs;

    // Resolve relative paths while Clang is in the build directory.
    // Keep `..` after a symbolic link. Removing `..` before the lookup
    // can select a different header.
    std::string absolute(Path path) {
      llvm::SmallString<256> name;
      path.toVector(name);
      if (getUnderlyingFS().makeAbsolute(name))
        return {};
      return name.str().str();
    }

    llvm::ErrorOr<std::unique_ptr<File>> open(Path path, bool binary) {
      auto &fs = getUnderlyingFS();
      auto file = binary ? fs.openFileForReadBinary(path) : fs.openFileForRead(path);
      auto name = absolute(path);
      if (!file) {
        inputs.save('s', name, missing(file.getError()));
        return file;
      }
      inputs.save('s', name, identity((*file)->status()));
      return std::make_unique<InputFile>(inputs, std::move(name), std::move(*file));
    }

  public:
    explicit Tracker(IncrementalInputs &inputs) : ProxyFileSystem(llvm::vfs::getRealFileSystem()), inputs(inputs) {}
    llvm::ErrorOr<std::unique_ptr<File>> openFileForRead(Path path) override { return open(path, false); }
    llvm::ErrorOr<std::unique_ptr<File>> openFileForReadBinary(Path path) override { return open(path, true); }
    llvm::ErrorOr<Status> status(Path path) override {
      auto result = getUnderlyingFS().status(path);
      inputs.save('s', absolute(path), identity(result));
      return result;
    }
    bool exists(Path path) override {
      bool result = getUnderlyingFS().exists(path);
      inputs.save('e', absolute(path), Hash().add(result).final());
      return result;
    }
    std::error_code getRealPath(Path path, llvm::SmallVectorImpl<char> &result) override {
      auto error = getUnderlyingFS().getRealPath(path, result);
      inputs.save('r', absolute(path),
                  error ? missing(error) : Result(Hash().add(StringRef(result.data(), result.size())).final()));
      return error;
    }
    llvm::vfs::directory_iterator dir_begin(Path path, std::error_code &error) override {
      auto name = absolute(path);
      inputs.save('d', name, listing(getUnderlyingFS(), name));
      return getUnderlyingFS().dir_begin(path, error);
    }
  };

  // An expansion of `__TIMESTAMP__` depends on the file time. The
  // values of `__DATE__` and `__TIME__` can also change without an
  // edit unless `SOURCE_DATE_EPOCH` fixes the compiler time.
  class TimeInputs : public clang::PPCallbacks {
    IncrementalInputs &inputs;
    clang::Preprocessor &pp;
    bool fixed;
    bool pragma = false;

  public:
    TimeInputs(IncrementalInputs &inputs, clang::Preprocessor &pp, bool fixed) : inputs(inputs), pp(pp), fixed(fixed) {}
    void MacroExpands(const clang::Token &name, const clang::MacroDefinition &macro, clang::SourceRange,
                      const clang::MacroArgs *) override {
      if (!macro.getMacroInfo()->isBuiltinMacro())
        return;
      auto spelling = name.getIdentifierInfo()->getName();
      if (spelling == "__TIMESTAMP__" || (!fixed && (spelling == "__DATE__" || spelling == "__TIME__")))
        inputs.reusable = false;
    }

    // With `#pragma GCC dependency "data"`, Clang warns when `data`
    // is newer than the file that contains the directive. Clang also
    // accepts the directive inside `_Pragma`. Check for the identifier
    // after macro expansion so both forms work. An unrelated use of
    // `dependency` with a pragma can also cause a time check.
    void PragmaDirective(clang::SourceLocation loc, clang::PragmaIntroducerKind) override {
      pragma |= !pp.getSourceManager().isInPredefinedFile(loc);
    }
    void EndOfMainFile() override {
      auto &names = pp.getIdentifierTable();
      inputs.check_times |= pragma && names.find("dependency") != names.end();
    }
  };
};
