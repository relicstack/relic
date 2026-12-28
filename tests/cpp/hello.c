#include <stdlib.h>

const char *get(char **argv) { return argv[1]; }   // source: argv

int main(int argc, char **argv) {
    const char *cmd = get(argv);
    system(cmd);                                    // sink: system()  <-- finding
    return 0;
}
