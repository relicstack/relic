#pragma once

#include <cstddef>

// clang-format off
// Add each new fact relation to `RELIC_RELATIONS`. The same list defines
// the `Rel` values and the file names in `kRelName`. Both expansions keep
// the same order so `FactWriter` writes each row to the correct file.
// Match each name to the schema. Most relations use tab-separated
// rows. Use JSON for `const_values` to preserve string values.
#define RELIC_RELATIONS(X)                                                    \
  X(functions) X(func_decls) X(func_params) X(decl_refs_func) X(variables)    \
  X(calls) X(call_args) X(decl_refs_var) X(var_inits) X(assigns) X(returns)   \
  X(expr_child) X(files) X(locations) X(expr_text) X(indirect_calls)          \
  X(member_refs) X(subscript_refs) X(modifies) X(exprs) X(stmts)              \
  X(stmt_child) X(stmt_role) X(jump) X(blockscope) X(cfg_edge)                \
  X(decl_stmt_vars) X(expr_types) X(const_values) X(types) X(func_ret)        \
  X(derived_types) X(builtin_types) X(array_sizes) X(user_types)              \
  X(func_ret_types) X(func_param_types) X(user_type_sizes) X(written_type)    \
  X(fields) X(bit_fields) X(enum_constants) X(pointer_sizes) X(type_uses)     \
  X(decl_specifiers) X(attributes) X(static_asserts) X(casts) X(macros)       \
  X(includes) X(preproc_conds) X(macro_uses) X(macro_undefs)                  \
  X(macro_generated) X(pragmas) X(embeds) X(var_decls) X(field_inits)         \
  X(element_inits) X(macro_args_pre) X(macro_args_post) X(vla_sizes)          \
  X(attribute_args) X(builtin_functions) X(comments) X(comment_binding)        \
  X(folders) X(compilations) X(compilation_args) X(compilation_node_ranges)   \
  X(decl_refs_enum_const)                                                     \
  X(typeof_exprs) X(typeof_types)                                             \
  X(vector_sizes) X(scalable_vectors) X(block_literals) X(var_decl_autos)     \
  X(complex_sizes)                                                            \
  X(func_prototypes)                                                          \
  X(typedefs) X(typedef_decls) X(typedef_uses)                                \
  X(macro_parents)                                                            \
  X(diagnostics)                                                              \
  X(param_array_bounds)                                                       \
  X(array_dimensions)                                                         \
  X(param_decls)                                                              \
  X(decl_stmt_decls)                                                          \
  X(func_decl_typedefs)                                                       \
  X(expr_reuse)                                                               \
  X(macro_generated_by)                                                       \
  X(expr_macro_tokens)                                                        \
  X(directives) X(line_directives)                                            \
  X(attribute_arg_names) X(attribute_arg_constants) X(attribute_arg_types) X(attribute_arg_exprs)\
  X(nonnull_params)                                                           \
  X(compilation_original_args)                                                \
  X(file_folders) X(folder_parents)                                           \
  X(macro_token_spellings) X(macro_arg_locations)                             \
  X(type_qualifiers)                                                          \
  X(decl_site_specifiers)                                                     \
  X(type_trait_operands)                                                      \
  X(generic_selections) X(generic_associations)                               \
  X(extractor_builds)                                                         \
  X(project_roots)                                                            \
  X(compilation_languages)                                                    \
  X(compilation_timings)                                                      \
  X(tag_decls) X(type_decl_scopes)                                            \
  X(typedef_forms)                                                            \
  X(line_counts)                                                              \
  X(generated_nodes)                                                          \
  X(expr_owners)                                                              \
  X(linker_symbols)                                                           \
  X(attribute_arg_labels)                                                     \
  X(precompiled_headers)                                                      \
  X(offset_steps)                                                             \
  X(offset_fields) X(cfg_nodes) X(cfg_decls) X(field_accesses)                \
  X(var_decl_types) X(param_decl_types) X(func_decl_returns) X(decl_names)   \
  X(expr_type_uses)                                                           \
  X(value_reads)                                                              \
  X(compound_types)                                                           \
  X(param_decl_aliases)                                                       \
  X(return_aliases)                                                           \
  X(tag_decl_forms)                                                           \
  X(stmt_expr_values)                                                         \
  X(record_layouts) X(record_fields)                                          \
  X(record_traits)                                                            \
  X(header_entries)                                                           \
  X(member_decls) X(type_decl_functions) X(predefined_names)                  \
  X(func_decl_types) X(func_variadic_types)                                   \
  X(macro_dependencies) X(field_macro_tokens)                                 \
  X(decl_type_uses) X(type_use_child) X(attribute_type_uses)

enum class Rel {
#define X(name) name,
  RELIC_RELATIONS(X)
#undef X
  count
};

static constexpr const char *kRelName[] = {
#define X(name) #name,
  RELIC_RELATIONS(X)
#undef X
};
// clang-format on

static_assert(sizeof(kRelName) / sizeof(*kRelName) == static_cast<size_t>(Rel::count),
              "kRelName is out of sync with enum Rel");
