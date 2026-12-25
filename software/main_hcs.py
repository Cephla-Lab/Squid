# set QT_API environment variable
import argparse
import logging
import os
import signal
import sys

# Squid runs on PyQt6 only. Set before the first qtpy import, which fixes the binding.
os.environ["QT_API"] = "pyqt6"

# qt libraries
from qtpy.QtCore import Qt
from qtpy.QtWidgets import *
from qtpy.QtGui import *

import squid.logging

squid.logging.setup_uncaught_exception_logging()

# app specific libraries
import control.gui_hcs as gui
from control._def import USE_TERMINAL_CONSOLE, ENABLE_MCP_SERVER_SUPPORT, CONTROL_SERVER_HOST, CONTROL_SERVER_PORT
import control._def
import control.theme
import control.utils
import control.microcontroller
import control.microscope
from control.single_instance import acquire_single_instance_lock
from control.startup_homing import StartupHomingDeclined
from control.widgets_homing import confirm_nosepiece_lowered

# Import auto-migration function
from tools.migrate_acquisition_configs import run_auto_migration


if USE_TERMINAL_CONSOLE:
    from control.console import ConsoleThread

if ENABLE_MCP_SERVER_SUPPORT:
    from control.microscope_control_server import MicroscopeControlServer, python_exec_enabled_at_startup
    from control.widgets_claude import (
        ClaudeApiKeyDialog,
        add_python_exec_menu_actions,
        load_claude_api_key_from_cache,
    )
    import shlex
    import subprocess
    import shutil
    import tempfile


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--simulation", help="Run the GUI with simulated hardware.", action="store_true")
    parser.add_argument("--live-only", help="Run the GUI only the live viewer.", action="store_true")
    parser.add_argument("--verbose", help="Turn on verbose logging (DEBUG level)", action="store_true")
    parser.add_argument(
        "--start-server", help="Auto-start the MCP control server for programmatic control", action="store_true"
    )
    parser.add_argument(
        "--enable-python-exec",
        help="With --start-server: start with the MCP python_exec command enabled, without the confirmation dialog "
        "(e.g. for an unattended relaunch). Whoever can reach the control server (by default only this computer) can "
        "then run Python in Squid.",
        action="store_true",
    )
    parser.add_argument(
        "--skip-init",
        help="Skip hardware initialization and homing (for restart after settings change)",
        action="store_true",
    )
    args = parser.parse_args()
    if args.enable_python_exec and not args.start_server:
        parser.error("--enable-python-exec needs --start-server")
    if args.enable_python_exec and not ENABLE_MCP_SERVER_SUPPORT:
        parser.error("--enable-python-exec: MCP support is off (enable_mcp_server_support in the machine .ini)")

    # This GUI embeds several napari viewers (Live, Multichannel, Mosaic), each
    # backed by its own vispy/OpenGL canvas, in a single process. Multiple vispy
    # canvases must share one OpenGL context or vispy misroutes GLIR draw commands
    # between them and rendering fails with "Cannot SIZE object N because it does
    # not exist" (the mosaic image never appears). This attribute MUST be set
    # before the QApplication is constructed. See napari's multiple-viewer example.
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts, True)

    # Construct QApplication first so the single-instance check can show a
    # QMessageBox before any other startup side effects (logging, migration).
    app = QApplication(["Squid"])
    app.setStyle("Fusion")
    try:
        control.theme.install(app, control.theme.load_theme_choice())
    except Exception:
        # The look is never a reason not to start: fall back to Classic (no stylesheet, default palette).
        squid.logging.get_logger("main_hcs").exception("Could not apply the UI theme; starting in Classic")
        try:
            control.theme.install(app, "classic")
        except Exception:
            squid.logging.get_logger("main_hcs").exception("Could not restore the Classic look either")
    app.setWindowIcon(QIcon("icon/cephla_logo.ico"))

    # Single-instance check before file logging or migration so a losing
    # second instance does not interleave log output or race the migration.
    # --skip-init: restarted from inside Squid, and the old process may still be on its way out.
    lock_result = acquire_single_instance_lock(wait_s=10.0 if args.skip_init else 0.0)
    if lock_result.lock is None:
        if lock_result.busy:
            QMessageBox.critical(
                None,
                "Squid Already Running",
                "Another instance of Squid is already running on this computer.\n\n"
                "Please close the existing Squid window before starting a new one.\n\n"
                f"If you believe this is an error, you can delete the lock file at:\n{lock_result.path}",
            )
        else:
            QMessageBox.critical(
                None,
                "Could Not Start Squid",
                f"Failed to create the lock file at:\n{lock_result.path}\n\n"
                "Check that the temp directory is writable.",
            )
        sys.exit(1)
    instance_lock = lock_result.lock
    # main_hcs.py exits via os._exit(), which skips destructors. aboutToQuit
    # fires before app.exec_() returns, so unlock() runs and the lock file is
    # removed on a normal exit.
    app.aboutToQuit.connect(instance_lock.unlock)

    log = squid.logging.get_logger("main_hcs")

    if args.verbose:
        log.info("Turning on debug logging.")
        squid.logging.set_stdout_log_level(logging.DEBUG)

    if not squid.logging.add_file_logging(f"{squid.logging.get_default_log_directory()}/main_hcs.log"):
        log.error("Couldn't setup logging to file!")
        sys.exit(1)

    # A long garbage collection stops every thread, and hardware waits time out meanwhile: put it in the log.
    gc_pause_logger = squid.logging.GcPauseLogger()
    gc_pause_logger.start()

    log.info(f"Squid Repository State: {control.utils.get_squid_repo_state_description()}")
    import qtpy

    log.info(f"Qt binding: {qtpy.API_NAME}, Qt {qtpy.QT_VERSION}")

    # Auto-migrate legacy acquisition configurations if present
    run_auto_migration()

    # This allows shutdown via ctrl+C even after the gui has popped up.
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    try:
        microscope = control.microscope.Microscope.build_from_global_config(
            args.simulation,
            skip_init=args.skip_init,
            # Piezo-only: the stop sign, asked before startup moves anything (only when it will home X and Y, or move an
            # objective changer)
            confirm_objective_lowered=lambda stage_homes: confirm_nosepiece_lowered(
                None, decline_text="Quit Squid", stage_homes=stage_homes
            ),
        )
    except StartupHomingDeclined:
        # The microscope closed its hardware; nothing homed. os._exit, as at the end: threads may still be winding down.
        log.info("Startup homing declined at the stop sign: quitting.")
        instance_lock.unlock()
        logging.shutdown()
        os._exit(0)
    except control.microcontroller.LimitSwitchConfigError as e:
        # Invalid [LIMIT_SWITCHES], or firmware too old to apply it: do not start with the limit switches read
        # wrong. The message says which.
        log.error(str(e))
        QMessageBox.critical(None, "Limit-switch configuration", str(e))
        instance_lock.unlock()
        sys.exit(1)
    win = gui.HighContentScreeningGui(
        microscope=microscope,
        is_simulation=args.simulation,
        live_only_mode=args.live_only,
        skip_init=args.skip_init,
    )

    menu_bar = win.menuBar()  # its Utils menu is built by the GUI

    # Show startup warning if simulated disk I/O mode is enabled
    if control._def.SIMULATED_DISK_IO_ENABLED:
        QMessageBox.warning(
            None,
            "Development Mode Active",
            "SIMULATED DISK I/O IS ENABLED\n\n"
            "Images are encoded to memory (exercises RAM/CPU) but NOT saved to disk.\n"
            f"Simulated write speed: {control._def.SIMULATED_DISK_IO_SPEED_MB_S} MB/s\n\n"
            "This mode is for development/testing only.\n\n"
            "To disable: Settings > Settings... > Dev tab",
            QMessageBox.Ok,
        )

    win.showMaximized()

    if USE_TERMINAL_CONSOLE:
        console_locals = {"microscope": win.microscope}
        console_thread = ConsoleThread(console_locals)
        console_thread.start()

    if ENABLE_MCP_SERVER_SUPPORT:
        # Create control server but don't start it yet (on-demand)
        control_server = MicroscopeControlServer(
            microscope=microscope,
            host=CONTROL_SERVER_HOST,
            port=CONTROL_SERVER_PORT,
            multipoint_controller=win.multipointController,
            scan_coordinates=win.scanCoordinates,
            gui=win,
        )
        win.control_server = control_server
        # Ensure clean shutdown of control server socket on app exit
        app.aboutToQuit.connect(control_server.stop)

        core_service = None
        core_rest_server = None
        if control._def.CORE_SERVICE_ENABLED:
            try:
                from pathlib import Path

                from squid_service.config import ServiceConfig
                from squid_service.gui_bridge import GuiBridge
                from squid_service.rest.app import create_app
                from squid_service.rest.server import CoreServiceServer
                from squid_service.service import SquidCoreService

                _service_config = ServiceConfig.from_def()
                core_service = SquidCoreService(
                    microscope=microscope,
                    multipoint_controller=win.multipointController,
                    scan_coordinates=win.scanCoordinates,
                    gui_bridge=GuiBridge(win),
                    simulation=args.simulation,
                    job_persist_path=Path("cache/last_job.json"),
                    methods_dir=Path(_service_config.methods_dir),
                )
                core_rest_server = CoreServiceServer(
                    create_app(core_service, _service_config), _service_config.host, _service_config.port
                )
                app.aboutToQuit.connect(core_rest_server.stop)
            except Exception as e:
                log.error(f"Core service setup failed; REST API unavailable: {e}")

        def sync_core_service_python_exec(*_):
            """The core service's python_exec is on exactly while the control server's is."""
            if core_service is not None:
                core_service.set_python_exec_enabled(control_server.is_python_exec_enabled())

        def start_control_server_if_needed():
            """Start the control server if not already running."""
            if core_rest_server is not None and not core_rest_server.is_running():
                try:
                    core_rest_server.start()
                except RuntimeError as e:
                    # The window and the control server work without it (its port is taken, say)
                    log.error(f"{e} The REST API is not available.")
            if not control_server.is_running():
                control_server.start()
                log.info(f"MCP control server started on {CONTROL_SERVER_HOST}:{CONTROL_SERVER_PORT}")
                return True
            return False

        # Load cached Anthropic API key for Claude Code
        load_claude_api_key_from_cache()

        # python_exec on from the start, without the confirmation dialog: only when --enable-python-exec or the saved
        # keep_mcp_python_exec_enabled asks for it (an unattended relaunch must not wait on a dialog).
        python_exec_reason = python_exec_enabled_at_startup(
            args.enable_python_exec, control._def.KEEP_MCP_PYTHON_EXEC_ENABLED
        )
        if python_exec_reason:
            control_server.set_python_exec_enabled(True, source=python_exec_reason)
            sync_core_service_python_exec()
            log.warning(
                f"MCP python_exec is ENABLED at startup ({python_exec_reason}), without the confirmation dialog: "
                f"MCP clients on {CONTROL_SERVER_HOST}:{CONTROL_SERVER_PORT} can run arbitrary Python in Squid"
            )

        # Auto-start server if --start-server flag is provided
        if args.start_server:
            start_control_server_if_needed()

        # Add MCP menu items to Settings menu
        settings_menu = None
        for action in menu_bar.actions():
            if action.text() == "Settings":
                settings_menu = action.menu()
                break

        if settings_menu:
            settings_menu.addSeparator()

            # Control server toggle
            control_server_action = QAction("Enable MCP Control Server", win)
            control_server_action.setCheckable(True)
            control_server_action.setChecked(control_server.is_running())  # on already with --start-server
            control_server_action.setToolTip("Start/stop the MCP control server for Claude Code integration")

            def on_control_server_toggled(checked):
                if checked:
                    start_control_server_if_needed()
                else:
                    control_server.stop()
                    log.info("MCP control server stopped")
                    if core_rest_server is not None:
                        core_rest_server.stop()

            control_server_action.toggled.connect(on_control_server_toggled)
            settings_menu.addAction(control_server_action)

            # Python exec toggle, and the saved setting that keeps it on across restarts
            python_exec_action, _ = add_python_exec_menu_actions(settings_menu, win, control_server)
            # The core service's python_exec follows the same switch. Connected after the menu's own handler, so it
            # reads what that handler decided (a declined confirmation leaves python_exec off).
            python_exec_action.toggled.connect(sync_core_service_python_exec)

            # Add Set Anthropic API Key action
            def open_api_key_dialog():
                dialog = ClaudeApiKeyDialog(parent=win)
                dialog.exec_()

            api_key_action = QAction("Set Anthropic API Key...", win)
            api_key_action.setToolTip("Set the API key used when launching Claude Code")
            api_key_action.triggered.connect(open_api_key_dialog)
            settings_menu.addAction(api_key_action)

            # Add Launch Claude Code action
            def launch_claude_code():
                # Check for API key (optional — user may already be logged in via claude.ai)
                api_key = control._def.ANTHROPIC_API_KEY
                if not api_key:
                    reply = QMessageBox.question(
                        win,
                        "API Key Not Set",
                        "No Anthropic API key is configured.\n\n"
                        "If you are already logged into claude.ai, you can skip this.\n"
                        "Otherwise, would you like to set an API key now?",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    if reply == QMessageBox.Yes:
                        open_api_key_dialog()
                        api_key = control._def.ANTHROPIC_API_KEY

                # Start control server if not running
                if start_control_server_if_needed():
                    control_server_action.setChecked(True)

                # Get the directory containing .mcp.json
                working_dir = os.path.dirname(os.path.abspath(__file__))

                # Check if claude is installed
                if not shutil.which("claude"):
                    reply = QMessageBox.question(
                        win,
                        "Claude Code Not Found",
                        "Claude Code CLI is not installed.\n\n" "Would you like to install it now?",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.Yes,
                    )
                    if reply == QMessageBox.Yes:
                        try:
                            if sys.platform in ("linux", "darwin"):
                                # Use official install script for Linux/macOS
                                install_cmd = (
                                    "curl -fsSL https://claude.ai/install.sh | bash && "
                                    "echo 'Installation complete! Press Enter to continue...' && read"
                                )
                                if sys.platform == "linux":
                                    subprocess.Popen(["gnome-terminal", "--", "bash", "-c", install_cmd])
                                else:
                                    script = f'tell application "Terminal" to do script "{install_cmd}"'
                                    subprocess.Popen(["osascript", "-e", script])
                            elif sys.platform == "win32":
                                # Use official install script for Windows (CMD version)
                                install_cmd = "curl -fsSL https://claude.ai/install.cmd -o install.cmd && install.cmd && del install.cmd"
                                subprocess.Popen(f'start cmd /k "{install_cmd}"', shell=True)
                            log.info("Started Claude Code installation")
                            QMessageBox.information(
                                win,
                                "Installation Started",
                                "Claude Code installation has started in a terminal window.\n\n"
                                "After installation completes, restart Squid to use Claude Code.",
                            )
                        except Exception as e:
                            log.error(f"Failed to start installation: {e}")
                            QMessageBox.warning(
                                win, "Installation Failed", f"Failed to start installation:\n\n{str(e)}"
                            )
                    return

                # Write a temporary launcher script so the API key never appears
                # in the terminal's visible command line (e.g., in `ps` output).
                # On Unix, the script deletes itself before launching claude.
                # On Windows, the batch file self-deletes after claude exits.
                try:
                    if sys.platform == "win32":
                        fd, script_path = tempfile.mkstemp(suffix=".bat", prefix="squid_claude_")
                        with os.fdopen(fd, "w") as f:
                            f.write("@echo off\n")
                            f.write("setlocal\n")
                            if api_key:
                                safe_key = api_key.replace("%", "%%").replace('"', '""')
                                f.write(f'set "ANTHROPIC_API_KEY={safe_key}"\n')
                            f.write('set "CLAUDE_MODEL=claude-opus-4-6"\n')
                            f.write(f'cd /d "{working_dir}"\n')
                            f.write("claude\n")
                            f.write("endlocal\n")
                            f.write('(goto) 2>nul & del "%~f0"\n')
                    else:
                        fd, script_path = tempfile.mkstemp(suffix=".sh", prefix="squid_claude_")
                        with os.fdopen(fd, "w") as f:
                            f.write("#!/bin/bash\n")
                            if api_key:
                                f.write(f"export ANTHROPIC_API_KEY={shlex.quote(api_key)}\n")
                            f.write("export CLAUDE_MODEL=claude-opus-4-6\n")
                            f.write(f"rm -f {shlex.quote(script_path)}\n")
                            f.write(f"cd {shlex.quote(working_dir)}\n")
                            f.write("claude\n")
                            # On Linux, keep the terminal open after claude exits.
                            # Unset API key so it doesn't linger in the interactive shell.
                            if sys.platform != "darwin":
                                f.write("unset ANTHROPIC_API_KEY\n")
                                f.write("exec bash\n")
                        os.chmod(script_path, 0o700)
                except Exception as e:
                    try:
                        os.unlink(script_path)
                    except (OSError, NameError) as cleanup_err:
                        log.debug(f"Failed to remove temporary launcher script during cleanup: {cleanup_err}")
                    log.error(f"Failed to create launcher script: {e}")
                    QMessageBox.warning(
                        win,
                        "Launch Failed",
                        f"Failed to create launcher script:\n\n{str(e)}",
                    )
                    return

                try:
                    if sys.platform == "darwin":  # macOS
                        bash_cmd = f"bash {shlex.quote(script_path)}"
                        escaped_cmd = bash_cmd.replace("\\", "\\\\").replace('"', '\\"')
                        script = (
                            'tell application "Terminal"\n'
                            "    activate\n"
                            f'    do script "{escaped_cmd}"\n'
                            "end tell"
                        )
                        subprocess.Popen(["osascript", "-e", script])

                    elif sys.platform == "win32":  # Windows
                        subprocess.Popen(f'start cmd /k "{script_path}"', shell=True)

                    else:  # Linux
                        terminals = [
                            ["gnome-terminal", "--", "bash", script_path],
                            ["konsole", "-e", "bash", script_path],
                            ["xfce4-terminal", "-e", f"bash {shlex.quote(script_path)}"],
                            ["xterm", "-e", f"bash {shlex.quote(script_path)}"],
                        ]
                        launched = False
                        for cmd in terminals:
                            try:
                                subprocess.Popen(cmd)
                                launched = True
                                break
                            except OSError:
                                continue

                        if not launched:
                            try:
                                os.unlink(script_path)
                            except OSError as cleanup_err:
                                log.warning(
                                    f"Failed to clean up launcher script at {script_path}: {cleanup_err}. "
                                    "This file contains the API key and should be manually deleted."
                                )
                            QMessageBox.warning(
                                win,
                                "Terminal Not Found",
                                "Could not find a supported terminal emulator.\n\n"
                                "Supported: gnome-terminal, konsole, xfce4-terminal, xterm",
                            )
                            return

                    log.info("Launched Claude Code")

                except Exception as e:
                    # Clean up temp script on failure
                    try:
                        os.unlink(script_path)
                    except OSError as cleanup_err:
                        log.warning(
                            f"Failed to clean up launcher script at {script_path}: {cleanup_err}. "
                            "This file contains the API key and should be manually deleted."
                        )
                    log.error(f"Failed to launch Claude Code: {e}")
                    QMessageBox.warning(
                        win,
                        "Launch Failed",
                        f"Failed to launch Claude Code:\n\n{str(e)}",
                    )

            launch_claude_action = QAction("Launch Claude Code", win)
            launch_claude_action.setToolTip("Open Claude Code CLI in a terminal with MCP connection")
            launch_claude_action.triggered.connect(launch_claude_code)
            settings_menu.addAction(launch_claude_action)

    # Use os._exit() to prevent segfault during Python's shutdown sequence.
    # PyQt5's C++ destructor order conflicts with Python's garbage collector.
    #
    # Note: This does NOT skip critical cleanup because:
    # - closeEvent() runs when the window closes (before app.exec_() returns)
    # - aboutToQuit signal fires before app.exec_() returns
    # All hardware cleanup (camera, stage, microcontroller) happens in closeEvent,
    # which completes before os._exit() is called.
    exit_code = app.exec_()

    # If the app is quitting mid-acquisition, request the normal abort and let the worker
    # write its end breadcrumb so the watchdog reports "aborted" rather than a crash.
    try:
        mpc = getattr(win, "multipointController", None)
        if mpc is not None and mpc.acquisition_in_progress():
            log.info("Acquisition in progress at shutdown; requesting abort before exit.")
            mpc.request_abort_aquisition()
            if getattr(mpc, "thread", None) is not None:
                mpc.thread.join(timeout=15.0)
                if mpc.thread.is_alive():
                    log.warning(
                        "Acquisition thread still alive 15s after abort request; exiting anyway — "
                        "the watchdog may report this run as a crash."
                    )
    except Exception as e:
        log.warning(f"Error during shutdown abort handling: {e}")

    gc_pause_logger.stop()  # writes out the pauses noted since its thread last looked
    logging.shutdown()  # Flush log handlers before os._exit() bypasses Python cleanup
    os._exit(exit_code)
