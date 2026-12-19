/*
 * Photo Mover.app's native start program (Contents/MacOS/PhotoMover).
 *
 * Why it exists: when an app's main program is a shell script, macOS on Apple Silicon runs it
 * under Rosetta (seen on a real Mac: arch=x86_64), and a Mac without Rosetta asks to install it
 * first. And right after "Open Anyway", macOS's own relaunch sometimes can't open the script by
 * its temporary path, so bash quit silently (exit 127). This program is native for both kinds of
 * Mac (built universal: arm64 + x86_64) and only runs the real start script,
 * Contents/Resources/start.sh, with /bin/bash. If the script can't be read even after waiting a
 * few seconds, it says so in a box instead of quitting silently.
 *
 * Built on GitHub's Mac (see .github/workflows/mac-app.yml) with:
 *   clang -arch arm64 -arch x86_64 -mmacosx-version-min=11.0 -Os -o PhotoMover launcher.c
 * and committed as macapp/bin/PhotoMover (build_app.py uses it when present).
 */
#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static void say(const char *msg) {
    /* A plain box; the message is passed as an argument, never inside the script text. */
    pid_t pid = fork();
    if (pid == 0) {
        execl("/usr/bin/osascript", "osascript",
              "-e", "on run argv",
              "-e", "display dialog (item 1 of argv) with title \"Photo Mover\" buttons {\"OK\"} default button 1 with icon caution",
              "-e", "end run", msg, (char *)NULL);
        _exit(127);
    }
}

int main(int argc, char *argv[]) {
    char raw[PATH_MAX], real[PATH_MAX], dir[PATH_MAX], script[PATH_MAX + 64];
    uint32_t size = sizeof(raw);
    int tries;

    for (tries = 0; tries < 10; tries++) {
        size = sizeof(raw);
        if (_NSGetExecutablePath(raw, &size) == 0 && realpath(raw, real) != NULL) {
            strncpy(dir, real, sizeof(dir) - 1);
            dir[sizeof(dir) - 1] = '\0';
            /* .../Photo Mover.app/Contents/MacOS/PhotoMover -> .../Contents/Resources/start.sh */
            snprintf(script, sizeof(script), "%s/../Resources/start.sh", dirname(dir));
            if (access(script, R_OK) == 0) break;
        }
        sleep(1); /* just after "Open Anyway" macOS may still be setting up the app's place */
    }
    if (tries == 10) {
        say("Photo Mover could not read its own files. Please open it again. If this keeps "
            "happening, move Photo Mover into your Applications folder in Finder and open it from there.");
        sleep(1);
        return 1;
    }

    char **args = calloc((size_t)argc + 2, sizeof(char *));
    if (args == NULL) return 1;
    args[0] = "/bin/bash";
    args[1] = script;
    for (int i = 1; i < argc; i++) args[i + 1] = argv[i];
    args[argc + 1] = NULL;
    execv("/bin/bash", args);
    say("Photo Mover could not start (the Mac's bash program is missing).");
    sleep(1);
    return 1;
}
