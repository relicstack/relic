# Explore the TPM 2.0 Source-code

Microsoft's [TPM 2.0 reference implementation](https://github.com/microsoft/ms-tpm-20-ref/tree/ee21db0a941decd3cac67925ea3310873af60ab3)
builds a simulator, a platform library and the TPM library. This example
starts in the simulator's `main` and finds a function defined in another
part of the project.

## Run the example

From the engine checkout, build the Relic image once.

```sh
make docker
export TPM_DB="$(mktemp -d)/db"
./scripts/relic-project-onboarding/tpm.sh
```

If you omit `TPM_DB`, the script creates a fresh directory under
`tests/oracle/` and prints its path. To use a checkout you already have,
run `TPM_SRC=/path/to/ms-tpm-20-ref ./scripts/relic-project-onboarding/tpm.sh`.
Use a fresh `TPM_DB` or unset it before a second run.

The [script](../scripts/relic-project-onboarding/tpm.sh) pins the upstream
revision. It installs the build tools in a Docker layer, then runs the
following steps.

1. Copy the full project checkout into `/tmp/tpm-work` inside the container.
   A local checkout stays mounted read-only.
2. Start the build in `TPMCmd`, the directory that contains the build
   scripts for the simulator, platform library and TPM library. Bear records
   the compiler commands in `compile_commands.json`.
3. Use the project root and those commands to extract the C files compiled
   by this build. Write the database to the host.
4. Run `find_function` and `get_callers`. The script fails if it cannot find
   the definition or a call from the simulator entry point.

The example builds the code without running it.

## Check the result

The pinned revision has 231 C files. Its OpenSSL build compiles 229 of
them. The two files for the alternative wolfSSL backend are in the copy
but outside this build.

```text
229 source files, 1372 function records
TPM_Manufacture defined at /tmp/tpm-work/TPMCmd/tpm/src/support/Manufacture.c:24
main calls TPM_Manufacture at /tmp/tpm-work/TPMCmd/Simulator/src/TPMCmds.c:240
main calls TPM_Manufacture at /tmp/tpm-work/TPMCmd/Simulator/src/TPMCmds.c:249
main calls TPM_Manufacture at /tmp/tpm-work/TPMCmd/Simulator/src/TPMCmds.c:255
```

Compare [the three calls](https://github.com/microsoft/ms-tpm-20-ref/blob/ee21db0a941decd3cac67925ea3310873af60ab3/TPMCmd/Simulator/src/TPMCmds.c#L240-L255)
with [the definition](https://github.com/microsoft/ms-tpm-20-ref/blob/ee21db0a941decd3cac67925ea3310873af60ab3/TPMCmd/tpm/src/support/Manufacture.c#L24).
Each call site gets its own row even though they share a caller and a target.
The paths refer to the temporary copy inside Docker. Function records
include declarations, so the count can exceed the number of definitions.

## Reuse the database

List the functions called by `TPM_Manufacture` without rebuilding the project.

```sh
docker run --rm --user "$(id -u):$(id -g)" -v "$TPM_DB:/db:ro" relic:latest \
  query queries/queries/get_callees.dl --db /db --input target_name=TPM_Manufacture
```
