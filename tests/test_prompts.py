"""Regression tests: load definitions only; never run the update entry point."""

import errno
import os
from pathlib import Path
import pty
import select
import shlex
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest


SOURCE = (Path(__file__).resolve().parents[1] / "aggiorna").read_text()
MARKER = "#== Cleanup:"
assert SOURCE.count(MARKER) == 1
DEFINITIONS = SOURCE.split(MARKER, 1)[0]
BASH = shutil.which("bash")


class PromptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="fedoraup-tests-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("AGGIORNA_DEBUG", "BASH_ENV", "ENV", "SUDO_PID")
            and not key.startswith("BASH_FUNC_")
        }
        self.env.update(
            PATH=f"{self.bin}{os.pathsep}{os.defpath}",
            TMPDIR=str(self.root),
            TEST_ROOT=str(self.root),
            TERM="xterm-256color",
        )
        # Fail closed if any test accidentally reaches a real system command.
        for name in (
            "sudo", "dnf", "flatpak", "fwupdmgr", "rpm", "curl",
            "systemctl", "busctl", "pkcon", "cromup",
        ):
            self.command(
                name,
                'printf "FORBIDDEN: %s\\n" "$0" >> "$TEST_ROOT/forbidden"\nexit 97',
            )

    def tearDown(self):
        self.assertFalse((self.root / "forbidden").exists(),
                         "A test reached an unmocked system command")

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\n" + textwrap.dedent(body) + "\n")
        path.chmod(0o700)
        return path

    def script(self, body):
        return DEFINITIONS + """
DEBUG_DIR=$TEST_ROOT
NO_AUTOREPAIR=1
PROMPT_TICKS=2
QUIET_TICKS=5
""" + textwrap.dedent(body)

    def bash(self, body, input=""):
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", self.script(body)],
            input=input, capture_output=True, text=True, env=self.env, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(result.stderr, "")
        return result.stdout

    def terminal(self, body, answers):
        """Reply through a real PTY only after each prompt becomes visible."""
        pid, master = pty.fork()
        if pid == 0:
            os.execve(BASH, [BASH, "--noprofile", "--norc", "-c",
                            self.script(body)], self.env)
        output = bytearray()
        answered = 0
        search_from = 0
        deadline = time.monotonic() + 8
        try:
            while time.monotonic() < deadline:
                readable, _, _ = select.select([master], [], [], 0.1)
                if not readable:
                    continue
                try:
                    chunk = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                output.extend(chunk)
                if answered < len(answers):
                    prompt, reply = answers[answered]
                    pos = output.find(prompt.encode(), search_from)
                    if pos >= 0 and b"\x1b[?25h" in output[pos:]:
                        # No redraw may overwrite the visible question while
                        # the command waits; no answer should be synthesized.
                        readable, _, _ = select.select([master], [], [], 0.25)
                        if readable:
                            extra = os.read(master, 65536)
                            output.extend(extra)
                            self.fail(f"Output changed before answering: {extra!r}")
                        os.write(master, reply.encode())
                        answered += 1
                        search_from = len(output)
            else:
                self.fail(f"Terminal test timed out: {output.decode(errors='replace')}")
            _, status = os.waitpid(pid, 0)
            pid = None
            self.assertEqual(os.waitstatus_to_exitcode(status), 0,
                             output.decode(errors="replace"))
            self.assertEqual(answered, len(answers),
                             output.decode(errors="replace"))
            return output.decode(errors="replace")
        finally:
            if pid is not None:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.waitpid(pid, 0)
            os.close(master)

    def test_recognizes_prompt_formats(self):
        prompts = [
            "Continue? [y/N]", "Perform operation? [Y|n]: ",
            "\x1b[33mContinue? [y/N]\x1b[0m", "Press ENTER to continue",
            "Premi INVIO per continuare", "PRESS RETURN", "Hit any key",
            "Premere il tasto INVIO", "Seleziona un'opzione:",
            "\x1b[2K\rChoose: ", "Choice: ", "Scelta: ", "Password:",
            "\x1b]8;;https://example.invalid\x1b\\Continue?\x1b]8;;\x1b\\",
            "\x1b]0;title\x07Continue?\x1b[0m\r",
        ]
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.bash(f"is_question {shlex.quote(prompt)}")

    def test_progress_and_blank_lines_are_not_questions(self):
        for text in ("", "   ", "\x1b[0m", "Downloading 15%", "Resolving...",
                     "Running transaction", "[1/2] Updating package 100%"):
            with self.subTest(text=text):
                self.bash(f"! is_question {shlex.quote(text)}")

    def test_normalizes_redraws_and_ignores_blank_lines(self):
        output = self.bash(r"""
            text=$'Downloading 10%\r\e[2KPremi INVIO\e[0m\r'
            clean_prompt_line text
            printf '%s\n' "$text"
            last_line=''
            remember_prompt_line $'\e[33mContinue? [y/N]\e[0m' last_line
            remember_prompt_line '' last_line
            remember_prompt_line $' \e[0m\r' last_line
            printf '%s\n' "$last_line"
            remember_prompt_line 'Downloading 15%' last_line
            printf '%s\n' "$last_line"
        """)
        self.assertEqual(output.splitlines(),
                         ["Premi INVIO", "Continue? [y/N]", "Downloading 15%"])

    def test_partial_prompt_keeps_context_without_duplicate_display(self):
        output = self.bash(r"""
            log=$TEST_ROOT/context.log
            printf 'Warning: keep the device connected\n' > "$log"
            pending='Continue? [y/N] '; stall=0; asking=0; last_line=''
            poll_prompt Test pending stall asking last_line "$log"
            (( asking == 0 )) || exit 1
            poll_prompt Test pending stall asking last_line "$log"
            (( asking == 1 )) || exit 2
            [[ -z $pending ]] || exit 3
            [[ $(wc -l < "$log") == 2 ]] || exit 4
            poll_prompt Test pending stall asking last_line "$log"
        """)
        self.assertIn("Warning: keep the device connected", output)
        self.assertIn("Continue? [y/N]", output)
        self.assertEqual(output.count("the command is asking:"), 1)
        self.assertIn("\a", output)          # una domanda vera si deve sentire

    def test_fallback_shows_unknown_menu_without_assuming_a_question(self):
        output = self.bash(r"""
            log=$TEST_ROOT/menu.log
            printf 'Choose a provider\n  1. Alpha\n  2. Beta\n' > "$log"
            pending=''; stall=0; asking=0; last_line='  2. Beta'
            for ((n=1; n<QUIET_TICKS; n++)); do
                poll_prompt Test pending stall asking last_line "$log"
                (( asking == 0 )) || exit 1
            done
            poll_prompt Test pending stall asking last_line "$log"
            (( asking == 1 ))
        """)
        for text in ("Choose a provider", "1. Alpha", "2. Beta", "otherwise wait"):
            self.assertIn(text, output)
        self.assertNotIn("the command is asking:", output)
        # un comando lento ma sano non deve suonare come un allarme
        self.assertNotIn("\a", output)

    def test_silent_command_fallback_leaves_stdin_untouched(self):
        output = self.bash(r"""
            pending=''; stall=$(( QUIET_TICKS - 1 )); asking=0; last_line=''
            poll_prompt Test pending stall asking last_line /dev/null
            IFS= read -r answer
            [[ $answer == untouched ]]
        """, input="untouched\n")
        self.assertIn("no output available yet", output)

    def test_display_removes_captured_terminal_controls(self):
        output = self.bash(r"""
            ask_begin Test $'\e[2J\e[HWarning\n\e[33mContinue? [y/N]\e[0m\n\n'
        """)
        self.assertIn("Warning", output)
        self.assertIn("Continue? [y/N]", output)
        self.assertNotIn("\x1b[2J", output)
        self.assertNotIn("\x1b[H", output)
        self.assertNotIn("\x1b[33m", output)

    def test_run_step_handles_colored_enter_prompt_and_function_hook(self):
        output = self.terminal(r"""
            mock_hook() {
                printf '\e[33mPremi INVIO per continuare\e[0m\n\n'
                IFS= read -r answer
                printf 'ANSWER=<%s>\n' "$answer"
            }
            run_step Test-step mock_hook
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("Premi INVIO per continuare", "\n")])
        self.assertIn("the command is asking:", output)
        self.assertIn("ANSWER=<>", (self.root / "Test-step.log").read_text())

    def test_run_step_external_hook_and_menu_fallback(self):
        self.command("mock-hook", """
            printf 'Choose a provider\\n  1. Alpha\\n  2. Beta\\n'
            IFS= read -r answer
            printf 'ANSWER=<%s>\\n' "$answer"
        """)
        output = self.terminal("""
            run_step Test-menu mock-hook
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("2. Beta", "2\n")])
        self.assertIn("otherwise wait", output)
        self.assertIn("ANSWER=<2>", (self.root / "Test-menu.log").read_text())

    def test_dnf_multiple_partial_prompts_resume_and_preserve_log(self):
        self.command("mock-dnf", r"""
            printf 'Warning: example transaction\n'
            printf '\e[33mFIRST? [y/N]\e[0m '
            IFS= read -r answer
            printf 'ANSWER1=<%s>\n' "$answer"
            printf 'SECOND? [y/N]\n\n'
            IFS= read -r answer
            printf 'ANSWER2=<%s>\nRunning transaction\n' "$answer"
            printf '[1/1] Upgrading example 100%% | done\n'
        """)
        self.terminal("""
            run_dnf Test-dnf Install 0 300 300 1000 mock-dnf
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("FIRST? [y/N]", "n\n"), ("SECOND? [y/N]", "y\n")])
        log = (self.root / "Test-dnf.log").read_text()
        self.assertEqual(log.count("FIRST?"), 1)
        self.assertEqual(log.count("SECOND?"), 1)
        self.assertIn("ANSWER1=<n>", log)
        self.assertIn("ANSWER2=<y>", log)
        self.assertNotIn("__RC__", log)

    def test_dnf_transaction_after_prompt_is_still_detected(self):
        self.command("mock-dnf", r"""
            printf 'Continue? [y/N] '
            IFS= read -r answer
            printf 'Running transaction\n'
            printf '[1/1] Upgrading example 100%% | done\n'
        """)
        output = self.terminal("""
            run_dnf Test-progress Install 0 300 300 1000 mock-dnf
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("Continue? [y/N]", "y\n")])
        self.assertIn("Install 1/1:", output)

    SIGNATURE_FAILURE = r'''
        printf 'Transaction failed: Signature verification failed.\n'
        printf 'OpenPGP check for package "%s-1-1.x86_64" (/var/cache/%s.rpm) from repo "%s" has failed: Import of the key didn'"'"'t help, wrong key?\n' "$1" "$1" "$2"
    '''

    def test_signature_failure_leaves_out_only_that_repo(self):
        self.command("mock-dnf", r'''
            signature_failure() {''' + self.SIGNATURE_FAILURE + r'''}
            printf '%s\n' "$*" >> "$TEST_ROOT/calls"
            case "$*" in
                *--disablerepo=vendor-b*) printf 'Running transaction\n'; exit 0;;
                *--disablerepo=vendor-a*) signature_failure pkg-b vendor-b; exit 1;;
                *) printf 'Skipping packages with broken dependencies:\n'
                   signature_failure pkg-a vendor-a; exit 1;;
            esac
        ''')
        output = self.terminal('''
            NO_AUTOREPAIR=0
            run_dnf Test-sig Install 0 300 300 1000 mock-dnf upgrade -y
            (( steps_ok == 0 && steps_fail == 1 ))
        ''', [])
        calls = (self.root / "calls").read_text().splitlines()
        self.assertEqual(calls, [
            "upgrade -y",
            "upgrade -y --disablerepo=vendor-a",
            "upgrade -y --disablerepo=vendor-a --disablerepo=vendor-b",
        ])
        self.assertIn("vendor-a: pkg-a-1-1.x86_64 failed the signature check", output)
        self.assertIn("vendor-b: pkg-b-1-1.x86_64 failed the signature check", output)
        self.assertIn("done, except: vendor-a vendor-b", output)
        # sudo is the forbidden mock here: no repair rung may have been reached.

    def test_signature_failure_never_disables_the_check(self):
        for word in ("nogpgcheck", "no-gpgchecks", "gpgcheck=0"):
            self.assertNotIn(word, SOURCE)

    def test_release_upgrade_does_not_skip_a_repo_on_signature_failure(self):
        self.command("mock-dnf", r'''
            signature_failure() {''' + self.SIGNATURE_FAILURE + r'''}
            printf '%s\n' "$*" >> "$TEST_ROOT/calls"
            signature_failure pkg-a vendor-a; exit 1
        ''')
        self.terminal('''
            run_dnf Test-sig Install 0 300 300 1000 mock-dnf system-upgrade download
            (( steps_ok == 0 && steps_fail == 1 ))
        ''', [])
        self.assertEqual((self.root / "calls").read_text().splitlines(),
                         ["system-upgrade download"])

    def test_held_back_update_is_not_a_broken_state(self):
        log = self.root / "dnf.log"
        log.write_text(
            "Skipping packages with conflicts:\n"
            " libheif x86_64 1.23.7-1.fc44 updates 2.4 MiB\n"
            "Skipping packages with broken dependencies:\n"
            " libheif-freeworld x86_64 1.21.2-3.fc44 rpmfusion-free 185.7 KiB\n"
            "Transaction failed: Signature verification failed.\n"
        )
        self.bash(f'! dnf_looks_broken "{log}"')

    def test_really_broken_states_still_trigger_the_repair(self):
        log = self.root / "dnf.log"
        for line in ("error: rpmdb open failed",
                     " - nothing provides libfoo needed by bar",
                     "Skipping packages with broken dependencies:\n"
                     "error: could not run transaction"):
            log.write_text(line + "\n")
            self.bash(f'dnf_looks_broken "{log}"')

    def test_flatpak_update_and_remove_prompts(self):
        self.command("flatpak", r"""
            [[ $1 == info ]] && exit 0     # il ref c'e' ancora
            printf '\e[33mPress ENTER to continue\e[0m\n\n'
            IFS= read -r answer
            printf 'ANSWER=<%s>\n100%%\n' "$answer"
        """)
        for mode in ("update", "remove"):
            with self.subTest(mode=mode):
                self.terminal(f"""
                    run_flatpak Test-flatpak {mode} 0 1000 org.example.Mock
                    (( steps_ok == 1 && steps_fail == 0 ))
                """, [("Press ENTER to continue", "\n")])
                self.assertIn("ANSWER=<>",
                              (self.root / "Test-flatpak.log").read_text())

    def test_firmware_prompt_with_carriage_returns(self):
        self.command("sudo", '[[ $1 == -n ]] || exit 96\nshift\nexec "$@"')
        self.command("fwupdmgr", r"""
            printf 'Downloading 50%%\r\e[33mContinue? [y/N]\e[0m\r\n\r\n'
            IFS= read -r answer
            printf 'ANSWER=<%s>\n100%%\n' "$answer"
        """)
        self.terminal("""
            run_fw Test-firmware 0 1000 mock-device
            (( steps_ok == 1 && steps_fail == 0 ))
        """, [("Continue? [y/N]", "n\n")])
        self.assertIn("ANSWER=<n>",
                      (self.root / "Test-firmware.log").read_text())

    def test_failed_sudo_is_reported_without_prompting(self):
        self.command("sudo", """
            [[ $1 == -n ]] || exit 96
            printf 'sudo: a password is required\\n' >&2
            exit 1
        """)
        output = self.bash("""
            run_fw Test-auth 0 1000 mock-device
            (( steps_ok == 0 && steps_fail == 1 ))
        """)
        self.assertIn("sudo: a password is required", output)
        self.assertNotIn("the command is asking:", output)

    def test_reboot_check_never_gets_the_terminal_stdin(self):
        """Il vero `fwupdmgr check-reboot-needed` chiede "Restart now? [y|N]" e
        aspetta. Con lo stdout in /dev/null e lo stdin sul terminale la domanda
        sparisce e lo script resta appeso sotto "controlli finali" (caso reale,
        11 set 2026). Il finto imita la regola vera: blocca se gli arriva lo
        stdin del terminale."""
        self.command("rpm", "exit 0")
        self.command("fwupdmgr", """
            if [ -t 0 ]; then
                printf 'An update requires a reboot to complete. Restart now? [y|N]: '
                IFS= read -r answer          # il vero fwupdmgr aspetta qui, per sempre
                exit 95
            fi
            exit 0
        """)
        output = self.terminal("""
            detect_reboot_needed
            printf 'REASONS=<%s>\\n' "${REBOOT_REASONS[*]}"
        """, [])
        self.assertIn("firmware update waiting to be applied at boot", output)
        self.assertNotIn("Restart now?", output)

    def test_script_questions_never_use_read_p(self):
        """`read -p` stampa il prompt solo se il *suo* stdin e' un terminale, e
        lo manda su stderr: con lo stdin altrove la domanda sparisce mentre il
        read continua ad aspettare. Qui lo stdin non e' un terminale e la
        domanda deve comparire lo stesso, senza errori su stderr."""
        code = "\n".join(l for l in DEFINITIONS.splitlines()
                         if not l.lstrip().startswith("#"))
        for forbidden in ("read -r -p", "read -p"):
            self.assertNotIn(forbidden, code,
                             f"{forbidden} e' tornato in un prompt dello script")
        output = self.bash("""
            ask_yes_no "Accetti e vuoi continuare?" && echo SI || echo NO
        """, input="y\n")
        self.assertIn("Accetti e vuoi continuare?", output)
        self.assertIn("SI", output)

    def test_failed_commands_remain_failed(self):
        self.command("mock-fail", "printf 'mock failure\\n' >&2\nexit 7")
        self.bash("""
            run_step Test-fail mock-fail
            run_dnf Test-dnf-fail Install 0 300 300 1000 mock-fail
            (( steps_ok == 0 && steps_fail == 2 ))
        """)

    def test_flatpak_delta_retry_is_preserved(self):
        self.command("flatpak", """
            [[ $1 == info ]] && exit 0        # gia' installato: si aggiorna
            printf '%s\\n' "$*" >> "$TEST_ROOT/flatpak-args"
            if [[ $* != *--no-static-deltas* ]]; then
                printf 'Decompressed delta part exceeds configured limit\\n'
                exit 1
            fi
            printf '100%%\\n'
        """)
        self.bash("""
            run_flatpak Test-delta update 0 1000 org.example.Mock
            (( steps_ok == 1 && steps_fail == 0 ))
        """)
        args = (self.root / "flatpak-args").read_text().splitlines()
        self.assertEqual(len(args), 2)
        self.assertIn("--no-static-deltas", args[1])

    def test_flatpak_remove_skips_refs_already_taken_with_their_runtime(self):
        """Togliere org.kde.Platform 6.10 si porta via anche la sua .Locale,
        che pero' e' piu' avanti nell'elenco: al suo turno flatpak diceva "No
        installed refs found" e il passo finiva rosso dopo aver fatto tutto
        (caso reale, 15 ott 2026)."""
        self.command("flatpak", r"""
            state="$TEST_ROOT/installed"
            [[ -e $state ]] || printf 'runtime/org.kde.Platform/x86_64/6.10\nruntime/org.kde.Platform.Locale/x86_64/6.10\n' >"$state"
            if [[ $1 == info ]]; then grep -qxF "$2" "$state"; exit; fi
            [[ $1 == uninstall ]] || exit 1
            ref=${!#}
            printf '%s\n' "$ref" >> "$TEST_ROOT/uninstalled"
            grep -qxF "$ref" "$state" || {
                printf 'error: No installed refs found for %s\n' "$ref" >&2; exit 1; }
            # come flatpak: il runtime se ne va con le sue estensioni
            grep -vF "${ref%/*/*}" "$state" >"$state.new"; mv "$state.new" "$state"
            printf 'Uninstall complete.\n'
        """)
        self.bash("""
            run_flatpak Test-unused remove 0 1000 \
                runtime/org.kde.Platform/x86_64/6.10 \
                runtime/org.kde.Platform.Locale/x86_64/6.10
            (( steps_ok == 1 && steps_fail == 0 ))
        """)
        self.assertEqual(
            (self.root / "uninstalled").read_text().splitlines(),
            ["runtime/org.kde.Platform/x86_64/6.10"])

    def test_flatpak_update_list_survives_a_new_runtime(self):
        """Quando un'app passa a un runtime non ancora installato, `flatpak
        update` prima di elencare qualsiasi cosa chiede se installarlo; in fase
        di sola lettura nessuno risponde e l'elenco intero viene abortito. Il
        caso reale (12 set 2026): KTorrent chiedeva org.kde.Platform 6.11 e la
        pipeline diceva "nothing to do" con dodici aggiornamenti in coda."""
        self.command("flatpak", r"""
            if [[ $1 == remote-ls ]]; then
                printf 'app/com.brave.Browser/x86_64/stable
'
                printf 'app/org.kde.ktorrent/x86_64/stable
'
                printf 'runtime/org.kde.Platform/x86_64/6.10
'
                printf 'app/com.brave.Browser/x86_64/stable
'   # doppione: un ref in due remoti
                exit 0
            fi
            # la via che faceva domande: nessuno risponde, l'elenco muore qui
            printf 'Required runtime for org.kde.ktorrent/x86_64/stable found in remote flathub
'
            printf 'Do you want to install it? [Y/n]: '
            IFS= read -r _answer
            printf 'error: requires the runtime org.kde.Platform/x86_64/6.11
' >&2
            exit 1
        """)
        output = self.bash("""
            flatpak_refs update
            printf 'LABEL=<%s>\n' "$(ref_label runtime/org.kde.Platform/x86_64/6.10)"
            printf 'LABEL=<%s>\n' "$(ref_label app/com.brave.Browser/x86_64/stable)"
        """)
        self.assertEqual(
            [line for line in output.splitlines() if not line.startswith("LABEL=")],
            ["app/com.brave.Browser/x86_64/stable",
             "app/org.kde.ktorrent/x86_64/stable",
             "runtime/org.kde.Platform/x86_64/6.10"])
        self.assertIn("LABEL=<org.kde.Platform 6.10>", output)
        self.assertIn("LABEL=<com.brave.Browser>", output)

    def test_flatpak_update_list_includes_end_of_life_runtimes(self):
        """Senza `--all` remote-ls nasconde i ref a fine vita, che pero'
        continuano a ricevere commit. Il caso reale (5 ott 2026): Discover
        mostrava freedesktop Platform 24.08 e i suoi GL.default, `aggiorna` no.
        Con `--all` arrivano anche le estensioni, che vanno scartate."""
        self.command("flatpak", r"""
            [[ $1 == remote-ls ]] || exit 1
            printf 'app/com.brave.Browser/x86_64/stable\n'
            if [[ " $* " == *" --all "* || " $* " == *" -a "* ]]; then
                printf 'runtime/org.freedesktop.Platform.GL.default/x86_64/24.08\n'
                printf 'runtime/org.freedesktop.Platform.Locale/x86_64/24.08\n'
                printf 'runtime/org.freedesktop.Platform/x86_64/24.08\n'
                printf 'runtime/org.freedesktop.Platform.Debug/x86_64/24.08\n'
                printf 'runtime/com.brave.Browser.Locale/x86_64/stable\n'
            fi
        """)
        output = self.bash("flatpak_refs update")
        self.assertEqual(
            output.splitlines(),
            ["app/com.brave.Browser/x86_64/stable",
             "runtime/org.freedesktop.Platform.GL.default/x86_64/24.08",
             "runtime/org.freedesktop.Platform/x86_64/24.08"])

    def test_flatpak_update_list_includes_missing_extensions(self):
        """remote-ls vede solo cio' che e' installato. OBS passato a
        freedesktop 26.08 voleva LinuxAudio.Plugins.CMT 26.08, che non c'era:
        Discover lo mostrava, `aggiorna` diceva "nothing to do" (caso reale,
        26 ott 2026). Quelle righe le ha solo il piano di `flatpak update`."""
        self.command("flatpak", r"""
            case $1 in
                remote-ls) printf 'app/com.brave.Browser/x86_64/stable\n'; exit 0 ;;
                --default-arch) printf 'x86_64\n'; exit 0 ;;
                update) ;;
                *) exit 1 ;;
            esac
            printf 'Looking for updates…\n\n\n'
            printf ' 1.\t   \tcom.brave.Browser\tstable\tu\tflathub\t< 120 MB\n'
            printf ' 2.\t   \torg.freedesktop.LinuxAudio.Plugins.CMT\t26.08\ti\tflathub\t< 54,3 kB\n'
            printf ' 3.\t   \torg.freedesktop.Platform.Debug\t26.08\ti\tflathub\t< 1 GB\n'
            printf '\nProceed with these changes to the system installation? [Y/n]: '
            IFS= read -r answer
            [[ $answer == n ]] || printf 'ANSWERED-%s\n' "$answer" >> "$TEST_ROOT/forbidden"
        """)
        output = self.bash("flatpak_refs update")
        self.assertEqual(
            output.splitlines(),
            ["app/com.brave.Browser/x86_64/stable",
             "runtime/org.freedesktop.LinuxAudio.Plugins.CMT/x86_64/26.08"])

    FLATPAK_TWO_REMOTES = r"""
        case $1 in
            list) printf 'system\tflathub\nsystem\tflathub\n'; exit 0 ;;
            remotes) printf 'fedora\tsystem,oci\nflathub\tsystem\n'; exit 0 ;;
            remote-ls) ;;
            *) exit 1 ;;
        esac
        printf '%s\n' "$*" >> "$TEST_ROOT/remote-ls-calls"
        remote=${!#}
        [[ $remote == fedora ]] && {
            printf 'error: Unable to load summary from remote fedora\n' >&2; exit 1; }
        n=$(grep -c . "$TEST_ROOT/remote-ls-calls")
        [[ -e $TEST_ROOT/flaky ]] && (( n == 1 )) && {
            printf 'error: Unable to load summary from remote flathub\n' >&2; exit 1; }
        [[ -e $TEST_ROOT/down ]] && {
            printf 'error: Unable to load summary from remote flathub\n' >&2; exit 1; }
        printf 'app/com.brave.Browser/x86_64/stable\napp/org.telegram.desktop/x86_64/stable\n'
    """

    def test_flatpak_update_list_survives_a_remote_that_does_not_answer(self):
        """Senza nome di remote, remote-ls abbandona l'intero elenco al primo
        remote che non risponde, e lo script diceva "nothing to do" (caso
        reale, 7 nov 2026: cinque app saltate, un minuto dopo l'avvio). Si
        interrogano solo i remote da cui e' installato qualcosa, uno per volta:
        `fedora`, che qui non fornisce niente, non viene nemmeno toccato."""
        self.command("flatpak", self.FLATPAK_TWO_REMOTES)
        output = self.bash("FP_RETRY_WAIT=0; flatpak_refs update")
        self.assertEqual(output.splitlines(),
                         ["app/com.brave.Browser/x86_64/stable",
                          "app/org.telegram.desktop/x86_64/stable"])
        self.assertEqual(
            (self.root / "remote-ls-calls").read_text().splitlines(),
            ["remote-ls --system --updates --all --columns=ref flathub"])

    def test_flatpak_update_list_retries_a_remote_once(self):
        """Un intoppo passeggero (rete appena salita) costa un secondo
        tentativo, non l'elenco."""
        self.command("flatpak", self.FLATPAK_TWO_REMOTES)
        (self.root / "flaky").touch()
        output = self.bash("FP_RETRY_WAIT=0; flatpak_refs update")
        self.assertEqual(output.splitlines(),
                         ["app/com.brave.Browser/x86_64/stable",
                          "app/org.telegram.desktop/x86_64/stable"])

    def test_flatpak_unreachable_remote_is_reported_not_silent(self):
        """Un remote che non risponde nemmeno al secondo tentativo non diventa
        "nothing to do": il passo Flatpak lo dice e non e' verde."""
        self.command("flatpak", self.FLATPAK_TWO_REMOTES)
        (self.root / "down").touch()
        output = self.bash("""
            FP_RETRY_WAIT=0
            mapfile -t got < <(flatpak_refs update)
            printf 'GOT=<%s>\\n' "${got[@]}"
            FU_UNREACH=(flathub)
            run_flatpak Test-update update 0 1000
            printf 'OK=%d FAIL=%d\\n' "$steps_ok" "$steps_fail"
        """)
        self.assertIn("GOT=<!flathub>", output)
        self.assertIn("not checked", output)
        self.assertIn("remote flathub did not answer", output)
        self.assertIn("OK=0 FAIL=1", output)

    def self_update_setup(self, published, installed="#!/bin/bash\necho vecchio\n"):
        """Finti curl (scarica `published`, o fallisce se None) e sudo (esegue
        il comando togliendo -n); lo script "installato" sta in TEST_ROOT."""
        (self.root / "installed").write_text(installed)
        if published is None:
            self.command("curl", 'echo "$*" >> "$TEST_ROOT/curl-calls"; exit 7')
        else:
            (self.root / "published").write_text(published)
            self.command("curl", r"""
                echo "$*" >> "$TEST_ROOT/curl-calls"
                while (( $# )); do [[ $1 == -o ]] && { cp "$TEST_ROOT/published" "$2"; exit 0; }; shift; done
                exit 2
            """)
        self.command("sudo", r"""
            [[ $1 == -n ]] && shift
            echo "$*" >> "$TEST_ROOT/sudo-calls"
            case $1 in
                chown|restorecon) exit 0 ;;                     # servirebbe root
                install) shift 5; exec install "$@" ;;          # via "-o root -g root"
            esac
            "$@"
        """)
        # Proprietario finto: i file del banco sono dell'utente che lo lancia.
        self.command("stat", 'echo "${FAKE_OWNER:-0}"')
        self.command("restorecon", "exit 97")
        return """
            SELF_PATH=$TEST_ROOT/installed
            SELF_RUNNING=$TEST_ROOT/installed
            self_update; printf 'RC=%d UPDATE=<%s> OK=%d FAIL=%d\\n' $? "$SCRIPT_UPDATE" "$steps_ok" "$steps_fail"
        """

    def test_self_update_installs_a_new_version_and_asks_to_relaunch(self):
        """Passo 0: una versione diversa su GitHub si installa subito e il
        chiamante deve rilanciarla, cosi' il giro lo fa la versione nuova (il
        7 nov 2026 la correzione dei Flatpak e' entrata solo a fine giro)."""
        body = self.self_update_setup("#!/bin/bash\necho nuovo\n")
        output = self.bash(body)
        self.assertIn("RC=10", output)
        self.assertEqual((self.root / "installed").read_text(), "#!/bin/bash\necho nuovo\n")
        self.assertTrue(os.access(self.root / "installed", os.X_OK))
        self.assertEqual(oct((self.root / "installed").stat().st_mode & 0o777), "0o755")

    def test_self_update_installs_as_root(self):
        """`sudo mv` lasciava lo script all'utente, riscrivibile senza password
        da qualunque suo programma (visto il 19 dic 2026)."""
        self.bash(self.self_update_setup("#!/bin/bash\necho nuovo\n"))
        calls = (self.root / "sudo-calls").read_text()
        self.assertRegex(calls, r"^install -o root -g root -m 755 \S+ \S+/installed\n$")
        self.assertEqual(list(self.root.glob("tmp.*")), [])

    def test_self_update_repairs_a_copy_owned_by_the_user(self):
        """Anche subito dopo il rilancio: la copia con la correzione l'ha messa
        li' la versione vecchia."""
        for relaunched in ("", "AGGIORNA_RELAUNCHED=$$\n"):
            with self.subTest(relaunched=relaunched):
                body = self.self_update_setup("#!/bin/bash\necho vecchio\n")
                (self.root / "sudo-calls").unlink(missing_ok=True)
                self.assertIn("RC=0", self.bash("export FAKE_OWNER=1000\n" + relaunched + body))
                calls = (self.root / "sudo-calls").read_text()
                self.assertIn(f"chown root:root {self.root}/installed", calls)
                self.assertIn(f"chmod 755 {self.root}/installed", calls)
                self.assertIn("restorecon", calls)

    def test_self_update_same_version_goes_on(self):
        body = self.self_update_setup("#!/bin/bash\necho vecchio\n")
        output = self.bash(body)
        self.assertIn("RC=0 UPDATE=<already up to date> OK=1 FAIL=0", output)
        self.assertFalse((self.root / "sudo-calls").exists())

    def test_self_update_never_installs_a_broken_download(self):
        """Un download troncato o che non e' uno script non sostituisce mai
        quello buono."""
        for broken in ("#!/bin/bash\nif true; then\n", "<html>404</html>\n", ""):
            with self.subTest(broken=broken):
                body = self.self_update_setup(broken)
                output = self.bash(body)
                self.assertIn("RC=0 UPDATE=<error ✗>", output)
                self.assertIn("FAIL=1", output)
                self.assertEqual((self.root / "installed").read_text(), "#!/bin/bash\necho vecchio\n")
                self.assertFalse((self.root / "sudo-calls").exists())

    def test_self_update_without_network_goes_on(self):
        body = self.self_update_setup(None)
        output = self.bash(body)
        self.assertIn("RC=0 UPDATE=<not checked> OK=1 FAIL=0", output)
        self.assertIn("GitHub unreachable", output)

    def test_self_update_after_relaunch_does_not_loop(self):
        """Dopo `exec` il PID e' lo stesso: la versione nuova si riconosce e
        non si riaggiorna. Un valore con un altro PID non conta."""
        body = self.self_update_setup("#!/bin/bash\necho ancora-piu-nuovo\n")
        output = self.bash("AGGIORNA_RELAUNCHED=$$\n" + body)
        self.assertIn("RC=0 UPDATE=<updated ✓> OK=1", output)
        self.assertFalse((self.root / "curl-calls").exists())
        output = self.bash("AGGIORNA_RELAUNCHED=1\n" + body)
        self.assertIn("RC=10", output)

    def test_self_update_leaves_a_local_copy_alone(self):
        """`./aggiorna` lanciato dal repo non viene sostituito a meta' prova."""
        body = self.self_update_setup("#!/bin/bash\necho nuovo\n").replace(
            "SELF_RUNNING=$TEST_ROOT/installed", "SELF_RUNNING=$TEST_ROOT/copia-locale")
        output = self.bash(body)
        self.assertIn("RC=0 UPDATE=<skipped (local copy)>", output)
        self.assertFalse((self.root / "curl-calls").exists())
        self.assertEqual((self.root / "installed").read_text(), "#!/bin/bash\necho vecchio\n")

    def test_relaunch_notice_counts_down_before_restarting(self):
        """Prima del rilancio l'utente legge perche' lo schermo ripartira', con
        un conto alla rovescia visibile (richiesta dell'utente, 7 nov 2026)."""
        start = time.monotonic()
        output = self.bash("RELAUNCH_WAIT=2; relaunch_notice")
        self.assertGreaterEqual(time.monotonic() - start, 1.9)
        self.assertIn("aggiorna was updated", output)
        self.assertIn("restarts by itself", output)
        self.assertLess(output.index("Restarting in \x1b[1m 2"), output.index("Restarting in \x1b[1m 1"))
        self.assertIn("Restarting now", output)
        self.assertEqual(SOURCE.count("\nRELAUNCH_WAIT=10\n"), 1)

    def inhibitors(self, busy_calls, mode="block", what="idle:sleep:shutdown"):
        """Finto busctl: per `busy_calls` chiamate c'e' anche il blocco di akmods,
        nel formato vero di `busctl call ... ListInhibitors` (systemd 262)."""
        self.command("busctl", f"""
            echo x >> "$TEST_ROOT/busctl-calls"
            others='"sleep" "UPower" "Pause device polling" "delay" 0 32220 "handle-power-key:handle-lid-switch" "PowerDevil" "KDE handles power events" "block" 1000 4919'
            if (( $(wc -l < "$TEST_ROOT/busctl-calls") <= {busy_calls} )); then
                echo "a(ssssuu) 3 $others \\"{what}\\" \\"akmods\\" \\"Akmods Transaction running\\" \\"{mode}\\" 0 101687"
            else
                echo "a(ssssuu) 2 $others"
            fi
        """)

    def test_reboot_waits_for_akmods_then_goes(self):
        """Riavviare mentre akmods compila veniva rifiutato da systemd (e prima
        della 257 interrompeva la compilazione): si aspetta, poi si riavvia."""
        self.inhibitors(2)
        output = self.terminal("do_reboot eval 'echo REBOOT-CMD $(wc -l < $TEST_ROOT/busctl-calls)'", [])
        self.assertIn("akmods: Akmods Transaction running", output)
        self.assertNotIn("PowerDevil", output)
        self.assertIn("REBOOT-CMD 3", output)
        self.assertLess(output.index("Waiting"), output.index("REBOOT-CMD"))

    def test_reboot_is_immediate_when_nothing_blocks(self):
        for mode, what in (("delay", "shutdown"), ("block", "sleep")):
            with self.subTest(mode=mode, what=what):
                self.inhibitors(99, mode, what)
                output = self.bash("do_reboot echo REBOOT-CMD")
                self.assertIn("REBOOT-CMD", output)
                self.assertNotIn("Waiting", output)

    def test_reboot_wait_can_be_given_up(self):
        self.inhibitors(9999)
        output = self.terminal("""
            RESET+=$'\\e[?25h'      # il segnale che il banco aspetta per rispondere
            do_reboot echo REBOOT-CMD && exit 9
            echo GIVEN-UP
        """, [("press q", "q")])
        self.assertIn("GIVEN-UP", output)
        self.assertNotIn("REBOOT-CMD", output)

    def test_reboot_refused_waits_again_or_reports(self):
        """Blocco nato fra il controllo e il comando: si riaspetta. Comando
        fallito senza blocchi: lo si dice, e lo script non esce come se nulla fosse."""
        self.command("busctl", """
            [ -f "$TEST_ROOT/busy" ] || exit 0
            rm "$TEST_ROOT/busy.2" 2>/dev/null || rm "$TEST_ROOT/busy"
            echo 'a(ssssuu) 1 "shutdown" "akmods" "Akmods Transaction running" "block" 0 1'
        """)
        output = self.bash("""
            try() { n=$((n+1)); echo "TRY $n"; (( n > 1 )) || { touch $TEST_ROOT/busy $TEST_ROOT/busy.2; return 1; }; }
            do_reboot try; echo "RC $?"
            do_reboot false; echo "RC $?"
        """)
        self.assertIn("TRY 2", output)
        self.assertIn("RC 0", output)
        self.assertIn("could not be started", output)
        self.assertIn("RC 1", output)

    def test_reboot_never_overrides_inhibitors(self):
        code = "\n".join(l for l in SOURCE.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotRegex(code, r"reboot (-i|--force|-f)\b|check-inhibitors")
        main = code.split("detect_reboot_needed || true", 1)[1]
        self.assertNotRegex(main, r"(?m)^\s*sudo .*reboot")

    def test_main_flow_runs_self_update_before_planning(self):
        """Il passo 0 viene dopo password e keep-alive, prima del piano; in
        fondo non resta un secondo autoaggiornamento."""
        main = SOURCE.split("#== START", 1)[1]
        self.assertLess(main.index("sudo -v"), main.index("self_update"))
        self.assertLess(main.index("self_update"), main.index("plan_phase"))
        self.assertNotIn("githubusercontent", main)
        self.assertIn('exec "$SELF_PATH" "$@"', main)
        self.assertLess(main.index("relaunch_notice"), main.index('exec "$SELF_PATH"'))

    def test_flatpak_update_installs_refs_not_yet_there(self):
        """Un'estensione che manca non si puo' aggiornare: `flatpak update`
        la rifiuta perche' non e' installata, serve install. Se un ref
        precedente se l'e' portata dietro, resta un update che non fa niente."""
        self.command("flatpak", r"""
            state="$TEST_ROOT/installed"
            [[ -e $state ]] || printf 'app/com.obsproject.Studio/x86_64/stable\n' >"$state"
            if [[ $1 == info ]]; then grep -qxF "$2" "$state"; exit; fi
            printf '%s\n' "$1 ${!#}" >> "$TEST_ROOT/flatpak-ops"
            case $1 in
                update) grep -qxF "${!#}" "$state" || {
                            printf 'error: %s not installed\n' "${!#}" >&2; exit 1; } ;;
                install) printf '%s\n' "${!#}" >>"$state" ;;
                *) exit 1 ;;
            esac
            printf '100%%\n'
        """)
        self.bash("""
            run_flatpak Test-install update 0 1000 \
                app/com.obsproject.Studio/x86_64/stable \
                runtime/org.freedesktop.LinuxAudio.Plugins.CMT/x86_64/26.08
            (( steps_ok == 1 && steps_fail == 0 ))
        """)
        self.assertEqual(
            (self.root / "flatpak-ops").read_text().splitlines(),
            ["update app/com.obsproject.Studio/x86_64/stable",
             "install runtime/org.freedesktop.LinuxAudio.Plugins.CMT/x86_64/26.08"])

    def test_flatpak_unused_list_gives_full_refs(self):
        """`uninstall --unused` mostra id e branch separati: col solo id
        flatpak chiedeva quale fra le Locale 6.10, 6.11 e 5.15-25.08
        togliere e la rimozione abortiva (caso reale, 15 ott 2026)."""
        self.command("flatpak", r"""
            if [[ $1 == uninstall ]]; then
                printf '\n\n 1.\t   \torg.kde.Platform\t6.10\tr\n'
                printf ' 2.\t   \torg.kde.Platform.Locale\t6.10\tr\n'
                printf '\nProceed with these changes to the system installation? [Y/n]: '
                exit 0
            fi
            [[ $1 == list ]] || exit 1
            printf 'org.kde.Platform/x86_64/6.10\n'
            printf 'org.kde.Platform/x86_64/6.11\n'
            printf 'org.kde.Platform.Locale/x86_64/5.15-25.08\n'
            printf 'org.kde.Platform.Locale/x86_64/6.10\n'
            printf 'org.kde.Platform.Locale/x86_64/6.11\n'
        """)
        output = self.bash("flatpak_refs unused")
        self.assertEqual(
            output.splitlines(),
            ["runtime/org.kde.Platform/x86_64/6.10",
             "runtime/org.kde.Platform.Locale/x86_64/6.10"])

    def test_main_dnf_calls_keep_command_argument_positions(self):
        calls = "\n".join(line for line in SOURCE.splitlines()
                          if line.startswith("run_dnf "))
        self.assertEqual(len(calls.splitlines()), 2)
        self.bash("""
            run_dnf() {
                shift 6
                [[ $1 == sudo && $2 == -n ]] || exit 1
                [[ ${!#} == -y ]] || exit 2
            }
        """ + calls)


if __name__ == "__main__":
    unittest.main()
