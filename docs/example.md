# Explore the TPM 2.0 source code

Microsoft's [TPM 2.0 reference implementation](https://github.com/microsoft/ms-tpm-20-ref/tree/ee21db0a941decd3cac67925ea3310873af60ab3)
builds a simulator, a platform library and the TPM library. This example
starts in the simulator's `main` and finds a function defined in another
part of the project.

## Run the example

Follow the [Docker quickstart](../README.md#install-the-launcher) to pull
the image and save `relic`. Save [`tpm.sh`](https://raw.githubusercontent.com/relicstack/relic/main/scripts/relic-project-onboarding/tpm.sh)
in the same directory. Run the script there.

```sh
RELIC_IMAGE=ghcr.io/relicstack/relic:main TPM_DB=tpm-db bash tpm.sh
```

## How the example works

The [script](../scripts/relic-project-onboarding/tpm.sh) downloads a
specific revision of the TPM project. It builds the code without running
the simulator.

1. The script copies the full project to `/tmp/tpm-work` inside the container.
2. The build starts in `TPMCmd`, which contains the build scripts for the
   simulator, platform library and TPM library. Bear records the compiler
   commands in `compile_commands.json`.
3. Relic uses those commands to extract facts from the C files in the
   build. It saves the database in `tpm-db` on your computer.
4. The script runs `find_function` and `get_callers`. It reports an error
   if it cannot find the definition of `TPM_Manufacture` or a call from
   the simulator's `main` function.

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
The three rows refer to three calls in the same function. The line
numbers distinguish the calls even though the caller and target are
the same.
The paths refer to the temporary copy inside Docker. Function records
include declarations, so the count can exceed the number of definitions.

## Reuse the database

Save [`get_callees.dl`](https://raw.githubusercontent.com/relicstack/relic-queries/main/queries/get_callees.dl)
beside `relic`. Run the query to list the functions that `TPM_Manufacture` calls.

```sh
./relic query get_callees.dl --db tpm-db --input target_name=TPM_Manufacture
```
